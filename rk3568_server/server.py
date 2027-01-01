# -*- coding: utf-8 -*-
"""
PineSentry RK3568 统一后端服务（零外部依赖，兼容 Python 3.7+）：
- 双轴 MG996R 云台控制 API（硬件 PWM / Mock 仿真自动切换）
- O5 Harness 自定义 HTTP 工具接口（/api/tools/*）
- 端云协同省流遥测与异常事件上报（SQLite 持久化）
- 飞书自定义机器人卡片告警
- 参赛级单页 Web 看板（/）
"""

import datetime
import json
import os
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

import config
import feishu
from gimbal import GimbalController
from pinedose import PineDoseManager
from storage import TelemetryStorage
from udp_receiver import UdpTrackingReceiver


class PineSentryApp:
    """应用容器，便于在生产模式和自动化单元测试中隔离实例化。"""

    def __init__(
        self,
        driver_mode: Optional[str] = None,
        db_path: Optional[str] = None,
        snapshot_dir: Optional[str] = None,
        stagger_delay_sec: Optional[float] = None,
        slew_rate_dps: Optional[float] = None,
        udp_host: Optional[str] = None,
        udp_port: Optional[int] = None,
        enable_udp: bool = True,
        missed_escalate_sec: Optional[float] = None,
    ):
        self.started_ts = time.time()
        self.gimbal = GimbalController(
            driver_mode=driver_mode,
            stagger_delay_sec=stagger_delay_sec,
            slew_rate_dps=slew_rate_dps,
        )
        self.storage = TelemetryStorage(db_path=db_path, snapshot_dir=snapshot_dir)
        self.dose = PineDoseManager(db_path=db_path)
        # 恢复持久化的云台工位预设
        for pname, pval in self.dose.load_presets().items():
            if pname in self.gimbal.presets:
                self.gimbal.presets[pname]["pan"] = pval["pan"]
                self.gimbal.presets[pname]["tilt"] = pval["tilt"]
        self.feishu_webhook_override = ""
        self._reminder_lock = threading.Lock()
        self._reminder_stop = threading.Event()
        self._visual_gate_lock = threading.Lock()
        self._visual_gate: Dict = {
            "updated_ts": 0.0,
            "stage": "idle",
            "emit": "none",
            "status": "idle",
            "plan_name": "",
            "observed_item": "",
            "reason": "",
            "message": "",
        }
        self._fired_slots = set()  # (YYYY-MM-DD, plan_name, HH:MM) 防止同一分钟重复触发
        self._udp_pkts_at_search_start = 0
        self.missed_escalate_sec = (
            float(missed_escalate_sec)
            if missed_escalate_sec is not None
            else float(os.environ.get("PINEDOSE_MISSED_ESCALATE_SEC", "900"))
        )
        self._reminder_started_m: float = 0.0
        self.reminder: Dict = {
            "state": "idle",  # idle | searching | waiting_intake | missed
            "plan_name": "",
            "bottle_hint": "",
            "schedule_time": "",
            "category": "medicine",
            "guard_mode": "privacy_patrol",  # privacy_patrol(严格隐私模式，默认) | companion(全天伴随模式)
            "auto_privacy_sec": 0,
            "message": "",
            "voice_seq": 0,
            "escalate_seq": 0,
            "escalated_at": "",
            "missed_reason": "",
            "missed_escalate_sec": self.missed_escalate_sec,
            "updated_at": "",
        }
        self.auto_privacy_delay_sec = 8.0
        self._auto_privacy_due: float = 0.0
        self._demo_chain_water_sec: float = 0.0
        self.udp_receiver: Optional[UdpTrackingReceiver] = None
        if enable_udp:
            self.udp_receiver = UdpTrackingReceiver(
                gimbal=self.gimbal,
                storage=self.storage,
                host=udp_host or config.HOST,
                port=config.UDP_PORT if udp_port is None else int(udp_port),
            )
            self.udp_receiver.start()
        self._reminder_thread = threading.Thread(target=self._reminder_loop, name="pinedose-reminder", daemon=True)
        self._reminder_thread.start()

    def is_person_present(self) -> bool:
        """根据最近 2.5 秒是否收到松果 CAM 的人脸/骨骼 UDP 追踪帧判断桌前是否有人。"""
        if self.udp_receiver is None:
            return False
        st = self.udp_receiver.get_status()
        last_ts = float(st.get("last_recv_ts", st.get("last_packet_ts", 0.0)) or 0.0)
        return (st.get("packets_ok", 0) > 0) and ((time.time() - last_ts) <= 2.5)

    def get_reminder_status(self) -> Dict:
        with self._reminder_lock:
            rem_left = max(0, int(round(self._auto_privacy_due - time.monotonic()))) if self._auto_privacy_due > 0 else 0
            return {
                **self.reminder,
                "auto_privacy_sec": rem_left,
                "person_present": self.is_person_present(),
            }

    def set_guard_mode(self, guard_mode: str, auto_privacy_delay_sec: Optional[float] = None) -> Dict:
        """切换守护模式：privacy_patrol(严格隐私：平时面壁，到点转身巡检) 或 companion(全天伴随)。"""
        mode = "companion" if str(guard_mode or "").strip().lower() == "companion" else "privacy_patrol"
        if auto_privacy_delay_sec is not None:
            self.auto_privacy_delay_sec = max(1.0, min(60.0, float(auto_privacy_delay_sec)))
        with self._reminder_lock:
            self.reminder["guard_mode"] = mode
            self.reminder["updated_at"] = time.strftime("%H:%M:%S")
            if mode == "companion":
                self._auto_privacy_due = 0.0
                self.reminder["auto_privacy_sec"] = 0
        if mode == "companion":
            try:
                self.gimbal.go_preset("user", speed_dps=40.0)
                self.gimbal.set_udp_tracking(True)
            except Exception:
                pass
        label = "严格隐私模式（平时面壁，吃药/喝水到点自动转身）" if mode == "privacy_patrol" else "全天伴随模式（持续跟拍喝水与坐姿守护）"
        return {"ok": True, "guard_mode": mode, "message": f"已切换为「{label}」", "reminder": self.get_reminder_status()}

    def trigger_reminder(
        self,
        plan_name: str = "",
        person_present: Optional[bool] = None,
        schedule_time: str = "",
        category: str = "",
    ) -> Dict:
        """触发到点提醒（支持吃药与定时喝水巡检）：若当前处于面壁休息位则自动转身唤醒，无人则满角度寻人呼叫。"""
        dash = self.dose.get_dashboard_data()
        all_plans = dash.get("plans", [])
        is_water = (str(category or "").strip().lower() == "water") or ("喝水" in str(plan_name or ""))
        if is_water:
            plans = [p for p in all_plans if p.get("category") == "water"]
        else:
            plans = [p for p in all_plans if p.get("category") != "water"]

        target = None
        if plan_name:
            for p in plans:
                if p["name"] == plan_name or plan_name in p["name"]:
                    target = p
                    break
        if target is None:
            target = next((p for p in plans if not p.get("completed")), None) or (plans[0] if plans else None)
        if target is None:
            return {"ok": False, "error": "当前没有可用的提醒计划"}

        # 取消任何待执行的自动面壁倒计时
        with self._reminder_lock:
            self._auto_privacy_due = 0.0
            self.reminder["auto_privacy_sec"] = 0
            self._reminder_started_m = time.monotonic()
            self.reminder["missed_reason"] = ""

        p_name = target["name"]
        p_cat = "water" if (is_water or target.get("category") == "water") else "medicine"
        p_hint = target.get("bottle_hint") or ("水杯" if p_cat == "water" else "指定药瓶")
        # 若云台正处于面壁休眠位（追踪已关且水平轴已卸力），先将其视为“需主动转身找人/回正”
        g_st = self.gimbal.get_status()
        waking_from_privacy = (not g_st.get("udp_tracking_enabled", True)) and (not g_st.get("pan_enabled", True))
        if person_present is None:
            present = self.is_person_present()
        else:
            present = bool(person_present)
        now_str = time.strftime("%H:%M:%S")

        if present:
            if p_cat == "water":
                msg = "该喝水啦。"
            else:
                msg = "该吃药啦，拿蓝绿瓶。"
            with self._reminder_lock:
                self.reminder["state"] = "waiting_intake"
                self.reminder["plan_name"] = p_name
                self.reminder["category"] = p_cat
                self.reminder["bottle_hint"] = p_hint
                self.reminder["schedule_time"] = schedule_time or time.strftime("%H:%M")
                self.reminder["message"] = msg
                self.reminder["voice_seq"] += 1
                self.reminder["updated_at"] = now_str
                self._waiting_since = time.monotonic()
                self._waiting_nudged = False
                self._waiting_recentered = False
                snap = dict(self.reminder)
            try:
                self.gimbal.set_idle_release_delay(5.0)
                if waking_from_privacy:
                    self.gimbal.go_preset("user", speed_dps=40.0)
                self.gimbal.set_udp_tracking(True)
            except Exception:
                pass
        else:
            if p_cat == "water":
                msg = "该喝水啦，你在哪呢？"
            else:
                msg = "该吃药啦，你在哪呢？"
            udp_pkts = self.udp_receiver.get_status().get("packets_ok", 0) if self.udp_receiver else 0
            with self._reminder_lock:
                self._udp_pkts_at_search_start = udp_pkts
                self._search_last_call_ts = time.monotonic()
                self._search_call_count = 1
                self.reminder["state"] = "searching"
                self.reminder["plan_name"] = p_name
                self.reminder["category"] = p_cat
                self.reminder["bottle_hint"] = p_hint
                self.reminder["schedule_time"] = schedule_time or time.strftime("%H:%M")
                self.reminder["message"] = msg
                self.reminder["voice_seq"] += 1
                self.reminder["updated_at"] = now_str
                snap = dict(self.reminder)
            self.gimbal.set_idle_release_delay(5.0)
            self.gimbal.start_look_around(speed_dps=32.0)

        return {"ok": True, "message": msg, "reminder": {**snap, "person_present": present}}

    def on_person_found(self) -> Dict:
        """在搜寻状态（searching）下检测到人影：立刻刹停巡视、锁定人脸并转为面对面等待服药/喝水。"""
        with self._reminder_lock:
            if self.reminder["state"] != "searching":
                return {"ok": True, "changed": False, "reminder": dict(self.reminder)}
            p_name = self.reminder["plan_name"]
            p_cat = self.reminder.get("category", "medicine")
            p_hint = self.reminder["bottle_hint"]
            if p_cat == "water":
                msg = "找到你了，喝口水吧。"
            else:
                msg = "找到你了，该吃药了。"
            self.reminder["state"] = "waiting_intake"
            self.reminder["message"] = msg
            self.reminder["voice_seq"] += 1
            self.reminder["updated_at"] = time.strftime("%H:%M:%S")
            self._waiting_since = time.monotonic()
            self._waiting_nudged = False
            self._waiting_recentered = False
            snap = dict(self.reminder)
        # 原地刹停巡视并保留 0.9s 惯性缓冲后再平滑切入 UDP 追人，杜绝巡视急停瞬间被追人包猛拉产生机械冲击
        self.gimbal.set_idle_release_delay(5.0)
        self.gimbal.stop_patrol()
        self.gimbal.set_udp_tracking(True, cooldown_sec=0.9)
        return {"ok": True, "changed": True, "message": msg, "reminder": {**snap, "person_present": True}}

    def _search_person_confirmed(self, start_pkts: int) -> bool:
        """搜寻态确认“真正扫到人”：需新增 >=8 个追踪包且最近 1s 内仍在持续来包，防画面边缘一闪而过的人影误刹停。"""
        if self.udp_receiver is None:
            return False
        st = self.udp_receiver.get_status()
        last_ts = float(st.get("last_recv_ts", 0.0) or 0.0)
        fresh = last_ts > 0 and (time.time() - last_ts) <= 1.0
        return (int(st.get("packets_ok", 0)) - int(start_pkts)) >= 8 and fresh

    def _maybe_resume_search_if_absent(self, now_m: float) -> bool:
        """waiting_intake 下连续 >2s 收不到任何追踪包（松果 CAM 画面无人即停发 UDP），说明刚才是边缘误刹停，自动恢复找人巡视，不僵在空白处。"""
        with self._reminder_lock:
            if self.reminder.get("state") != "waiting_intake":
                return False
            ws = float(getattr(self, "_waiting_since", 0.0) or 0.0)
            if ws <= 0 or (now_m - ws) < 2.0:
                return False
            p_name = str(self.reminder.get("plan_name", ""))
        if self.udp_receiver is None:
            return False
        st = self.udp_receiver.get_status()
        if int(st.get("packets_ok", 0)) <= 0:
            return False
        last_ts = float(st.get("last_recv_ts", 0.0) or 0.0)
        no_pkts_sec = (time.time() - last_ts) if last_ts > 0 else 999.0
        if no_pkts_sec <= 2.0:
            return False
        udp_pkts = int(st.get("packets_ok", 0))
        with self._reminder_lock:
            if self.reminder.get("state") != "waiting_intake":
                return False
            self._udp_pkts_at_search_start = udp_pkts
            self._search_last_call_ts = now_m
            self._search_call_count = 1
            self.reminder["state"] = "searching"
            # 只更新界面文字、不递增 voice_seq，避免反复自动搜寻时反复大声呼叫打扰
            self.reminder["message"] = "没看到人，继续找找。"
            self.reminder["updated_at"] = time.strftime("%H:%M:%S")
        self.gimbal.set_idle_release_delay(5.0)
        self.gimbal.start_look_around(speed_dps=32.0)
        return True

    def check_missed_escalation(self, now_m: Optional[float] = None) -> Optional[Dict]:
        """漏服超时升级状态机：提醒持续超过 missed_escalate_sec 未完成，流转为 missed 并触发家属红卡告警。"""
        now_val = time.monotonic() if now_m is None else float(now_m)
        with self._reminder_lock:
            st = self.reminder.get("state")
            if st not in ("searching", "waiting_intake"):
                return None
            started = float(getattr(self, "_reminder_started_m", 0.0) or 0.0)
            if started <= 0 or (now_val - started) < self.missed_escalate_sec:
                return None
            p_name = self.reminder.get("plan_name") or "当前服药计划"
            p_cat = self.reminder.get("category", "medicine")
            elapsed_min = max(1, int(round((now_val - started) / 60.0)))
            reason = f"提醒超时 {elapsed_min} 分钟仍未完成「{p_name}」"
            msg = "超时未喝水，已通知家人。" if p_cat == "water" else "超时未吃药，已通知家人。"
            self.reminder["state"] = "missed"
            self.reminder["message"] = msg
            self.reminder["missed_reason"] = reason
            self.reminder["escalate_seq"] = int(self.reminder.get("escalate_seq", 0)) + 1
            self.reminder["escalated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.reminder["voice_seq"] += 1
            self.reminder["updated_at"] = time.strftime("%H:%M:%S")
            snap = dict(self.reminder)
        try:
            self.gimbal.stop_patrol()
            self.gimbal.set_idle_release_delay(0.6)
        except Exception:
            pass
        g_st = self.gimbal.get_status()
        self.storage.record_event(
            event_type=f"漏服超时升级告警 · {p_name}",
            severity="critical",
            source="reminder-escalation",
            local_summary=reason,
            vlm_verdict=f"系统已自动升级为漏服告警状态（escalate_seq={snap['escalate_seq']}），触发家属群红卡通知。",
            confirmed=True,
            tokens_used=0,
            cloud_invoked=False,
            feishu_sent=False,
            pan=g_st["pan"],
            tilt=g_st["tilt"],
        )
        return snap

    def nbv_peek(self, step_idx: int = 0, delta_pan: float = 12.0, delta_tilt: float = 4.0) -> Dict:
        """主动下一最佳视角（Active Next-Best-View）：瓶身遮挡/模糊时小步左右交替侧转，Tilt 严格钳位在平视区防越仰越高。"""
        g_st = self.gimbal.get_status()
        cur_pan = float(g_st.get("pan", 90.0))
        cur_tilt = float(g_st.get("tilt", 90.0))
        sign = 1.0 if (int(step_idx) % 2 == 0) else -1.0
        target_pan = max(config.PAN_MIN_DEG, min(config.PAN_MAX_DEG, cur_pan + sign * abs(float(delta_pan))))
        # Tilt 不做单向累加：以 90° 平视中心交替微调，且严格限制在 [82°, 100°] 防越仰越高看天花板
        base_tilt = max(82.0, min(98.0, cur_tilt))
        target_tilt = max(82.0, min(100.0, base_tilt + sign * abs(float(delta_tilt))))
        self.gimbal.quiet_udp_tracking(seconds=1.8)
        self.gimbal.set_idle_release_delay(4.0)
        new_st = self.gimbal.set_target(pan=target_pan, tilt=target_tilt, source="nbv-peek", speed_dps=42.0)
        return {
            "ok": True,
            "step_idx": int(step_idx),
            "from": {"pan": cur_pan, "tilt": cur_tilt},
            "to": {"pan": new_st["target_pan"], "tilt": new_st["target_tilt"]},
            "gimbal": new_st,
        }

    def dismiss_reminder(self) -> Dict:
        """手动关闭/延后当前吃药提醒，停止搜寻巡视。"""
        self.gimbal.stop_patrol()
        self.gimbal.set_idle_release_delay(0.6)
        with self._reminder_lock:
            self.reminder["state"] = "idle"
            self.reminder["message"] = "好的，本次提醒已暂停。"
            self.reminder["updated_at"] = time.strftime("%H:%M:%S")
            snap = dict(self.reminder)
        return {"ok": True, "message": "好的，本次提醒已暂停。", "reminder": {**snap, "person_present": self.is_person_present()}}

    def _reminder_loop(self):
        """后台每 2 秒巡检：1) 搜寻中一旦收到新人影 UDP 包立刻锁定提醒；2) 每到计划时间自动触发提醒。"""
        while not self._reminder_stop.is_set():
            try:
                with self._reminder_lock:
                    cur_state = self.reminder["state"]
                    start_pkts = self._udp_pkts_at_search_start
                # 搜寻态下：1) 只要扫到人影立刻刹停锁脸喊吃药；2) 没找到人则边继续巡视边每隔 6.5 秒循环语音呼唤（最多 4 轮）
                if cur_state == "searching":
                    if self._search_person_confirmed(start_pkts):
                        self.on_person_found()
                        self._reminder_stop.wait(0.15)
                        continue
                    now_m = time.monotonic()
                    # 若当前一轮左右巡视刚转完但还没找到人，自动续巡并呼唤
                    if not self.gimbal.patrolling:
                        with self._reminder_lock:
                            cnt = getattr(self, "_search_call_count", 1)
                            last_c = getattr(self, "_search_last_call_ts", 0.0)
                            p_name = self.reminder["plan_name"]
                        if cnt < 4 and (now_m - last_c) >= 6.5:
                            calls = [
                                "该吃药了，快过来吧。",
                                "别忘了吃药哦。",
                                "记得回来吃药。",
                            ]
                            next_msg = calls[min(cnt - 1, len(calls) - 1)]
                            with self._reminder_lock:
                                self._search_call_count = cnt + 1
                                self._search_last_call_ts = now_m
                                self.reminder["message"] = next_msg
                                self.reminder["voice_seq"] += 1
                                self.reminder["updated_at"] = time.strftime("%H:%M:%S")
                            self.gimbal.start_look_around(speed_dps=32.0)
                    self.check_missed_escalation()
                # 等待服药/喝水态下：
                # 1) 若喊“找到你啦”后却在边缘刹停把人甩出画面（连续 >4.5 秒看不到人且偏离中心 >35°），自动平滑回正 90° 找回视野！
                # 2) 若 35 秒内仍未完成且人在桌前，温柔二次提醒一次
                if cur_state == "waiting_intake":
                    if self._maybe_resume_search_if_absent(time.monotonic()):
                        self._reminder_stop.wait(0.15)
                        continue
                    if not self.is_person_present():
                        with self._reminder_lock:
                            ws = getattr(self, "_waiting_since", 0.0)
                            recentered = getattr(self, "_waiting_recentered", False)
                        g_now = self.gimbal.get_status()
                        if ws > 0 and (not recentered) and (time.monotonic() - ws) >= 4.5 and (not g_now.get("patrolling")) and abs(g_now.get("pan", 90.0) - 90.0) >= 35.0:
                            with self._reminder_lock:
                                self._waiting_recentered = True
                            try:
                                self.gimbal.go_preset("user", speed_dps=40.0)
                                self.gimbal.set_udp_tracking(True)
                            except Exception:
                                pass
                    else:
                        with self._reminder_lock:
                            self._waiting_recentered = False
                            ws = getattr(self, "_waiting_since", 0.0)
                            nudged = getattr(self, "_waiting_nudged", True)
                            if ws > 0 and (not nudged) and (time.monotonic() - ws) >= 35.0:
                                p_cat = self.reminder.get("category", "medicine")
                                self.reminder["message"] = (
                                    "还没喝水哦。"
                                    if p_cat == "water"
                                    else "还没吃药哦。"
                                )
                                self.reminder["voice_seq"] += 1
                                self.reminder["updated_at"] = time.strftime("%H:%M:%S")
                                self._waiting_nudged = True
                    self.check_missed_escalation()
                # 空闲态下：1) 若严格隐私模式面壁倒计时到点，自动扭头 155° 物理面壁卸力；2) 检查计划时间自动触发提醒
                if cur_state == "idle":
                    due_ts = 0.0
                    with self._reminder_lock:
                        if self.reminder.get("guard_mode") == "privacy_patrol" and self._auto_privacy_due > 0:
                            due_ts = self._auto_privacy_due
                    if due_ts > 0 and time.monotonic() >= due_ts:
                        chain_water = 0.0
                        with self._reminder_lock:
                            self._auto_privacy_due = 0.0
                            self.reminder["auto_privacy_sec"] = 0
                            self.reminder["message"] = "休息啦。"
                            self.reminder["voice_seq"] += 1
                            self.reminder["updated_at"] = time.strftime("%H:%M:%S")
                            if self._demo_chain_water_sec > 0:
                                chain_water = self._demo_chain_water_sec
                                self._demo_chain_water_sec = 0.0
                        try:
                            self.gimbal.go_preset("privacy", speed_dps=38.0)
                        except Exception:
                            pass
                        # 一键演示隐私闭环：面壁后自动接力安排一次定时喝水巡检唤醒（完整演示吃药->面壁->喝水->再面壁）
                        if chain_water > 0:
                            def _chain_fire_water(delay_s=chain_water):
                                time.sleep(delay_s)
                                self.trigger_reminder(category="water", person_present=None, schedule_time=time.strftime("%H:%M:%S"))
                            threading.Thread(target=_chain_fire_water, daemon=True).start()

                    now_dt = datetime.datetime.now()
                    today_s = now_dt.strftime("%Y-%m-%d")
                    dash = self.dose.get_dashboard_data()
                    fired_now = False
                    for p in dash.get("plans", []):
                        if p.get("completed"):
                            continue
                        times = [t.strip() for t in str(p.get("schedule_times", "")).split(",") if t.strip()]
                        for t_str in times:
                            try:
                                hh, mm = map(int, t_str.split(":"))
                                sched_dt = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
                            except Exception:
                                continue
                            # 允许 5 分钟补发窗口：避免整点那一分钟因忙于其他状态导致永久漏提醒
                            lag_sec = (now_dt - sched_dt).total_seconds()
                            if 0.0 <= lag_sec <= 300.0:
                                slot = (today_s, p["name"], t_str)
                                if slot not in self._fired_slots:
                                    self._fired_slots.add(slot)
                                    self.trigger_reminder(
                                        plan_name=p["name"],
                                        schedule_time=t_str,
                                        category=p.get("category", "medicine"),
                                    )
                                    fired_now = True
                                    break
                        if fired_now:
                            break
            except Exception as exc:
                print(f"[REMINDER-LOOP-ERR] {exc}", flush=True)
            self._reminder_stop.wait(0.15 if cur_state == "searching" else 0.5)

    def get_feishu_webhook(self) -> str:
        return (self.feishu_webhook_override or config.FEISHU_WEBHOOK_URL).strip()

    def update_visual_gate(self, data: Dict) -> Dict:
        """同步后台视觉守门员（MiniCPM-V + AprilTag + FSM）的最新判定快照，供 O5.5 降权工具查询。"""
        with self._visual_gate_lock:
            self._visual_gate = {
                "updated_ts": time.time(),
                "stage": str(data.get("stage", "") or "idle").strip(),
                "emit": str(data.get("emit", "") or "none").strip(),
                "status": str(data.get("status", "") or "idle").strip(),
                "plan_name": str(data.get("plan_name", "") or "").strip(),
                "observed_item": str(data.get("observed_item", "") or "").strip(),
                "reason": str(data.get("reason", "") or "").strip(),
                "message": str(data.get("message", "") or "").strip(),
            }
            return dict(self._visual_gate)

    def handle_o5_verify_request(self, data: Dict) -> Dict:
        """O5.5 降权核验入口：剥夺前台对话模型直接拍板打卡权限，仅依据后台视觉守门员证据池裁决。"""
        req_plan = str(data.get("plan_name", "") or "").strip()
        now_ts = time.time()
        with self._visual_gate_lock:
            vg = dict(self._visual_gate)
        age = now_ts - float(vg.get("updated_ts", 0.0) or 0.0)
        vg_status = vg.get("status", "idle")
        vg_emit = vg.get("emit", "none")
        vg_plan = vg.get("plan_name") or req_plan or "当前服药计划"
        vg_item = vg.get("observed_item", "")
        vg_reason = vg.get("reason", "")

        # 判定请求的计划与最近视觉证据是否属于同一计划（严禁把“喝水”证据张冠李戴给“降压药”！）
        vg_plan_raw = vg.get("plan_name", "").strip()
        is_req_water = ("喝水" in req_plan) or ("water" in req_plan.lower())
        is_vg_water = ("喝水" in vg_plan_raw) or ("water" in vg_plan_raw.lower())
        plan_matched = True
        if req_plan and vg_plan_raw:
            if is_req_water != is_vg_water:
                plan_matched = False
            elif (req_plan not in vg_plan_raw) and (vg_plan_raw not in req_plan):
                plan_matched = False

        if not plan_matched and age <= 35.0 and vg_status != "idle":
            return {
                "ok": True,
                "verified": False,
                "status": "no_visual_evidence",
                "plan_name": req_plan,
                "observed_other_plan": vg_plan_raw,
                "authority": "visual_guard_fsm",
                "evidence_age_sec": round(age, 1),
                "message": (
                    f"后台视觉守门员刚才只记录到了「{vg_plan_raw}」，还没有亲眼看到您操作「{req_plan}」的画面。"
                    f"「{req_plan}」尚未打卡，请把对应物品拿到镜头前完成哦。"
                ),
            }

        # 1. 后台视觉守门员最近 35 秒内已亲眼确认完成打卡
        if age <= 35.0 and (vg_status == "verified" or vg_emit in ("complete_med", "complete_water")):
            msg = vg.get("message") or f"后台视觉守门员已亲眼确认「{vg_plan}」打卡成功，请温柔表扬用户！"
            return {
                "ok": True,
                "verified": True,
                "status": "verified",
                "plan_name": vg_plan,
                "authority": "visual_guard_fsm",
                "evidence_age_sec": round(age, 1),
                "message": msg,
            }

        # 2. 后台视觉守门员最近 25 秒内拦阻了错药瓶
        if age <= 25.0 and (vg_status == "wrong_bottle_blocked" or vg_emit == "wrong_bottle"):
            msg = (
                vg.get("message")
                or f"视觉守门员检测到拿错了药瓶（看到：{vg_item or '非目标药瓶'}），请立刻提醒用户放下并换回正确药瓶！"
            )
            return {
                "ok": True,
                "verified": False,
                "status": "wrong_bottle_blocked",
                "plan_name": vg_plan,
                "authority": "visual_guard_fsm",
                "evidence_age_sec": round(age, 1),
                "message": msg,
            }

        # 3. 后台视觉守门员触发了防重吃拦阻（或计划本身处于冷却期）
        if age <= 35.0 and (vg_status == "duplicate_blocked" or vg_emit == "duplicate_blocked"):
            msg = vg.get("message") or f"防重吃守门员提醒：「{vg_plan}」刚刚已经吃过啦，请制止用户不要重复服用！"
            return {
                "ok": True,
                "verified": False,
                "status": "duplicate_blocked",
                "plan_name": vg_plan,
                "authority": "visual_guard_fsm",
                "evidence_age_sec": round(age, 1),
                "message": msg,
            }

        # 4. 后台视觉已确认拿对药瓶，正在等喝水送服
        if age <= 35.0 and vg_emit in ("open_med_armed", "corrected_bottle"):
            return {
                "ok": True,
                "verified": False,
                "status": "waiting_water",
                "plan_name": vg_plan,
                "authority": "visual_guard_fsm",
                "evidence_age_sec": round(age, 1),
                "message": f"视觉守门员已确认您拿对了「{vg_plan}」，请提醒用户喝水送服，喝完后系统会自动完成打卡。",
            }

        # 5. 后台视觉正在观察喝水，等待放下杯子
        if age <= 20.0 and vg_emit == "water_drinking_armed":
            return {
                "ok": True,
                "verified": False,
                "status": "waiting_put_down",
                "plan_name": vg_plan,
                "authority": "visual_guard_fsm",
                "evidence_age_sec": round(age, 1),
                "message": "视觉守门员看到您正在喝水，放下杯子后系统就会自动记录完成。",
            }

        # 6. 瓶身标签被手指遮挡看不清
        if age <= 20.0 and vg_emit in ("unclear", "unclear_soft"):
            return {
                "ok": True,
                "verified": False,
                "status": "unclear",
                "plan_name": vg_plan,
                "authority": "visual_guard_fsm",
                "evidence_age_sec": round(age, 1),
                "message": "视觉守门员暂时没看清瓶身标签，请提醒用户把药瓶标签转正面向镜头。",
            }

        # 7. 默认兜底：严禁仅凭口头声称打卡（眼见为实铁律）
        return {
            "ok": True,
            "verified": False,
            "status": "no_visual_evidence",
            "plan_name": vg_plan,
            "authority": "visual_guard_fsm",
            "evidence_age_sec": round(age, 1) if vg.get("updated_ts") else -1,
            "reason": vg_reason,
            "message": (
                f"后台视觉守门员还没有亲眼看到您操作「{vg_plan}」或喝水的画面。"
                "为防止漏吃、吃错或糊涂重吃，系统不能仅凭口头打卡；请把药瓶或水杯拿到镜头前完成，守门员看到后会自动打卡。"
            ),
        }

    def build_status(self) -> Dict:
        with self._visual_gate_lock:
            vg_snap = dict(self._visual_gate)
        return {
            "ok": True,
            "uptime_sec": round(time.time() - self.started_ts, 1),
            "gimbal": self.gimbal.get_status(),
            "stats": self.storage.get_summary(),
            "dose": self.dose.get_dashboard_data(),
            "reminder": self.get_reminder_status(),
            "visual_gate": vg_snap,
            "udp": self.udp_receiver.get_status() if self.udp_receiver else {"enabled": False, "port": 0, "packets_ok": 0},
            "feishu_configured": bool(self.get_feishu_webhook()),
        }

    def execute_verify_intake(self, data: Dict, source: str = "pinedose") -> Dict:
        """统一执行眼见为实核验：联动云台拟人动作、事件时间线与飞书推送。"""
        img_b64 = str(data.get("image_b64", ""))
        image_url = ""
        if img_b64:
            try:
                fn = self.storage.save_snapshot_base64(img_b64)
                image_url = f"/snapshots/{fn}" if fn else ""
            except Exception:
                image_url = ""

        res = self.dose.verify_intake(
            plan_name=str(data.get("plan_name", "")),
            plan_id=data.get("plan_id"),
            observed_bottle=str(data.get("observed_bottle", "")),
            bottle_mismatch=bool(data.get("bottle_mismatch", False)),
            swallowed=bool(data.get("swallowed", True)),
            vlm_verdict=str(data.get("vlm_verdict", "")),
            image_url=image_url,
            bypass_dup_guard=bool(data.get("bypass_dup_guard", False)),
        )

        # 自动触发云台拟人动作（点头表扬 / 摇头拦阻 / 好奇观察）
        action = res.get("action")
        if action in ("nod", "shake", "curious") and bool(data.get("trigger_gimbal", True)):
            # 拟人动作窗口内禁止 0.6s 空闲立即断 Pan 电，避免点头收尾后松劲→上电猛追产生冲击
            self.gimbal.set_idle_release_delay(3.5)
            self.gimbal.express_emotion(action)

        # 同步记入端云省流时间线
        status = res.get("status", "")
        if source != "o5-harness" and status in ("verified", "wrong_bottle_blocked", "duplicate_blocked"):
            p_name_resolved = res.get("plan_name") or str(data.get("plan_name", ""))
            vg_msg = str(res.get("message", ""))
            if status == "verified" and ("喝水" in p_name_resolved or res.get("category") == "water"):
                vg_msg = "喝水打卡成功！"
            self.update_visual_gate({
                "stage": status,
                "emit": status,
                "status": status,
                "plan_name": p_name_resolved,
                "observed_item": str(data.get("observed_bottle", "")),
                "reason": str(data.get("vlm_verdict", "")),
                "message": vg_msg,
            })
        if status in ("verified", "wrong_bottle_blocked", "duplicate_blocked"):
            g_st = self.gimbal.get_status()
            severity = "info" if status == "verified" else "warning"
            ev_title_map = {
                "verified": f"眼见为实打卡 · {res['plan_name']}",
                "wrong_bottle_blocked": f"防吃错药拦阻 · {res['plan_name']}",
                "duplicate_blocked": f"防糊涂重吃拦阻 · {res['plan_name']}",
            }
            ev = self.storage.record_event(
                event_type=ev_title_map.get(status, res["plan_name"]),
                severity=severity,
                source=source,
                local_summary=f"核对物品：{data.get('observed_bottle') or res['plan_name']}",
                vlm_verdict=res["vlm_verdict"],
                confirmed=(status != "verified"),
                tokens_used=int(data.get("tokens_used", 560)),
                cloud_invoked=True,
                feishu_sent=False,
                pan=g_st["pan"],
                tilt=g_st["tilt"],
            )
            notify = bool(data.get("notify_feishu", False))
            feishu_res = {"sent": False, "reason": "未开启推送"}
            if notify:
                feishu_res = feishu.send_feishu_alert(
                    ev, self.storage.get_summary(), webhook_url=self.get_feishu_webhook()
                )
                if feishu_res.get("sent") and res.get("log_id"):
                    self.dose.mark_log_feishu_sent(res["log_id"], True)
            res["feishu"] = feishu_res
            res["event"] = ev

        # 若核验通过：1) 结束当前进行中的提醒；2) 若处于严格隐私模式，安排延迟 8 秒自动物理面壁休息
        # 若触发防吃错/防重吃拦阻：立刻取消待执行的面壁倒计时，继续盯着老人换对药！
        if res.get("status") in ("wrong_bottle_blocked", "duplicate_blocked"):
            with self._reminder_lock:
                self._auto_privacy_due = 0.0
                self.reminder["auto_privacy_sec"] = 0
            # 拦阻换瓶时立即恢复持续追人并延长不断电窗口，确保换对药瓶能及时看到、不误静默
            self.gimbal.set_udp_tracking(True)
            self.gimbal.set_idle_release_delay(5.0)
        elif res.get("status") == "verified":
            with self._reminder_lock:
                if self.reminder["state"] in ("searching", "waiting_intake", "missed"):
                    if (
                        not self.reminder["plan_name"]
                        or self.reminder["plan_name"] == res.get("plan_name")
                        or self.reminder.get("category") == res.get("category")
                    ):
                        self.reminder["state"] = "idle"
                        self.reminder["updated_at"] = time.strftime("%H:%M:%S")
                if self.reminder.get("guard_mode") == "privacy_patrol":
                    self._auto_privacy_due = time.monotonic() + self.auto_privacy_delay_sec
                    # 已挂上自动面壁倒计时：点头结束后不再切回高速追人来回拉扯，原地柔和停稳直到直接面壁
                    self.gimbal.quiet_udp_tracking(seconds=self.auto_privacy_delay_sec + 1.5)
                    self.gimbal.set_idle_release_delay(self.auto_privacy_delay_sec + 1.5)
        res["dose"] = self.dose.get_dashboard_data()
        res["reminder"] = self.get_reminder_status()
        return res

    def simulate_demo_cycle(self) -> Dict:
        """一键注入一轮贴近真实的端云协同演示数据（供硬件未到齐时联调大屏）。"""
        local_delta = random.randint(95, 165)
        self.storage.record_heartbeat(local_frames_delta=local_delta)

        # 随机演示两类典型场景：误报过滤 vs 真实异常确认
        scenarios = [
            {
                "event_type": "疑似跌倒（已拦截误报）",
                "severity": "info",
                "source": "pineacam-yolo-pose",
                "local_summary": "本地 Pose 检测到人体宽高比骤变 + 头部高度下降 42%，触发二次复核",
                "vlm_verdict": "MiniCPM-V-4.7 复核：用户正在桌下弯腰捡笔，肢体支撑正常，判定为误报，未触发语音打扰。",
                "confirmed": False,
                "tokens_used": 620,
                "pan": random.choice([62.0, 75.0, 112.0]),
                "tilt": random.choice([68.0, 72.0]),
            },
            {
                "event_type": "持续低头/驼背久坐",
                "severity": "warning",
                "source": "pineacam-yolo-pose",
                "local_summary": "本地 Pose 连续 45 秒检测到颈肩夹角 < 128°，触发二次复核",
                "vlm_verdict": "MiniCPM-V-4.7 复核：确认存在明显低头驼背姿势，已通过 VoxCPM2 播报柔和坐姿提醒。",
                "confirmed": True,
                "tokens_used": 740,
                "pan": random.choice([84.0, 96.0, 105.0]),
                "tilt": random.choice([88.0, 98.0]),
            },
            {
                "event_type": "桌面离座巡检完成",
                "severity": "info",
                "source": "o5-harness-tool",
                "local_summary": "用户通过 O5 Harness 语音指令触发主动环顾巡检",
                "vlm_verdict": "MiniCPM-o 5：已调用 set_gimbal 完成桌面左右扫描，未发现异常，已归中待命。",
                "confirmed": False,
                "tokens_used": 480,
                "pan": 90.0,
                "tilt": 90.0,
            },
        ]
        chosen = random.choice(scenarios)
        self.gimbal.set_target(pan=chosen["pan"], tilt=chosen["tilt"], source="demo-sim")
        ev = self.storage.record_event(
            event_type=chosen["event_type"],
            severity=chosen["severity"],
            source=chosen["source"],
            local_summary=chosen["local_summary"],
            vlm_verdict=chosen["vlm_verdict"],
            confirmed=chosen["confirmed"],
            tokens_used=chosen["tokens_used"],
            cloud_invoked=True,
            feishu_sent=False,
            pan=chosen["pan"],
            tilt=chosen["tilt"],
        )
        return {
            "ok": True,
            "local_frames_added": local_delta,
            "event": ev,
            "status": self.build_status(),
        }

    def shutdown(self):
        self._reminder_stop.set()
        if self._reminder_thread.is_alive():
            self._reminder_thread.join(timeout=0.5)
        if self.udp_receiver is not None:
            self.udp_receiver.stop()
        try:
            self.storage.flush()
        except Exception:
            pass
        self.gimbal.shutdown()


def make_handler(app: PineSentryApp):
    """创建绑定到指定 PineSentryApp 实例的 HTTP 处理器类。"""

    class PineSentryRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, payload: Dict):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, code: int, text: str, content_type: str = "text/plain; charset=utf-8"):
            body = text.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Dict:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 5 * 1024 * 1024))
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html", "/themes", "/styles_demo.html", "/elder", "/elder.html"):
                if path in ("/themes", "/styles_demo.html"):
                    fname = "styles_demo.html"
                elif path in ("/elder", "/elder.html"):
                    fname = "elder.html"
                else:
                    fname = "index.html"
                html_path = os.path.join(config.STATIC_DIR, fname)
                if not os.path.exists(html_path):
                    self.send_error(404, f"{fname} not found")
                    return
                with open(html_path, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return

            if path.startswith("/snapshots/"):
                filename = os.path.basename(path[len("/snapshots/"):])
                if not filename or "/" in filename or "\\" in filename or ".." in filename:
                    self.send_error(400, "Invalid filename")
                    return
                full_path = os.path.join(app.storage.snapshot_dir, filename)
                if not os.path.isfile(full_path):
                    self.send_error(404, "Snapshot not found")
                    return
                with open(full_path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "pinesentry-rk3568",
                        "driver_mode": app.gimbal.driver_mode,
                        "udp_port": app.udp_receiver.bound_port if app.udp_receiver else 0,
                        "uptime_sec": round(time.time() - app.started_ts, 1),
                    },
                )
                return

            if path == "/api/status":
                self._send_json(200, app.build_status())
                return

            if path == "/api/events":
                qs = parse_qs(parsed.query)
                limit = int(qs.get("limit", ["30"])[0])
                self._send_json(200, {"ok": True, "events": app.storage.list_events(limit=limit)})
                return

            if path == "/api/dose/dashboard":
                self._send_json(200, {"ok": True, "dose": app.dose.get_dashboard_data()})
                return

            if path == "/api/dose/weekly":
                qs = parse_qs(parsed.query)
                days = int(qs.get("days", ["7"])[0])
                self._send_json(200, {"ok": True, "weekly": app.dose.get_weekly_report(days=days)})
                return

            if path == "/api/o5-snippet":
                snippet_path = os.path.join(config.BASE_DIR, "o5_tools_snippet.json")
                if os.path.exists(snippet_path):
                    with open(snippet_path, "r", encoding="utf-8") as f:
                        self._send_text(200, f.read(), "application/json; charset=utf-8")
                    return
                self._send_json(404, {"ok": False, "error": "snippet not found"})
                return

            self.send_error(404, "Not Found")

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path
            data = self._read_json()

            try:
                # 1. 云台直接控制接口（Web 滑块 / MaixPy 追踪高频调用）
                if path == "/api/gimbal/target":
                    st = app.gimbal.set_target(
                        pan=data.get("pan"),
                        tilt=data.get("tilt"),
                        source=str(data.get("source", "web")),
                        speed_dps=data.get("speed_dps"),
                    )
                    self._send_json(200, {"ok": True, "gimbal": st})
                    return

                if path == "/api/gimbal/nbv_peek":
                    res = app.nbv_peek(
                        step_idx=int(data.get("step_idx", 0) or 0),
                        delta_pan=float(data.get("delta_pan", 12.0) or 12.0),
                        delta_tilt=float(data.get("delta_tilt", 6.0) or 6.0),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/dose/mark_feishu_sent":
                    updated = app.dose.mark_log_feishu_sent(
                        log_id=data.get("log_id"),
                        sent=bool(data.get("sent", True)),
                    )
                    self._send_json(200, {"ok": True, "updated": updated})
                    return

                if path == "/api/gimbal/relative":
                    st = app.gimbal.move_relative(
                        d_pan=float(data.get("d_pan", 0.0)),
                        d_tilt=float(data.get("d_tilt", 0.0)),
                        source=str(data.get("source", "web-nudge")),
                    )
                    self._send_json(200, {"ok": True, "gimbal": st})
                    return

                if path == "/api/gimbal/center":
                    st = app.gimbal.center(source=str(data.get("source", "web-center")))
                    self._send_json(200, {"ok": True, "gimbal": st})
                    return

                if path == "/api/gimbal/look_around":
                    speed = float(data.get("speed_dps", 55.0))
                    st = app.gimbal.start_look_around(speed_dps=speed)
                    self._send_json(200, {"ok": True, "gimbal": st})
                    return

                if path == "/api/gimbal/release":
                    st = app.gimbal.release()
                    self._send_json(200, {"ok": True, "gimbal": st})
                    return

                if path == "/api/gimbal/udp_tracking":
                    st = app.gimbal.set_udp_tracking(bool(data.get("enabled", True)))
                    self._send_json(200, {"ok": True, "gimbal": st})
                    return

                if path == "/api/gimbal/preset":
                    preset_name = str(data.get("preset", "user")).strip()
                    speed = float(data.get("speed_dps", 38.0))
                    st = app.gimbal.go_preset(preset_name, speed_dps=speed)
                    self._send_json(200, {"ok": True, "gimbal": st})
                    return

                if path == "/api/gimbal/preset/save":
                    preset_name = str(data.get("preset", "")).strip()
                    saved = app.gimbal.save_preset(
                        preset_name,
                        pan=data.get("pan"),
                        tilt=data.get("tilt"),
                    )
                    app.dose.save_preset(preset_name, saved["pan"], saved["tilt"], saved.get("label", ""))
                    self._send_json(200, {"ok": True, "preset": saved, "gimbal": app.gimbal.get_status()})
                    return

                if path == "/api/gimbal/emotion":
                    gesture = str(data.get("gesture", "nod")).strip()
                    st = app.gimbal.express_emotion(gesture)
                    self._send_json(200, {"ok": True, "gimbal": st})
                    return

                # 1.5 PineDose 服药/喝水计划与核验 API
                if path == "/api/dose/plans":
                    plan = app.dose.add_or_update_plan(
                        name=str(data.get("name", "")),
                        category=str(data.get("category", "medicine")),
                        dosage=str(data.get("dosage", "")),
                        bottle_hint=str(data.get("bottle_hint", "")),
                        schedule_times=str(data.get("schedule_times", "09:00")),
                        daily_target=int(data.get("daily_target", 1)),
                        dup_guard_minutes=int(data.get("dup_guard_minutes", 180)),
                    )
                    self._send_json(200, {"ok": True, "plan": plan, "dose": app.dose.get_dashboard_data()})
                    return

                if path == "/api/dose/plans/delete":
                    ok_del = app.dose.delete_plan(int(data.get("id", 0)))
                    self._send_json(200, {"ok": ok_del, "dose": app.dose.get_dashboard_data()})
                    return

                if path == "/api/dose/verify":
                    res = app.execute_verify_intake(data, source=str(data.get("source", "web-dashboard")))
                    self._send_json(200, res)
                    return

                if path == "/api/dose/water":
                    dash = app.dose.get_dashboard_data()
                    water_plan = next((p for p in dash.get("plans", []) if p.get("category") == "water"), None)
                    water_name = water_plan["name"] if water_plan else "日常主动喝水"
                    cups = max(1, min(5, int(data.get("cups", 1) or 1)))
                    res = {}
                    for _ in range(cups):
                        res = app.execute_verify_intake(
                            {
                                "plan_name": water_name,
                                "observed_bottle": str(data.get("observed_bottle") or "水杯"),
                                "bottle_mismatch": False,
                                "swallowed": True,
                                "vlm_verdict": str(data.get("vlm_verdict") or "眼见为实确认：已喝水补水"),
                                "image_b64": str(data.get("image_b64", "")),
                                "bypass_dup_guard": bool(data.get("bypass_dup_guard", True)),
                                "trigger_gimbal": bool(data.get("trigger_gimbal", True)),
                            },
                            source=str(data.get("source", "water-verify")),
                        )
                    self._send_json(200, res)
                    return

                if path == "/api/dose/reset":
                    app.dose.reset_logs()
                    self._send_json(200, {"ok": True, "dose": app.dose.get_dashboard_data()})
                    return

                # 2. O5 Harness 自定义 HTTP 工具接口（返回清晰中文结果供前台口播）
                if path == "/api/tools/go_preset":
                    preset = str(data.get("preset", "user")).strip()
                    st = app.gimbal.go_preset(preset, speed_dps=float(data.get("speed", 38.0)))
                    label_map = {"user": "人物对话位", "med_tray": "药盒/水杯角位", "privacy": "物理隐私面壁位（已自动释放力矩）"}
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": f"云台已切换到{label_map.get(preset, preset)}",
                            "gimbal": st,
                        },
                    )
                    return

                if path == "/api/tools/express_emotion":
                    gesture = str(data.get("gesture", "nod")).strip()
                    st = app.gimbal.express_emotion(gesture)
                    g_map = {"nod": "开心点头", "shake": "摇头提醒", "curious": "好奇探头"}
                    self._send_json(
                        200,
                        {"ok": True, "message": f"已执行拟人动作：{g_map.get(gesture, gesture)}", "gimbal": st},
                    )
                    return

                if path == "/api/tools/add_med_plan":
                    plan = app.dose.add_or_update_plan(
                        name=str(data.get("name", "")),
                        category=str(data.get("category", "medicine")),
                        dosage=str(data.get("dosage", "")),
                        bottle_hint=str(data.get("bottle_hint", "")),
                        schedule_times=str(data.get("schedule_times", "09:00")),
                        daily_target=int(data.get("daily_target", 1)),
                        dup_guard_minutes=int(data.get("dup_guard_minutes", 180)),
                    )
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": f"已为你建好计划「{plan['name']}」（{plan['dosage']}，时间 {plan['schedule_times']}），瓶身特征已记住：{plan['bottle_hint'] or '无'}。",
                            "plan": plan,
                        },
                    )
                    return

                if path == "/api/internal/visual_gate":
                    snap = app.update_visual_gate(data)
                    self._send_json(200, {"ok": True, "visual_gate": snap})
                    return

                if path == "/api/system/sync_time":
                    # 接收 PC 中继桥推送的精准时间，自动校准无外网/无 RTC 电池的鲁班猫2 系统时钟
                    import subprocess
                    target_str = str(data.get("time_str", "") or "").strip()
                    epoch = data.get("epoch")
                    before_str = time.strftime("%Y-%m-%d %H:%M:%S")
                    synced = False
                    err_msg = ""
                    try:
                        if epoch is not None and abs(float(epoch) - time.time()) <= 5.0:
                            synced = True
                        elif target_str and os.name != "nt":
                            cp = subprocess.run(["date", "-s", target_str], capture_output=True, text=True, timeout=4)
                            synced = (cp.returncode == 0)
                            if not synced:
                                err_msg = (cp.stderr or cp.stdout or "").strip()
                    except Exception as exc:
                        err_msg = str(exc)
                    self._send_json(
                        200,
                        {
                            "ok": synced or (os.name == "nt"),
                            "synced": synced,
                            "before": before_str,
                            "after": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "error": err_msg,
                        },
                    )
                    return

                if path in ("/api/tools/request_verify_intake", "/api/tools/verify_intake"):
                    # 双模安全降权：O5.5 语音管家不得直接拍板打卡，必须由后端视觉守门员证据池裁决
                    res = app.handle_o5_verify_request(data)
                    self._send_json(200, res)
                    return

                if path == "/api/tools/check_history":
                    reply = app.dose.build_voice_history_reply()
                    self._send_json(200, {"ok": True, "message": reply, "dose": app.dose.get_dashboard_data()})
                    return

                if path == "/api/tools/weekly_report":
                    days = int(data.get("days", 7) or 7)
                    reply = app.dose.build_weekly_voice_reply(days=days)
                    self._send_json(200, {"ok": True, "message": reply, "weekly": app.dose.get_weekly_report(days=days)})
                    return
                if path == "/api/tools/set_gimbal":
                    pan = data.get("pan")
                    tilt = data.get("tilt")
                    reason = str(data.get("reason", "O5 语音指令")).strip()
                    st = app.gimbal.set_target(pan=pan, tilt=tilt, source="o5-harness")
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": f"云台已平滑转向 Pan={st['target_pan']}°、Tilt={st['target_tilt']}°（原因：{reason}）",
                            "gimbal": st,
                        },
                    )
                    return

                if path == "/api/tools/look_around":
                    speed = float(data.get("speed", 55.0))
                    st = app.gimbal.start_look_around(speed_dps=speed)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": "已启动云台左右平滑巡视（40° → 140° → 90° 归中）",
                            "gimbal": st,
                        },
                    )
                    return

                if path == "/api/tools/center_gimbal":
                    st = app.gimbal.center(source="o5-harness")
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": "云台已安全归中至 Pan=90°、Tilt=90°",
                            "gimbal": st,
                        },
                    )
                    return

                if path == "/api/tools/report_event":
                    event_type = str(data.get("event_type", "语音记录事件")).strip()
                    summary_txt = str(data.get("summary", "O5 Harness 主动上报")).strip()
                    severity = str(data.get("severity", "warning")).strip()
                    notify = bool(data.get("notify_feishu", True))
                    g_st = app.gimbal.get_status()
                    ev = app.storage.record_event(
                        event_type=event_type,
                        severity=severity,
                        source="o5-harness",
                        local_summary="O5 Harness 实时对话触发",
                        vlm_verdict=summary_txt,
                        confirmed=(severity in ("warning", "critical", "high", "alert")),
                        tokens_used=int(data.get("tokens_used", 0)),
                        cloud_invoked=True,
                        image_b64=str(data.get("image_b64", "")),
                        feishu_sent=False,
                        pan=g_st["pan"],
                        tilt=g_st["tilt"],
                    )
                    feishu_res = {"sent": False, "reason": "未开启推送"}
                    if notify:
                        feishu_res = feishu.send_feishu_alert(
                            ev, app.storage.get_summary(), webhook_url=app.get_feishu_webhook()
                        )
                        if feishu_res.get("sent"):
                            ev["feishu_sent"] = True
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": f"事件「{event_type}」已记录到看板" + ("并推送飞书" if feishu_res.get("sent") else "（飞书未配置，仅本地入库）"),
                            "event": ev,
                            "feishu": feishu_res,
                        },
                    )
                    return

                # 3. 松果 CAM 哨兵端遥测与异常事件上报
                if path == "/api/telemetry/heartbeat":
                    stats = app.storage.record_heartbeat(
                        local_frames_delta=int(data.get("local_frames", 1)),
                        local_suspects_delta=int(data.get("local_suspects", 0)),
                    )
                    self._send_json(200, {"ok": True, "stats": stats})
                    return

                if path == "/api/events":
                    g_st = app.gimbal.get_status()
                    confirmed = bool(data.get("confirmed", False))
                    notify = bool(data.get("notify_feishu", confirmed))
                    ev = app.storage.record_event(
                        event_type=str(data.get("event_type", "异常初筛")),
                        severity=str(data.get("severity", "warning" if confirmed else "info")),
                        source=str(data.get("source", "pineacam")),
                        local_summary=str(data.get("local_summary", "")),
                        vlm_verdict=str(data.get("vlm_verdict", "")),
                        confirmed=confirmed,
                        tokens_used=int(data.get("tokens_used", 0)),
                        cloud_invoked=bool(data.get("cloud_invoked", True)),
                        image_b64=str(data.get("image_b64", "")),
                        feishu_sent=False,
                        pan=float(data.get("pan", g_st["pan"])),
                        tilt=float(data.get("tilt", g_st["tilt"])),
                    )
                    feishu_res = {"sent": False, "reason": "无需推送"}
                    if notify:
                        feishu_res = feishu.send_feishu_alert(
                            ev, app.storage.get_summary(), webhook_url=app.get_feishu_webhook()
                        )
                    self._send_json(200, {"ok": True, "event": ev, "feishu": feishu_res})
                    return

                # 3.5 主动吃药/喝水提醒状态机（双模式隐私守护：平时面壁 -> 到点转身巡检 -> 打卡后延迟面壁）
                if path == "/api/reminder/mode":
                    res = app.set_guard_mode(
                        guard_mode=str(data.get("guard_mode", "privacy_patrol")),
                        auto_privacy_delay_sec=data.get("auto_privacy_delay_sec"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/reminder/trigger":
                    person_opt = data.get("person_present", None)
                    res = app.trigger_reminder(
                        plan_name=str(data.get("plan_name", "")),
                        person_present=None if person_opt is None else bool(person_opt),
                        schedule_time=str(data.get("schedule_time", "")),
                        category=str(data.get("category", "")),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/reminder/person_found":
                    self._send_json(200, app.on_person_found())
                    return

                if path == "/api/reminder/dismiss":
                    self._send_json(200, app.dismiss_reminder())
                    return

                if path == "/api/reminder/schedule_in":
                    delay_sec = max(1.0, min(300.0, float(data.get("seconds", 10.0) or 10.0)))
                    plan_name = str(data.get("plan_name", "")).strip()
                    cat = str(data.get("category", "")).strip()
                    chain_water_sec = float(data.get("chain_water_after_privacy_sec", 0.0) or 0.0)
                    if chain_water_sec > 0:
                        with app._reminder_lock:
                            app._demo_chain_water_sec = max(5.0, min(120.0, chain_water_sec))

                    def _delayed_fire():
                        time.sleep(delay_sec)
                        app.trigger_reminder(
                            plan_name=plan_name,
                            person_present=None,
                            schedule_time=time.strftime("%H:%M:%S"),
                            category=cat,
                        )

                    threading.Thread(target=_delayed_fire, daemon=True).start()
                    kind_txt = "喝水定时巡检" if cat == "water" else "吃药提醒"
                    self._send_json(200, {
                        "ok": True,
                        "seconds": delay_sec,
                        "message": f"已设定 {int(delay_sec)} 秒后自动到点触发{kind_txt}（若在面壁中会自动转身唤醒）",
                    })
                    return

                # 4. 飞书测试与演示辅助
                if path == "/api/feishu/test":
                    webhook = str(data.get("webhook_url", "")).strip()
                    if webhook:
                        app.feishu_webhook_override = webhook
                    g_st = app.gimbal.get_status()
                    test_ev = {
                        "event_type": "飞书连通性测试",
                        "severity": "info",
                        "source": "rk3568-dashboard",
                        "local_summary": "看板手动点击测试推送",
                        "vlm_verdict": "飞书自定义机器人卡片通道正常。",
                        "confirmed": False,
                        "pan": g_st["pan"],
                        "tilt": g_st["tilt"],
                        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    res = feishu.send_feishu_alert(
                        test_ev, app.storage.get_summary(), webhook_url=app.get_feishu_webhook()
                    )
                    self._send_json(200, {"ok": bool(res.get("sent")), "feishu": res})
                    return

                if path == "/api/demo/simulate":
                    self._send_json(200, app.simulate_demo_cycle())
                    return

                if path == "/api/stats/reset":
                    stats = app.storage.reset()
                    self._send_json(200, {"ok": True, "stats": stats})
                    return

            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
                return

            self.send_error(404, "Not Found")

    return PineSentryRequestHandler


def create_server(host: str, port: int, app: Optional[PineSentryApp] = None):
    application = app or PineSentryApp()
    httpd = ThreadingHTTPServer((host, port), make_handler(application))
    httpd.daemon_threads = True
    return httpd, application


def main():
    import signal

    port = int(sys.argv[1]) if len(sys.argv) > 1 else config.PORT
    httpd, application = create_server(config.HOST, port)
    udp_port = application.udp_receiver.bound_port if application.udp_receiver else 0
    print(
        f"PineSentry RK3568 统一后端已启动: HTTP http://127.0.0.1:{port} | "
        f"高速 UDP 追踪 :{udp_port} (驱动模式: {application.gimbal.driver_mode.upper()})",
        flush=True,
    )

    def _graceful_stop(signum, frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _graceful_stop)
    signal.signal(signal.SIGINT, _graceful_stop)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        application.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main()
