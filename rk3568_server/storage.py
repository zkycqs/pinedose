# -*- coding: utf-8 -*-
"""
PineSentry SQLite 持久化存储模块：
负责记录端云协同 Token 省流统计、异常复核事件时间线与抓拍图片。
"""

import base64
import datetime
import os
import sqlite3
import threading
import time
import uuid
from typing import Dict, List, Optional

import config


class TelemetryStorage:
    """线程安全的 SQLite 省流统计与事件存储。"""

    def __init__(self, db_path: Optional[str] = None, snapshot_dir: Optional[str] = None):
        self.db_path = db_path or config.DB_PATH
        self.snapshot_dir = snapshot_dir or config.SNAPSHOT_DIR
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        os.makedirs(self.snapshot_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._pending_local_frames = 0
        self._pending_local_suspects = 0
        self._last_flush_ts = time.monotonic()
        self._flush_interval_sec = 5.0
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._lock, self._connect() as conn:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            except Exception:
                pass
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stats (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    local_frames INTEGER NOT NULL DEFAULT 0,
                    local_suspects INTEGER NOT NULL DEFAULT 0,
                    cloud_calls INTEGER NOT NULL DEFAULT 0,
                    false_positives_filtered INTEGER NOT NULL DEFAULT 0,
                    confirmed_alerts INTEGER NOT NULL DEFAULT 0,
                    tokens_used INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    source TEXT NOT NULL,
                    local_summary TEXT NOT NULL,
                    vlm_verdict TEXT NOT NULL,
                    confirmed INTEGER NOT NULL DEFAULT 0,
                    tokens_used INTEGER NOT NULL DEFAULT 0,
                    image_filename TEXT NOT NULL DEFAULT '',
                    feishu_sent INTEGER NOT NULL DEFAULT 0,
                    pan REAL NOT NULL DEFAULT 90.0,
                    tilt REAL NOT NULL DEFAULT 90.0
                )
                """
            )
            now = self._now_str()
            conn.execute(
                """
                INSERT OR IGNORE INTO stats (
                    id, local_frames, local_suspects, cloud_calls,
                    false_positives_filtered, confirmed_alerts, tokens_used, updated_at
                ) VALUES (1, 0, 0, 0, 0, 0, 0, ?)
                """,
                (now,),
            )
            conn.commit()

    @staticmethod
    def _now_str() -> str:
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def save_snapshot_base64(self, image_b64: str) -> str:
        """将 Base64（可含 data URI 前缀）保存为 JPEG 文件，返回文件名。"""
        if not image_b64:
            return ""
        raw_str = image_b64.strip()
        if "," in raw_str and raw_str.lower().startswith("data:"):
            raw_str = raw_str.split(",", 1)[1]
        img_bytes = base64.b64decode(raw_str)
        filename = f"snap_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.jpg"
        out_path = os.path.join(self.snapshot_dir, filename)
        with open(out_path, "wb") as f:
            f.write(img_bytes)
        # 自动滚删最旧抓拍图（最多保留 200 张），防止 7x24 长期运行撑爆板载存储
        try:
            snaps = sorted(
                (os.path.join(self.snapshot_dir, fn) for fn in os.listdir(self.snapshot_dir) if fn.endswith(".jpg")),
                key=os.path.getmtime,
            )
            if len(snaps) > 200:
                for old_p in snaps[:-200]:
                    try:
                        os.remove(old_p)
                    except OSError:
                        pass
        except Exception:
            pass
        return filename

    def _flush_pending_locked(self, conn: Optional[sqlite3.Connection] = None):
        """将内存中聚合的 0-Token 巡检帧计数批量落盘，大幅降低 eMMC 写磨损。"""
        if self._pending_local_frames == 0 and self._pending_local_suspects == 0:
            return
        lf = self._pending_local_frames
        ls = self._pending_local_suspects
        now = self._now_str()
        if conn is not None:
            conn.execute(
                """
                UPDATE stats
                SET local_frames = local_frames + ?,
                    local_suspects = local_suspects + ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (lf, ls, now),
            )
        else:
            with self._connect() as c:
                c.execute(
                    """
                    UPDATE stats
                    SET local_frames = local_frames + ?,
                        local_suspects = local_suspects + ?,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (lf, ls, now),
                )
                c.commit()
        self._pending_local_frames = 0
        self._pending_local_suspects = 0
        self._last_flush_ts = time.monotonic()

    def flush(self):
        """主动刷盘（服务优雅退出时调用）。"""
        with self._lock:
            self._flush_pending_locked()

    def record_heartbeat(self, local_frames_delta: int = 1, local_suspects_delta: int = 0) -> Dict:
        """记录端侧 0-Token 巡检帧数增量（内存聚合 + 每 5 秒批量落盘，防止 20Hz eMMC 写风暴）。"""
        lf = max(0, int(local_frames_delta))
        ls = max(0, int(local_suspects_delta))
        with self._lock:
            self._pending_local_frames += lf
            self._pending_local_suspects += ls
            now_m = time.monotonic()
            if (now_m - self._last_flush_ts) >= self._flush_interval_sec or self._pending_local_frames >= 200:
                self._flush_pending_locked()
        return self.get_summary()

    def record_event(
        self,
        event_type: str,
        severity: str,
        source: str,
        local_summary: str,
        vlm_verdict: str,
        confirmed: bool,
        tokens_used: int = 0,
        cloud_invoked: bool = True,
        image_b64: str = "",
        feishu_sent: bool = False,
        pan: float = 90.0,
        tilt: float = 90.0,
    ) -> Dict:
        """写入一条端云协同事件，并同步更新省流统计表。"""
        now = self._now_str()
        image_filename = ""
        if image_b64:
            try:
                image_filename = self.save_snapshot_base64(image_b64)
            except Exception:
                image_filename = ""

        t_used = max(0, int(tokens_used))
        c_inc = 1 if cloud_invoked else 0
        fp_inc = 1 if (cloud_invoked and not confirmed) else 0
        conf_inc = 1 if confirmed else 0
        susp_inc = 1 if cloud_invoked else 0

        with self._lock, self._connect() as conn:
            self._flush_pending_locked(conn)
            cur = conn.execute(
                """
                INSERT INTO events (
                    created_at, event_type, severity, source, local_summary,
                    vlm_verdict, confirmed, tokens_used, image_filename,
                    feishu_sent, pan, tilt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    event_type,
                    severity,
                    source,
                    local_summary,
                    vlm_verdict,
                    1 if confirmed else 0,
                    t_used,
                    image_filename,
                    1 if feishu_sent else 0,
                    float(pan),
                    float(tilt),
                ),
            )
            event_id = cur.lastrowid
            conn.execute(
                """
                UPDATE stats
                SET local_suspects = local_suspects + ?,
                    cloud_calls = cloud_calls + ?,
                    false_positives_filtered = false_positives_filtered + ?,
                    confirmed_alerts = confirmed_alerts + ?,
                    tokens_used = tokens_used + ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (susp_inc, c_inc, fp_inc, conf_inc, t_used, now),
            )
            conn.commit()

        return {
            "id": event_id,
            "created_at": now,
            "event_type": event_type,
            "severity": severity,
            "source": source,
            "local_summary": local_summary,
            "vlm_verdict": vlm_verdict,
            "confirmed": bool(confirmed),
            "tokens_used": t_used,
            "image_url": f"/snapshots/{image_filename}" if image_filename else "",
            "feishu_sent": bool(feishu_sent),
            "pan": round(float(pan), 1),
            "tilt": round(float(tilt), 1),
        }

    def get_summary(self) -> Dict:
        """获取省流统计摘要与 Token 节省率（合并内存中尚未刷盘的巡检帧增量）。"""
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM stats WHERE id = 1").fetchone()
            pend_f = self._pending_local_frames
            pend_s = self._pending_local_suspects

        local_frames = int(row["local_frames"]) + pend_f
        cloud_calls = int(row["cloud_calls"])
        tokens_used = int(row["tokens_used"])
        total_frames = local_frames + cloud_calls

        # 计算帧级省流率与估算节省 Token（对照全量上传云端方案）
        baseline_tokens = total_frames * config.ESTIMATED_TOKENS_PER_FRAME
        tokens_saved = max(0, baseline_tokens - tokens_used)
        if total_frames > 0:
            frame_saving_rate = round((local_frames / total_frames) * 100.0, 2)
            token_saving_rate = round((tokens_saved / max(1, baseline_tokens)) * 100.0, 2)
        else:
            frame_saving_rate = 100.0
            token_saving_rate = 100.0

        return {
            "local_frames": local_frames,
            "local_suspects": int(row["local_suspects"]) + pend_s,
            "cloud_calls": cloud_calls,
            "false_positives_filtered": int(row["false_positives_filtered"]),
            "confirmed_alerts": int(row["confirmed_alerts"]),
            "tokens_used": tokens_used,
            "tokens_saved": tokens_saved,
            "baseline_tokens": baseline_tokens,
            "frame_saving_rate": frame_saving_rate,
            "token_saving_rate": token_saving_rate,
            "tokens_per_frame_est": config.ESTIMATED_TOKENS_PER_FRAME,
            "updated_at": row["updated_at"],
        }

    def list_events(self, limit: int = 30) -> List[Dict]:
        limit = max(1, min(100, int(limit)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()

        result = []
        for r in rows:
            fn = r["image_filename"]
            result.append(
                {
                    "id": r["id"],
                    "created_at": r["created_at"],
                    "event_type": r["event_type"],
                    "severity": r["severity"],
                    "source": r["source"],
                    "local_summary": r["local_summary"],
                    "vlm_verdict": r["vlm_verdict"],
                    "confirmed": bool(r["confirmed"]),
                    "tokens_used": int(r["tokens_used"]),
                    "image_url": f"/snapshots/{fn}" if fn else "",
                    "feishu_sent": bool(r["feishu_sent"]),
                    "pan": round(float(r["pan"]), 1),
                    "tilt": round(float(r["tilt"]), 1),
                }
            )
        return result

    def reset(self) -> Dict:
        now = self._now_str()
        with self._lock, self._connect() as conn:
            self._pending_local_frames = 0
            self._pending_local_suspects = 0
            self._last_flush_ts = time.monotonic()
            conn.execute("DELETE FROM events")
            conn.execute(
                """
                UPDATE stats
                SET local_frames = 0,
                    local_suspects = 0,
                    cloud_calls = 0,
                    false_positives_filtered = 0,
                    confirmed_alerts = 0,
                    tokens_used = 0,
                    updated_at = ?
                WHERE id = 1
                """,
                (now,),
            )
            conn.commit()
        return self.get_summary()
