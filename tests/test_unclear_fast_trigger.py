# -*- coding: utf-8 -*-
"""验证：标签遮挡首票立即秒播提醒 + 端侧触发区域放宽到胸前展示标签区。"""
import ast
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from action_fsm import TemporalActionFSM


def _load_hand_near_mouth_fn():
    src_path = os.path.join(ROOT, "pineacam_app", "main.py")
    with open(src_path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=src_path)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "is_hand_near_mouth":
            mod = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(mod)
            ns = {}
            exec(compile(mod, src_path, "exec"), ns)
            return ns["is_hand_near_mouth"]
    raise RuntimeError("is_hand_near_mouth not found")


class _FakeTarget:
    def __init__(self, wx, wy, nx=320, ny=150, sh_w=100):
        # 鼻子(0), 左腕(9), 右腕(10), 左肩(5)在 index 10/11, 右肩(6)在 index 12/13
        pts = [0] * 34
        pts[0], pts[1] = nx, ny
        pts[10], pts[11] = nx - sh_w // 2, ny + 60
        pts[12], pts[13] = nx + sh_w // 2, ny + 60
        pts[18], pts[19] = wx, wy
        self.points = pts
        self.x, self.y, self.w, self.h = 200, 50, 240, 400


class TestFastUnclearAndTrigger(unittest.TestCase):
    def test_hand_zone_widened_to_chest_but_not_desk(self):
        fn = _load_hand_near_mouth_fn()
        # 嘴边（原本就触发）
        self.assertTrue(fn(_FakeTarget(340, 165), 640, 480))
        # 胸口/上腹展示标签（原 dy>1.45*肩宽 不触发，现在 1.8*肩宽 触发）
        self.assertTrue(fn(_FakeTarget(330, 150 + 180), 640, 480))
        self.assertTrue(fn(_FakeTarget(460, 150 + 180), 640, 480))  # dx=140=1.4*肩宽
        # 垂手在桌面深处（dy=3.2*肩宽）与远远伸到侧方（dx=2.2*肩宽）仍不误触
        self.assertFalse(fn(_FakeTarget(330, 150 + 320), 640, 480))
        self.assertFalse(fn(_FakeTarget(540, 200), 640, 480))

    def test_first_vote_unclear_prompts_immediately_with_cooldown(self):
        import pc_bridge as bridge
        fsm = TemporalActionFSM()
        verdict = {"stage1_object": "occluded_bottle", "stage2_action": "taking", "stage1_conf": 0.9, "observed_item": "白瓶", "reason": "标签被手遮挡"}
        out1 = TemporalActionFSM().step(verdict, plan_name="日常降压药")
        self.assertEqual(out1["emit"], "unclear_soft")

        with mock.patch.object(bridge, "ACTION_FSM", fsm), \
             mock.patch.object(bridge, "LAST_UNCLEAR_TS", -100.0), \
             mock.patch.object(bridge, "_fetch_active_plan_and_dup", return_value=("日常降压药", "蓝绿标签", False, "medicine")), \
             mock.patch.object(bridge, "call_minicpm_v_verify", return_value=verdict), \
             mock.patch.object(bridge, "_speak_async") as m_say:
            r1 = bridge.handle_vlm_verify_pipeline(b"f1")
            self.assertEqual(r1["action"], "unclear_soft")
            self.assertEqual(m_say.call_count, 1)
            self.assertIn("标签没看清", m_say.call_args_list[0].args[0])

            # 紧接着第二次 unclear 处于 12s 冷却内 -> 不重复播报
            r2 = bridge.handle_vlm_verify_pipeline(b"f2")
            self.assertIn(r2["action"], ("unclear", "unclear_soft"))
            self.assertEqual(m_say.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
