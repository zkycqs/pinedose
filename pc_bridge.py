# -*- coding: utf-8 -*-
"""
松果 CAM (USB 10.217.208.1) <-> 鲁班猫2 RK3568 (192.168.137.45) 零延迟有线中继桥。
同时转发：
- TCP :8080 -> 192.168.137.45:8080（供 O5 Harness HTTP 工具调用）
- UDP :8081 -> 192.168.137.45:8081（供 PineDose 追踪 NPU 高速追人）
"""

import array
import base64
import hashlib
import io
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from action_fsm import TemporalActionFSM
from blackbox_recorder import RollingBlackbox
from local_bottle_classifier import classify_hand_crop_jpeg

TARGET_HOST = "192.168.137.45"
PINEACAM_HOST = os.environ.get("PINEACAM_HOST", "10.217.207.1")
PINEACAM_SPEAKER_PORT = 8092
LISTEN_HTTP_PORT = 18080
LISTEN_SPEAK_PORT = 18081
TARGET_HTTP_PORT = 8080
UDP_PORT = 8081
CURRENT_VOLUME = 65  # 0~100 黑松果喇叭播报音量百分比
VIDEO_ABORT_GEN = 0  # 每次前端切页时递增，主动掐断正在推流的 /video 长连接防 Chromium 导航卡死
# 全局唯一音色（豆包风清亮女声）：所有播报、自动提醒、缓存预热一律使用，严禁被请求或克隆覆盖
FIXED_VOICE_STYLE = "A bright, clear, warm young Chinese female voice in her early 20s, natural conversational and friendly tone, slightly cheerful, smooth and moderate pace"
CURRENT_VOICE_STYLE = FIXED_VOICE_STYLE
FIXED_REF_WAV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixed_voice_ref.wav")
FEISHU_CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feishu_config.json")
FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
FEISHU_WEBHOOK_SECRET = os.environ.get("FEISHU_WEBHOOK_SECRET", "").strip()
if os.path.exists(FEISHU_CFG_PATH):
    try:
        with open(FEISHU_CFG_PATH, "r", encoding="utf-8") as _ff:
            _fc = json.load(_ff)
            FEISHU_WEBHOOK_URL = str(_fc.get("webhook_url", "") or FEISHU_WEBHOOK_URL).strip()
            FEISHU_WEBHOOK_SECRET = str(_fc.get("secret", "") or FEISHU_WEBHOOK_SECRET).strip()
    except Exception:
        pass
FIXED_REF_AUDIO_B64 = ""
if os.path.exists(FIXED_REF_WAV_PATH):
    try:
        with open(FIXED_REF_WAV_PATH, "rb") as _rf:
            FIXED_REF_AUDIO_B64 = "data:audio/wav;base64," + base64.b64encode(_rf.read()).decode("ascii")
    except Exception:
        FIXED_REF_AUDIO_B64 = ""
ALLOW_CLONE_VOICE = False          # 关闭外部克隆覆盖，全局统一锁定 fixed_voice_ref.wav 母带音色
ALLOW_LOCAL_TTS_FALLBACK = False   # 关闭 Windows 本地机械语音回退，宁可重试/跳过也不用异音色播报
CLONE_REF_AUDIO_B64 = ""  # data:audio/wav;base64,... 若非空则启用 VoxCPM2 声音克隆
CLONE_REF_NAME = ""
CLONE_REF_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clone_ref_audio.dat")
VOXCPM_API_URL = "https://api.modelbest.cn/v1/audio/speech"
VOXCPM_MODEL = "VoxCPM2"
VLM_API_URL = "https://api.modelbest.cn/v1/chat/completions"
VLM_MODEL = os.environ.get("PINEDOSE_VLM_MODEL", "MiniCPM-V-4.7-35B-A3B")
VLM_VERIFY_LOCK = threading.Lock()
MED_REF_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "med_refs")
MED_REF_CORRECT_PATH = os.path.join(MED_REF_DIR, "correct_med.jpg")
MED_REF_WRONG_PATH = os.path.join(MED_REF_DIR, "wrong_med.jpg")
# 工业级两阶段解耦 + 滑动窗口多数投票有限状态机
ACTION_FSM = TemporalActionFSM(
    window_size=3,
    window_ttl_sec=5.5,
    med_session_sec=20.0,
    post_med_quiet_sec=20.0,
    water_cooldown_sec=25.0,
)
SHAKE_COOLDOWN_SEC = 15.0
LAST_SHAKE_TS = 0.0
EMOTION_COOLDOWN_SEC = 6.0
LAST_EMOTION_TS = 0.0
TTS_CACHE = OrderedDict()
TTS_CACHE_LOCK = threading.Lock()
TTS_CACHE_MAX = 48
VOICE_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice_cache")
os.makedirs(VOICE_CACHE_DIR, exist_ok=True)
LOCAL_FAST_COOLDOWN = {"wrong_bottle": 0.0, "open_med": 0.0}
LOCAL_FAST_LOCK = threading.Lock()
PENDING_WATER_EVIDENCE = {"observed": "水杯", "reason": "已亲眼看到喝水并放下杯子", "img_b64": ""}
PENDING_WATER_LOCK = threading.Lock()
PREWARM_VOICE_TEXTS = [
    "该吃药啦，拿蓝绿瓶。",
    "该吃药啦，你在哪呢？",
    "该吃药了，快过来吧。",
    "别忘了吃药哦。",
    "记得回来吃药。",
    "找到你了，该吃药了。",
    "还没吃药哦。",
    "该喝水啦。",
    "该喝水啦，你在哪呢？",
    "找到你了，喝口水吧。",
    "还没喝水哦。",
    "没看到人，继续找找。",
    "拿错啦，换蓝绿瓶！",
    "刚吃过啦，别重复吃。",
    "刚吃过药，喝水记上啦。",
    "没看清，转一下瓶身。",
    "没看清，我换个角度看看。",
    "超时未吃药，已通知家人。",
    "离线已确认药瓶，请喝水送服。",
    "拿对了，请喝水送服。",
    "换对啦，喝水送服。",
    "吃药打卡成功！",
    "喝水打卡成功！",
    "休息啦。",
]
LAST_UNCLEAR_TS = 0.0
LAST_NBV_TS = 0.0
NBV_STEP_COUNTER = 0
# 防 HTTP 429 限流退避与断网降级保底
VLM_CONSEC_IGNORE = 0
VLM_CONSEC_ERRORS = 0
VLM_LAST_CALL_TS = 0.0
VLM_RATE_LIMIT_UNTIL = 0.0
VLM_IDLE_BACKOFF_SEC = 4.5
OFFLINE_TAG0_FIRST_TS = 0.0
OFFLINE_TAG0_COOLDOWN_UNTIL = 0.0
BLACKBOX = RollingBlackbox(
    video_url=f"http://{PINEACAM_HOST}:8091/video",
    rk_status_url=f"http://{TARGET_HOST}:{TARGET_HTTP_PORT}/api/status",
    dump_root=os.path.join(os.path.dirname(os.path.abspath(__file__)), "blackbox"),
    window_sec=120.0,
    capture_fps=5.0,
    status_hz=4.0,
)


def _load_saved_clone_voice():
    global CLONE_REF_AUDIO_B64, CLONE_REF_NAME
    if not ALLOW_CLONE_VOICE:
        CLONE_REF_AUDIO_B64 = ""
        CLONE_REF_NAME = ""
        return
    try:
        if os.path.exists(CLONE_REF_PATH):
            with open(CLONE_REF_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            CLONE_REF_AUDIO_B64 = str(saved.get("ref_audio", "") or "")
            CLONE_REF_NAME = str(saved.get("name", "") or "")
    except Exception:
        pass


_load_saved_clone_voice()


def pipe_tcp(src: socket.socket, dst: socket.socket):
    try:
        while True:
            data = src.recv(8192)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle_tcp_client(client: socket.socket):
    upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    upstream.settimeout(10.0)
    try:
        upstream.connect((TARGET_HOST, TARGET_HTTP_PORT))
        upstream.settimeout(None)
        t1 = threading.Thread(target=pipe_tcp, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=pipe_tcp, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass
        try:
            upstream.close()
        except OSError:
            pass


def tcp_forwarder(bind_host: str):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind_host, LISTEN_HTTP_PORT))
    srv.listen(64)
    print(f"[BRIDGE] TCP {bind_host}:{LISTEN_HTTP_PORT} -> {TARGET_HOST}:{TARGET_HTTP_PORT}", flush=True)
    while True:
        client, _ = srv.accept()
        threading.Thread(target=handle_tcp_client, args=(client,), daemon=True).start()


def udp_forwarder(bind_host: str):
    in_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    in_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    in_sock.bind((bind_host, UDP_PORT))
    out_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    print(f"[BRIDGE] UDP {bind_host}:{UDP_PORT} -> {TARGET_HOST}:{UDP_PORT}", flush=True)
    last_err_ts = 0.0
    while True:
        try:
            data, _ = in_sock.recvfrom(2048)
        except OSError as exc:
            now_m = time.monotonic()
            if now_m - last_err_ts >= 5.0:
                print(f"[BRIDGE-UDP-RECV-ERR] {exc}", flush=True)
                last_err_ts = now_m
            time.sleep(0.1)
            continue
        try:
            out_sock.sendto(data, (TARGET_HOST, UDP_PORT))
        except OSError as exc:
            now_m = time.monotonic()
            if now_m - last_err_ts >= 5.0:
                print(f"[BRIDGE-UDP-SEND-ERR] {exc} (目标网络暂不可达，恢复后自动续传)", flush=True)
                last_err_ts = now_m
            continue
        try:
            pkt = json.loads(data.decode("utf-8"))
            BLACKBOX.record_signal("udp_track", {
                "pan": pkt.get("pan", pkt.get("p")),
                "tilt": pkt.get("tilt", pkt.get("t")),
                "dp": pkt.get("dp"),
                "dt": pkt.get("dt"),
                "seq": pkt.get("seq"),
                "speed": pkt.get("speed", pkt.get("speed_dps")),
            }, throttle_sec=0.08)
        except Exception:
            pass


def synthesize_zh_wav(text: str) -> bytes:
    """使用 Windows 内置中文语音合成（System.Speech）将文本转为 16kHz WAV 字节。"""
    fd, wav_path = tempfile.mkstemp(prefix="pinedose_tts_", suffix=".wav")
    os.close(fd)
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'zh*' } | Select-Object -First 1; "
        "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
        "$s.Rate = 1; "
        "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono); "
        f"$s.SetOutputToWaveFile('{wav_path}', $fmt); "
        "$s.Speak($env:PINEDOSE_TTS_TEXT); "
        "$s.Dispose()"
    )
    env = os.environ.copy()
    env["PINEDOSE_TTS_TEXT"] = text
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        with open(wav_path, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(wav_path)
        except OSError:
            pass


NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fix_streaming_wav_header(raw_bytes: bytes) -> bytes:
    """修正 VoxCPM2 流式 SSE 返回的 WAV 头中 0xFFFFFFFF 占位长度，确保标准兼容 aplay 与 wave 模块。"""
    if len(raw_bytes) < 44 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WAVE":
        return raw_bytes
    buf = bytearray(raw_bytes)
    riff_size = len(buf) - 8
    buf[4:8] = struct.pack("<I", riff_size)
    # 查找 data chunk 位置并回填精确长度
    pos = 12
    while pos + 8 <= len(buf):
        cid = buf[pos:pos + 4]
        csize = struct.unpack("<I", buf[pos + 4:pos + 8])[0]
        if cid == b"data":
            data_size = len(buf) - (pos + 8)
            buf[pos + 4:pos + 8] = struct.pack("<I", data_size)
            break
        if csize == 0xFFFFFFFF or csize == 0:
            break
        pos += 8 + csize
    return bytes(buf)


def synthesize_voxcpm_wav(text: str, style: str = "") -> bytes:
    """调用 OpenBMB MAP 平台 VoxCPM2（SSE 流式接口）生成 48kHz 高保真中文语音 WAV（支持音色设计与声音克隆）。"""
    api_key = os.environ.get("MAP_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("未配置 MAP_API_KEY")

    clean_text = text.strip()
    use_fixed_ref = bool(FIXED_REF_AUDIO_B64)
    use_clone = (not use_fixed_ref) and ALLOW_CLONE_VOICE and bool(CLONE_REF_AUDIO_B64)
    style_to_use = FIXED_VOICE_STYLE if not ALLOW_CLONE_VOICE else (style or FIXED_VOICE_STYLE)
    if use_fixed_ref:
        # 全局母带锁音：所有句子共用同一段 zh-female-bright.wav 参考音频，彻底消除 VoxCPM2 每次生成的音色漂移
        prompt_text = clean_text
        cache_key = f"LOCKED_REF:zh-female-bright:{clean_text}"
    elif use_clone:
        prompt_text = clean_text
        cache_key = f"CLONE:{CLONE_REF_NAME}:{clean_text}"
    else:
        # 兜底（无母带文件时）：使用固定风格描述
        if clean_text.startswith("(") or clean_text.startswith("（"):
            prompt_text = clean_text
        else:
            prompt_text = f"({style_to_use}) {clean_text}"
        cache_key = prompt_text

    with TTS_CACHE_LOCK:
        if cache_key in TTS_CACHE:
            TTS_CACHE.move_to_end(cache_key)
            return TTS_CACHE[cache_key]

    disk_name = hashlib.md5(cache_key.encode("utf-8")).hexdigest() + ".wav"
    disk_path = os.path.join(VOICE_CACHE_DIR, disk_name)
    if os.path.exists(disk_path):
        try:
            with open(disk_path, "rb") as f:
                cached_wav = f.read()
            if len(cached_wav) > 1024:
                with TTS_CACHE_LOCK:
                    TTS_CACHE[cache_key] = cached_wav
                    if len(TTS_CACHE) > TTS_CACHE_MAX:
                        TTS_CACHE.popitem(last=False)
                return cached_wav
        except Exception:
            pass

    req_body = {
        "model": VOXCPM_MODEL,
        "input": prompt_text,
        "response_format": "wav",
    }
    if use_fixed_ref:
        req_body["ref_audio"] = FIXED_REF_AUDIO_B64
    elif use_clone:
        req_body["ref_audio"] = CLONE_REF_AUDIO_B64

    payload = json.dumps(req_body, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(
        VOXCPM_API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )

    chunks = []
    with urllib.request.urlopen(req, timeout=30) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                evt = json.loads(data_str)
            except Exception:
                continue
            if evt.get("type") == "speech.audio.delta" and evt.get("audio"):
                chunks.append(base64.b64decode(evt["audio"]))
            elif evt.get("type") == "speech.audio.done":
                break

    if not chunks:
        raise RuntimeError("VoxCPM2 未返回音频分片")

    wav_bytes = _fix_streaming_wav_header(b"".join(chunks))
    try:
        with open(disk_path, "wb") as f:
            f.write(wav_bytes)
    except Exception:
        pass
    with TTS_CACHE_LOCK:
        TTS_CACHE[cache_key] = wav_bytes
        if len(TTS_CACHE) > TTS_CACHE_MAX:
            TTS_CACHE.popitem(last=False)
    return wav_bytes


def synthesize_best_wav(text: str, style: str = "") -> bytes:
    """统一用 VoxCPM2 + FIXED_VOICE_STYLE 合成；失败最多重试 2 次，严禁回退成不同音色的 Windows 本地语音。"""
    if not os.environ.get("MAP_API_KEY", "").strip():
        raise RuntimeError("未配置 MAP_API_KEY，无法使用统一音色 VoxCPM2")
    last_exc = None
    for attempt in range(2):
        try:
            return synthesize_voxcpm_wav(text, style=FIXED_VOICE_STYLE)
        except Exception as exc:
            last_exc = exc
            print(f"[SPEAK] VoxCPM2 合成失败（第 {attempt + 1}/2 次）: {exc}", flush=True)
            if attempt == 0:
                time.sleep(0.8)
    raise RuntimeError(f"为保证音色统一，VoxCPM2 失败不回退本地语音（本次跳过播报）: {last_exc}")


def scale_wav_volume(wav_bytes: bytes, volume: int) -> bytes:
    """按 0~100 百分比对 16-bit PCM WAV 做人耳感知曲线音量缩放。"""
    vol = max(0, min(100, int(volume)))
    if vol >= 100:
        return wav_bytes
    gain = (vol / 100.0) ** 1.5
    with wave.open(io.BytesIO(wav_bytes), "rb") as rf:
        params = rf.getparams()
        frames = rf.readframes(rf.getnframes())
    if params.sampwidth != 2:
        return wav_bytes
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


def fetch_pineacam_volume() -> int:
    """从黑松果板端读取真实系统音量（0~100），实现网页与板子双向同步。"""
    global CURRENT_VOLUME
    try:
        with NO_PROXY_OPENER.open(f"http://{PINEACAM_HOST}:{PINEACAM_SPEAKER_PORT}/volume", timeout=1.2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if "volume" in data:
                CURRENT_VOLUME = max(0, min(100, int(data["volume"])))
    except Exception:
        pass
    return CURRENT_VOLUME


def push_pineacam_volume(vol: int) -> int:
    """将统一音量同步写入黑松果板端系统设置。"""
    global CURRENT_VOLUME
    CURRENT_VOLUME = max(0, min(100, int(vol)))
    try:
        req = urllib.request.Request(
            url=f"http://{PINEACAM_HOST}:{PINEACAM_SPEAKER_PORT}/volume",
            data=json.dumps({"volume": CURRENT_VOLUME}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with NO_PROXY_OPENER.open(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if "volume" in data:
                CURRENT_VOLUME = max(0, min(100, int(data["volume"])))
    except Exception:
        pass
    return CURRENT_VOLUME


def push_wav_to_pineacam(wav_bytes: bytes) -> bool:
    req = urllib.request.Request(
        url=f"http://{PINEACAM_HOST}:{PINEACAM_SPEAKER_PORT}/play",
        data=wav_bytes,
        headers={"Content-Type": "audio/wav"},
        method="POST",
    )
    with NO_PROXY_OPENER.open(req, timeout=5) as resp:
        return resp.status == 200


def _lubancat_json(path: str, payload: dict = None) -> dict:
    """绕过系统代理与鲁班猫2 (192.168.137.45:8080) 通信。"""
    url = f"http://{TARGET_HOST}:{TARGET_HTTP_PORT}{path}"
    if payload is None:
        with NO_PROXY_OPENER.open(url, timeout=4) as resp:
            return json.loads(resp.read().decode("utf-8"))
    req = urllib.request.Request(
        url=url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with NO_PROXY_OPENER.open(req, timeout=6) as resp:
        return json.loads(resp.read().decode("utf-8"))


LAST_SPEAK_TEXT = ""
LAST_SPEAK_TS = 0.0
PC_SPEAKER_LOCK = threading.Lock()


def _play_wav_on_pc(wav_bytes: bytes) -> bool:
    """在 B1 模式下（松果 CAM 喇叭由 O5.5 独占）通过本机 Windows 扬声器播放同一套 VoxCPM2 WAV。"""
    try:
        import winsound
        with PC_SPEAKER_LOCK:
            winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
        return True
    except Exception as exc:
        print(f"[VLM-SPEAK] 本机扬声器播放失败: {exc}", flush=True)
        return False


def _build_3panel_evidence_b64(current_frame: bytes, labels=("1. -6s", "2. -3s", "3. DONE")) -> str:
    """从黑匣子环形缓冲抽取 T-6s、T-3s 前情帧与当前关键帧，横拼为 3 格时间轴证据链 JPEG（Base64）。"""
    if not current_frame:
        return ""
    try:
        prev_frames = BLACKBOX.get_frames_before(time.time(), offsets_sec=(6.0, 3.0))
        frames = [f for f in prev_frames if f] + [current_frame]
        if len(frames) < 2:
            return base64.b64encode(current_frame).decode("ascii")
        from PIL import Image as _PILImage, ImageDraw as _ImageDraw
        cell_w, cell_h, gap = 320, 240, 4
        n = len(frames)
        canvas = _PILImage.new("RGB", (cell_w * n + gap * (n - 1), cell_h), (15, 23, 42))
        draw = _ImageDraw.Draw(canvas)
        for idx, jb in enumerate(frames):
            with _PILImage.open(io.BytesIO(jb)) as im:
                im = im.convert("RGB").resize((cell_w, cell_h), _PILImage.BILINEAR)
            x0 = idx * (cell_w + gap)
            canvas.paste(im, (x0, 0))
            tag = labels[idx] if idx < len(labels) else f"STEP {idx + 1}"
            draw.rectangle([x0 + 6, 6, x0 + 96, 26], fill=(15, 23, 42))
            draw.text((x0 + 12, 10), tag, fill=(56, 189, 248))
        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=78, optimize=False)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return base64.b64encode(current_frame).decode("ascii")


def _send_feishu_card_sync(
    title: str,
    detail: str,
    level: str = "green",
    item: str = "",
    plan_name: str = "",
    log_id: int = None,
    max_retries: int = 3,
    retry_base_sec: float = 0.8,
) -> dict:
    """通过有外网的 PC 中继桥发送飞书交互式彩色卡片（支持可选加签 Secret、自动重试与真实回写 feishu_sent）。"""
    url = FEISHU_WEBHOOK_URL.strip()
    if not url:
        return {"ok": False, "sent": False, "reason": "未配置 FEISHU_WEBHOOK_URL"}
    tpl_map = {"green": "green", "blue": "blue", "orange": "orange", "red": "red"}
    template = tpl_map.get(level, "green")
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    # 尝试附带今日最新进度
    progress_line = ""
    try:
        st = _lubancat_json("/api/status")
        dose = st.get("dose") or {}
        progress_line = (
            f"\n**今日进度**：吃药 `{dose.get('med_done', 0)}/{dose.get('med_target', 3)}` 次 ｜ "
            f"喝水 `{dose.get('water_done', 0)}/{dose.get('water_target', 8)}` 杯 ｜ "
            f"已拦阻异常 `{dose.get('total_blocked', 0)}` 次"
        )
    except Exception:
        pass

    md = (
        f"**计划项**：{plan_name or 'PineDose 督导记录'}\n"
        f"**视觉识别物品**：{item or '-'}\n"
        f"**核验详情**：{detail}"
        f"{progress_line}\n"
        f"**记录时间**：{now_str}"
    )
    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"PineDose · {title}"},
                "template": template,
            },
            "elements": [{"tag": "markdown", "content": md}],
        },
    }
    if FEISHU_WEBHOOK_SECRET:
        import hmac
        ts = str(int(time.time()))
        sign_str = f"{ts}\n{FEISHU_WEBHOOK_SECRET}".encode("utf-8")
        hmac_code = hmac.new(sign_str, b"", digestmod=hashlib.sha256).digest()
        payload["timestamp"] = ts
        payload["sign"] = base64.b64encode(hmac_code).decode("utf-8")

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    attempts = max(1, int(max_retries))
    last_err = ""
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            url=url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                txt = resp.read().decode("utf-8", errors="replace")
                ok = resp.status == 200 and ('"code":0' in txt or '"StatusCode":0' in txt or '"code": 0' in txt)
                if ok:
                    print(f"[FEISHU] 推送卡片「{title}」成功 (第 {attempt}/{attempts} 次)", flush=True)
                    if log_id:
                        try:
                            _lubancat_json("/api/dose/mark_feishu_sent", {"log_id": int(log_id), "sent": True})
                        except Exception:
                            pass
                    return {"ok": True, "sent": True, "status": resp.status, "attempts": attempt, "response": txt[:200]}
                last_err = f"status={resp.status} body={txt[:120]}"
        except Exception as exc:
            last_err = str(exc)
        if attempt < attempts and retry_base_sec > 0:
            time.sleep(retry_base_sec * (2 ** (attempt - 1)))
    print(f"[FEISHU] 推送最终失败（已重试 {attempts} 次）: {last_err}", flush=True)
    return {"ok": False, "sent": False, "attempts": attempts, "reason": last_err}


FEISHU_DEDUP_LOCK = threading.Lock()
FEISHU_LAST_PUSH_TS = {}
FEISHU_COOLDOWN_MAP = {
    "wrong_bottle": 60.0,   # 防吃错药（端侧 AprilTag + 云端 VLM 合并去重）：60s 内只推 1 次
    "duplicate": 60.0,      # 防重吃拦阻：60s 内只推 1 次
    "missed": 300.0,        # 漏服升级红卡：5 分钟内只推 1 次
    "med_ok": 30.0,         # 吃药打卡成功：30s 内只推 1 次
    "water_ok": 30.0,       # 喝水打卡成功：30s 内只推 1 次
}


def _feishu_dedup_key(title: str, level: str) -> str:
    t = str(title or "")
    if "错药" in t:
        return "wrong_bottle"
    if "重吃" in t:
        return "duplicate"
    if "漏服" in t:
        return "missed"
    if "吃药" in t and level == "green":
        return "med_ok"
    if "喝水" in t and level == "blue":
        return "water_ok"
    return f"{level}:{t[:16]}"


def _push_feishu_async(
    title: str,
    detail: str,
    level: str = "green",
    item: str = "",
    plan_name: str = "",
    log_id: int = None,
    cooldown_sec: float = None,
) -> bool:
    """异步推送飞书彩色卡片（带按事件类别全局冷却去重，杜绝端侧+云端双通道重复刷屏）。"""
    if not FEISHU_WEBHOOK_URL.strip():
        return False
    dkey = _feishu_dedup_key(title, level)
    cd = float(FEISHU_COOLDOWN_MAP.get(dkey, 30.0) if cooldown_sec is None else cooldown_sec)
    now_m = time.monotonic()
    with FEISHU_DEDUP_LOCK:
        last_ts = FEISHU_LAST_PUSH_TS.get(dkey, 0.0)
        if cd > 0 and last_ts > 0 and (now_m - last_ts) < cd:
            print(f"[FEISHU-DEDUP] 同类事件({dkey})处于 {int(cd)}s 冷却期，已跳过重复推送：{title}", flush=True)
            return False
        FEISHU_LAST_PUSH_TS[dkey] = now_m
    threading.Thread(
        target=_send_feishu_card_sync,
        args=(title, detail, level, item, plan_name, log_id),
        daemon=True,
    ).start()
    return True


def _send_feishu_weekly_report_sync(days: int = 7) -> dict:
    """拉取鲁班猫2本地周级依从性统计并发送飞书每周健康简报卡。"""
    try:
        res = _lubancat_json(f"/api/dose/weekly?days={int(days)}")
        w = res.get("weekly") or {}
    except Exception as exc:
        return {"ok": False, "sent": False, "reason": f"拉取周报失败: {exc}"}
    lines = []
    for d in w.get("daily", []):
        bar = "✅" if (d.get("med_target", 0) > 0 and d.get("med_done", 0) >= d.get("med_target", 0)) else "▫️"
        lines.append(
            f"{bar} `{d['label']}` 吃药 `{d['med_done']}/{d['med_target']}` · 喝水 `{d['water_done']}/{d['water_target']}杯`"
        )
    detail = (
        f"统计区间：`{w.get('start_date', '')} ~ {w.get('end_date', '')}`\n"
        f"- **吃药综合完成率**：`{w.get('adherence_rate', 0)}%`（{w.get('total_med_done', 0)}/{w.get('total_med_target', 0)} 次）\n"
        f"- **喝水达标天数**：`{w.get('water_goal_days', 0)}/{w.get('days', 7)}` 天（共 {w.get('total_water_done', 0)} 杯）\n"
        f"- **平均服药偏移**：`{w.get('avg_delay_min', 0)}` 分钟 ｜ **防呆拦阻**：`{w.get('total_blocked', 0)}` 次\n"
        + "\n".join(lines)
        + f"\n> {w.get('trend_text', '')}"
    )
    return _send_feishu_card_sync(
        title="📈 近 7 天健康依从性周报",
        detail=detail,
        level="blue",
        item="本地 SQLite 周级健康记忆",
        plan_name="PineDose 每周健康简报",
    )


def _sync_visual_gate_async(
    stage: str,
    emit: str,
    status: str,
    plan_name: str,
    observed_item: str = "",
    reason: str = "",
    message: str = "",
):
    """异步将后台视觉守门员（MiniCPM-V / AprilTag / FSM）的最新裁决同步给鲁班猫2，供 O5.5 降权工具读取。"""
    payload = {
        "stage": stage,
        "emit": emit,
        "status": status,
        "plan_name": plan_name,
        "observed_item": observed_item,
        "reason": reason,
        "message": message,
    }

    def _post():
        try:
            _lubancat_json("/api/internal/visual_gate", payload)
        except Exception:
            pass

    threading.Thread(target=_post, daemon=True).start()


def _speak_async(text: str) -> bool:
    """所有播报的唯一出口：统一音色 + 4.5s 内同文本去重（防止网页按钮与中继提醒监听双播互顶）。"""
    global LAST_SPEAK_TEXT, LAST_SPEAK_TS
    if not text:
        return False
    now_s = time.monotonic()
    if text == LAST_SPEAK_TEXT and (now_s - LAST_SPEAK_TS) < 4.5:
        return False
    LAST_SPEAK_TEXT = text
    LAST_SPEAK_TS = now_s
    BLACKBOX.record_signal("speak", {"text": text[:80], "channel": "auto"})

    def _run():
        try:
            if CURRENT_VOLUME <= 0:
                return
            wav = synthesize_best_wav(text, style=FIXED_VOICE_STYLE)
            push_wav_to_pineacam(wav)
        except Exception as exc:
            print(f"[VLM-SPEAK] 播报失败: {exc}", flush=True)

    threading.Thread(target=_run, daemon=True).start()
    return True


def call_minicpm_v_verify(frames_bytes: list, plan_name: str, bottle_hint: str, hand_crops: list = None) -> dict:
    """调用 OpenBMB MiniCPM-V-4.7-35B-A3B 对端侧连续多帧 + 手部高清局部特写做时序与药瓶精细核验。"""
    api_key = os.environ.get("MAP_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("未配置 MAP_API_KEY")

    def _valid_crop(jb: bytes) -> bool:
        if not jb or len(jb) < 1200:
            return False
        try:
            from PIL import Image as _PILImage
            with _PILImage.open(io.BytesIO(jb)) as _im:
                return _im.width >= 64 and _im.height >= 64
        except Exception:
            return False

    def _shrink_jpeg(jb: bytes, max_side: int, quality: int) -> bytes:
        """极速瘦身上传图像（砍掉 70% 体积与视觉 Token 编码耗时），显著降低慢速 Wi-Fi 下 VLM 延迟。"""
        try:
            from PIL import Image as _PILImage
            with _PILImage.open(io.BytesIO(jb)) as _im:
                _im = _im.convert("RGB")
                if max(_im.width, _im.height) > max_side:
                    _im.thumbnail((max_side, max_side), _PILImage.BILINEAR)
                buf = io.BytesIO()
                _im.save(buf, format="JPEG", quality=quality, optimize=False)
                return buf.getvalue()
        except Exception:
            return jb

    n = len(frames_bytes)
    small_frames = [_shrink_jpeg(jb, 448, 72) for jb in frames_bytes]
    crops = [_shrink_jpeg(c, 224, 82) for c in (hand_crops or []) if _valid_crop(c)][:1]

    # 对动态 bottle_hint 做医疗词中性化脱敏（不向 VLM 传 plan_name 如“降压药”），彻底避免云端 content_policy_violation HTTP 400
    clean_hint = str(bottle_hint or "")
    for bad_w, safe_w in (
        ("药瓶", "小瓶"), ("药盒", "小盒"), ("药片", "物品"), ("胶囊", "物品"),
        ("降压药", "小瓶"), ("服药", "拿取"), ("吃药", "拿取"), ("吞咽", "饮用"),
    ):
        clean_hint = clean_hint.replace(bad_w, safe_w)
    target_desc = (
        clean_hint.strip()
        if clean_hint.strip()
        else "白盖小瓶，标签呈浅蓝灰底（室内冷光下可显浅灰紫/淡紫蓝）+ 底部深绿横条"
    )

    def _do_request(use_crops: list, minimal_safe: bool = False) -> dict:
        crop_note = "最后附带 1 张手部持物局部特写，请重点看清瓶身标签颜色。" if use_crops else ""
        if minimal_safe:
            prompt = (
                "请分两阶段客观分析画面中手部接触的日常物品与动作，只输出一行合法JSON：\n"
                '{"stage1_object": "target_bottle|other_bottle|cup|occluded_bottle|none", "stage1_conf": 0.9, '
                '"stage2_action": "opening|taking|drinking|holding|idle", "observed_item": "物品简述", "reason": "不超过20字"}\n'
                "Stage1物体：target_bottle=蓝绿标签完整可见的白盖小瓶；other_bottle=标签完整可见且为橙黄/红/粉等其他颜色的小瓶；"
                "cup=水杯/保温杯/马克杯；occluded_bottle=小瓶但标签被手指遮挡未完整露出或看不清颜色（禁止猜颜色）；none=空手或手机。\n"
                "Stage2动作：opening=拧盖/开盖；taking=取物；drinking=杯口贴嘴喝水；holding=仅拿着；idle=无。"
            )
        else:
            prompt = (
                f"你是桌面日常物体与手部动作两阶段视觉分析器。下面有 {n} 张画面，{crop_note}\n"
                "请严格按两阶段推理，只输出一行合法 JSON（无 markdown）：\n"
                '{"stage1_object": "target_bottle|other_bottle|cup|occluded_bottle|none", "stage1_conf": 0.92, '
                '"stage2_action": "opening|taking|drinking|holding|idle", "observed_item": "物品简述", "reason": "不超过22字"}\n'
                "【Stage 1 先判物体类别（互斥）】：\n"
                f"- target_bottle：{target_desc}（必须标签颜色清晰露出且确实符合特征才可选）；\n"
                "- other_bottle：标签颜色完整可见且明确属于其他颜色的小瓶/盒子（如橙黄/粉红/红/棕等非冷色调）；\n"
                "- cup：任意材质与颜色的水杯、保温杯、玻璃杯、马克杯（注意：仰头喝水时杯底正对镜头会呈现白色/金属圆形底面，也属于 cup）；\n"
                "- occluded_bottle：确认为小瓶，但标签被手指/手掌遮挡未完整露出、或背对镜头看不清颜色；只要标签颜色没看全就必须选它，严禁猜测颜色；\n"
                "- none：空手、摸脸、托腮、手机、平板、笔等无关物品。\n"
                "【Stage 2 再基于 Stage 1 判交互动作（只要任意一帧满足即可）】：\n"
                "- opening：正在拧开小瓶盖或瓶盖已打开；\n"
                "- taking：正从小瓶取片或送入口中（画面无水杯喝水）；\n"
                "- drinking：水杯/保温杯杯口贴近嘴唇、用吸管喝水、或倾斜杯身遮挡嘴部仰头喝水（若同时清晰握有 target_bottle 选 target_bottle+drinking，否则选 cup+drinking）；\n"
                "- holding：仅单手握闭盖小瓶或仅端着水杯在胸口未喝水；\n"
                "- idle：无上述交互。"
            )
        content = [{"type": "text", "text": prompt}]
        for jb in small_frames:
            b64_img = base64.b64encode(jb).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}})
        if use_crops:
            content.append({"type": "text", "text": "【手部持物局部特写】："})
            b64_c = base64.b64encode(use_crops[0]).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_c}"}})

        payload = json.dumps({
            "model": VLM_MODEL,
            "temperature": 0.1,
            "max_tokens": 110,
            "messages": [{"role": "user", "content": content}],
        }, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(
            VLM_API_URL,
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=35) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        raw = _do_request(crops, minimal_safe=False)
    except urllib.error.HTTPError as he:
        err_body = ""
        try:
            err_body = he.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        print(f"[VLM] HTTP {he.code} ({err_body})，切换精简中性文案重试", flush=True)
        if he.code == 400:
            raw = _do_request([], minimal_safe=True)
        else:
            raise
    text = raw["choices"][0]["message"]["content"].strip()
    # 兼容模型偶尔包裹 ```json ... ``` 的情况
    s = text.find("{")
    e = text.rfind("}")
    if s != -1 and e != -1 and e > s:
        return json.loads(text[s:e + 1])
    return {"action": "ignore", "observed_item": "", "reason": text[:40]}


def _fetch_active_plan_and_dup():
    """读取鲁班猫2当前应服计划、提醒类别与防重吃冷却状态。"""
    plan_name = "日常降压药"
    bottle_hint = "蓝绿标签白盖药瓶（底部深绿横条），勿拿橙黄标签"
    plan_dup_blocked = False
    active_rem_cat = ""
    try:
        st = _lubancat_json("/api/status")
        rem = st.get("reminder") or {}
        if rem.get("state") in ("searching", "waiting_intake"):
            active_rem_cat = str(rem.get("category") or "")
        plans = [p for p in (st.get("dose") or {}).get("plans", []) if p.get("category") != "water"]
        logs = (st.get("dose") or {}).get("logs") or []
        selected_plan = None
        if rem.get("state") in ("searching", "waiting_intake") and rem.get("plan_name"):
            plan_name = rem["plan_name"]
            bottle_hint = rem.get("bottle_hint") or bottle_hint
            selected_plan = next((p for p in plans if p["name"] == plan_name), None)
        else:
            selected_plan = next((p for p in plans if not p.get("completed")), None) or (plans[0] if plans else None)
            if selected_plan:
                plan_name = selected_plan["name"]
                bottle_hint = selected_plan.get("bottle_hint") or bottle_hint
        if selected_plan and selected_plan.get("today_done", 0) > 0:
            dup_min = int(selected_plan.get("dup_guard_minutes") or 180)
            last_ok = next((lg for lg in logs if lg.get("plan_name") == plan_name and lg.get("status") == "verified"), None)
            if last_ok and last_ok.get("created_at"):
                try:
                    from datetime import datetime as _dt
                    t_last = _dt.strptime(last_ok["created_at"][:19], "%Y-%m-%d %H:%M:%S")
                    if abs((_dt.now() - t_last).total_seconds()) < dup_min * 60:
                        plan_dup_blocked = True
                except Exception:
                    pass
    except Exception as exc:
        print(f"[VLM] 读取鲁班猫2状态失败，使用默认计划: {exc}", flush=True)
    return plan_name, bottle_hint, plan_dup_blocked, active_rem_cat


VLM_PENDING_LOCK = threading.Lock()
VLM_PENDING_JOB = None


def enqueue_vlm_verify(frames_list: list, hand_crops: list = None):
    """单槽最新帧优先调度：若上一组核验正在执行，则将最新帧存入待处理槽，结束后立即无缝接力，彻底杜绝关键帧静默丢弃。"""
    global VLM_PENDING_JOB
    with VLM_PENDING_LOCK:
        VLM_PENDING_JOB = (frames_list, hand_crops or [])

    def _drain():
        global VLM_PENDING_JOB
        if not VLM_VERIFY_LOCK.acquire(blocking=False):
            return
        try:
            while True:
                with VLM_PENDING_LOCK:
                    job = VLM_PENDING_JOB
                    VLM_PENDING_JOB = None
                if job is None:
                    break
                flist, clist = job
                try:
                    handle_vlm_verify_pipeline(flist, hand_crops=clist, _already_locked=True)
                except Exception as exc:
                    print(f"[VLM] 视觉核验异常: {exc}", flush=True)
        finally:
            VLM_VERIFY_LOCK.release()

    threading.Thread(target=_drain, daemon=True).start()


def handle_vlm_verify_pipeline(frames_bytes, hand_crops=None, _already_locked: bool = False) -> dict:
    """端云双速闭环（单槽最新帧防丢帧 + 两阶段 Object-First VLM + TemporalActionFSM 投票状态机）。"""
    if isinstance(frames_bytes, (bytes, bytearray)):
        frames_list = [bytes(frames_bytes)]
    else:
        frames_list = [bytes(x) for x in frames_bytes if x]
    crops_list = [bytes(x) for x in (hand_crops or []) if x]
    if not frames_list:
        return {"ok": False, "error": "empty frames"}

    if not _already_locked:
        if not VLM_VERIFY_LOCK.acquire(blocking=False):
            return {"ok": True, "skipped": True, "reason": "上一组动作正在云端核验中"}
    try:
        global VLM_CONSEC_IGNORE, VLM_CONSEC_ERRORS, VLM_LAST_CALL_TS, VLM_RATE_LIMIT_UNTIL
        eval_frames = frames_list[:2]
        t_vlm0 = time.monotonic()
        if t_vlm0 < VLM_RATE_LIMIT_UNTIL:
            return {"ok": True, "skipped": True, "reason": "云端429限流退避中"}
        if VLM_CONSEC_IGNORE >= 3 and (t_vlm0 - VLM_LAST_CALL_TS) < VLM_IDLE_BACKOFF_SEC:
            return {"ok": True, "skipped": True, "reason": "连续空闲(ignore)自动降频节流"}
        VLM_LAST_CALL_TS = t_vlm0
        plan_name, bottle_hint, plan_dup_blocked, active_rem_cat = _fetch_active_plan_and_dup()

        try:
            verdict = call_minicpm_v_verify(eval_frames, plan_name, bottle_hint, hand_crops=crops_list)
            VLM_CONSEC_ERRORS = 0
        except urllib.error.HTTPError as he:
            VLM_CONSEC_ERRORS += 1
            if he.code == 429:
                VLM_RATE_LIMIT_UNTIL = time.monotonic() + 12.0
                print("[VLM] 命中 HTTP 429，自动进入 12s 退避冷却（端侧 AprilTag 离线保底待命）", flush=True)
                return {"ok": False, "skipped": True, "reason": "HTTP 429 rate_limit_backoff"}
            raise
        except Exception:
            VLM_CONSEC_ERRORS += 1
            raise
        vlm_ms = int((time.monotonic() - t_vlm0) * 1000)
        observed = str(verdict.get("observed_item", "")).strip()
        reason = str(verdict.get("reason", "")).strip()
        s1_obj = str(verdict.get("stage1_object", "")).strip()
        s2_act = str(verdict.get("stage2_action", "")).strip()
        # 证据墙存当前关键全景帧
        key_frame = frames_list[len(frames_list) // 2]
        img_b64 = base64.b64encode(key_frame).decode("ascii")

        now_m = time.monotonic()
        fsm_out = ACTION_FSM.step(verdict, plan_name=plan_name, plan_dup_blocked=plan_dup_blocked, now_m=now_m)
        emit = fsm_out.get("emit", "none")
        cand = fsm_out.get("candidate", "ignore")
        votes = fsm_out.get("votes", 0)
        if cand == "ignore" and emit == "none":
            VLM_CONSEC_IGNORE += 1
        else:
            VLM_CONSEC_IGNORE = 0
        print(
            f"[VLM-2STAGE {vlm_ms}ms] obj={s1_obj} act={s2_act} -> cand={cand}(v={votes}) emit={emit} item={observed} reason={reason}",
            flush=True,
        )
        if emit != "none":
            _sync_visual_gate_async(
                stage=cand,
                emit=emit,
                status="verified" if emit in ("complete_med", "complete_water") else emit,
                plan_name=fsm_out.get("plan_name") or plan_name,
                observed_item=observed,
                reason=reason,
            )
        BLACKBOX.record_signal("vlm", {
            "frames": len(eval_frames),
            "crops": len(crops_list),
            "stage1_object": s1_obj,
            "stage2_action": s2_act,
            "action": cand,
            "emit": emit,
            "votes": votes,
            "item": observed,
            "reason": reason,
            "plan": plan_name,
        })

        global LAST_SHAKE_TS, LAST_EMOTION_TS, LAST_UNCLEAR_TS, LAST_NBV_TS, NBV_STEP_COUNTER

        def _can_trigger_gimbal() -> bool:
            global LAST_EMOTION_TS
            if (now_m - LAST_EMOTION_TS) >= EMOTION_COOLDOWN_SEC:
                LAST_EMOTION_TS = now_m
                return True
            return False

        if emit in ("unclear", "unclear_soft"):
            # Active Next-Best-View：瓶身遮挡/看不清时，云台先自动小步侧转换视角看清，同时播报短提示
            nbv_triggered = False
            if (now_m - LAST_NBV_TS) >= 8.0:
                LAST_NBV_TS = now_m
                try:
                    nbv_res = _lubancat_json("/api/gimbal/nbv_peek", {"step_idx": NBV_STEP_COUNTER})
                    NBV_STEP_COUNTER += 1
                    nbv_triggered = bool(nbv_res.get("ok"))
                    print(f"[NBV-PEEK] 遮挡自动换角 step={NBV_STEP_COUNTER} -> {nbv_res.get('to')}", flush=True)
                except Exception as exc:
                    print(f"[NBV-PEEK] 换角失败: {exc}", flush=True)
            if (now_m - LAST_UNCLEAR_TS) >= 12.0:
                LAST_UNCLEAR_TS = now_m
                _speak_async("没看清，我换个角度看看。" if nbv_triggered else "没看清，转一下瓶身。")
            return {"ok": True, "action": emit, "nbv_triggered": nbv_triggered, "verdict": verdict, "fsm": fsm_out}

        if emit == "open_med_armed":
            return {"ok": True, "action": "open_med", "stage": "waiting_water", "verdict": verdict, "fsm": fsm_out}

        if emit == "corrected_bottle":
            # 拿错药后换回正确药瓶：语音提示“请喝水送服”+ 轻点头表扬，送服窗口已在 FSM 内激活，随后喝水直接合龙吃药打卡
            prompt_txt = "换对啦，喝水送服。"
            _speak_async(prompt_txt)
            if _can_trigger_gimbal():
                try:
                    _lubancat_json("/api/gimbal/emotion", {"gesture": "nod"})
                except Exception:
                    pass
            return {"ok": True, "action": "corrected_bottle", "stage": "waiting_water", "verdict": verdict, "fsm": fsm_out}

        if emit == "duplicate_blocked":
            if (now_m - LAST_SHAKE_TS) < SHAKE_COOLDOWN_SEC:
                return {"ok": True, "action": "duplicate_blocked_cooldown_skip", "verdict": verdict}
            LAST_SHAKE_TS = now_m
            res = _lubancat_json("/api/dose/verify", {
                "plan_name": plan_name,
                "observed_bottle": observed or plan_name,
                "bottle_mismatch": False,
                "swallowed": False,
                "vlm_verdict": f"两阶段FSM防重吃拦阻：{reason or '冷却期内重复开瓶'}",
                "image_b64": img_b64,
                "trigger_gimbal": _can_trigger_gimbal(),
            })
            _speak_async(res.get("message") or "刚吃过啦，别重复吃。")
            _push_feishu_async(
                title="⚠️ 防糊涂重吃拦阻",
                detail=f"在防重吃冷却期内检测到重复拿取药瓶，已摇头并语音制止（{reason or '防重吃保护'}）。",
                level="orange",
                item=observed or plan_name,
                plan_name=plan_name,
                log_id=res.get("log_id"),
            )
            return {"ok": True, "action": "duplicate_blocked", "verdict": verdict, "backend": res}

        if emit == "wrong_bottle":
            if (now_m - LAST_SHAKE_TS) < SHAKE_COOLDOWN_SEC:
                return {"ok": True, "action": "wrong_bottle_cooldown_skip", "verdict": verdict}
            LAST_SHAKE_TS = now_m
            res = _lubancat_json("/api/dose/verify", {
                "plan_name": plan_name,
                "observed_bottle": observed or "非目标药瓶",
                "bottle_mismatch": True,
                "swallowed": False,
                "vlm_verdict": f"两阶段FSM防吃错拦阻：{reason or '手持非目标药瓶'}",
                "image_b64": img_b64,
                "trigger_gimbal": _can_trigger_gimbal(),
            })
            _speak_async(res.get("message") or "拿错啦，换蓝绿瓶！")
            _push_feishu_async(
                title="🚨 防吃错药高优拦阻",
                detail=f"检测到手持非目标药瓶，已触发云台摇头并语音提醒换瓶（{reason or '标签特征不匹配'}）。",
                level="red",
                item=observed or "非目标药瓶",
                plan_name=plan_name,
                log_id=res.get("log_id"),
            )
            return {"ok": True, "action": "wrong_bottle", "verdict": verdict, "backend": res}

        if emit == "complete_med":
            med_plan = fsm_out.get("plan_name") or plan_name
            med_bottle = fsm_out.get("bottle") or observed or med_plan
            chain_b64 = _build_3panel_evidence_b64(key_frame, labels=("1. -6s MED", "2. -3s DRINK", "3. VERIFIED"))
            res = _lubancat_json("/api/dose/verify", {
                "plan_name": med_plan,
                "observed_bottle": med_bottle,
                "bottle_mismatch": False,
                "swallowed": True,
                "vlm_verdict": f"两阶段FSM眼见为实吃药（3格证据链：开盖→喝水送服）：{reason or '已亲眼确认完整服药'}",
                "image_b64": chain_b64,
                "trigger_gimbal": _can_trigger_gimbal(),
            })
            if res.get("status") == "duplicate_blocked":
                _lubancat_json("/api/dose/water", {
                    "cups": 1,
                    "observed_bottle": observed or "水杯",
                    "vlm_verdict": f"喝水已正常记录（吃药处于防重吃期）：{reason or '端杯喝水'}",
                    "image_b64": img_b64,
                    "trigger_gimbal": False,
                })
                _speak_async("刚吃过药，喝水记上啦。")
                _push_feishu_async(
                    title="💧 喝水打卡成功（吃药处于防重吃期）",
                    detail="吃药在防重吃冷却期内未重复计入，本次喝水已正常记录。",
                    level="blue",
                    item=observed or "水杯",
                    plan_name="日常主动喝水",
                )
                return {"ok": True, "action": "water_saved_during_dup", "verdict": verdict, "backend": res}
            _speak_async(res.get("message") or "吃药打卡成功！")
            _push_feishu_async(
                title="✅ 眼见为实 · 吃药打卡成功",
                detail=f"已完成「开盖确认药瓶 → 喝水送服」完整动作核验（{reason or '已亲眼确认服药'}）。",
                level="green",
                item=med_bottle,
                plan_name=med_plan,
                log_id=res.get("log_id"),
            )
            return {"ok": True, "action": "med_completed", "verdict": verdict, "backend": res}

        if emit == "water_drinking_armed":
            with PENDING_WATER_LOCK:
                PENDING_WATER_EVIDENCE["observed"] = observed or "水杯"
                PENDING_WATER_EVIDENCE["reason"] = reason or "端杯喝水"
                PENDING_WATER_EVIDENCE["img_b64"] = img_b64
            return {"ok": True, "action": "water_drinking_armed", "stage": "waiting_put_down", "verdict": verdict, "fsm": fsm_out}

        if emit == "complete_water":
            with PENDING_WATER_LOCK:
                ev_obs = PENDING_WATER_EVIDENCE.get("observed") or observed or "水杯"
                ev_reason = PENDING_WATER_EVIDENCE.get("reason") or reason or "端杯喝水"
                ev_img = PENDING_WATER_EVIDENCE.get("img_b64") or img_b64
                PENDING_WATER_EVIDENCE["img_b64"] = ""
            chain_w_b64 = _build_3panel_evidence_b64(key_frame, labels=("1. -6s CUP", "2. -3s DRINK", "3. PUT DOWN")) or ev_img
            res = _lubancat_json("/api/dose/water", {
                "cups": 1,
                "observed_bottle": ev_obs,
                "vlm_verdict": f"两阶段FSM眼见为实确认（3格证据链：喝完并放下杯子）：{ev_reason}",
                "image_b64": chain_w_b64,
                "trigger_gimbal": _can_trigger_gimbal(),
            })
            _speak_async("喝水打卡成功！")
            _push_feishu_async(
                title="💧 眼见为实 · 喝水打卡成功",
                detail=f"已亲眼确认喝水并放下水杯（{ev_reason}）。",
                level="blue",
                item=ev_obs,
                plan_name="日常主动喝水",
                log_id=res.get("log_id"),
            )
            return {"ok": True, "action": "drinking_water", "verdict": verdict, "backend": res}

        return {"ok": True, "action": cand, "emit": emit, "verdict": verdict, "fsm": fsm_out}
    finally:
        if not _already_locked:
            VLM_VERIFY_LOCK.release()


def handle_apriltag_event(tag_id: int, frame_bytes: bytes = b"") -> dict:
    """方案 1 极速通道：松果 CAM 原生 AprilTag (36ms) 零公网秒判。
    - tag_id == 0: 唯一正确药瓶（静默开启 30s 吃药送服窗口；若防重吃期则 0.05s 秒摇头提醒）
    - tag_id >= 1: 错药瓶（0.05s 瞬发预热语音 + 摇头拦阻，彻底不走云端 VLM！）
    """
    global LAST_SHAKE_TS, LAST_EMOTION_TS, VLM_CONSEC_IGNORE, OFFLINE_TAG0_FIRST_TS, OFFLINE_TAG0_COOLDOWN_UNTIL
    VLM_CONSEC_IGNORE = 0
    now_m = time.monotonic()
    plan_name, _, plan_dup_blocked, _ = _fetch_active_plan_and_dup()
    img_b64 = base64.b64encode(frame_bytes).decode("ascii") if frame_bytes else ""

    def _can_gimbal() -> bool:
        global LAST_EMOTION_TS
        if (now_m - LAST_EMOTION_TS) >= EMOTION_COOLDOWN_SEC:
            LAST_EMOTION_TS = now_m
            return True
        return False

    if tag_id not in (0, 1, 2):
        return {"ok": True, "action": "ignored_unknown_tag", "tag_id": tag_id}

    if tag_id in (1, 2):
        ACTION_FSM.mark_wrong_bottle(now_m)
        if (now_m - LAST_SHAKE_TS) < 10.0:
            return {"ok": True, "action": "wrong_cooldown"}
        LAST_SHAKE_TS = now_m
        # 先 0.05 秒瞬发预热语音，再同步触发鲁班猫2 摇头 + 写证据照
        _speak_async("拿错啦，换蓝绿瓶！")
        print(f"[APRILTAG-FAST] TAG_ID={tag_id} -> WRONG_BOTTLE 秒拦！", flush=True)
        BLACKBOX.record_signal("vlm", {
            "engine": "apriltag_36h11",
            "tag_id": tag_id,
            "action": "wrong_bottle",
            "item": f"AprilTag错药瓶(ID={tag_id})",
            "reason": f"端侧36ms硬件码秒判：TAG{tag_id}非目标药瓶",
            "plan": plan_name,
        })
        res = _lubancat_json("/api/dose/verify", {
            "plan_name": plan_name,
            "observed_bottle": f"错药瓶 (AprilTag #{tag_id})",
            "bottle_mismatch": True,
            "swallowed": False,
            "vlm_verdict": f"端侧 AprilTag 0.05s 秒判防吃错：检测到非目标药瓶码 TAG#{tag_id}",
            "image_b64": img_b64,
            "trigger_gimbal": _can_gimbal(),
            "tokens_used": 0,
        })
        _push_feishu_async(
            title="🚨 端侧秒判 · 防吃错药拦阻",
            detail=f"端侧 36ms AprilTag 检测到错药瓶码 TAG#{tag_id}，已瞬间摇头并语音拦阻！",
            level="red",
            item=f"错药瓶 (AprilTag #{tag_id})",
            plan_name=plan_name,
        )
        return {"ok": True, "action": "wrong_bottle", "tag_id": tag_id, "backend": res}

    # tag_id == 0: 唯一正确药瓶
    print(f"[APRILTAG-FAST] TAG_ID=0 -> 正确药瓶确认 (dup={plan_dup_blocked})", flush=True)
    BLACKBOX.record_signal("vlm", {
        "engine": "apriltag_36h11",
        "tag_id": 0,
        "action": "open_med",
        "item": f"{plan_name}(AprilTag #0)",
        "reason": "端侧36ms硬件码确认正确药瓶",
        "plan": plan_name,
    })
    if plan_dup_blocked:
        ACTION_FSM.med_session_until = 0.0
        if (now_m - LAST_SHAKE_TS) < 10.0:
            return {"ok": True, "action": "dup_cooldown"}
        LAST_SHAKE_TS = now_m
        _speak_async("刚吃过啦，别重复吃。")
        res = _lubancat_json("/api/dose/verify", {
            "plan_name": plan_name,
            "observed_bottle": f"{plan_name} (AprilTag #0)",
            "bottle_mismatch": False,
            "swallowed": False,
            "vlm_verdict": "端侧 AprilTag 0.05s 秒判防重吃：冷却期内重复拿取正确药瓶",
            "image_b64": img_b64,
            "trigger_gimbal": _can_gimbal(),
            "tokens_used": 0,
        })
        _push_feishu_async(
            title="⚠️ 端侧秒判 · 防糊涂重吃拦阻",
            detail="端侧 36ms AprilTag 检测到防重吃冷却期内重复拿起正确药瓶，已语音制止。",
            level="orange",
            item=f"{plan_name} (AprilTag #0)",
            plan_name=plan_name,
        )
        return {"ok": True, "action": "duplicate_blocked", "tag_id": 0, "backend": res}

    ACTION_FSM.med_session_until = now_m + 30.0
    ACTION_FSM.med_plan_name = plan_name
    ACTION_FSM.med_observed_bottle = f"{plan_name} (AprilTag #0)"
    _sync_visual_gate_async(
        stage="open_med",
        emit="open_med_armed",
        status="waiting_water",
        plan_name=plan_name,
        observed_item=f"{plan_name} (AprilTag #0)",
        reason="端侧36ms硬件码确认正确药瓶，等待喝水送服",
    )
    if ACTION_FSM.consume_wrong_correction(now_m):
        _speak_async("换对啦，喝水送服。")
        if _can_gimbal():
            try:
                _lubancat_json("/api/gimbal/emotion", {"gesture": "nod"})
            except Exception:
                pass
        return {"ok": True, "action": "corrected_bottle", "tag_id": 0}

    # 断网/429 离线降级保底：当云端 VLM 暂不可用时，连续两次端侧 TAG#0（间隔 3~20s）触发离线兜底打卡并标记待家属确认
    cloud_degraded = (VLM_CONSEC_ERRORS >= 2) or (now_m < VLM_RATE_LIMIT_UNTIL)
    if cloud_degraded and now_m >= OFFLINE_TAG0_COOLDOWN_UNTIL:
        if OFFLINE_TAG0_FIRST_TS <= 0.0 or (now_m - OFFLINE_TAG0_FIRST_TS) > 20.0:
            OFFLINE_TAG0_FIRST_TS = now_m
            _speak_async("离线已确认药瓶，请喝水送服。")
            return {"ok": True, "action": "offline_degraded_armed", "tag_id": 0}
        if (now_m - OFFLINE_TAG0_FIRST_TS) >= 3.0:
            OFFLINE_TAG0_FIRST_TS = 0.0
            OFFLINE_TAG0_COOLDOWN_UNTIL = now_m + 30.0
            res = _lubancat_json("/api/dose/verify", {
                "plan_name": plan_name,
                "observed_bottle": f"{plan_name} (AprilTag #0 · 离线降级)",
                "bottle_mismatch": False,
                "swallowed": True,
                "vlm_verdict": "【离线降级·待家属确认】云端视觉暂不可用，端侧 AprilTag #0 连续确认目标药瓶，已降级保底记录。",
                "image_b64": img_b64,
                "trigger_gimbal": _can_gimbal(),
                "tokens_used": 0,
            })
            _speak_async("吃药打卡成功！")
            _push_feishu_async(
                title="🟠 离线降级打卡 · 待家属确认",
                detail="云端视觉暂不可用（断网或限流），端侧 AprilTag #0 已连续确认目标药瓶并完成降级保底打卡，请家属留意。",
                level="orange",
                item=f"{plan_name} (AprilTag #0)",
                plan_name=plan_name,
                log_id=res.get("log_id"),
            )
            return {"ok": True, "action": "offline_degraded_verified", "tag_id": 0, "backend": res}

    return {"ok": True, "action": "ok_med", "tag_id": 0}


def speak_server():
    class SpeakHandler(BaseHTTPRequestHandler):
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
            global VIDEO_ABORT_GEN
            engine = VOXCPM_MODEL if os.environ.get("MAP_API_KEY", "").strip() else "WindowsTTS"
            path_only = self.path.split("?", 1)[0]
            if path_only == "/api/video/abort":
                VIDEO_ABORT_GEN += 1
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only == "/video":
                # 流式反代松果 CAM MJPEG 视频流（支持 /api/video/abort 主动掐断，防 Chromium 切页卡死）
                stream_url = f"http://{PINEACAM_HOST}:8091/video"
                my_gen = VIDEO_ABORT_GEN
                try:
                    with NO_PROXY_OPENER.open(stream_url, timeout=8) as upstream:
                        ctype = upstream.headers.get("Content-Type") or "multipart/x-mixed-replace; boundary=frame"
                        self.send_response(200)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                        self.send_header("Connection", "close")
                        self._cors()
                        self.end_headers()
                        while my_gen == VIDEO_ABORT_GEN:
                            chunk = upstream.read(2048)
                            if not chunk or my_gen != VIDEO_ABORT_GEN:
                                break
                            try:
                                self.wfile.write(chunk)
                                self.wfile.flush()
                            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                                break
                except Exception:
                    try:
                        self.send_error(502, "Pineacam stream unavailable")
                    except Exception:
                        pass
                return
            if path_only == "/api/tune":
                try:
                    with NO_PROXY_OPENER.open(f"http://{PINEACAM_HOST}:8091/api/tune", timeout=4) as up:
                        body = up.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self._cors()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as exc:
                    body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8")
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self._cors()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                return
            if path_only == "/api/blackbox/status":
                body = json.dumps(BLACKBOX.get_status(), ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only in ("/health", "/api/volume"):
                vol = fetch_pineacam_volume()
                body = json.dumps({
                    "ok": True,
                    "volume": vol,
                    "pineacam_host": PINEACAM_HOST,
                    "tts_engine": engine,
                    "voice_style": CURRENT_VOICE_STYLE,
                    "clone_name": CLONE_REF_NAME,
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self):
            global CURRENT_VOLUME, CURRENT_VOICE_STYLE, CLONE_REF_AUDIO_B64, CLONE_REF_NAME, VIDEO_ABORT_GEN
            path_only = self.path.split("?", 1)[0]
            if path_only == "/api/video/abort":
                VIDEO_ABORT_GEN += 1
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only == "/api/tune":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 8192)) if length > 0 else b"{}"
                try:
                    req = urllib.request.Request(
                        url=f"http://{PINEACAM_HOST}:8091/api/tune",
                        data=raw,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with NO_PROXY_OPENER.open(req, timeout=4) as up:
                        body = up.read()
                    self.send_response(200)
                except Exception as exc:
                    body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8")
                    self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only == "/api/feishu/test":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 8192)) if length > 0 else b"{}"
                global FEISHU_WEBHOOK_URL, FEISHU_WEBHOOK_SECRET
                is_local = self.client_address[0] in ("127.0.0.1", "::1")
                try:
                    data = json.loads(raw.decode("utf-8"))
                    if data.get("webhook_url"):
                        if not is_local:
                            body = json.dumps({"ok": False, "error": "仅允许本机 127.0.0.1 修改飞书 Webhook 配置"}, ensure_ascii=False).encode("utf-8")
                            self.send_response(403)
                            self.send_header("Content-Type", "application/json")
                            self._cors()
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        FEISHU_WEBHOOK_URL = str(data["webhook_url"]).strip()
                        FEISHU_WEBHOOK_SECRET = str(data.get("secret", "") or "").strip()
                        with open(FEISHU_CFG_PATH, "w", encoding="utf-8") as ff:
                            json.dump({"webhook_url": FEISHU_WEBHOOK_URL, "secret": FEISHU_WEBHOOK_SECRET}, ff, ensure_ascii=False, indent=2)
                except Exception:
                    pass
                res = _send_feishu_card_sync(
                    title="🔔 飞书家属群推送测试成功",
                    detail="PineDose 端云全量消息链路已打通！后续吃药打卡、喝水打卡、拿错药与防重吃拦阻都将自动推送到本群。",
                    level="green",
                    item="PineDose 双轴督导机器人",
                    plan_name="系统联调测试",
                )
                body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only == "/api/feishu/weekly_report":
                res = _send_feishu_weekly_report_sync(days=7)
                body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only == "/api/blackbox/dump":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 4096)) if length > 0 else b"{}"
                reason = ""
                try:
                    reason = str(json.loads(raw.decode("utf-8")).get("reason", "")).strip()
                except Exception:
                    pass
                res = BLACKBOX.dump(reason=reason)
                print(f"[BLACKBOX] 已导出近2分钟回放: {res['dump_dir']} ({res['frame_count']}帧, {res['signal_count']}条信号)", flush=True)
                body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/clone_voice":
                if not ALLOW_CLONE_VOICE:
                    CLONE_REF_AUDIO_B64 = ""
                    CLONE_REF_NAME = ""
                    with TTS_CACHE_LOCK:
                        TTS_CACHE.clear()
                    body = json.dumps({"ok": True, "clone_name": "", "voice_style": FIXED_VOICE_STYLE, "message": "音色已统一锁定为默认女声，声音克隆已关闭"}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self._cors()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 10 * 1024 * 1024)) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                    ref_audio = str(data.get("ref_audio", "") or "").strip()
                    name = str(data.get("name", "") or "").strip()[:40]
                    CLONE_REF_AUDIO_B64 = ref_audio
                    CLONE_REF_NAME = name if ref_audio else ""
                    with TTS_CACHE_LOCK:
                        TTS_CACHE.clear()
                    if ref_audio:
                        with open(CLONE_REF_PATH, "w", encoding="utf-8") as f:
                            json.dump({"name": CLONE_REF_NAME, "ref_audio": CLONE_REF_AUDIO_B64}, f, ensure_ascii=False)
                    elif os.path.exists(CLONE_REF_PATH):
                        os.remove(CLONE_REF_PATH)
                    body = json.dumps({"ok": True, "clone_name": CLONE_REF_NAME}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self._cors()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                except Exception as exc:
                    body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self._cors()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            if self.path == "/api/volume":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 4096)) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                    if "volume" in data and data["volume"] is not None:
                        push_pineacam_volume(int(data["volume"]))
                    # 音色统一锁定：忽略外部 style，CURRENT_VOICE_STYLE 恒为 FIXED_VOICE_STYLE
                except Exception:
                    pass
                body = json.dumps({
                    "ok": True,
                    "volume": CURRENT_VOLUME,
                    "voice_style": FIXED_VOICE_STYLE,
                    "clone_name": CLONE_REF_NAME,
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/apriltag_event":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 2 * 1024 * 1024)) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                    tag_id = int(data.get("tag_id", -1))
                    fb = base64.b64decode(data["frame_b64"]) if data.get("frame_b64") else b""
                    res = handle_apriltag_event(tag_id, fb) if tag_id >= 0 else {"ok": False, "error": "bad tag_id"}
                except Exception as exc:
                    res = {"ok": False, "error": str(exc)}
                body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/vlm_verify":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw_body = self.rfile.read(min(length, 8 * 1024 * 1024)) if length > 0 else b""
                if not raw_body:
                    self.send_error(400)
                    return
                ctype = (self.headers.get("Content-Type") or "").lower()
                crops_list = []
                if "application/json" in ctype:
                    try:
                        parsed_j = json.loads(raw_body.decode("utf-8"))
                        frames_list = [base64.b64decode(x) for x in (parsed_j.get("frames") or []) if x]
                        crops_list = [base64.b64decode(x) for x in (parsed_j.get("hand_crops") or []) if x]
                    except Exception:
                        frames_list = []
                        crops_list = []
                else:
                    frames_list = [raw_body]
                if not frames_list:
                    self.send_error(400)
                    return

                enqueue_vlm_verify(frames_list, hand_crops=crops_list)
                body = json.dumps({"ok": True, "status": "queued", "frames": len(frames_list), "crops": len(crops_list)}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/speak":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 32768)) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                    text = str(data.get("text", "")).strip()
                    if "volume" in data and data["volume"] is not None:
                        push_pineacam_volume(int(data["volume"]))
                    # 音色统一锁定：忽略请求中的 style，走全局唯一 _speak_async 出口（带同文本去重）
                except Exception:
                    text = ""
                if not text:
                    self.send_error(400)
                    return

                dispatched = _speak_async(text)
                BLACKBOX.record_signal("speak", {"text": text[:80], "vol": CURRENT_VOLUME})
                body = json.dumps({
                    "ok": True,
                    "target": "pineacam",
                    "tts_engine": VOXCPM_MODEL,
                    "volume": CURRENT_VOLUME,
                    "dedup": not dispatched,
                    "voice_style": FIXED_VOICE_STYLE,
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

    srv = ThreadingHTTPServer(("0.0.0.0", LISTEN_SPEAK_PORT), SpeakHandler)
    srv.daemon_threads = True
    print(f"[BRIDGE] SPEAK & VLM http://0.0.0.0:{LISTEN_SPEAK_PORT} (/api/speak, /api/vlm_verify) -> Pineacam :{PINEACAM_SPEAKER_PORT}", flush=True)
    srv.serve_forever()


def reminder_voice_watcher():
    """后台监听鲁班猫2 吃药提醒 voice_seq、漏服升级 escalate_seq 及面壁隐私清缓存（不依赖打开网页）。"""
    last_seq = -1
    last_msg = ""
    last_esc_seq = -1
    last_privacy_paused = False
    last_weekly_push_key = ""
    while True:
        try:
            # 0) 每周日晚 20:00 自动推送一次飞书周报卡（按 ISO 周号去重）
            now_tm = time.localtime()
            if now_tm.tm_wday == 6 and now_tm.tm_hour == 20 and now_tm.tm_min < 5 and FEISHU_WEBHOOK_URL.strip():
                wk_key = time.strftime("%Y-W%W", now_tm)
                if wk_key != last_weekly_push_key:
                    last_weekly_push_key = wk_key
                    threading.Thread(target=_send_feishu_weekly_report_sync, args=(7,), daemon=True).start()

            st = _lubancat_json("/api/status")
            rem = st.get("reminder") or {}
            g = st.get("gimbal") or {}
            # 1) 面壁隐私凭证：检测到云台进入面壁休息态，立即清空黑匣子环形视频缓冲并暂停采帧
            is_privacy_wall = (
                rem.get("state") == "idle"
                and (not g.get("udp_tracking_enabled", True))
                and (not g.get("pan_enabled", True))
                and (g.get("last_source") == "preset:privacy" or abs(float(g.get("pan", 90.0)) - 155.0) <= 12.0)
            )
            if is_privacy_wall != last_privacy_paused:
                last_privacy_paused = is_privacy_wall
                bb_res = BLACKBOX.set_privacy_pause(is_privacy_wall)
                print(f"[PRIVACY-CACHE] 面壁隐私态={is_privacy_wall} -> 清空缓冲帧={bb_res.get('frames_cleared', 0)}", flush=True)

            # 2) 漏服超时升级红卡监听
            esc_seq = rem.get("escalate_seq")
            if isinstance(esc_seq, int):
                if last_esc_seq == -1:
                    last_esc_seq = esc_seq
                elif esc_seq > last_esc_seq:
                    last_esc_seq = esc_seq
                    p_name = str(rem.get("plan_name") or "日常服药计划")
                    m_reason = str(rem.get("missed_reason") or "提醒超时仍未完成服药/喝水")
                    print(f"[MISSED-ESCALATE] seq={esc_seq} plan={p_name} reason={m_reason}", flush=True)
                    _push_feishu_async(
                        title="🚨 漏服超时升级告警",
                        detail=f"{m_reason}，老人长时间未完成操作，请家属尽快电话关心确认！",
                        level="red",
                        item="超时未响应",
                        plan_name=p_name,
                    )

            seq = rem.get("voice_seq")
            msg = str(rem.get("message") or "").strip()
            if isinstance(seq, int):
                if last_seq == -1:
                    last_seq = seq
                    last_msg = msg
                elif seq > 0 and (seq != last_seq or (msg and msg != last_msg)):
                    last_seq = seq
                    last_msg = msg
                    if msg:
                        print(f"[REMINDER-VOICE] seq={seq} state={rem.get('state')} msg={msg}", flush=True)
                        _speak_async(msg)
                elif seq == 0:
                    last_seq = 0
                    last_msg = ""
            # 定时检查：确认喝水后杯子已放下离开嘴边超时未再举杯，自动完成喝水打卡
            t_out = ACTION_FSM.poll_timeouts()
            if t_out and t_out.get("emit") == "complete_water":
                with PENDING_WATER_LOCK:
                    ev_obs = PENDING_WATER_EVIDENCE.get("observed") or "水杯"
                    ev_reason = PENDING_WATER_EVIDENCE.get("reason") or "端杯喝水"
                    ev_img = PENDING_WATER_EVIDENCE.get("img_b64") or ""
                    PENDING_WATER_EVIDENCE["img_b64"] = ""
                try:
                    _lubancat_json("/api/dose/water", {
                        "cups": 1,
                        "observed_bottle": ev_obs,
                        "vlm_verdict": f"两阶段FSM眼见为实确认（喝完并放下杯子）：{ev_reason}",
                        "image_b64": ev_img,
                        "trigger_gimbal": True,
                    })
                    print(f"[VLM-2STAGE] cup_put_down(timeout) -> emit=complete_water item={ev_obs}", flush=True)
                    _speak_async("喝水打卡成功！")
                    _push_feishu_async(
                        title="💧 眼见为实 · 喝水打卡成功",
                        detail=f"已亲眼确认喝水并放下水杯（{ev_reason}）。",
                        level="blue",
                        item=ev_obs,
                        plan_name="日常主动喝水",
                    )
                except Exception as exc:
                    print(f"[WATER-PUTDOWN] 提交打卡失败: {exc}", flush=True)
        except Exception:
            pass
        __import__("time").sleep(0.6)


def prewarm_core_voices():
    """后台预生成并磁盘缓存高频核心提示语（VoxCPM2），确保现场端侧秒判时 0.05 秒瞬发播报。"""
    if not os.environ.get("MAP_API_KEY", "").strip():
        return
    time.sleep(1.5)
    for txt in PREWARM_VOICE_TEXTS:
        try:
            synthesize_voxcpm_wav(txt, style=FIXED_VOICE_STYLE)
        except Exception:
            pass
    print(f"[VOICE-CACHE] 高频核心提示语已就绪（{len(PREWARM_VOICE_TEXTS)} 条秒播缓存）", flush=True)


def _probe_tcp(ip: str, port: int, src_ip: str = "", timeout: float = 0.45) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        if src_ip:
            s.bind((src_ip, 0))
        return s.connect_ex((ip, port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def _detect_wlan_ip() -> str:
    """自动获取本机当前 WLAN 接口 IPv4（用于换热点后自动发现松果 CAM，绕过 FlClash TUN）。"""
    try:
        cp = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "(Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias WLAN -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress",
            ],
            capture_output=True, text=True, timeout=4,
        )
        ip = (cp.stdout or "").strip()
        if ip and ip.count(".") == 3:
            return ip
    except Exception:
        pass
    return ""


def auto_discover_pineacam():
    """自动检测/发现当前局域网内的松果 CAM（:8091），换热点后无需手动改 IP。"""
    global PINEACAM_HOST
    wlan_ip = _detect_wlan_ip()
    if PINEACAM_HOST and _probe_tcp(PINEACAM_HOST, 8091, src_ip=wlan_ip, timeout=0.7):
        print(f"[DISCOVER] 松果 CAM 已连通: {PINEACAM_HOST}:8091 (本机 WLAN: {wlan_ip or 'auto'})", flush=True)
        return PINEACAM_HOST
    if not wlan_ip:
        return PINEACAM_HOST
    prefix = ".".join(wlan_ip.split(".")[:3])
    # 优先探测 .200（松果 CAM 在手机热点下最常见尾号）
    cand200 = f"{prefix}.200"
    if _probe_tcp(cand200, 8091, src_ip=wlan_ip, timeout=0.8):
        PINEACAM_HOST = cand200
        BLACKBOX.video_url = f"http://{PINEACAM_HOST}:8091/video"
        print(f"[DISCOVER] 自动发现松果 CAM 新 IP: {PINEACAM_HOST}:8091", flush=True)
        return PINEACAM_HOST
    # 全网段并发快扫 :8091
    import concurrent.futures
    found = []

    def _chk(i: int):
        ip = f"{prefix}.{i}"
        if ip != wlan_ip and _probe_tcp(ip, 8091, src_ip=wlan_ip, timeout=0.45):
            found.append(ip)

    with concurrent.futures.ThreadPoolExecutor(max_workers=48) as ex:
        ex.map(_chk, range(1, 255))
    if found:
        PINEACAM_HOST = found[0]
        BLACKBOX.video_url = f"http://{PINEACAM_HOST}:8091/video"
        print(f"[DISCOVER] 自动扫描发现松果 CAM 新 IP: {PINEACAM_HOST}:8091", flush=True)
    return PINEACAM_HOST


def sync_rk3568_time_once():
    """启动时自动将本机精准时间同步给无外网/无 RTC 电池的鲁班猫2，确保打卡日期准确。"""
    try:
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        res = _lubancat_json("/api/system/sync_time", {"time_str": now_str, "epoch": time.time()})
        print(f"[TIME-SYNC] 鲁班猫2 校时: {res.get('before')} -> {res.get('after')} (synced={res.get('synced')})", flush=True)
    except Exception as exc:
        print(f"[TIME-SYNC] 鲁班猫2 校时跳过: {exc}", flush=True)


def main():
    bind_host = sys.argv[1] if len(sys.argv) > 1 else "0.0.0.0"
    auto_discover_pineacam()
    sync_rk3568_time_once()
    BLACKBOX.start()
    print("[BRIDGE] BLACKBOX 近 120s 环形视频+信号记录仪已启动 (/api/blackbox/status, /api/blackbox/dump)", flush=True)
    t_rem = threading.Thread(target=reminder_voice_watcher, daemon=True)
    t_rem.start()
    print("[BRIDGE] REMINDER 后台到点语音播报监听已启动（脱离浏览器全自动播报）", flush=True)
    t_pre = threading.Thread(target=prewarm_core_voices, daemon=True)
    t_pre.start()
    t_tcp = threading.Thread(target=tcp_forwarder, args=(bind_host,), daemon=True)
    t_udp = threading.Thread(target=udp_forwarder, args=(bind_host,), daemon=True)
    t_spk = threading.Thread(target=speak_server, daemon=True)
    t_tcp.start()
    t_udp.start()
    t_spk.start()
    try:
        t_tcp.join()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
