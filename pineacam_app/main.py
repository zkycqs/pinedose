# -*- coding: utf-8 -*-
"""
PineDose 松果 CAM 端侧 0-Token NPU 人脸/骨骼追踪应用（MaixPy 4.12.6）。

遵循松果 CAM 官方开发约定：
1. 运行期间写 PID 到 /maixapp/modelbest/run/busy，退出时清理，防止演示中途触发 OTA；
2. 退出时显式 cam.close()，防止再次初始化触发 AX_POOL 错误；
3. 复用硬件无关的 tracker_core.py（DualAxisPidTracker + UdpGimbalClient），
   支持正脸/侧脸/低头全角度锁定，并通过 UDP (:8081) 低延迟驱动 RK3568 双轴云台。
"""

import base64
import json
import os
import signal
import subprocess
import sys
import threading
import time as pytime
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from maix import app, camera, display, image, nn, touchscreen

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from tracker_core import DetectionObservation, DualAxisPidTracker, UdpGimbalClient
from face_ui import RobotFaceRenderer

BUSY_LOCK_PATH = "/maixapp/modelbest/run/busy"
# 默认使用 640x480 硬件 NPU YOLO11n-Pose（正脸/侧脸/低头/背身全角度追踪）
POSE_MODEL_PATH = "/root/models/yolo11n_pose.mud"
FACE_MODEL_PATH = "/root/models/yolo11s_face.mud"

# 可通过环境变量指定 RK3568 云台主机 IP（默认经纯 Wi-Fi 中继直通鲁班猫2）
GIMBAL_HOST = os.environ.get("PINEDOSE_GIMBAL_HOST", "10.61.150.110")
GIMBAL_UDP_PORT = int(os.environ.get("PINEDOSE_UDP_PORT", "8081"))
VLM_BRIDGE_URL = os.environ.get("PINEDOSE_VLM_URL", f"http://{GIMBAL_HOST}:18081/api/vlm_verify")
APRILTAG_EVENT_URL = VLM_BRIDGE_URL.replace("/api/vlm_verify", "/api/apriltag_event")
STATUS_BRIDGE_URL = os.environ.get("PINEDOSE_STATUS_URL", f"http://{GIMBAL_HOST}:18080/api/status")
MJPEG_PORT = int(os.environ.get("PINEDOSE_MJPEG_PORT", "8091"))
MODE_SWITCH_SH = os.path.join(APP_DIR, "mode_switch.sh")


class MjpegStreamServer:
    """轻量 MJPEG 视频流 + 实时在线 PID 调参服务。"""

    def __init__(self, port: int, on_get_tune=None, on_set_tune=None, on_mode_action=None):
        self.port = int(port)
        self._cond = threading.Condition()
        self._latest = b""
        self._httpd = None
        self._thread = None
        self._on_get_tune = on_get_tune
        self._on_set_tune = on_set_tune
        self._on_mode_action = on_mode_action

    def update(self, jpeg_bytes: bytes):
        if not jpeg_bytes:
            return
        with self._cond:
            self._latest = jpeg_bytes
            self._cond.notify_all()

    def start(self):
        ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_json(self, code: int, payload: dict):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self):
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()

            def do_GET(self):
                if self.path.startswith("/video"):
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    try:
                        while True:
                            with ref._cond:
                                ref._cond.wait(timeout=0.5)
                                jpg = ref._latest
                            if not jpg:
                                continue
                            hdr = (
                                b"--frame\r\n"
                                b"Content-Type: image/jpeg\r\n"
                                b"Content-Length: " + str(len(jpg)).encode("ascii") + b"\r\n\r\n"
                            )
                            self.wfile.write(hdr + jpg + b"\r\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                if self.path == "/health":
                    self._send_json(200, {"ok": True})
                    return
                if self.path == "/api/tune" and ref._on_get_tune:
                    self._send_json(200, {"ok": True, "tune": ref._on_get_tune()})
                    return
                if self.path == "/api/mode/status" and ref._on_mode_action:
                    self._send_json(200, ref._on_mode_action("status", {}))
                    return
                self.send_error(404)

            def do_POST(self):
                if self.path == "/api/tune" and ref._on_set_tune:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                    raw = self.rfile.read(min(length, 65536)) if length > 0 else b"{}"
                    try:
                        data = json.loads(raw.decode("utf-8"))
                    except Exception:
                        data = {}
                    updated = ref._on_set_tune(data if isinstance(data, dict) else {})
                    self._send_json(200, {"ok": True, "tune": updated})
                    return
                if self.path in ("/api/mode/exit", "/api/mode/resume") and ref._on_mode_action:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                    raw = self.rfile.read(min(length, 16384)) if length > 0 else b"{}"
                    try:
                        data = json.loads(raw.decode("utf-8"))
                    except Exception:
                        data = {}
                    if self.path == "/api/mode/exit":
                        act = "disable" if bool((data or {}).get("disable_autostart", True)) else "once"
                    else:
                        act = "enable"
                    res = ref._on_mode_action(act, data if isinstance(data, dict) else {})
                    self._send_json(200, res)
                    return
                self.send_error(404)

        self._httpd = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


def acquire_busy_lock():
    try:
        os.makedirs(os.path.dirname(BUSY_LOCK_PATH), exist_ok=True)
        with open(BUSY_LOCK_PATH, "w", encoding="ascii") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass


def release_busy_lock():
    try:
        if os.path.exists(BUSY_LOCK_PATH):
            os.remove(BUSY_LOCK_PATH)
    except Exception:
        pass


def is_in_rect(x: int, y: int, rect) -> bool:
    return rect[0] <= x <= rect[0] + rect[2] and rect[1] <= y <= rect[1] + rect[3]


def is_hand_near_mouth(target, img_w: int, img_h: int) -> bool:
    """端侧 0-Token 抬手动作触发：检测左手腕(9)或右手腕(10)是否抬起进入鼻子/胸口核验区。"""
    if target is None:
        return False
    pts = getattr(target, "points", None) or []
    if len(pts) < 22:
        return False
    nx, ny = pts[0], pts[1]
    if nx <= 0 or ny <= 0:
        nx = target.x + target.w * 0.5
        ny = target.y + target.h * 0.22
    l_sh_x, l_sh_y = pts[10], pts[11]
    r_sh_x, r_sh_y = pts[12], pts[13]
    if l_sh_x > 0 and r_sh_x > 0:
        ref_scale = max(36.0, abs(l_sh_x - r_sh_x))
    else:
        ref_scale = max(36.0, target.w * 0.55)

    for w_idx in (9, 10):
        wx, wy = pts[w_idx * 2], pts[w_idx * 2 + 1]
        if wx <= 0 or wy <= 0:
            continue
        dx = abs(wx - nx)
        dy = wy - ny
        # 放宽核验触发区：覆盖口鼻区 + 胸前/上腹持物展示标签区（手腕低于嘴部也能触发），桌面自然垂手仍不触发
        if dx <= ref_scale * 1.6 and (-ref_scale * 0.55) <= dy <= (ref_scale * 2.3):
            return True
    return False


def crop_hand_roi_jpeg(img, target, img_w: int, img_h: int):
    """根据 YOLO11-Pose 活跃手腕坐标，裁剪手部及持物周围 240x240 高清局部特写（JPEG 质量 95）。"""
    if target is None:
        return None
    pts = getattr(target, "points", None) or []
    if len(pts) < 22:
        return None
    wrists = []
    for w_idx in (9, 10):
        wx, wy = pts[w_idx * 2], pts[w_idx * 2 + 1]
        if wx > 0 and wy > 0:
            wrists.append((wx, wy))
    if not wrists:
        return None
    # 优先选位置最高（y 最小，最靠近胸口/嘴边持物）的手腕；若双手高度接近则取双手中心
    wrists.sort(key=lambda p: p[1])
    if len(wrists) == 2 and abs(wrists[0][1] - wrists[1][1]) < 90 and abs(wrists[0][0] - wrists[1][0]) < 220:
        cx = int((wrists[0][0] + wrists[1][0]) * 0.5)
        cy = int((wrists[0][1] + wrists[1][1]) * 0.5) - 36
    else:
        cx = int(wrists[0][0])
        cy = int(wrists[0][1]) - 36
    box = 280
    rx = max(0, min(img_w - box, cx - box // 2))
    ry = max(0, min(img_h - box, cy - box // 2))
    rw = min(box, img_w - rx)
    rh = min(box, img_h - ry)
    if rw < 64 or rh < 64:
        return None
    try:
        roi = img.crop(rx, ry, rw, rh)
        return roi.to_jpeg(95).to_bytes()
    except Exception:
        return None


def post_vlm_sequence_async(jpeg_list, crop_list, status_box: dict):
    """异步将多帧动作连拍序列 + 手部高清局部特写推送到中继桥的 MiniCPM-V-4.7 时序核验接口。"""
    # 同步置忙，杜绝新线程尚未调度时主循环下一帧再次并发发送
    status_box["busy"] = True
    status_box["label"] = "VLM_CHECK"

    def _worker():
        try:
            payload = json.dumps({
                "frames": [base64.b64encode(b).decode("ascii") for b in jpeg_list],
                "hand_crops": [base64.b64encode(b).decode("ascii") for b in (crop_list or []) if b],
            }).encode("utf-8")
            req = urllib.request.Request(
                VLM_BRIDGE_URL,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=14) as resp:
                status_box["label"] = "VLM_SENT" if resp.status == 200 else "VLM_ERR"
        except Exception:
            status_box["label"] = "VLM_OFF"
        finally:
            status_box["busy"] = False
            status_box["label_until"] = pytime.monotonic() + 3.0

    threading.Thread(target=_worker, daemon=True).start()


def extract_observation_from_pose(objs, img_w: int, img_h: int, now: float, hand_weight: float = 0.30):
    """从 YOLO11-Pose 输出的 17 关键点中融合头部中心与活跃手腕位置（手部自适应构图权重），兼顾脸部与手中持物。"""
    if not objs:
        return DetectionObservation(detected=False, timestamp=now), None

    valid_candidates = []
    for o in objs:
        pts = getattr(o, "points", None) or []
        head_xs, head_ys = [], []
        shoulder_xs, shoulder_ys = [], []
        nose_y = None
        if len(pts) >= 14:
            for idx in (0, 1, 2, 3, 4):
                px, py = pts[idx * 2], pts[idx * 2 + 1]
                if px > 0 and py > 0:
                    head_xs.append(px)
                    head_ys.append(py)
                    if idx == 0:
                        nose_y = py / float(img_h)
            for idx in (5, 6):
                px, py = pts[idx * 2], pts[idx * 2 + 1]
                if px > 0 and py > 0:
                    shoulder_xs.append(px)
                    shoulder_ys.append(py)
        # 严格过滤：必须至少检测到 1 个头部关键点，或同时检测到双肩（防止挂在椅子/床架上的羽绒服假人框把云台拉向天花板）
        if head_xs or len(shoulder_xs) >= 2:
            valid_candidates.append((o, head_xs, head_ys, shoulder_xs, shoulder_ys, nose_y))

    if not valid_candidates:
        return DetectionObservation(detected=False, timestamp=now), None

    # 优先选有头部关键点且面积最大的前景真人
    target, head_xs, head_ys, shoulder_xs, shoulder_ys, nose_y = max(
        valid_candidates,
        key=lambda item: (1 if item[1] else 0, item[0].w * item[0].h),
    )

    if head_xs:
        hx = (sum(head_xs) / len(head_xs)) / float(img_w)
        hy = (sum(head_ys) / len(head_ys)) / float(img_h)
        # 锚点从眉心精确下移至“嘴部”：有鼻子与双肩时取鼻-肩连线 28% 处，否则按脸框比例微下移
        if nose_y is not None and shoulder_ys:
            sh_y_norm = (sum(shoulder_ys) / len(shoulder_ys)) / float(img_h)
            mouth_y = nose_y + max(0.02, min(0.10, (sh_y_norm - nose_y) * 0.28))
        else:
            mouth_y = min(0.95, hy + min(0.08, (target.h / float(img_h)) * 0.06))
        mx, my = hx, mouth_y
    else:
        # 仅见双肩（背身）时，取双肩中点偏上一点点，绝不用满屏外框 25% 盲追天花板
        mx = (sum(shoulder_xs) / len(shoulder_xs)) / float(img_w)
        my = max(0.05, (sum(shoulder_ys) / len(shoulder_ys) - target.h * 0.08) / float(img_h))

    cx, cy = mx, my
    # 动态「平时锁脸、举手主锁手」构图：
    # 检测到手抬起至胸前/嘴边持物区时，排除垂放闲置手、仅锁最高活跃手（或双手中心）并上移 0.06 对准手中瓶/杯，
    # 权重自动拉升至 0.78（主锁手部持物区），让药瓶始终位于画面中央；手放下后自然平滑回落锁脸。
    base_hw = max(0.0, min(0.85, float(hand_weight)))
    pts = getattr(target, "points", None) or []
    if base_hw > 0.0 and len(pts) >= 22:
        active_wrists = []
        for w_idx in (9, 10):
            wx, wy = pts[w_idx * 2], pts[w_idx * 2 + 1]
            if wx > 0 and wy > 0:
                nwx, nwy = wx / float(img_w), wy / float(img_h)
                if abs(nwx - mx) <= 0.60 and -0.35 <= (nwy - my) <= 0.62:
                    active_wrists.append((nwx, nwy))
        if active_wrists:
            # 按高度排序，优先选位置最高（y 最小）的举物手；仅当双手高度接近时取双手中心
            active_wrists.sort(key=lambda p: p[1])
            if len(active_wrists) == 2 and abs(active_wrists[0][1] - active_wrists[1][1]) <= 0.16:
                hand_x = (active_wrists[0][0] + active_wrists[1][0]) * 0.5
                hand_y = (active_wrists[0][1] + active_wrists[1][1]) * 0.5
            else:
                hand_x, hand_y = active_wrists[0]
            # 锚点从手腕微上移 0.06，精准对准掌心握持的药瓶/水杯
            hand_y = max(0.05, hand_y - 0.06)
            # 若手抬到胸前/脸部附近（举瓶/喝水态），主锁手权重拉升至 0.78
            is_raised = (hand_y - my) <= 0.42
            eff_hw = max(base_hw, 0.78) if is_raised else base_hw
            dx_bias = max(-0.42, min(0.42, (hand_x - mx) * eff_hw))
            dy_bias = max(-0.35, min(0.35, (hand_y - my) * eff_hw))
            cx = mx + dx_bias
            cy = my + dy_bias

    shoulder_y = (sum(shoulder_ys) / len(shoulder_ys)) / float(img_h) if shoulder_ys else None
    obs = DetectionObservation(
        detected=True,
        cx=max(0.0, min(1.0, cx)),
        cy=max(0.0, min(1.0, cy)),
        box_w=target.w / float(img_w),
        box_h=target.h / float(img_h),
        nose_y=nose_y,
        shoulder_y=shoulder_y,
        confidence=float(target.score),
        timestamp=now,
    )
    return obs, target


def main():
    def _handle_sigterm(signum, frame):
        app.set_exit_flag(True)

    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)
    acquire_busy_lock()
    cam = None
    udp_client = None
    mjpeg = None
    try:
        disp = None
        ts = None
        try:
            disp = display.Display()
            ts = touchscreen.TouchScreen()
        except Exception as exc:
            print(f"[INFO] 屏幕 VO 被桌面占用，自动切为后台推流模式: {exc}", flush=True)

        use_pose = os.path.exists(POSE_MODEL_PATH)
        model_path = POSE_MODEL_PATH if use_pose else FACE_MODEL_PATH
        detector = nn.YOLO11(model=model_path)

        w = detector.input_width()
        h = detector.input_height()
        cam = camera.Camera(w, h, detector.input_format())

        # 机身小屏灵动大眼睛表情渲染器（方案 A：默认大眼睛，触屏一键切换实景）
        face_renderer = RobotFaceRenderer(w, h) if disp is not None else None
        face_state = {
            "mood": "normal",
            "text": "PINEDOSE GUARDING",
            "ui_mode": "eyes",
            "override_until": 0.0,
        }
        face_lock = threading.Lock()
        status_stop = threading.Event()

        def _poll_robot_status():
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            while not status_stop.is_set() and not app.need_exit():
                try:
                    req = urllib.request.Request(STATUS_BRIDGE_URL, method="GET")
                    with opener.open(req, timeout=1.0) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    rem = data.get("reminder") or {}
                    g = data.get("gimbal") or {}
                    pan_v = float(g.get("pan", 90.0))
                    is_resting = (
                        (not g.get("pan_enabled", True))
                        and (not g.get("udp_tracking_enabled", True))
                        and abs(pan_v - 90.0) > 35.0
                    )
                    r_state = str(rem.get("state") or "idle")
                    r_cat = str(rem.get("category") or "medicine")
                    auto_priv = int(rem.get("auto_privacy_sec") or 0)

                    if r_state == "searching" or g.get("patrolling"):
                        mood, txt = "searching", "SEARCHING FOR YOU..."
                    elif is_resting:
                        mood, txt = "sleep", "PRIVACY SLEEP MODE"
                    elif r_state == "waiting_intake":
                        mood = "normal"
                        txt = "TIME FOR WATER!" if r_cat == "water" else "TIME FOR MEDICINE!"
                    elif auto_priv > 0:
                        mood, txt = "happy", f"GOOD JOB! SLEEP IN {auto_priv}S"
                    else:
                        mood, txt = "normal", "PINEDOSE GUARDING"

                    now_ts = pytime.monotonic()
                    with face_lock:
                        if now_ts >= face_state["override_until"]:
                            face_state["mood"] = mood
                            face_state["text"] = txt
                except Exception:
                    pass
                status_stop.wait(0.7)

        threading.Thread(target=_poll_robot_status, daemon=True).start()

        tracker = DualAxisPidTracker(
            invert_pan=False,
            invert_tilt=False,
            deadband=0.048,
            start_deadband=0.085,
            kp_pan=115.0,
            kd_pan=9.0,
            kp_tilt=95.0,
            kd_tilt=5.5,
            max_step_deg=4.2,
            ema_alpha=0.48,
        )
        udp_client = UdpGimbalClient(host=GIMBAL_HOST, port=GIMBAL_UDP_PORT)
        tune_state = {"speed_dps": 100.0, "hand_weight": 0.28}
        tune_lock = threading.Lock()

        def _get_tune():
            with tune_lock:
                with face_lock:
                    cur_ui_mode = face_state["ui_mode"]
                    cur_mood = face_state["mood"]
                return {
                    "kp_pan": round(tracker.kp_pan, 1),
                    "kp_tilt": round(tracker.kp_tilt, 1),
                    "speed_dps": round(tune_state["speed_dps"], 1),
                    "start_deadband": round(tracker.start_deadband, 3),
                    "deadband": round(tracker.deadband, 3),
                    "ema_alpha": round(tracker.ema_alpha, 2),
                    "invert_pan": bool(tracker.invert_pan),
                    "invert_tilt": bool(tracker.invert_tilt),
                    "hand_weight": round(float(tune_state.get("hand_weight", 0.28)), 2),
                    "ui_mode": cur_ui_mode,
                    "mood": cur_mood,
                    "display_active": disp is not None,
                }

        def _set_tune(data: dict):
            with tune_lock:
                if "ui_mode" in data and str(data["ui_mode"]) in ("eyes", "camera"):
                    with face_lock:
                        face_state["ui_mode"] = str(data["ui_mode"])
                if "mood" in data and str(data["mood"]) in ("normal", "searching", "happy", "alert", "sleep"):
                    with face_lock:
                        face_state["mood"] = str(data["mood"])
                        face_state["override_until"] = pytime.monotonic() + float(data.get("mood_sec", 4.0))
                if "hand_weight" in data:
                    tune_state["hand_weight"] = max(0.0, min(0.65, float(data["hand_weight"])))
                if "kp_pan" in data:
                    tracker.kp_pan = max(15.0, min(260.0, float(data["kp_pan"])))
                if "kp_tilt" in data:
                    tracker.kp_tilt = max(15.0, min(220.0, float(data["kp_tilt"])))
                if "speed_dps" in data:
                    tune_state["speed_dps"] = max(30.0, min(240.0, float(data["speed_dps"])))
                if "start_deadband" in data:
                    sd = max(0.05, min(0.25, float(data["start_deadband"])))
                    tracker.start_deadband = sd
                    tracker.deadband = max(0.03, round(sd * 0.6, 3))
                if "ema_alpha" in data:
                    tracker.ema_alpha = max(0.15, min(0.85, float(data["ema_alpha"])))
                if "invert_pan" in data:
                    tracker.invert_pan = bool(data["invert_pan"])
                if "invert_tilt" in data:
                    tracker.invert_tilt = bool(data["invert_tilt"])
                if data.get("center"):
                    tracker.reset()
                    try:
                        udp_client.send_target(90.0, 90.0, local_frames=0, speed_dps=tune_state["speed_dps"])
                    except Exception:
                        pass
            return _get_tune()

        exit_mode_state = {"pending": False, "label": ""}

        def _on_mode_action(action: str, data: dict):
            """通过独立 transient systemd 单元执行模式切换脚本，避免停本服务时把切换脚本一起杀掉。"""
            if action == "status":
                try:
                    out = subprocess.check_output(["/bin/bash", MODE_SWITCH_SH, "status"], timeout=10)
                    d = json.loads(out.decode("utf-8", errors="replace").strip())
                    d["pending_exit"] = bool(exit_mode_state["pending"])
                    return d
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}
            if action not in ("disable", "once", "enable"):
                return {"ok": False, "error": f"unknown action {action}"}
            unit_name = f"pinedose-modeswitch-{int(pytime.time() * 1000)}"
            try:
                exit_mode_state["pending"] = True
                exit_mode_state["label"] = "EXITING..." if action in ("disable", "once") else "SWITCHING..."
                subprocess.Popen(
                    ["systemd-run", "--quiet", "--collect", f"--unit={unit_name}", "/bin/bash", MODE_SWITCH_SH, action],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                msg_map = {
                    "disable": "已请求关闭开机自启寻人并切回系统桌面（稍后自动生效）",
                    "once": "已请求仅本次退出寻人到系统桌面（保留下次开机自启）",
                    "enable": "已请求恢复开机自启寻人并立即切换回寻人模式",
                }
                return {"ok": True, "action": action, "message": msg_map[action]}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        if MJPEG_PORT > 0:
            mjpeg = MjpegStreamServer(
                MJPEG_PORT,
                on_get_tune=_get_tune,
                on_set_tune=_set_tune,
                on_mode_action=_on_mode_action,
            )
            mjpeg.start()

        last_udp_ts = 0.0
        acc_d_pan = 0.0
        acc_d_tilt = 0.0
        frames_since_udp = 0
        frame_cnt = 0
        fps = 0.0
        fps_t0 = pytime.monotonic()

        # 端侧 0-Token 抬手极速触发（双帧连拍防漏掉仰头喝水瞬间）+ AprilTag 0.05 秒硬件级防错码识别
        hand_hold_since = None
        first_snap_jpg = None
        first_crop_jpg = None
        first_snap_ts = 0.0
        last_vlm_ts = 0.0
        vlm_status = {"busy": False, "label": "", "label_until": 0.0}
        last_tag_report = {}   # {tag_id: monotonic_ts}
        cached_tags = []       # [(id, x, y, w, h, expire_ts)]

        def _post_apriltag_async(tag_id: int, jpg_bytes: bytes):
            def _run():
                try:
                    payload = json.dumps({
                        "tag_id": int(tag_id),
                        "frame_b64": base64.b64encode(jpg_bytes).decode("ascii"),
                    }).encode("utf-8")
                    req = urllib.request.Request(
                        APRILTAG_EVENT_URL,
                        data=payload,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                    act = str(res.get("action") or "")
                    if act:
                        vlm_status["label"] = f"TAG{tag_id}:{act.upper()}"
                        vlm_status["label_until"] = pytime.monotonic() + 3.0
                except Exception:
                    pass
            threading.Thread(target=_run, daemon=True).start()

        cx_mid, cy_mid = w // 2, h // 2
        last_touch_toggle_ts = 0.0
        touch_down_ts = None
        touch_down_in_exit = False
        exit_hold_sec = 0.0

        def _draw_exit_badge(canvas_img, hold_sec=0.0):
            """在机身小屏右上角绘制退出按钮（长按满 1.5s 仅 stop 退回桌面，不 disable 自启，防误触）。"""
            try:
                active = (hold_sec > 0.05) or exit_mode_state["pending"]
                if exit_mode_state["pending"]:
                    label = "EXITING"
                elif hold_sec > 0.05:
                    left = max(0.0, 1.5 - hold_sec)
                    label = f"HOLD {left:.1f}s"
                else:
                    label = "X EXIT"
                canvas_img.draw_rect(w - 118, 6, 110, 28, color=image.COLOR_BLACK, thickness=-1)
                canvas_img.draw_rect(w - 118, 6, 110, 28, color=image.COLOR_YELLOW if active else image.COLOR_RED, thickness=2 if active else 1)
                canvas_img.draw_string(w - 110, 12, label, color=image.COLOR_YELLOW if active else image.COLOR_RED, scale=1.1, thickness=1)
            except Exception:
                pass

        while not app.need_exit():
            img = cam.read()
            now = pytime.monotonic()
            frame_cnt += 1
            frames_since_udp += 1
            if frame_cnt % 15 == 0:
                fps = 15.0 / max(1e-3, now - fps_t0)
                fps_t0 = now

            if use_pose:
                objs = detector.detect(img, conf_th=0.45, iou_th=0.45, keypoint_th=0.4)
                with tune_lock:
                    cur_hw = float(tune_state.get("hand_weight", 0.28))
                obs, target = extract_observation_from_pose(objs, w, h, now, hand_weight=cur_hw)
            else:
                objs = detector.detect(img, conf_th=0.5, iou_th=0.45)
                if objs:
                    target = max(objs, key=lambda o: o.w * o.h)
                    obs = DetectionObservation(
                        detected=True,
                        cx=(target.x + target.w * 0.5) / float(w),
                        cy=(target.y + target.h * 0.5) / float(h),
                        box_w=target.w / float(w),
                        box_h=target.h / float(h),
                        confidence=float(target.score),
                        timestamp=now,
                    )
                else:
                    target = None
                    obs = DetectionObservation(detected=False, timestamp=now)

            # AprilTag 锁瓶优先：若画面中刚识别到药瓶标签，优先将追踪准星吸附到药瓶中心（80% 药瓶 + 20% 脸部）
            if obs.detected and cached_tags:
                live_tags = [ct for ct in cached_tags if now < ct[5]]
                if live_tags:
                    _, tx0, ty0, tw0, th0, _ = live_tags[0]
                    tag_cx = max(0.0, min(1.0, (tx0 + tw0 * 0.5) / float(w)))
                    tag_cy = max(0.0, min(1.0, (ty0 + th0 * 0.5) / float(h)))
                    obs.cx = obs.cx * 0.20 + tag_cx * 0.80
                    obs.cy = obs.cy * 0.20 + tag_cy * 0.80

            with tune_lock:
                pan, tilt, info = tracker.update(obs)
                cur_speed = tune_state["speed_dps"]
                db_x, db_y = int(w * tracker.deadband), int(h * tracker.deadband)
                db_out_x, db_out_y = int(w * tracker.start_deadband), int(h * tracker.start_deadband)

            # 20Hz 高速相对增量 UDP 发包（dp/dt）：仅在画面检测到真人时发包，人走开后鲁班猫2 可精准判定“桌前无人”并触发到点搜寻
            if obs.detected:
                acc_d_pan += float(info.get("d_pan", 0.0))
                acc_d_tilt += float(info.get("d_tilt", 0.0))
                need_send = abs(acc_d_pan) >= 0.3 or abs(acc_d_tilt) >= 0.3
                if (need_send and now - last_udp_ts >= 0.05) or (now - last_udp_ts >= 0.4):
                    try:
                        dp_send = max(-5.0, min(5.0, acc_d_pan)) if need_send else 0.0
                        dt_send = max(-5.0, min(5.0, acc_d_tilt)) if need_send else 0.0
                        udp_client.send_relative(d_pan=dp_send, d_tilt=dt_send, local_frames=frames_since_udp, speed_dps=cur_speed)
                    except Exception:
                        pass
                    acc_d_pan = 0.0
                    acc_d_tilt = 0.0
                    frames_since_udp = 0
                    last_udp_ts = now
            else:
                acc_d_pan = 0.0
                acc_d_tilt = 0.0

            # 端侧 0-Token 双帧连拍：抬手 0.25s 抓第 1 帧+手部特写，再过 0.3s 抓第 2 帧一并送云端（总准备约 0.55s），放手中途也不丢特写
            hand_up = use_pose and obs.detected and is_hand_near_mouth(target, w, h)
            hand_hold_sec = 0.0
            if hand_up:
                if hand_hold_since is None:
                    hand_hold_since = now
                    first_snap_jpg = None
                    first_crop_jpg = None
                    first_snap_ts = 0.0
                hand_hold_sec = now - hand_hold_since
                if (
                    first_snap_jpg is None
                    and hand_hold_sec >= 0.25
                    and (not vlm_status["busy"])
                    and (now - last_vlm_ts >= 0.8)
                ):
                    try:
                        first_snap_jpg = img.to_jpeg(82).to_bytes()
                        try:
                            first_crop_jpg = crop_hand_roi_jpeg(img, target, w, h)
                        except Exception:
                            first_crop_jpg = None
                        first_snap_ts = now
                    except Exception:
                        first_snap_jpg = None
                        first_crop_jpg = None
                elif (
                    first_snap_jpg is not None
                    and (now - first_snap_ts) >= 0.3
                    and (not vlm_status["busy"])
                ):
                    try:
                        second_jpg = img.to_jpeg(82).to_bytes()
                        crop_jpg = crop_hand_roi_jpeg(img, target, w, h) or first_crop_jpg
                        frames_pack = [first_snap_jpg, second_jpg]
                        last_vlm_ts = now
                        hand_hold_since = None
                        first_snap_jpg = None
                        first_crop_jpg = None
                        first_snap_ts = 0.0
                        post_vlm_sequence_async(frames_pack, [crop_jpg] if crop_jpg else [], vlm_status)
                    except Exception:
                        first_snap_jpg = None
                        first_crop_jpg = None
            else:
                # 若刚拍了第 1 帧手就放下了，补发这一帧连同第 1 帧手部特写，既看清标签又能识别放下杯子
                if first_snap_jpg is not None and (not vlm_status["busy"]) and (now - last_vlm_ts >= 0.8):
                    try:
                        last_vlm_ts = now
                        post_vlm_sequence_async(
                            [first_snap_jpg],
                            [first_crop_jpg] if first_crop_jpg else [],
                            vlm_status,
                        )
                    except Exception:
                        pass
                hand_hold_since = None
                first_snap_jpg = None
                first_crop_jpg = None
                first_snap_ts = 0.0

            # 端侧 AprilTag TAG36H11 0.05s 硬件级药瓶防错识别（严格白名单 ID 0/1/2 + 最小边长防背景毛巾格子伪码）
            if frame_cnt % 5 == 0:
                try:
                    small_im = img.resize(320, 240)
                    tags = small_im.find_apriltags()
                    if tags:
                        sx, sy = float(w) / 320.0, float(h) / 240.0
                        new_cached = []
                        for tg in tags:
                            tid = int(tg.id())
                            # 严格只认发行的 TAG 0(正确)/1(错药A)/2(错药B)，彻底忽略背景纹理误扫出的 226/506 等野生 ID
                            if tid not in (0, 1, 2):
                                continue
                            if int(tg.w()) < 18 or int(tg.h()) < 18:
                                continue
                            tx0, ty0, tw0, th0 = int(tg.x() * sx), int(tg.y() * sy), int(tg.w() * sx), int(tg.h() * sy)
                            new_cached.append((tid, tx0, ty0, tw0, th0, now + 0.45))
                            if now - last_tag_report.get(tid, 0.0) >= 2.2:
                                last_tag_report[tid] = now
                                if tid in (1, 2):
                                    with face_lock:
                                        face_state["mood"] = "alert"
                                        face_state["text"] = "WRONG BOTTLE! STOP"
                                        face_state["override_until"] = pytime.monotonic() + 3.5
                                jpg_tag = img.to_jpeg(80).to_bytes()
                                _post_apriltag_async(tid, jpg_tag)
                        cached_tags = new_cached
                except Exception:
                    pass

            # 绘制 AprilTag 实时识别框（绿色=TAG0 正确药瓶，红色=错药瓶秒拦）
            if cached_tags:
                cached_tags = [ct for ct in cached_tags if now < ct[5]]
                for tid, tx0, ty0, tw0, th0, _ in cached_tags:
                    tcol = image.COLOR_GREEN if tid == 0 else image.COLOR_RED
                    tmsg = "TAG0 OK" if tid == 0 else f"TAG{tid} WRONG!"
                    img.draw_rect(tx0, ty0, tw0, th0, color=tcol, thickness=3)
                    img.draw_string(tx0, max(36, ty0 - 20), tmsg, color=tcol, scale=1.2, thickness=2)

            # 绘制滞回双死区框（内绿=锁定 ±6%，外青=唤醒 ±12%）与十字准星
            img.draw_rect(cx_mid - db_out_x, cy_mid - db_out_y, db_out_x * 2, db_out_y * 2, color=image.COLOR_BLUE, thickness=1)
            img.draw_rect(cx_mid - db_x, cy_mid - db_y, db_x * 2, db_y * 2, color=image.COLOR_GREEN, thickness=2)
            img.draw_line(cx_mid - 14, cy_mid, cx_mid + 14, cy_mid, color=image.COLOR_GREEN, thickness=1)
            img.draw_line(cx_mid, cy_mid - 14, cx_mid, cy_mid + 14, color=image.COLOR_GREEN, thickness=1)

            # 绘制目标框、骨骼与追踪连线
            if obs.detected and target is not None:
                img.draw_rect(target.x, target.y, target.w, target.h, color=image.COLOR_GREEN, thickness=2)
                if use_pose and getattr(target, "points", None):
                    detector.draw_pose(img, target.points, 4, image.COLOR_YELLOW)
                tx, ty = int(obs.cx * w), int(obs.cy * h)
                img.draw_circle(tx, ty, 10, color=image.COLOR_RED, thickness=2)
                img.draw_line(cx_mid, cy_mid, tx, ty, color=image.COLOR_BLUE, thickness=2)

            # 顶部状态条（ASCII 清晰无乱码）
            state_str = str(info.get("state", "idle")).upper()
            vlm_tag = ""
            if vlm_status["busy"]:
                vlm_tag = " | VLM..."
            elif now < vlm_status["label_until"] and vlm_status["label"]:
                vlm_tag = f" | {vlm_status['label']}"
            elif hand_hold_sec > 0.12:
                vlm_tag = f" | HAND {hand_hold_sec:.1f}s"
            hud = f"FPS:{fps:4.1f} | PAN:{pan:5.1f} TILT:{tilt:5.1f} | {state_str}{vlm_tag}"
            img.draw_rect(0, 0, w, 34, color=image.COLOR_BLACK, thickness=-1)
            img.draw_string(74, 8, hud, color=image.COLOR_WHITE, scale=1.15, thickness=2)

            # 机身 2.4 寸 LCD 显示：默认灵动大眼睛表情脸（方案 A），触屏一键切换实景画面
            if disp is not None:
                with face_lock:
                    cur_ui_mode = face_state["ui_mode"]
                    cur_mood = face_state["mood"]
                    cur_text = face_state["text"]
                if cur_ui_mode == "eyes" and face_renderer is not None:
                    face_img = face_renderer.render(
                        mood=cur_mood,
                        target_cx=obs.cx,
                        target_cy=obs.cy,
                        detected=obs.detected,
                        status_text=cur_text,
                    )
                    _draw_exit_badge(face_img, hold_sec=exit_hold_sec)
                    disp.show(face_img)
                else:
                    _draw_exit_badge(img, hold_sec=exit_hold_sec)
                    img.draw_string(w - 154, h - 30, "TAP: EYES", color=image.COLOR_YELLOW, scale=1.1, thickness=2)
                    disp.show(img)

            # 约 15Hz 推送高清实景 JPEG 到网页大屏（不受机身切换大眼睛影响）
            if mjpeg is not None and frame_cnt % 2 == 0:
                try:
                    mjpeg.update(img.to_jpeg(65).to_bytes())
                except Exception:
                    pass

            # 触摸屏交互：
            # 1) 按住右上角「X EXIT」满 1.5s → 仅 stop 退出回到系统桌面（不 disable，重启仍自动恢复，防误触）；
            # 2) 其他区域短按 → 切换「大眼睛表情脸」↔「实时画面」。
            if ts is not None:
                try:
                    tx, ty, pressed = ts.read()
                except Exception:
                    tx, ty, pressed = 0, 0, False
                in_exit_box = (tx >= w - 135) and (ty <= 56)
                if pressed:
                    if touch_down_ts is None:
                        touch_down_ts = now
                        touch_down_in_exit = in_exit_box
                    if touch_down_in_exit and in_exit_box:
                        exit_hold_sec = now - touch_down_ts
                        if exit_hold_sec >= 1.5 and not exit_mode_state["pending"]:
                            exit_mode_state["pending"] = True
                            print("[EXIT] 用户长按右上角 X EXIT 满 1.5s，退出回到系统桌面（保留自启）", flush=True)
                            try:
                                import subprocess as _sp
                                _sp.Popen(["systemctl", "stop", "pinedose-tracker.service"])
                            except Exception:
                                pass
                            break
                    else:
                        exit_hold_sec = 0.0
                else:
                    if touch_down_ts is not None:
                        held = now - touch_down_ts
                        if (not touch_down_in_exit) and held < 1.5 and (now - last_touch_toggle_ts >= 0.45):
                            last_touch_toggle_ts = now
                            with face_lock:
                                face_state["ui_mode"] = "camera" if face_state["ui_mode"] == "eyes" else "eyes"
                    touch_down_ts = None
                    touch_down_in_exit = False
                    exit_hold_sec = 0.0
    finally:
        status_stop.set()
        if mjpeg is not None:
            mjpeg.stop()
        if udp_client is not None:
            udp_client.close()
        if cam is not None:
            try:
                cam.close()
            except Exception:
                pass
        release_busy_lock()


if __name__ == "__main__":
    main()
