# -*- coding: utf-8 -*-
"""
PineDose 近 2 分钟环形黑匣子（Rolling 120s Flight Recorder）。

职责：
1. 在内存中滚动缓存最近 120 秒的松果 CAM 视频帧（~5 fps，约 600 帧 ≈ 15MB 内存）；
2. 同步滚动记录最近 120 秒的全量数据信号：
   - udp_track：松果 CAM 发往鲁班猫2 的 UDP 追踪指令（pan/tilt/seq）
   - gimbal：鲁班猫2 云台实际角度、目标角度、PWM 使能状态、动作与提醒状态（4Hz）
   - vlm：MiniCPM-V 视觉核验结果（action/item/reason）
   - speak：VoxCPM2 语音播报记录
3. 随时一键冻结导出到 D:\\work\\pinesentry\\blackbox\\dump_YYYYMMDD_HHMMSS\\，
   自动生成 signals.jsonl + frames/*.jpg + 离线同步可视化回放页 replay.html。
"""

import json
import os
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime
from typing import Any, Deque, Dict, List, Optional, Tuple


class RollingBlackbox:
    """线程安全的 120 秒环形视频 + 数据信号记录仪。"""

    def __init__(
        self,
        video_url: str,
        rk_status_url: str,
        dump_root: str,
        window_sec: float = 120.0,
        capture_fps: float = 5.0,
        status_hz: float = 4.0,
    ):
        self.video_url = video_url
        self.rk_status_url = rk_status_url
        self.dump_root = dump_root
        self.window_sec = float(window_sec)
        self.min_frame_interval = 1.0 / max(1.0, float(capture_fps))
        self.status_interval = 1.0 / max(1.0, float(status_hz))

        self._lock = threading.Lock()
        # 每项: (epoch_ts, jpeg_bytes)
        self._frames: Deque[Tuple[float, bytes]] = deque()
        # 每项: {"ts": epoch_ts, "t": "HH:MM:SS.mmm", "kind": str, "data": dict}
        self._signals: Deque[Dict[str, Any]] = deque()

        self._stop = threading.Event()
        self._video_connected = False
        self._privacy_paused = False
        self._privacy_cleared_at = 0.0
        self._last_frame_ts = 0.0
        self._last_udp_log_ts = 0.0
        self._last_dump_dir = ""
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @staticmethod
    def _fmt_ts(epoch_ts: float) -> str:
        dt = datetime.fromtimestamp(epoch_ts)
        return dt.strftime("%H:%M:%S.") + f"{int(dt.microsecond / 1000):03d}"

    def _prune_locked(self, now: float):
        cutoff = now - self.window_sec
        while self._frames and self._frames[0][0] < cutoff:
            self._frames.popleft()
        while self._signals and self._signals[0]["ts"] < cutoff:
            self._signals.popleft()

    def record_signal(self, kind: str, data: Dict[str, Any], throttle_sec: float = 0.0):
        """写入一条带毫秒时间戳的数据信号，自动淘汰 120 秒之前的旧记录。"""
        now = time.time()
        with self._lock:
            if throttle_sec > 0 and kind == "udp_track":
                if (now - self._last_udp_log_ts) < throttle_sec:
                    return
                self._last_udp_log_ts = now
            self._signals.append({
                "ts": round(now, 3),
                "t": self._fmt_ts(now),
                "kind": kind,
                "data": data,
            })
            self._prune_locked(now)

    def _video_loop(self):
        """后台拉取松果 CAM MJPEG 流并按 5fps 存入环形缓冲，断线自动重连。"""
        while not self._stop.is_set():
            resp = None
            try:
                resp = self._opener.open(self.video_url, timeout=5)
                self._video_connected = True
                buf = bytearray()
                while not self._stop.is_set():
                    chunk = resp.read(8192)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > 512 * 1024:
                        buf = buf[-128 * 1024:]
                    while True:
                        s = buf.find(b"\xff\xd8")
                        if s == -1:
                            if len(buf) > 4096:
                                del buf[:-2]
                            break
                        e = buf.find(b"\xff\xd9", s + 2)
                        if e == -1:
                            if s > 0:
                                del buf[:s]
                            break
                        jpg = bytes(buf[s:e + 2])
                        del buf[:e + 2]
                        now = time.time()
                        if (now - self._last_frame_ts) >= self.min_frame_interval:
                            self._last_frame_ts = now
                            with self._lock:
                                if not self._privacy_paused:
                                    self._frames.append((now, jpg))
                                    self._prune_locked(now)
            except Exception:
                self._video_connected = False
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
            self._stop.wait(1.5)

    def _status_loop(self):
        """后台 4Hz 采集鲁班猫2 云台角度、目标角度与 PWM 状态。"""
        while not self._stop.is_set():
            try:
                with self._opener.open(self.rk_status_url, timeout=1.5) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                g = st.get("gimbal") or {}
                u = st.get("udp") or {}
                rem = st.get("reminder") or {}
                self.record_signal("gimbal", {
                    "pan": g.get("pan"),
                    "target_pan": g.get("target_pan"),
                    "tilt": g.get("tilt"),
                    "target_tilt": g.get("target_tilt"),
                    "pan_en": g.get("pan_enabled"),
                    "tilt_en": g.get("tilt_enabled"),
                    "udp_en": g.get("udp_tracking_enabled"),
                    "act": g.get("current_action"),
                    "src": g.get("last_source"),
                    "pkts": u.get("packets_ok"),
                    "rem": rem.get("state"),
                })
            except Exception:
                pass
            self._stop.wait(self.status_interval)

    def start(self):
        threading.Thread(target=self._video_loop, name="bb-video", daemon=True).start()
        threading.Thread(target=self._status_loop, name="bb-status", daemon=True).start()

    def get_frames_before(self, anchor_ts: float, offsets_sec: Tuple[float, ...] = (6.0, 4.0)) -> List[bytes]:
        """从 120s 环形内存缓冲中按相对偏移秒数回溯抽取前情帧，用于补齐吃药前段的开盖取药动作。"""
        result: List[bytes] = []
        with self._lock:
            if not self._frames:
                return result
            snap = list(self._frames)
        for off in offsets_sec:
            target_ts = anchor_ts - float(off)
            best_jpg = None
            best_diff = 1.2  # 允许最多 1.2s 时间误差
            for ts, jpg in snap:
                diff = abs(ts - target_ts)
                if diff < best_diff:
                    best_diff = diff
                    best_jpg = jpg
            if best_jpg is not None:
                result.append(best_jpg)
        return result

    def set_privacy_pause(self, paused: bool) -> Dict[str, Any]:
        """面壁隐私凭证：进入物理面壁态时立即清空环形视频帧缓冲并暂停采集；唤醒时自动恢复。"""
        flag = bool(paused)
        cleared = 0
        with self._lock:
            self._privacy_paused = flag
            if flag:
                cleared = len(self._frames)
                self._frames.clear()
                self._privacy_cleared_at = time.time()
        return {
            "privacy_paused": flag,
            "frames_cleared": cleared,
            "privacy_cache_cleared": flag,
        }

    def get_status(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            f_cnt = len(self._frames)
            s_cnt = len(self._signals)
            span = round(self._frames[-1][0] - self._frames[0][0], 1) if f_cnt >= 2 else 0.0
            mem_mb = round(sum(len(b) for _, b in self._frames) / (1024 * 1024), 2)
            p_paused = self._privacy_paused
            p_cleared_at = self._privacy_cleared_at
        return {
            "ok": True,
            "window_sec": self.window_sec,
            "video_connected": self._video_connected,
            "frames_buffered": f_cnt,
            "signals_buffered": s_cnt,
            "span_sec": span,
            "video_mem_mb": mem_mb,
            "privacy_paused": p_paused,
            "privacy_cache_cleared": bool(p_paused and f_cnt == 0),
            "privacy_cleared_at": p_cleared_at,
            "last_dump_dir": self._last_dump_dir,
        }

    def dump(self, reason: str = "") -> Dict[str, Any]:
        """将当前内存中最近 120 秒的视频帧与数据信号冻结落盘，并生成 replay.html。"""
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            frames_snap = list(self._frames)
            signals_snap = list(self._signals)

        stamp = datetime.fromtimestamp(now).strftime("%Y%m%d_%H%M%S")
        out_dir = os.path.join(self.dump_root, f"dump_{stamp}")
        frames_dir = os.path.join(out_dir, "frames")
        os.makedirs(frames_dir, exist_ok=True)

        frame_meta: List[Dict[str, Any]] = []
        for idx, (ts, jpg) in enumerate(frames_snap):
            fname = f"f_{idx:04d}.jpg"
            with open(os.path.join(frames_dir, fname), "wb") as f:
                f.write(jpg)
            frame_meta.append({
                "idx": idx,
                "ts": round(ts, 3),
                "t": self._fmt_ts(ts),
                "file": f"frames/{fname}",
            })

        signals_path = os.path.join(out_dir, "signals.jsonl")
        with open(signals_path, "w", encoding="utf-8") as f:
            for sig in signals_snap:
                f.write(json.dumps(sig, ensure_ascii=False) + "\n")

        summary = {
            "created_at": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
            "reason": reason,
            "window_sec": self.window_sec,
            "frame_count": len(frame_meta),
            "signal_count": len(signals_snap),
            "span_sec": round(frames_snap[-1][0] - frames_snap[0][0], 1) if len(frames_snap) >= 2 else 0.0,
            "dump_dir": out_dir,
        }
        with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)

        replay_path = os.path.join(out_dir, "replay.html")
        with open(replay_path, "w", encoding="utf-8") as f:
            f.write(self._build_replay_html(summary, frame_meta, signals_snap))

        self._last_dump_dir = out_dir
        summary["replay_html"] = replay_path
        summary["signals_jsonl"] = signals_path
        summary["ok"] = True
        return summary

    @staticmethod
    def _build_replay_html(summary: Dict[str, Any], frames: List[Dict[str, Any]], signals: List[Dict[str, Any]]) -> str:
        payload = json.dumps({"summary": summary, "frames": frames, "signals": signals}, ensure_ascii=False)
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<title>PineDose 黑匣子回放 · {summary['created_at']}</title>
<style>
  body {{ margin:0; font-family:-apple-system,"Microsoft YaHei",sans-serif; background:#0b1120; color:#e2e8f0; }}
  .wrap {{ max-width:1280px; margin:0 auto; padding:16px 20px; }}
  h1 {{ font-size:18px; margin:0 0 6px; color:#38bdf8; }}
  .meta {{ font-size:12px; color:#94a3b8; margin-bottom:14px; }}
  .grid {{ display:grid; grid-template-columns:1.2fr 1fr; gap:16px; }}
  .card {{ background:#111827; border:1px solid #1e293b; border-radius:12px; padding:14px; }}
  .vid {{ width:100%; border-radius:8px; background:#000; display:block; max-height:460px; object-fit:contain; }}
  .ctrl {{ display:flex; align-items:center; gap:10px; margin-top:10px; flex-wrap:wrap; }}
  button {{ background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:8px; padding:6px 12px; cursor:pointer; font-weight:600; }}
  button:hover {{ background:#334155; }}
  input[type=range] {{ flex:1; min-width:200px; accent-color:#10b981; }}
  .kv {{ display:grid; grid-template-columns:repeat(3,1fr); gap:8px; margin-bottom:12px; }}
  .box {{ background:#0f172a; border:1px solid #1e293b; border-radius:8px; padding:8px; }}
  .k {{ font-size:11px; color:#94a3b8; }}
  .v {{ font-size:15px; font-weight:700; color:#34d399; margin-top:2px; font-variant-numeric:tabular-nums; }}
  .log {{ height:360px; overflow-y:auto; font-family:Consolas,monospace; font-size:12px; background:#020617; border-radius:8px; padding:8px; }}
  .row {{ padding:3px 6px; border-bottom:1px solid #0f172a; }}
  .row.udp_track {{ color:#7dd3fc; }}
  .row.gimbal {{ color:#cbd5e1; }}
  .row.vlm {{ color:#fbbf24; font-weight:700; }}
  .row.speak {{ color:#c084fc; font-weight:700; }}
  .row.cur {{ background:#1e3a8a; border-radius:4px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>📼 PineDose 近 2 分钟黑匣子同步回放</h1>
  <div class="meta">导出时间：{summary['created_at']} ｜ 帧数：{summary['frame_count']} ｜ 信号：{summary['signal_count']} 条 ｜ 时长：{summary['span_sec']}s ｜ 快捷键：空格播放/暂停，←/→ 逐帧微调</div>
  <div class="grid">
    <div class="card">
      <img id="img" class="vid" alt="frame" />
      <div class="ctrl">
        <button id="playBtn" onclick="togglePlay()">▶ 播放</button>
        <button onclick="step(-1)">◀ 上一帧</button>
        <button onclick="step(1)">下一帧 ▶</button>
        <select id="spd" onchange="setSpeed(this.value)" style="background:#1e293b;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:6px;">
          <option value="0.5">0.5x 慢放</option>
          <option value="1" selected>1.0x 原速</option>
          <option value="2">2.0x 倍速</option>
        </select>
        <span id="timeTxt" style="font-family:Consolas,monospace;font-size:13px;color:#38bdf8;">--:--:--.---</span>
      </div>
      <div class="ctrl">
        <input id="slider" type="range" min="0" max="0" value="0" oninput="seek(Number(this.value))" />
      </div>
    </div>
    <div class="card">
      <div class="kv">
        <div class="box"><div class="k">Pan (当前→目标)</div><div class="v" id="kPan">-</div></div>
        <div class="box"><div class="k">Tilt (当前→目标)</div><div class="v" id="kTilt">-</div></div>
        <div class="box"><div class="k">PWM 使能 (Pan/Tilt)</div><div class="v" id="kPwm">-</div></div>
        <div class="box"><div class="k">UDP 追踪 / 包数</div><div class="v" id="kUdp">-</div></div>
        <div class="box"><div class="k">最新 UDP 指令</div><div class="v" id="kCmd">-</div></div>
        <div class="box"><div class="k">动作 / 提醒态</div><div class="v" id="kAct">-</div></div>
      </div>
      <div class="log" id="logBox"></div>
    </div>
  </div>
</div>
<script>
const DATA = {payload};
const frames = DATA.frames || [];
const signals = DATA.signals || [];
let curIdx = 0, playing = false, timer = null, speed = 1;
const slider = document.getElementById("slider");
slider.max = Math.max(0, frames.length - 1);

function findNearest(ts, kind) {{
  let best = null;
  for (let i = signals.length - 1; i >= 0; i--) {{
    if (signals[i].kind === kind && signals[i].ts <= ts + 0.15) {{ best = signals[i]; break; }}
  }}
  return best;
}}

function renderFrame(idx) {{
  if (!frames.length) return;
  curIdx = Math.max(0, Math.min(frames.length - 1, idx));
  slider.value = curIdx;
  const f = frames[curIdx];
  document.getElementById("img").src = f.file;
  document.getElementById("timeTxt").textContent = `${{f.t}} (${{curIdx + 1}}/${{frames.length}})`;

  const g = findNearest(f.ts, "gimbal");
  if (g) {{
    const d = g.data;
    document.getElementById("kPan").textContent = `${{d.pan}}° → ${{d.target_pan}}°`;
    document.getElementById("kTilt").textContent = `${{d.tilt}}° → ${{d.target_tilt}}°`;
    document.getElementById("kPwm").textContent = `${{d.pan_en ? "ON" : "OFF"}} / ${{d.tilt_en ? "ON" : "OFF"}}`;
    document.getElementById("kUdp").textContent = `${{d.udp_en ? "开" : "关"}} · ${{d.pkts}}`;
    document.getElementById("kAct").textContent = `${{d.act || "idle"}} / ${{d.rem || "idle"}}`;
  }}
  const u = findNearest(f.ts, "udp_track");
  if (u) {{
    const d = u.data;
    document.getElementById("kCmd").textContent = `P:${{d.pan}} T:${{d.tilt}} #${{d.seq ?? "-"}}`;
  }}

  // 列出当前时刻前后 3 秒窗口的信号明细
  const win = signals.filter(s => Math.abs(s.ts - f.ts) <= 3.0);
  const box = document.getElementById("logBox");
  box.innerHTML = win.map(s => {{
    const near = Math.abs(s.ts - f.ts) <= 0.18 ? "cur" : "";
    return `<div class="row ${{s.kind}} ${{near}}">[${{s.t}}] <b>${{s.kind}}</b> ${{JSON.stringify(s.data)}}</div>`;
  }}).join("");
  const curEl = box.querySelector(".cur");
  if (curEl) curEl.scrollIntoView({{ block: "center" }});
}}

function seek(i) {{ renderFrame(i); }}
function step(d) {{ playing = false; clearInterval(timer); document.getElementById("playBtn").textContent = "▶ 播放"; renderFrame(curIdx + d); }}
function setSpeed(v) {{ speed = Number(v) || 1; if (playing) {{ clearInterval(timer); timer = setInterval(tick, Math.max(40, 200 / speed)); }} }}
function tick() {{ if (curIdx >= frames.length - 1) {{ togglePlay(); return; }} renderFrame(curIdx + 1); }}
function togglePlay() {{
  playing = !playing;
  document.getElementById("playBtn").textContent = playing ? "⏸ 暂停" : "▶ 播放";
  clearInterval(timer);
  if (playing) timer = setInterval(tick, Math.max(40, 200 / speed));
}}
window.addEventListener("keydown", e => {{
  if (e.code === "Space") {{ e.preventDefault(); togglePlay(); }}
  if (e.code === "ArrowLeft") step(-1);
  if (e.code === "ArrowRight") step(1);
}});
renderFrame(Math.max(0, frames.length - 1));
</script>
</body>
</html>"""
