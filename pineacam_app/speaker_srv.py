# -*- coding: utf-8 -*-
"""
PineDose 松果 CAM 板载 1W 扬声器极简播音守护服务（监听 0.0.0.0:8092）。
接收 WAV 字节流，通过 ALSA (plughw:0,1) 直接从松果 CAM 机身喇叭播放。
"""

import array
import io
import os
import subprocess
import tempfile
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLAY_LOCK = threading.Lock()
CURRENT_PROC = None
BOOT_CONFIGS_PATH = "/boot/configs"
VOLUME_STATE_PATH = "/maixapp/apps/pinedose_tracker/volume.txt"
DEFAULT_VOLUME = 10


def read_board_speaker_volume() -> int:
    """优先读取 PineDose 独立持久化音量文件，缺省默认为 10%，绝不改写系统 /boot/configs。"""
    try:
        if os.path.exists(VOLUME_STATE_PATH):
            with open(VOLUME_STATE_PATH, "r", encoding="ascii") as f:
                return max(0, min(100, int(float(f.read().strip()))))
    except Exception:
        pass
    return DEFAULT_VOLUME


def write_board_speaker_volume(vol: int) -> int:
    """将统一音量（0~100）写入独立安全文件，绝不触碰系统 /boot/configs。"""
    vol = max(0, min(100, int(vol)))
    try:
        with open(VOLUME_STATE_PATH, "w", encoding="ascii") as f:
            f.write(str(vol))
    except Exception:
        pass
    return vol


def scale_wav_by_board_volume(wav_bytes: bytes, board_vol: int) -> bytes:
    """按黑松果机身系统音量（0~100）缩放 16-bit PCM WAV 振幅，使屏幕声音设置实时生效。"""
    if board_vol >= 100:
        return wav_bytes
    gain = (board_vol / 100.0) ** 1.35
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as rf:
            params = rf.getparams()
            if params.sampwidth != 2:
                return wav_bytes
            frames = rf.readframes(rf.getnframes())
        samples = array.array("h")
        samples.frombytes(frames)
        for i in range(len(samples)):
            val = int(samples[i] * gain)
            if val > 32767:
                val = 32767
            elif val < -32768:
                val = -32768
            samples[i] = val
        out_buf = io.BytesIO()
        with wave.open(out_buf, "wb") as wf:
            wf.setparams(params)
            wf.writeframes(samples.tobytes())
        return out_buf.getvalue()
    except Exception:
        return wav_bytes


def play_wav_bytes(wav_bytes: bytes):
    global CURRENT_PROC
    if not wav_bytes:
        return
    board_vol = read_board_speaker_volume()
    if board_vol <= 0:
        return
    wav_bytes = scale_wav_by_board_volume(wav_bytes, board_vol)
    with PLAY_LOCK:
        # 打断上一句未播完的语音，保证响应跟手
        if CURRENT_PROC is not None and CURRENT_PROC.poll() is None:
            try:
                CURRENT_PROC.terminate()
                CURRENT_PROC.wait(timeout=0.5)
            except Exception:
                pass
        fd, tmp_path = tempfile.mkstemp(prefix="pinedose_", suffix=".wav", dir="/tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(wav_bytes)
            CURRENT_PROC = subprocess.Popen(
                ["aplay", "-q", "-D", "plughw:0,1", tmp_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            proc_ref = CURRENT_PROC
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return

    def _cleanup(p, path):
        try:
            p.wait(timeout=20)
        except Exception:
            pass
        try:
            os.remove(path)
        except OSError:
            pass

    threading.Thread(target=_cleanup, args=(proc_ref, tmp_path), daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path in ("/health", "/volume"):
            vol = read_board_speaker_volume()
            body = f'{{"ok":true,"speaker":"plughw:0,1","volume":{vol},"board_volume":{vol}}}'.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._cors()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self):
        if self.path == "/volume":
            import json
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(min(length, 4096)) if length > 0 else b"{}"
            vol = read_board_speaker_volume()
            try:
                data = json.loads(raw.decode("utf-8"))
                if "volume" in data and data["volume"] is not None:
                    vol = write_board_speaker_volume(int(data["volume"]))
            except Exception:
                pass
            body = f'{{"ok":true,"volume":{vol},"board_volume":{vol}}}'.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._cors()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/play":
            length = int(self.headers.get("Content-Length", "0") or 0)
            wav_data = self.rfile.read(min(length, 8 * 1024 * 1024)) if length > 0 else b""
            play_wav_bytes(wav_data)
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._cors()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)


def main():
    httpd = ThreadingHTTPServer(("0.0.0.0", 8092), Handler)
    print("PineDose 松果 CAM 播音服务已启动: :8092 (plughw:0,1)", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
