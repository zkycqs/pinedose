# -*- coding: utf-8 -*-
"""
PineSentry 跨平台核心算法（tracker_core.py）全量单元测试。
覆盖：双轴 PD 死区追踪、软限位保护、超时自动回中、坐姿基线校准、低头/跌倒/离座状态机与冷却防刷屏。
"""

import os
import sys
import unittest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from tracker_core import DetectionObservation, DualAxisPidTracker, PostureSentryStateMachine


class TestDualAxisPidTracker(unittest.TestCase):
    def test_deadband_prevents_jitter(self):
        """滞回双死区：锁定态在 ±12% 内保持不动，偏离超 12% 启动后进入 ±6% 重新锁死。"""
        tracker = DualAxisPidTracker(deadband=0.06, start_deadband=0.12)
        pan, tilt, info = tracker.update(DetectionObservation(detected=True, cx=0.58, cy=0.43, timestamp=1.0))
        self.assertEqual(pan, 90.0)
        self.assertEqual(tilt, 90.0)
        self.assertEqual(info["state"], "locked")

        # 连续 5 帧偏离到 0.25 (>12%)，经 EMA 滤波后稳定进入 tracking
        t = 1.05
        for _ in range(5):
            pan2, _, info2 = tracker.update(DetectionObservation(detected=True, cx=0.25, cy=0.5, timestamp=t))
            t += 0.05
        self.assertEqual(info2["state"], "tracking")
        self.assertGreater(pan2, 90.0)

        # 回到中心附近 (0.50)，连续平滑后重新锁死
        for _ in range(15):
            _, _, info3 = tracker.update(DetectionObservation(detected=True, cx=0.5, cy=0.5, timestamp=t))
            t += 0.05
        self.assertEqual(info3["state"], "locked")

    def test_tracking_direction_and_limits(self):
        """目标偏左(cx<0.5)时增大 Pan，偏上(cy<0.5)时增大 Tilt，并严格遵守软限位。"""
        tracker = DualAxisPidTracker(pan_min=15.0, pan_max=165.0, tilt_min=45.0, tilt_max=135.0)
        t = 1.0
        for _ in range(50):
            pan, tilt, _ = tracker.update(DetectionObservation(detected=True, cx=0.1, cy=0.1, timestamp=t))
            t += 0.05
        self.assertGreater(pan, 120.0)
        self.assertGreater(tilt, 110.0)
        self.assertLessEqual(pan, 165.0)
        self.assertLessEqual(tilt, 135.0)

    def test_auto_center_after_target_lost(self):
        """目标丢失超过 lost_center_sec 后平滑回归中心位。"""
        tracker = DualAxisPidTracker(lost_center_sec=2.0)
        tracker.update(DetectionObservation(detected=True, cx=0.1, cy=0.1, timestamp=1.0))
        pan_moved, _, _ = tracker.update(DetectionObservation(detected=True, cx=0.1, cy=0.1, timestamp=1.1))
        self.assertGreater(pan_moved, 90.0)

        # 未超时：保持
        pan_hold, _, info_hold = tracker.update(DetectionObservation(detected=False, timestamp=2.0))
        self.assertEqual(pan_hold, pan_moved)
        self.assertEqual(info_hold["state"], "hold")

        # 超时：开始回中
        pan_back, _, info_back = tracker.update(DetectionObservation(detected=False, timestamp=3.5))
        self.assertLess(pan_back, pan_moved)
        self.assertEqual(info_back["state"], "auto_center")


class TestPostureSentryStateMachine(unittest.TestCase):
    def _calibrate(self, sm: PostureSentryStateMachine, base_y: float = 0.35, start_t: float = 0.0) -> float:
        t = start_t
        for _ in range(12):
            ev, _ = sm.update(DetectionObservation(detected=True, cx=0.5, cy=base_y, timestamp=t))
            self.assertIsNone(ev)
            t += 0.1
        self.assertAlmostEqual(sm.baseline_y, base_y, delta=0.01)
        return t

    def test_slouch_detection_and_cooldown(self):
        """头部下沉持续超过 slouch_sec 触发低头/驼背告警，并在冷却期内不重复刷屏。"""
        sm = PostureSentryStateMachine(slouch_drop_ratio=0.10, slouch_sec=3.0, cooldown_sec=10.0)
        t = self._calibrate(sm, base_y=0.35, start_t=0.0)

        # 低头下沉 0.16，持续 2.5s 内不触发
        triggered = None
        for _ in range(25):
            triggered, _ = sm.update(DetectionObservation(detected=True, cx=0.5, cy=0.51, timestamp=t))
            t += 0.1
        self.assertIsNone(triggered)

        # 继续低头超过 3.0s，触发告警
        for _ in range(10):
            ev, _ = sm.update(DetectionObservation(detected=True, cx=0.5, cy=0.51, timestamp=t))
            t += 0.1
            if ev is not None:
                triggered = ev
                break
        self.assertIsNotNone(triggered)
        self.assertIn("低头", triggered.event_type)

        # 冷却期内不重复触发
        ev_again, _ = sm.update(DetectionObservation(detected=True, cx=0.5, cy=0.51, timestamp=t + 1.0))
        self.assertIsNone(ev_again)

    def test_fall_detection(self):
        """头部骤降至画面下方持续超过 fall_sec 触发疑似跌倒告警。"""
        sm = PostureSentryStateMachine(fall_y_threshold=0.75, fall_sec=1.5, cooldown_sec=10.0)
        t = self._calibrate(sm, base_y=0.35, start_t=0.0)

        triggered = None
        for _ in range(25):
            ev, _ = sm.update(DetectionObservation(detected=True, cx=0.5, cy=0.82, timestamp=t))
            t += 0.1
            if ev is not None:
                triggered = ev
                break
        self.assertIsNotNone(triggered)
        self.assertEqual(triggered.severity, "critical")

    def test_away_timeout(self):
        """持续无人超过 away_sec 触发离座超时事件。"""
        sm = PostureSentryStateMachine(away_sec=5.0, cooldown_sec=10.0)
        t = self._calibrate(sm, base_y=0.35, start_t=0.0)

        triggered = None
        for _ in range(60):
            ev, _ = sm.update(DetectionObservation(detected=False, timestamp=t))
            t += 0.1
            if ev is not None:
                triggered = ev
                break
        self.assertIsNotNone(triggered)
        self.assertIn("离座", triggered.event_type)


if __name__ == "__main__":
    unittest.main(verbosity=2)
