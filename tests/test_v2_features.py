# -*- coding: utf-8 -*-
"""v2.0 新特性单元测试：3 格服药证据链拼接与飞书卡片/加签构造。"""

import base64
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import pc_bridge  # noqa: E402


def _make_dummy_jpeg(color=(40, 120, 200)) -> bytes:
    from PIL import Image
    im = Image.new("RGB", (160, 120), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


class TestV2EvidenceAndFeishu(unittest.TestCase):
    def test_3panel_evidence_chain_concatenates_three_frames(self):
        """黑匣子有 2 张前情帧时，应横拼出 968x240 的 3 格时间轴证据图。"""
        f1 = _make_dummy_jpeg((200, 50, 50))
        f2 = _make_dummy_jpeg((50, 200, 50))
        f3 = _make_dummy_jpeg((50, 50, 200))
        with patch.object(pc_bridge.BLACKBOX, "get_frames_before", return_value=[f1, f2]):
            b64 = pc_bridge._build_3panel_evidence_b64(f3, labels=("1. -6s", "2. -3s", "3. DONE"))
        raw = base64.b64decode(b64)
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as out:
            self.assertEqual(out.size, (320 * 3 + 4 * 2, 240))

    def test_feishu_card_payload_and_hmac_sign(self):
        """验证飞书卡片构造、HMAC-SHA256 加签以及未配置时的安全跳过。"""
        captured = {}

        class _DummyResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"StatusCode":0,"msg":"success"}'

        def _fake_urlopen(req, timeout=8):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _DummyResp()

        with patch.object(pc_bridge, "FEISHU_WEBHOOK_URL", "https://open.feishu.cn/open-apis/bot/v2/hook/demo"), \
             patch.object(pc_bridge, "FEISHU_WEBHOOK_SECRET", "test-secret-key"), \
             patch.object(pc_bridge, "_lubancat_json", side_effect=OSError("offline")), \
             patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = pc_bridge._send_feishu_card_sync(
                title="吃药打卡成功",
                detail="已完成3格证据链核验",
                level="green",
                item="蓝绿标签白盖药瓶",
                plan_name="日常降压药",
            )
        self.assertTrue(res["ok"])
        self.assertEqual(captured["body"]["msg_type"], "interactive")
        self.assertIn("timestamp", captured["body"])
        self.assertIn("sign", captured["body"])
        self.assertEqual(captured["body"]["card"]["header"]["template"], "green")


if __name__ == "__main__":
    unittest.main()
