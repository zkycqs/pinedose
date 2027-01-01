# -*- coding: utf-8 -*-
"""
PineDose 工业级流式 VLM 动作识别决策引擎：
Layer 1: Object-First 两阶段结构化输出解耦（stage1_object × stage2_action 合法性矩阵）
Layer 2: Temporal Sliding-Window Majority Voting（滑动窗口多数投票，滤除单帧毛刺与偶发幻觉）
Layer 3: Finite State Machine（有限状态机，执行物理逻辑跃迁与冷却保护）
"""

import threading
import time
from collections import Counter, deque
from typing import Dict, Optional, Tuple


class TemporalActionFSM:
    """带滑动窗口投票与冷却保护的有限状态机（彻底替代零散的 Prompt/分支打补丁）。"""

    def __init__(
        self,
        window_size: int = 3,
        window_ttl_sec: float = 5.5,
        med_session_sec: float = 20.0,
        post_med_quiet_sec: float = 20.0,
        water_cooldown_sec: float = 25.0,
        water_putdown_timeout_sec: float = 2.6,
        wrong_correct_window_sec: float = 90.0,
    ):
        self.window_size = int(window_size)
        self.window_ttl_sec = float(window_ttl_sec)
        self.med_session_sec = float(med_session_sec)
        self.post_med_quiet_sec = float(post_med_quiet_sec)
        self.water_cooldown_sec = float(water_cooldown_sec)
        self.water_putdown_timeout_sec = float(water_putdown_timeout_sec)
        self.wrong_correct_window_sec = float(wrong_correct_window_sec)

        self._lock = threading.Lock()
        # 滑动窗口元素：(ts_monotonic, candidate_action, confidence)
        self._window: deque = deque(maxlen=self.window_size)
        self.med_session_until: float = 0.0
        self.med_plan_name: str = ""
        self.med_observed_bottle: str = ""
        self.last_med_completed_ts: float = 0.0
        self.last_water_logged_ts: float = 0.0
        # 喝水“放下杯子完成”子状态：确认正在喝水后先挂起，等杯子离开嘴边/放下再正式打卡
        self.water_drinking_armed: bool = False
        self.water_last_drink_ts: float = 0.0
        # 拿错药纠偏标记：记录最近一次错药拦阻时间，下次拿对药瓶时给出“请喝水送服”语音提示
        self.wrong_bottle_ts: float = 0.0

    def mark_wrong_bottle(self, now_m: Optional[float] = None):
        """登记一次错药拦阻（同时清空当前服药窗口），供后续换对药瓶时识别为纠正行为。"""
        with self._lock:
            now_m = time.monotonic() if now_m is None else float(now_m)
            self.wrong_bottle_ts = now_m
            self.med_session_until = 0.0
            self.water_drinking_armed = False

    def _consume_wrong_locked(self, now_m: float) -> bool:
        if self.wrong_bottle_ts > 0:
            if (now_m - self.wrong_bottle_ts) <= self.wrong_correct_window_sec:
                self.wrong_bottle_ts = 0.0
                return True
            self.wrong_bottle_ts = 0.0
        return False

    def consume_wrong_correction(self, now_m: Optional[float] = None) -> bool:
        """若在拿错药后的纠偏有效期内，则消费该标记一次并返回 True（防止后续重复播报）。"""
        with self._lock:
            now_m = time.monotonic() if now_m is None else float(now_m)
            return self._consume_wrong_locked(now_m)

    @staticmethod
    def map_two_stage_to_candidate(verdict: Dict) -> Tuple[str, float]:
        """
        Layer 1：两阶段结构化映射（先物体 stage1_object，再动作 stage2_action）。
        同时向后兼容旧版单字段 action 格式。
        """
        obj = str(verdict.get("stage1_object", "")).strip().lower()
        act = str(verdict.get("stage2_action", "")).strip().lower()
        try:
            conf = float(verdict.get("stage1_conf", 0.85))
        except Exception:
            conf = 0.85
        conf = max(0.0, min(1.0, conf))

        # 若返回了标准两阶段字段，严格走 object × action 合法性矩阵
        if obj:
            if conf < 0.65:
                return "ignore", conf
            if obj == "cup":
                # 物体锚定为水杯后，结构上绝不可能误映射到任何药瓶/unclear分支
                if act == "drinking":
                    return "drinking_water", conf
                return "ignore", conf
            if obj == "other_bottle":
                if act in ("opening", "taking", "holding"):
                    return "wrong_bottle", conf
                return "ignore", conf
            if obj == "target_bottle":
                if act == "drinking":
                    return "taking_med", conf
                if act in ("opening", "taking"):
                    return "open_med", conf
                if act == "holding":
                    return "hold_target", conf
                return "ignore", conf
            if obj == "occluded_bottle":
                if act in ("opening", "taking", "holding"):
                    return "unclear", conf
                return "ignore", conf
            return "ignore", conf

        # 兜底兼容单字段 action
        legacy = str(verdict.get("action", "ignore")).strip().lower()
        return legacy, conf

    def _prune_window(self, now_m: float):
        while self._window and (now_m - self._window[0][0]) > self.window_ttl_sec:
            self._window.popleft()

    def _votes(self, action_name: str) -> int:
        return sum(1 for _, a, _ in self._window if a == action_name)

    def poll_timeouts(self, now_m: Optional[float] = None) -> Optional[Dict]:
        """定时轮询：已确认喝水且手放下杯子离开嘴边超过 water_putdown_timeout_sec 未再举杯时，正式完成喝水打卡。"""
        now_m = time.monotonic() if now_m is None else float(now_m)
        with self._lock:
            if self.water_drinking_armed and (now_m - self.water_last_drink_ts) >= self.water_putdown_timeout_sec:
                self.water_drinking_armed = False
                self.last_water_logged_ts = now_m
                self._window.clear()
                return {"emit": "complete_water", "candidate": "cup_put_down", "votes": 1, "note": "putdown_timeout"}
        return None

    def step(
        self,
        verdict: Dict,
        plan_name: str,
        plan_dup_blocked: bool = False,
        now_m: Optional[float] = None,
    ) -> Dict:
        """
        输入单帧 VLM 两阶段推理结果，经过投票窗口与状态机决策，返回确定性指令：
        - emit: "none" | "open_med_armed" | "water_drinking_armed" | "complete_med" | "complete_water" | "wrong_bottle" | "duplicate_blocked" | "unclear"
        """
        now_m = time.monotonic() if now_m is None else float(now_m)
        with self._lock:
            return self._step_locked(verdict, plan_name, plan_dup_blocked, now_m)

    def _step_locked(
        self,
        verdict: Dict,
        plan_name: str,
        plan_dup_blocked: bool,
        now_m: float,
    ) -> Dict:
        cand, conf = self.map_two_stage_to_candidate(verdict)
        observed = str(verdict.get("observed_item", "")).strip()
        reason = str(verdict.get("reason", "")).strip()
        obj = str(verdict.get("stage1_object", "")).strip().lower()
        act = str(verdict.get("stage2_action", "")).strip().lower()

        # 若模型吐 taking_med 但描述里不含水杯/喝水，安全降级为 open_med
        if cand == "taking_med":
            desc = f"{observed} {reason}"
            if not any(k in desc for k in ("杯", "喝水", "饮水", "水瓶", "送服")):
                cand = "open_med"

        self._prune_window(now_m)
        self._window.append((now_m, cand, conf))

        # 刚完成一次吃药打卡的收尾静默期内，屏蔽放下瓶杯引起的连拍抖动
        if self.last_med_completed_ts > 0 and (now_m - self.last_med_completed_ts) < self.post_med_quiet_sec:
            if cand in ("taking_med", "open_med", "wrong_bottle", "drinking_water", "unclear"):
                return {"emit": "none", "candidate": cand, "votes": self._votes(cand), "note": "post_med_quiet"}

        # 若之前已确认正在喝水，且本帧看到杯子已离开嘴边/放下/空手 -> 以“放下杯子”正式完成喝水打卡！
        if self.water_drinking_armed and cand != "drinking_water":
            if cand == "ignore" or obj == "none" or (obj == "cup" and act in ("holding", "idle")):
                self.water_drinking_armed = False
                self.last_water_logged_ts = now_m
                self._window.clear()
                return {"emit": "complete_water", "candidate": "cup_put_down", "votes": 1, "note": "putdown_visual"}

        votes = self._votes(cand)

        # 1. unclear（瓶身遮挡）：>= 2 票走正式状态跃迁；首票先给 unclear_soft 让上层用 12s 冷却秒播提示，避免用户干等不知要转标签
        if cand == "unclear":
            if votes >= 2:
                self._window.clear()
                return {"emit": "unclear", "candidate": cand, "votes": votes}
            return {"emit": "unclear_soft", "candidate": cand, "votes": votes, "note": "unclear_first_vote_hint"}

        # 2. wrong_bottle（错药瓶）：要求窗口内 >= 2 票一致，或单帧极高置信度 (>=0.94)
        if cand == "wrong_bottle":
            if votes >= 2 or conf >= 0.94:
                self.med_session_until = 0.0
                self.water_drinking_armed = False
                self.wrong_bottle_ts = now_m
                self._window.clear()
                return {"emit": "wrong_bottle", "candidate": cand, "votes": votes}
            return {"emit": "none", "candidate": cand, "votes": votes, "note": "wrong_wait_consensus"}

        # 3. taking_med（同框看到目标瓶 + 喝水）：立即完成吃药
        if cand == "taking_med":
            self.med_session_until = 0.0
            self.water_drinking_armed = False
            self.wrong_bottle_ts = 0.0
            self.last_med_completed_ts = now_m
            self.last_water_logged_ts = now_m
            self._window.clear()
            return {"emit": "complete_med", "candidate": cand, "votes": votes, "plan_name": plan_name, "bottle": observed or plan_name}

        # 4. open_med（打开目标瓶取药）：
        if cand == "open_med":
            self.water_drinking_armed = False
            if plan_dup_blocked:
                # 防重吃摇头拦阻要求 >= 2 票一致，防止单帧误拦
                if votes >= 2:
                    self.med_session_until = 0.0
                    self._window.clear()
                    return {"emit": "duplicate_blocked", "candidate": cand, "votes": votes, "plan_name": plan_name}
                return {"emit": "none", "candidate": cand, "votes": votes, "note": "dup_wait_consensus"}
            # 正常开盖激活送服窗口：普通开盖保持静默零打扰；若紧接“拿错药”之后换对药瓶，给出语音纠正提示
            self.med_session_until = now_m + self.med_session_sec
            self.med_plan_name = plan_name
            self.med_observed_bottle = observed or plan_name
            if self._consume_wrong_locked(now_m):
                self.water_drinking_armed = False
                return {
                    "emit": "corrected_bottle",
                    "candidate": cand,
                    "votes": votes,
                    "plan_name": plan_name,
                    "bottle": observed or plan_name,
                }
            return {"emit": "open_med_armed", "candidate": cand, "votes": votes}

        # 4b. 仅手持正确药瓶未开盖：纠偏窗口内确认后同样提示“请喝水送服”并开启送服窗口；平时静默开启窗口
        if cand == "hold_target":
            self.water_drinking_armed = False
            if plan_dup_blocked:
                return {"emit": "none", "candidate": cand, "votes": votes, "note": "hold_target_dup_skip"}
            if (votes >= 2 or conf >= 0.85) and self._consume_wrong_locked(now_m):
                self.med_session_until = now_m + self.med_session_sec
                self.med_plan_name = plan_name
                self.med_observed_bottle = observed or plan_name
                return {
                    "emit": "corrected_bottle",
                    "candidate": cand,
                    "votes": votes,
                    "plan_name": plan_name,
                    "bottle": observed or plan_name,
                }
            self.med_session_until = now_m + self.med_session_sec
            self.med_plan_name = plan_name
            self.med_observed_bottle = observed or plan_name
            return {"emit": "none", "candidate": cand, "votes": votes, "note": "hold_target_silent"}

        # 5. drinking_water（端杯喝水）：
        if cand == "drinking_water":
            in_med_window = now_m < self.med_session_until
            # 若处于吃药送服窗口内且高置信度(>=0.82)直接合龙
            if in_med_window and (votes >= 2 or conf >= 0.82):
                med_plan = self.med_plan_name or plan_name
                med_bottle = self.med_observed_bottle or med_plan
                self.med_session_until = 0.0
                self.water_drinking_armed = False
                self.wrong_bottle_ts = 0.0
                self.last_med_completed_ts = now_m
                self.last_water_logged_ts = now_m
                self._window.clear()
                return {
                    "emit": "complete_med",
                    "candidate": cand,
                    "votes": votes,
                    "plan_name": med_plan,
                    "bottle": med_bottle,
                }
            # 独立喝水：确认喝水后先挂起，等杯子放下/离开嘴边再正式完成打卡！
            if not in_med_window:
                if self.last_water_logged_ts > 0 and (now_m - self.last_water_logged_ts) < self.water_cooldown_sec:
                    return {"emit": "none", "candidate": cand, "votes": votes, "note": "water_cooldown"}
                if self.water_drinking_armed or votes >= 2 or conf >= 0.90:
                    self.water_drinking_armed = True
                    self.water_last_drink_ts = now_m
                    return {"emit": "water_drinking_armed", "candidate": cand, "votes": votes, "note": "wait_put_down"}
            return {"emit": "none", "candidate": cand, "votes": votes, "note": "water_wait_consensus"}

        return {"emit": "none", "candidate": cand, "votes": votes}
