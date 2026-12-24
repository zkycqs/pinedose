# -*- coding: utf-8 -*-
"""
拿错药后再拿正确药瓶的识别与语音提示回归测试：
- 普通拿对药：保持静默开启送服窗口（零打扰）
- 拿错药后再拿对药：发出 corrected_bottle（播报“换对啦！请喝水送服。”）并激活送服窗口
- 随后喝水合龙为吃药打卡（complete_med），而不是记成普通喝水
- VLM 管线与 AprilTag 快通道均覆盖
"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from action_fsm import TemporalActionFSM


def v_target(act, conf=0.9):
    return {"stage1_object": "target_bottle", "stage2_action": act, "stage1_conf": conf, "observed_item": "蓝绿标签白盖小瓶", "reason": "手持蓝绿瓶"}


def v_wrong(act="holding", conf=0.96):
    return {"stage1_object": "other_bottle", "stage2_action": act, "stage1_conf": conf, "observed_item": "橙黄标签瓶", "reason": "标签非蓝绿"}


def v_cup(act="drinking", conf=0.88):
    return {"stage1_object": "cup", "stage2_action": act, "stage1_conf": conf, "observed_item": "白色水杯", "reason": "杯口贴近嘴唇"}


class TestFsmWrongThenCorrect(unittest.TestCase):
    def setUp(self):
        self.fsm = TemporalActionFSM()

    def test_wrong_then_open_right_prompts_and_water_completes_med(self):
        t0 = 1000.0
        r_wrong = self.fsm.step(v_wrong(), plan_name="日常降压药", now_m=t0)
        self.assertEqual(r_wrong["emit"], "wrong_bottle")
        self.assertEqual(self.fsm.med_session_until, 0.0)

        r_open = self.fsm.step(v_target("opening"), plan_name="日常降压药", now_m=t0 + 3)
        self.assertEqual(r_open["emit"], "corrected_bottle")
        self.assertGreater(self.fsm.med_session_until, t0 + 3)

        # 随后端杯喝水：处于服药窗口内，应直接合龙吃药打卡而不是记成独立喝水
        r_water = self.fsm.step(v_cup("drinking", 0.88), plan_name="日常降压药", now_m=t0 + 8)
        self.assertEqual(r_water["emit"], "complete_med")
        self.assertEqual(r_water["plan_name"], "日常降压药")

    def test_normal_open_without_wrong_remains_silent(self):
        out = self.fsm.step(v_target("opening"), plan_name="日常降压药", now_m=1000.0)
        self.assertEqual(out["emit"], "open_med_armed")

    def test_hold_target_correction_requires_confidence_and_prompts_once(self):
        t0 = 1000.0
        self.fsm.step(v_wrong(), plan_name="日常降压药", now_m=t0)
        # 低置信单帧手持不应直接消费纠偏标记
        low = self.fsm.step(v_target("holding", 0.70), plan_name="日常降压药", now_m=t0 + 1)
        self.assertNotEqual(low["emit"], "corrected_bottle")
        self.assertGreater(self.fsm.wrong_bottle_ts, 0)
        high = self.fsm.step(v_target("holding", 0.90), plan_name="日常降压药", now_m=t0 + 2)
        self.assertEqual(high["emit"], "corrected_bottle")
        # 再次开盖不再重复纠偏提示
        again = self.fsm.step(v_target("opening"), plan_name="日常降压药", now_m=t0 + 3)
        self.assertEqual(again["emit"], "open_med_armed")

    def test_correction_window_expires(self):
        t0 = 1000.0
        self.fsm.step(v_wrong(), plan_name="日常降压药", now_m=t0)
        out = self.fsm.step(v_target("opening"), plan_name="日常降压药", now_m=t0 + 100)
        self.assertEqual(out["emit"], "open_med_armed")


class TestBridgeCorrectionHandlers(unittest.TestCase):
    def setUp(self):
        import pc_bridge
        self.bridge = pc_bridge

    def test_vlm_pipeline_speaks_prompt_and_no_premature_verify(self):
        fsm = TemporalActionFSM()
        verdicts = [v_wrong(), v_target("opening")]
        with mock.patch.object(self.bridge, "ACTION_FSM", fsm), \
             mock.patch.object(self.bridge, "LAST_SHAKE_TS", -100.0), \
             mock.patch.object(self.bridge, "LAST_EMOTION_TS", -100.0), \
             mock.patch.object(self.bridge, "_fetch_active_plan_and_dup", return_value=("日常降压药", "蓝绿标签白盖药瓶", False, "medicine")), \
             mock.patch.object(self.bridge, "call_minicpm_v_verify", side_effect=lambda *a, **k: verdicts.pop(0)), \
             mock.patch.object(self.bridge, "_lubancat_json", return_value={"status": "wrong_bottle_blocked", "message": "拿错啦"}) as m_post, \
             mock.patch.object(self.bridge, "_speak_async") as m_say:
            r1 = self.bridge.handle_vlm_verify_pipeline(b"frame1")
            self.assertEqual(r1["action"], "wrong_bottle")
            self.assertEqual(len(m_say.call_args_list), 1)

            r2 = self.bridge.handle_vlm_verify_pipeline(b"frame2")
            self.assertEqual(r2["action"], "corrected_bottle")
            spoken = [c.args[0] for c in m_say.call_args_list]
            self.assertTrue(any("请喝水送服" in s for s in spoken[1:]))
            # 纠偏提示阶段绝不提前写吃药打卡 verified；只允许出现过 wrong_bottle 那次 verify + 一次 nod
            verify_payloads = [c.args[1] for c in m_post.call_args_list if c.args and c.args[0] == "/api/dose/verify"]
            self.assertEqual(len(verify_payloads), 1)
            self.assertTrue(all(p.get("bottle_mismatch") for p in verify_payloads))

    def test_apriltag_wrong_then_tag0_prompts_only_once(self):
        fsm = TemporalActionFSM()
        with mock.patch.object(self.bridge, "ACTION_FSM", fsm), \
             mock.patch.object(self.bridge, "LAST_SHAKE_TS", -100.0), \
             mock.patch.object(self.bridge, "LAST_EMOTION_TS", -100.0), \
             mock.patch.object(self.bridge, "_fetch_active_plan_and_dup", return_value=("日常降压药", "蓝绿标签白盖药瓶", False, "medicine")), \
             mock.patch.object(self.bridge, "_lubancat_json", return_value={"status": "wrong_bottle_blocked", "message": "拿错啦"}) as m_post, \
             mock.patch.object(self.bridge, "_speak_async") as m_say:
            r_wrong = self.bridge.handle_apriltag_event(1)
            self.assertEqual(r_wrong["action"], "wrong_bottle")
            r_fix = self.bridge.handle_apriltag_event(0)
            self.assertEqual(r_fix["action"], "corrected_bottle")
            self.assertIn("请喝水送服", m_say.call_args_list[-1].args[0])
            n_says = m_say.call_count
            r_again = self.bridge.handle_apriltag_event(0)
            self.assertEqual(r_again["action"], "ok_med")
            self.assertEqual(m_say.call_count, n_says)


if __name__ == "__main__":
    unittest.main(verbosity=2)
