# -*- coding: utf-8 -*-
"""PineDose v2.1.0 四项高 ROI 升级专项单元测试。"""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.request

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RK_DIR = os.path.join(ROOT_DIR, "rk3568_server")
for p in (ROOT_DIR, RK_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from blackbox_recorder import RollingBlackbox
import pc_bridge
from server import PineSentryApp, create_server


class TestV21Features(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.snap_dir = os.path.join(self.tmp.name, "snaps")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missed_escalation_and_mark_feishu_sent(self):
        """验证漏服超时升级状态机与真实落库 feishu_sent。"""
        app = PineSentryApp(
            driver_mode="mock",
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            stagger_delay_sec=0.0,
            slew_rate_dps=1000.0,
            enable_udp=False,
            missed_escalate_sec=0.15,
        )
        try:
            trig = app.trigger_reminder(plan_name="日常降压药", person_present=True)
            self.assertTrue(trig["ok"])
            self.assertEqual(app.get_reminder_status()["state"], "waiting_intake")

            # 模拟超时触发升级
            snap = app.check_missed_escalation(now_m=time.monotonic() + 1.0)
            self.assertIsNotNone(snap)
            self.assertEqual(snap["state"], "missed")
            self.assertEqual(snap["escalate_seq"], 1)
            self.assertIn("日常降压药", snap["missed_reason"])

            # 核验打卡并真实回写 feishu_sent = 1
            vr = app.dose.verify_intake(plan_name="日常降压药", swallowed=True)
            log_id = vr["log_id"]
            self.assertTrue(app.dose.mark_log_feishu_sent(log_id, True))
            logs = app.dose.get_dashboard_data()["logs"]
            matched = next(lg for lg in logs if lg["id"] == log_id)
            self.assertEqual(matched["feishu_sent"], 1)
        finally:
            app.shutdown()

    def test_nbv_peek_alternates_angles_safely(self):
        """验证 Active Next-Best-View 主动侧转/抬头换角度且在安全限位内。"""
        app = PineSentryApp(
            driver_mode="mock",
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            stagger_delay_sec=0.0,
            slew_rate_dps=1000.0,
            enable_udp=False,
        )
        try:
            r0 = app.nbv_peek(step_idx=0, delta_pan=12.0, delta_tilt=6.0)
            self.assertTrue(r0["ok"])
            self.assertGreater(r0["to"]["pan"], r0["from"]["pan"])
            self.assertGreaterEqual(r0["to"]["tilt"], r0["from"]["tilt"])

            r1 = app.nbv_peek(step_idx=1, delta_pan=12.0, delta_tilt=6.0)
            self.assertTrue(r1["ok"])
            self.assertLess(r1["to"]["pan"], r1["from"]["pan"])
        finally:
            app.shutdown()

    def test_blackbox_privacy_pause_clears_buffer(self):
        """验证面壁隐私态真正清空环形视频缓存并暴露凭证字段。"""
        bb = RollingBlackbox("http://127.0.0.1:9/v", "http://127.0.0.1:9/s", self.tmp.name)
        now = time.time()
        with bb._lock:
            bb._frames.append((now - 2.0, b"\xff\xd8FAKE1\xff\xd9"))
            bb._frames.append((now - 1.0, b"\xff\xd8FAKE2\xff\xd9"))
        self.assertEqual(bb.get_status()["frames_buffered"], 2)

        res = bb.set_privacy_pause(True)
        self.assertEqual(res["frames_cleared"], 2)
        st = bb.get_status()
        self.assertTrue(st["privacy_paused"])
        self.assertTrue(st["privacy_cache_cleared"])
        self.assertEqual(st["frames_buffered"], 0)

    def test_feishu_retry_and_callback_mark_sent(self):
        """验证飞书推送失败自动重试并在成功后回调 mark_feishu_sent。"""
        class _FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"code":0,"msg":"success"}'

        calls = {"n": 0}
        def _flaky_urlopen(req, timeout=8):
            calls["n"] += 1
            if calls["n"] < 3:
                raise OSError("temporary network glitch")
            return _FakeResp()

        orig_url = pc_bridge.FEISHU_WEBHOOK_URL
        try:
            pc_bridge.FEISHU_WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/test-mock"
            with mock.patch.object(urllib.request, "urlopen", side_effect=_flaky_urlopen), \
                 mock.patch.object(pc_bridge, "_lubancat_json", return_value={"ok": True}) as mock_rk:
                res = pc_bridge._send_feishu_card_sync(
                    title="测试重试",
                    detail="前两次失败第三次成功",
                    level="red",
                    log_id=42,
                    max_retries=3,
                    retry_base_sec=0.0,
                )
            self.assertTrue(res["sent"])
            self.assertEqual(res["attempts"], 3)
            # 确认触发了 /api/dose/mark_feishu_sent 回调
            called_paths = [c.args[0] for c in mock_rk.call_args_list]
            self.assertIn("/api/dose/mark_feishu_sent", called_paths)
        finally:
            pc_bridge.FEISHU_WEBHOOK_URL = orig_url

    def test_offline_degraded_apriltag_fallback(self):
        """验证云端 VLM 连续出错时，端侧 AprilTag #0 两次确认可走离线降级保底打卡。"""
        orig_errs = pc_bridge.VLM_CONSEC_ERRORS
        orig_first = pc_bridge.OFFLINE_TAG0_FIRST_TS
        orig_cd = pc_bridge.OFFLINE_TAG0_COOLDOWN_UNTIL
        try:
            pc_bridge.VLM_CONSEC_ERRORS = 3
            pc_bridge.OFFLINE_TAG0_FIRST_TS = 0.0
            pc_bridge.OFFLINE_TAG0_COOLDOWN_UNTIL = 0.0
            with mock.patch.object(pc_bridge, "_fetch_active_plan_and_dup", return_value=("日常降压药", "蓝绿瓶", False, "")), \
                 mock.patch.object(pc_bridge, "_speak_async"), \
                 mock.patch.object(pc_bridge, "_push_feishu_async"), \
                 mock.patch.object(pc_bridge, "_sync_visual_gate_async"), \
                 mock.patch.object(pc_bridge, "_lubancat_json", return_value={"ok": True, "log_id": 7, "status": "verified"}):
                r1 = pc_bridge.handle_apriltag_event(0, b"")
                self.assertEqual(r1["action"], "offline_degraded_armed")
                # 模拟 4 秒后第二次识别到 TAG#0
                pc_bridge.OFFLINE_TAG0_FIRST_TS = time.monotonic() - 4.0
                r2 = pc_bridge.handle_apriltag_event(0, b"")
                self.assertEqual(r2["action"], "offline_degraded_verified")
        finally:
            pc_bridge.VLM_CONSEC_ERRORS = orig_errs
            pc_bridge.OFFLINE_TAG0_FIRST_TS = orig_first
            pc_bridge.OFFLINE_TAG0_COOLDOWN_UNTIL = orig_cd

    def test_elder_page_http_route(self):
        """验证独立 /elder 长辈大字速查页可正常访问。"""
        app = PineSentryApp(
            driver_mode="mock",
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            stagger_delay_sec=0.0,
            slew_rate_dps=1000.0,
            enable_udp=False,
        )
        httpd, _ = create_server("127.0.0.1", 0, app=app)
        port = httpd.server_address[1]
        import threading
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{port}/elder", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("长辈大字服药速查", html)
                self.assertIn("font-size: 32px", html)
        finally:
            httpd.shutdown()
            httpd.server_close()
            app.shutdown()

    def test_weekly_report_aggregation_and_voice_reply(self):
        """验证本地 SQLite 近 7 天周级依从性聚合、平均延迟与语音总结。"""
        import datetime
        import sqlite3
        from pinedose import PineDoseManager

        mgr = PineDoseManager(db_path=self.db_path)
        today = datetime.date.today()
        yest = (today - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        tday = today.strftime("%Y-%m-%d")

        # 默认“日常降压药”计划时间为 08:30；注入昨天 08:45(+15分) + 1次错瓶，今天 08:35(+5分) + 8杯水
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO intake_logs (date_str, created_at, plan_name, category, status, observed_bottle, vlm_verdict) "
                "VALUES (?, ?, '日常降压药', 'medicine', 'verified', '蓝绿瓶', 'ok')",
                (yest, f"{yest} 08:45:00"),
            )
            conn.execute(
                "INSERT INTO intake_logs (date_str, created_at, plan_name, category, status, observed_bottle, vlm_verdict) "
                "VALUES (?, ?, '日常降压药', 'medicine', 'wrong_bottle_blocked', '橙瓶', 'blocked')",
                (yest, f"{yest} 08:40:00"),
            )
            conn.execute(
                "INSERT INTO intake_logs (date_str, created_at, plan_name, category, status, observed_bottle, vlm_verdict) "
                "VALUES (?, ?, '日常降压药', 'medicine', 'verified', '蓝绿瓶', 'ok')",
                (tday, f"{tday} 08:35:00"),
            )
            for i in range(8):
                conn.execute(
                    "INSERT INTO intake_logs (date_str, created_at, plan_name, category, status, observed_bottle, vlm_verdict) "
                    "VALUES (?, ?, '日常主动喝水', 'water', 'verified', '水杯', 'ok')",
                    (tday, f"{tday} {9 + i:02d}:00:00"),
                )
            conn.commit()
        finally:
            conn.close()

        w = mgr.get_weekly_report(days=7)
        self.assertEqual(len(w["daily"]), 7)
        self.assertEqual(w["total_med_done"], 2)
        self.assertEqual(w["total_wrong_blocked"], 1)
        self.assertEqual(w["water_goal_days"], 1)
        self.assertEqual(w["avg_delay_min"], 10.0)
        voice = mgr.build_weekly_voice_reply(days=7)
        self.assertIn("这周吃药完成率", voice)
        self.assertIn("喝水达标1天", voice)

    def test_feishu_weekly_report_card(self):
        """验证飞书近 7 天健康周报卡片构造与推送。"""
        class _FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"code":0,"msg":"ok"}'

        fake_weekly = {
            "ok": True,
            "weekly": {
                "days": 7,
                "start_date": "2026-12-25",
                "end_date": "2026-12-31",
                "adherence_rate": 85.7,
                "total_med_done": 18,
                "total_med_target": 21,
                "total_water_done": 42,
                "water_goal_days": 5,
                "avg_delay_min": 6.5,
                "total_blocked": 1,
                "trend_text": "本周服药非常规律，继续保持！",
                "daily": [{"label": "12/31", "med_done": 3, "med_target": 3, "water_done": 8, "water_target": 8}],
            },
        }
        orig_url = pc_bridge.FEISHU_WEBHOOK_URL
        try:
            pc_bridge.FEISHU_WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/test-weekly"
            with mock.patch.object(pc_bridge, "_lubancat_json", return_value=fake_weekly), \
                 mock.patch.object(urllib.request, "urlopen", return_value=_FakeResp()):
                res = pc_bridge._send_feishu_weekly_report_sync(days=7)
            self.assertTrue(res["sent"])
        finally:
            pc_bridge.FEISHU_WEBHOOK_URL = orig_url

    def test_feishu_push_cooldown_dedup(self):
        """验证同类错药事件（端侧 AprilTag + 云端 VLM）在 60s 冷却期内只推 1 次，不重复刷屏。"""
        orig_url = pc_bridge.FEISHU_WEBHOOK_URL
        with pc_bridge.FEISHU_DEDUP_LOCK:
            pc_bridge.FEISHU_LAST_PUSH_TS.clear()
        try:
            pc_bridge.FEISHU_WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/test-dedup"
            with mock.patch.object(pc_bridge, "_send_feishu_card_sync") as mock_send:
                ok1 = pc_bridge._push_feishu_async("🚨 端侧秒判 · 防吃错药拦阻", "d1", level="red")
                ok2 = pc_bridge._push_feishu_async("🚨 防吃错药高优拦阻", "d2", level="red")
                self.assertTrue(ok1)
                self.assertFalse(ok2)
        finally:
            pc_bridge.FEISHU_WEBHOOK_URL = orig_url
            with pc_bridge.FEISHU_DEDUP_LOCK:
                pc_bridge.FEISHU_LAST_PUSH_TS.clear()


if __name__ == "__main__":
    unittest.main()
