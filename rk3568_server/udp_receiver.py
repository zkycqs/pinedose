# -*- coding: utf-8 -*-
"""
PineSentry 高速 UDP 追踪接收器（默认端口 8081）。

专为松果 CAM 本地 YOLO/Pose 高频追人设计：
- 无 TCP 握手、无重传阻塞，局域网延迟 1~3ms；
- 支持极简 JSON 协议：
  1) 绝对目标角：{"p": 95.2, "t": 88.0} 或 {"pan": 95.2, "tilt": 88.0}
  2) 相对偏移角：{"dp": -2.5, "dt": 1.0}
  3) 可选序号防乱序：{"seq": 102}（丢弃比当前最新序号更旧的乱序包）
  4) 可选附带端侧 0-Token 帧增量：{"lf": 1}（省去额外 HTTP 心跳请求）
"""

import json
import socket
import threading
import time
from typing import Dict, Optional

from gimbal import GimbalController
from storage import TelemetryStorage


class UdpTrackingReceiver:
    """线程安全的低延迟 UDP 云台追踪接收服务。"""

    def __init__(
        self,
        gimbal: GimbalController,
        storage: TelemetryStorage,
        host: str = "0.0.0.0",
        port: int = 8081,
    ):
        self.gimbal = gimbal
        self.storage = storage
        self.host = host
        self.requested_port = int(port)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

        self.bound_port = 0
        self.packets_ok = 0
        self.packets_invalid = 0
        self.out_of_order_dropped = 0
        self._last_seq: Optional[int] = None
        self.last_sender = ""
        self.last_recv_ts = 0.0

    def start(self) -> int:
        """绑定 UDP 套接字并启动后台接收线程，返回实际监听端口号。"""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.requested_port))
        sock.settimeout(0.2)
        self._sock = sock
        self.bound_port = sock.getsockname()[1]

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._recv_loop, name="udp-tracker", daemon=True)
        self._thread.start()
        return self.bound_port

    def _recv_loop(self):
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                raw, addr = self._sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            self._handle_datagram(raw, addr)

    def _handle_datagram(self, raw: bytes, addr):
        try:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("payload must be JSON object")
        except Exception:
            with self._lock:
                self.packets_invalid += 1
            return

        # 序号防乱序检查（允许新会话 seq=0/1 重置）
        seq_raw = payload.get("seq", payload.get("s"))
        if seq_raw is not None:
            try:
                seq = int(seq_raw)
            except Exception:
                with self._lock:
                    self.packets_invalid += 1
                return
            with self._lock:
                # 仅拦截短时间内小幅回退的真正乱序包；若发包端重启导致序号大幅回退(>50)或静默超时(>1.5s)，自动重置会话
                now_ts = time.time()
                stale_session = (self.last_recv_ts > 0) and ((now_ts - self.last_recv_ts) > 1.5)
                if (
                    self._last_seq is not None
                    and seq < self._last_seq
                    and seq > 1
                    and (self._last_seq - seq) <= 50
                    and not stale_session
                ):
                    self.out_of_order_dropped += 1
                    return
                self._last_seq = seq

        pan = payload.get("p", payload.get("pan"))
        tilt = payload.get("t", payload.get("tilt"))
        d_pan = payload.get("dp", payload.get("d_pan"))
        d_tilt = payload.get("dt", payload.get("d_tilt"))
        speed = payload.get("speed", payload.get("speed_dps"))
        local_frames = payload.get("lf", payload.get("local_frames"))

        handled = False
        try:
            if pan is not None or tilt is not None:
                self.gimbal.set_target(
                    pan=float(pan) if pan is not None else None,
                    tilt=float(tilt) if tilt is not None else None,
                    source="udp-track",
                    speed_dps=float(speed) if speed is not None else None,
                )
                handled = True
            elif d_pan is not None or d_tilt is not None:
                self.gimbal.move_relative(
                    d_pan=float(d_pan or 0.0),
                    d_tilt=float(d_tilt or 0.0),
                    source="udp-track",
                    speed_dps=float(speed) if speed is not None else None,
                )
                handled = True

            if local_frames is not None:
                lf_int = int(local_frames)
                if lf_int > 0:
                    self.storage.record_heartbeat(local_frames_delta=lf_int)
                    handled = True
        except Exception:
            with self._lock:
                self.packets_invalid += 1
            return

        with self._lock:
            if handled:
                self.packets_ok += 1
                self.last_sender = f"{addr[0]}:{addr[1]}"
                self.last_recv_ts = time.time()
            else:
                self.packets_invalid += 1

    def get_status(self) -> Dict:
        with self._lock:
            return {
                "enabled": self._sock is not None and not self._stop_event.is_set(),
                "port": self.bound_port,
                "packets_ok": self.packets_ok,
                "packets_invalid": self.packets_invalid,
                "out_of_order_dropped": self.out_of_order_dropped,
                "last_sender": self.last_sender,
                "last_recv_ts": self.last_recv_ts,
            }

    def stop(self):
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)
