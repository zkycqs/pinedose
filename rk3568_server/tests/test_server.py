# -*- coding: utf-8 -*-
"""
PineSentry RK3568 统一后端全量自动化测试套件。
覆盖：5 项云台稳定性规范、SQLite 省流统计、抓拍存取、O5 Harness 工具协议与全部 HTTP API。
"""

import base64
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

# 确保可以导入上级目录模块
SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import config
from gimbal import GimbalController, angle_to_safe_us
from server import PineSentryApp, create_server


class TestGimbalSafetyRules(unittest.TestCase):
    """验证云台驱动的 5 项稳定性规范。"""

    def test_safe_pulse_clamping(self):
        """规范 2：脉宽严格钳位在 600~2400 μs，防打齿。"""
        self.assertEqual(angle_to_safe_us(0.0), config.SAFE_MIN_US)
        self.assertEqual(angle_to_safe_us(-50.0), config.SAFE_MIN_US)
        self.assertEqual(angle_to_safe_us(90.0), 1500)
        self.assertEqual(angle_to_safe_us(180.0), config.SAFE_MAX_US)
        self.assertEqual(angle_to_safe_us(260.0), config.SAFE_MAX_US)

    def test_software_limits_and_smooth_ramp(self):
        """规范 2 & 3：软件限位生效，且角度经缓启缓停斜坡平滑到达。"""
        g = GimbalController(driver_mode="mock", stagger_delay_sec=0.05, slew_rate_dps=180.0)
        try:
            st = g.set_target(pan=5.0, tilt=200.0, source="test-limit")
            self.assertEqual(st["target_pan"], config.PAN_MIN_DEG)
            self.assertEqual(st["target_tilt"], config.TILT_MAX_DEG)
            # 刚下发目标时不会瞬间跳变到位
            self.assertGreater(st["pan"], config.PAN_MIN_DEG + 10.0)

            # 等待斜坡平滑到位
            time.sleep(0.85)
            end_st = g.get_status()
            self.assertAlmostEqual(end_st["pan"], config.PAN_MIN_DEG, delta=0.5)
            self.assertAlmostEqual(end_st["tilt"], config.TILT_MAX_DEG, delta=0.5)
            self.assertGreaterEqual(end_st["pan_us"], config.SAFE_MIN_US)
            self.assertLessEqual(end_st["tilt_us"], config.SAFE_MAX_US)
        finally:
            g.shutdown()

    def test_staggered_enable(self):
        """规范 1：双舵机首次使能按设定错峰延迟先后上电。"""
        stagger = 0.12
        g = GimbalController(driver_mode="mock", stagger_delay_sec=stagger, slew_rate_dps=120.0)
        try:
            g.center()
            pan_ts = g.pan_axis.history[0][0]
            tilt_ts = g.tilt_axis.history[0][0]
            self.assertGreaterEqual(tilt_ts - pan_ts, stagger * 0.85)
        finally:
            g.shutdown()

    def test_latest_frame_priority(self):
        """规范 4：高频下发目标时直接覆盖旧包，记录丢弃帧数并最终到达最新目标。"""
        g = GimbalController(driver_mode="mock", stagger_delay_sec=0.0, slew_rate_dps=240.0)
        try:
            for angle in range(40, 145, 5):
                g.set_target(pan=float(angle), tilt=90.0, source="track-burst")
            st = g.get_status()
            self.assertGreater(st["dropped_frames"], 0)
            self.assertEqual(st["target_pan"], 140.0)
            time.sleep(0.55)
            self.assertAlmostEqual(g.get_status()["pan"], 140.0, delta=0.8)
        finally:
            g.shutdown()

    def test_patrol_stop_brake_distance_not_hard_snap(self):
        """巡视中刹停按 v²/2a 预留制动距离（32°/s 约 3.8°），不再用 ±1.2° 硬刹造成机械顿挫。"""
        g = GimbalController(driver_mode="mock", stagger_delay_sec=0.0, slew_rate_dps=240.0)
        try:
            g.start_look_around(speed_dps=32.0)
            # 等巡视加速到接近 32°/s 再刹停
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and abs(g._cur_pan_vel) < 28.0:
                time.sleep(0.02)
            self.assertGreaterEqual(abs(g._cur_pan_vel), 28.0)
            g.stop_patrol()
            st = g.get_status()
            gap = abs(st["target_pan"] - st["pan"])
            self.assertGreater(gap, 2.0, "制动目标应有明显前伸余量，而非 1.2° 硬刹")
            self.assertLessEqual(gap, 10.0)
        finally:
            g.shutdown()

    def test_udp_soft_resume_ramp_after_cooldown(self):
        """追人冷却解禁后的 0.8s 内速度软切入（25→100°/s），不再从静止直接跳到 100。"""
        g = GimbalController(driver_mode="mock", stagger_delay_sec=0.0, slew_rate_dps=240.0)
        try:
            g._udp_cooldown_until = time.monotonic() - 0.01
            g.set_target(pan=120.0, tilt=90.0, source="udp-track", speed_dps=100.0)
            self.assertLessEqual(g.slew_rate_dps, 60.0)
            self.assertGreaterEqual(g.slew_rate_dps, 15.0)
            time.sleep(1.0)
            g.set_target(pan=130.0, tilt=90.0, source="udp-track", speed_dps=100.0)
            self.assertAlmostEqual(g.slew_rate_dps, 100.0, delta=1.0)
        finally:
            g.shutdown()

    def test_person_found_cooldown_not_overridden_by_sequence_end(self):
        """巡视被 on_person_found 刹停时，0.9s 冷却不被动作收尾的 1.8s 覆盖。"""
        g = GimbalController(driver_mode="mock", stagger_delay_sec=0.0, slew_rate_dps=240.0)
        try:
            g.start_look_around(speed_dps=32.0)
            time.sleep(0.25)
            g.stop_patrol()
            g.set_udp_tracking(True, cooldown_sec=0.9)
            remaining = g._udp_cooldown_until - time.monotonic()
            self.assertLessEqual(remaining, 1.0)
            self.assertGreaterEqual(remaining, 0.5)
        finally:
            g.shutdown()


class TestHttpServerAndO5Tools(unittest.TestCase):
    """验证完整 HTTP API、O5 Harness 工具协议、SQLite 统计与抓拍存取。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmpdir.name, "test.db")
        snap_dir = os.path.join(self.tmpdir.name, "snaps")
        self.app = PineSentryApp(
            driver_mode="mock",
            db_path=db_path,
            snapshot_dir=snap_dir,
            stagger_delay_sec=0.01,
            slew_rate_dps=240.0,
            udp_host="127.0.0.1",
            udp_port=0,
            enable_udp=True,
        )
        self.httpd, _ = create_server("127.0.0.1", 0, app=self.app)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.app.shutdown()
        self.httpd.server_close()
        self.tmpdir.cleanup()

    def _get(self, path: str):
        with urllib.request.urlopen(f"{self.base_url}{path}", timeout=5) as resp:
            return resp.status, resp.read()

    def _post_json(self, path: str, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_index_and_health(self):
        code, html = self._get("/")
        self.assertEqual(code, 200)
        self.assertIn("PineDose", html.decode("utf-8"))

        code, raw = self._get("/api/health")
        self.assertEqual(code, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["driver_mode"], "mock")

        code, snippet = self._get("/api/o5-snippet")
        self.assertEqual(code, 200)
        parsed = json.loads(snippet.decode("utf-8"))
        self.assertIn("tools", parsed)
        self.assertIn("foreground", parsed)

    def test_pinedose_presets_emotions_and_safety_guards(self):
        """验证 PineDose 核心闭环：3 工位标定、隐私面壁释放、防吃错药、防重吃、眼见为实打卡与语音自查。"""
        # 1. 标定药盒位并持久化，验证隐私位到位自动释放力矩
        code, res = self._post_json("/api/gimbal/preset/save", {"preset": "med_tray", "pan": 48.0, "tilt": 64.0})
        self.assertEqual(code, 200)
        self.assertEqual(res["preset"]["pan"], 48.0)

        code, res = self._post_json("/api/tools/go_preset", {"preset": "privacy", "speed": 240.0})
        self.assertEqual(code, 200)
        # 面壁动作含 0.55s 到位保持再卸力，mock 下总耗时约 0.95~1.0s，留足余量防偶发边界抖动
        time.sleep(1.25)
        _, st_raw = self._get("/api/status")
        st = json.loads(st_raw.decode("utf-8"))
        self.assertFalse(st["gimbal"]["pan_enabled"])
        self.assertFalse(st["gimbal"]["udp_tracking_enabled"])

        # 2. OCR 识别药盒建计划
        code, res = self._post_json(
            "/api/tools/add_med_plan",
            {
                "name": "降压片",
                "category": "medicine",
                "dosage": "每日1次，每次1片",
                "bottle_hint": "蓝色圆瓶",
                "schedule_times": "08:00",
                "daily_target": 1,
            },
        )
        self.assertEqual(code, 200)
        self.assertIn("降压片", res["message"])

        # 3. 后台视觉守门员检测到拿错药瓶 -> 触发防吃错药拦阻 + 摇头动作
        code, res = self._post_json(
            "/api/dose/verify",
            {
                "plan_name": "降压片",
                "observed_bottle": "红色维生素瓶",
                "bottle_mismatch": True,
                "swallowed": False,
                "trigger_gimbal": False,
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "wrong_bottle_blocked")
        self.assertEqual(res["action"], "shake")

        # 4. 后台视觉守门员确认正确吃药 -> 眼见为实打卡通过 + 开心点头
        code, res = self._post_json(
            "/api/dose/verify",
            {
                "plan_name": "降压片",
                "observed_bottle": "蓝色圆瓶",
                "bottle_mismatch": False,
                "swallowed": True,
                "trigger_gimbal": False,
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "verified")
        self.assertEqual(res["action"], "nod")

        # 5. 后台视觉守门员检测到短时间内再次吃同一种药 -> 触发防糊涂重吃拦阻 + 摇头
        code, res = self._post_json(
            "/api/dose/verify",
            {
                "plan_name": "降压片",
                "observed_bottle": "蓝色圆瓶",
                "bottle_mismatch": False,
                "swallowed": True,
                "trigger_gimbal": False,
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "duplicate_blocked")
        self.assertEqual(res["action"], "shake")

        # 6. 语音自查“我今天吃药了吗？”
        code, res = self._post_json("/api/tools/check_history", {})
        self.assertEqual(code, 200)
        self.assertIn("降压片已吃1次", res["message"])
        self.assertEqual(res["dose"]["wrong_bottle_blocked"], 1)
        self.assertEqual(res["dose"]["duplicate_blocked"], 1)

    def test_o5_verify_downgrade_requires_visual_evidence(self):
        """验证双模安全降权：O5.5 语音管家不能仅凭口头拍板打卡，必须依据后台视觉守门员证据池裁决。"""
        # 1. 无视觉证据时，O5.5 即使传 swallowed=True 也绝不能写库打卡
        code, res = self._post_json(
            "/api/tools/request_verify_intake",
            {"plan_name": "日常降压药", "swallowed": True},
        )
        self.assertEqual(code, 200)
        self.assertFalse(res["verified"])
        self.assertEqual(res["status"], "no_visual_evidence")

        # 兼容旧路径 /api/tools/verify_intake 同样被安全降权
        code, res2 = self._post_json(
            "/api/tools/verify_intake",
            {"plan_name": "日常降压药", "swallowed": True},
        )
        self.assertEqual(code, 200)
        self.assertFalse(res2["verified"])
        self.assertEqual(res2["status"], "no_visual_evidence")

        # 2. 后台视觉守门员上报拿错药瓶 -> O5.5 查询拿到拦阻结论
        code, _ = self._post_json(
            "/api/internal/visual_gate",
            {
                "stage": "wrong_bottle",
                "emit": "wrong_bottle",
                "status": "wrong_bottle_blocked",
                "plan_name": "日常降压药",
                "observed_item": "橙黄标签瓶",
                "reason": "标签颜色不匹配",
            },
        )
        self.assertEqual(code, 200)
        code, res3 = self._post_json("/api/tools/request_verify_intake", {"plan_name": "日常降压药"})
        self.assertEqual(code, 200)
        self.assertFalse(res3["verified"])
        self.assertEqual(res3["status"], "wrong_bottle_blocked")

        # 3. 后台视觉守门员亲眼确认喝水打卡 -> O5.5 查“日常降压药”绝不能被喝水证据张冠李戴！
        code, w_res = self._post_json(
            "/api/dose/water",
            {"cups": 1, "observed_bottle": "白色水杯", "trigger_gimbal": False},
        )
        self.assertEqual(code, 200)
        code, res_cross = self._post_json("/api/tools/request_verify_intake", {"plan_name": "日常降压药"})
        self.assertEqual(code, 200)
        self.assertFalse(res_cross["verified"])
        self.assertEqual(res_cross["status"], "no_visual_evidence")
        self.assertIn("日常主动喝水", res_cross["message"])
        # 查“日常主动喝水”则正确返回 verified=True 且文案为喝水打卡成功
        code, res_w = self._post_json("/api/tools/request_verify_intake", {"plan_name": "日常主动喝水"})
        self.assertEqual(code, 200)
        self.assertTrue(res_w["verified"])
        self.assertIn("喝水", res_w["message"])

        # 4. 后台视觉守门员亲眼确认吃药打卡 -> O5.5 查询返回已核验通过
        code, v_res = self._post_json(
            "/api/dose/verify",
            {
                "plan_name": "日常降压药",
                "observed_bottle": "蓝绿标签白盖药瓶",
                "bottle_mismatch": False,
                "swallowed": True,
                "trigger_gimbal": False,
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(v_res["status"], "verified")
        code, res4 = self._post_json("/api/tools/request_verify_intake", {"plan_name": "日常降压药"})
        self.assertEqual(code, 200)
        self.assertTrue(res4["verified"])
        self.assertEqual(res4["status"], "verified")

    def test_o5_tools_and_release(self):
        code, res = self._post_json("/api/tools/set_gimbal", {"pan": 120, "tilt": 80, "reason": "看左侧桌面"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertIn("120", res["message"])
        self.assertEqual(res["gimbal"]["target_pan"], 120.0)
        self.assertEqual(res["gimbal"]["target_tilt"], 80.0)

        code, res = self._post_json("/api/tools/center_gimbal", {})
        self.assertEqual(code, 200)
        self.assertEqual(res["gimbal"]["target_pan"], 90.0)

        code, res = self._post_json("/api/gimbal/release", {})
        self.assertEqual(code, 200)
        self.assertFalse(res["gimbal"]["enabled"])

    def test_telemetry_events_snapshot_and_saving_rate(self):
        # 上报 99 帧本地 0-Token 巡检
        code, res = self._post_json("/api/telemetry/heartbeat", {"local_frames": 99})
        self.assertEqual(code, 200)
        self.assertEqual(res["stats"]["local_frames"], 99)

        # 上报 1 次云端复核（带 Base64 模拟 JPEG 数据）
        fake_jpeg = b"\xff\xd8\xff\xe0MOCKJPEGDATA\xff\xd9"
        img_b64 = "data:image/jpeg;base64," + base64.b64encode(fake_jpeg).decode("ascii")
        code, res = self._post_json(
            "/api/events",
            {
                "event_type": "持续低头久坐",
                "severity": "warning",
                "source": "pineacam-yolo-pose",
                "local_summary": "颈肩角持续偏低",
                "vlm_verdict": "MiniCPM-V 确认低头驼背",
                "confirmed": True,
                "tokens_used": 700,
                "image_b64": img_b64,
                "notify_feishu": False,
            },
        )
        self.assertEqual(code, 200)
        image_url = res["event"]["image_url"]
        self.assertTrue(image_url.startswith("/snapshots/"))

        # 验证抓拍图可正确回读
        img_code, img_bytes = self._get(image_url)
        self.assertEqual(img_code, 200)
        self.assertEqual(img_bytes, fake_jpeg)

        # 验证省流率（99 本地 / 100 总帧 -> 99.0%）
        _, st_raw = self._get("/api/status")
        st = json.loads(st_raw.decode("utf-8"))
        self.assertEqual(st["stats"]["frame_saving_rate"], 99.0)
        self.assertGreater(st["stats"]["token_saving_rate"], 98.0)
        self.assertEqual(st["stats"]["confirmed_alerts"], 1)

        # 验证演示模拟与清空统计
        code, sim = self._post_json("/api/demo/simulate", {})
        self.assertEqual(code, 200)
        self.assertTrue(sim["ok"])

        code, rst = self._post_json("/api/stats/reset", {})
        self.assertEqual(code, 200)
        self.assertEqual(rst["stats"]["local_frames"], 0)

    def test_udp_fast_tracking_and_out_of_order(self):
        """验证高速 UDP 追踪通道：绝对角、序号防乱序、相对偏移、附带 0-Token 帧与异常容错。"""
        udp_port = self.app.udp_receiver.bound_port
        self.assertGreater(udp_port, 0)

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # 1. 发送极简追踪帧（附带 30 帧本地 0-Token 增量）
            sock.sendto(
                json.dumps({"p": 125.5, "t": 75.0, "seq": 10, "lf": 30}).encode("utf-8"),
                ("127.0.0.1", udp_port),
            )
            time.sleep(0.08)
            _, st_raw = self._get("/api/status")
            st = json.loads(st_raw.decode("utf-8"))
            self.assertEqual(st["gimbal"]["target_pan"], 125.5)
            self.assertEqual(st["gimbal"]["target_tilt"], 75.0)
            self.assertEqual(st["gimbal"]["last_source"], "udp-track")
            self.assertEqual(st["stats"]["local_frames"], 30)
            self.assertEqual(st["udp"]["packets_ok"], 1)

            # 2. 发送乱序旧包（seq=5 < 10），应被丢弃且不覆盖当前目标
            sock.sendto(
                json.dumps({"p": 40.0, "t": 60.0, "seq": 5}).encode("utf-8"),
                ("127.0.0.1", udp_port),
            )
            time.sleep(0.06)
            _, st_raw = self._get("/api/status")
            st = json.loads(st_raw.decode("utf-8"))
            self.assertEqual(st["gimbal"]["target_pan"], 125.5)
            self.assertEqual(st["udp"]["out_of_order_dropped"], 1)

            # 3. 发送相对微调包（seq=11）：UDP 追人相对微调以当前真实角度为基准防滚雪球超前过冲
            sock.sendto(
                json.dumps({"dp": 3.0, "dt": -3.0, "seq": 11}).encode("utf-8"),
                ("127.0.0.1", udp_port),
            )
            time.sleep(0.06)
            _, st_raw = self._get("/api/status")
            st = json.loads(st_raw.decode("utf-8"))
            self.assertLessEqual(abs(st["gimbal"]["target_pan"] - st["gimbal"]["pan"]), 4.6)
            self.assertLessEqual(abs(st["gimbal"]["target_tilt"] - st["gimbal"]["tilt"]), 4.6)

            # 4. 发送损坏报文，服务稳定不崩溃并统计 invalid
            sock.sendto(b"not-a-json", ("127.0.0.1", udp_port))
            time.sleep(0.06)
            _, st_raw = self._get("/api/status")
            st = json.loads(st_raw.decode("utf-8"))
            self.assertEqual(st["udp"]["packets_invalid"], 1)
        finally:
            sock.close()

    def test_reminder_searching_person_found_and_clear(self):
        """验证吃药提醒闭环：无人到点进入搜寻巡视呼叫 -> 扫到人立刻锁定提醒 -> 核验打卡后自动解除。"""
        # 1. 无人到点触发 -> searching + 语音呼叫
        code, res = self._post_json("/api/reminder/trigger", {"person_present": False})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["reminder"]["state"], "searching")
        self.assertIn("你在哪呢", res["message"])
        plan_name = res["reminder"]["plan_name"]
        seq1 = res["reminder"]["voice_seq"]

        # 2. 巡视中发现人影 -> waiting_intake + 语音喊找到你啦
        code, found = self._post_json("/api/reminder/person_found", {})
        self.assertEqual(code, 200)
        self.assertTrue(found["changed"])
        self.assertEqual(found["reminder"]["state"], "waiting_intake")
        self.assertGreater(found["reminder"]["voice_seq"], seq1)
        self.assertIn("找到你了", found["message"])

        # 3. 眼见为实打卡通过 -> 自动归回 idle
        code, ver = self._post_json(
            "/api/dose/verify",
            {"plan_name": plan_name, "bottle_mismatch": False, "swallowed": True, "trigger_gimbal": False},
        )
        self.assertEqual(code, 200)
        self.assertEqual(ver["status"], "verified")
        self.assertEqual(ver["reminder"]["state"], "idle")

    def test_dual_privacy_mode_and_water_patrol(self):
        """验证双模式隐私守护：严格隐私模式打卡后触发自动面壁倒计时 -> 喝水定时巡检唤醒 -> 切换全天伴随模式。"""
        # 1. 严格隐私模式（默认），设置 1.2s 延迟方便测试
        code, m1 = self._post_json(
            "/api/reminder/mode",
            {"guard_mode": "privacy_patrol", "auto_privacy_delay_sec": 1.2},
        )
        self.assertEqual(code, 200)
        self.assertEqual(m1["guard_mode"], "privacy_patrol")

        # 2. 触发喝水定时巡检（人在桌前）
        code, wr = self._post_json("/api/reminder/trigger", {"category": "water", "person_present": True})
        self.assertEqual(code, 200)
        self.assertEqual(wr["reminder"]["category"], "water")
        self.assertEqual(wr["reminder"]["state"], "waiting_intake")
        self.assertIn("喝水", wr["message"])

        # 3. 完成喝水打卡 -> 解除提醒并开启自动面壁倒计时
        code, wv = self._post_json("/api/dose/water", {"cups": 1, "trigger_gimbal": False})
        self.assertEqual(code, 200)
        self.assertEqual(wv["reminder"]["state"], "idle")
        self.assertGreater(wv["reminder"]["auto_privacy_sec"], 0)

        # 4. 切换到全天伴随模式 -> 取消自动面壁倒计时
        code, m2 = self._post_json("/api/reminder/mode", {"guard_mode": "companion"})
        self.assertEqual(code, 200)
        self.assertEqual(m2["guard_mode"], "companion")
        self.assertEqual(m2["reminder"]["auto_privacy_sec"], 0)

    def test_search_confirmation_rejects_edge_single_packet(self):
        """搜寻态边缘扫到一帧人影（仅多1~2包）不得误刹停；需 >=8 个新包且最近1s持续来包。"""
        app = self.app
        real_udp = app.udp_receiver
        fake = mock.MagicMock()
        app.udp_receiver = fake
        try:
            fake.get_status.return_value = {"packets_ok": 1002, "last_recv_ts": time.time()}
            self.assertFalse(app._search_person_confirmed(1000))
            fake.get_status.return_value = {"packets_ok": 1008, "last_recv_ts": time.time()}
            self.assertTrue(app._search_person_confirmed(1000))
            fake.get_status.return_value = {"packets_ok": 1020, "last_recv_ts": time.time() - 3.0}
            self.assertFalse(app._search_person_confirmed(1000))
        finally:
            app.udp_receiver = real_udp

    def test_waiting_intake_resumes_search_when_no_packets_over_2s(self):
        """waiting_intake 下连续 >2s 没有任何追踪包，自动恢复搜寻且不僵死在空白方向。"""
        app = self.app
        real_udp = app.udp_receiver
        fake = mock.MagicMock()
        app.udp_receiver = fake
        fake.get_status.return_value = {"packets_ok": 500, "last_recv_ts": time.time() - 3.0}
        try:
            with app._reminder_lock:
                app.reminder["state"] = "waiting_intake"
                app.reminder["plan_name"] = "日常主动喝水"
                app.reminder["voice_seq"] = 10
                app._waiting_since = time.monotonic() - 5.0
            ok = app._maybe_resume_search_if_absent(time.monotonic())
            self.assertTrue(ok)
            st = app.get_reminder_status()
            self.assertEqual(st["state"], "searching")
            self.assertEqual(st["voice_seq"], 10)
            time.sleep(0.2)
            # 清理本轮自动开启的巡视，避免影响后续测试
            app.dismiss_reminder()
        finally:
            app.udp_receiver = real_udp

    def test_verified_water_quiet_until_privacy_and_wrong_bottle_resumes_tracking(self):
        """打卡后已挂自动面壁时压静默不切回高速追人；若紧接错药拦阻则立即恢复追人。"""
        app = self.app
        code, _ = self._post_json("/api/reminder/mode", {"guard_mode": "privacy_patrol", "auto_privacy_delay_sec": 2.5})
        self.assertEqual(code, 200)
        code, wv = self._post_json("/api/dose/water", {"cups": 1, "trigger_gimbal": True})
        self.assertEqual(code, 200)
        self.assertEqual(wv["status"], "verified")
        rem_quiet = app.gimbal._udp_cooldown_until - time.monotonic()
        self.assertGreater(rem_quiet, 2.0)
        self.assertGreaterEqual(app.gimbal.auto_idle_release_sec, 3.0)

        # 紧接拿错药 -> 取消面壁同时立刻恢复追人（冷却清零）
        res = app.execute_verify_intake(
            {"plan_name": "日常降压药", "bottle_mismatch": True, "swallowed": False, "trigger_gimbal": False},
            source="test",
        )
        self.assertEqual(res["status"], "wrong_bottle_blocked")
        self.assertLessEqual(app.gimbal._udp_cooldown_until, time.monotonic() + 0.05)
        with app._reminder_lock:
            app._auto_privacy_due = 0.0


if __name__ == "__main__":
    unittest.main(verbosity=2)
