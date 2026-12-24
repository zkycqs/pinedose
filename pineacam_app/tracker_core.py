# -*- coding: utf-8 -*-
"""
PineSentry 端侧硬件无关核心算法模块（可直接复用于电脑摄像头模拟与松果 CAM MaixPy）。

包含 3 个零第三方依赖的纯 Python 组件：
1. DualAxisPidTracker：双轴 PD+死区+低通滤波云台追踪器（防高频微颤与过冲）
2. PostureSentryStateMachine：低头/驼背、疑似跌倒、离座超时三类异常初筛状态机（防抖 + 冷却）
3. UdpGimbalClient：超低延迟 UDP 追踪发包客户端（对接 RK3568 8081 端口）
"""

import json
import math
import socket
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


class OneEuroFilter:
    """
    CHI 2012 一欧元自适应低通滤波器（业界头部/云台追踪标准，零外部依赖）：
    - 目标静止或慢动时：截止频率接近 min_cutoff，强力滤除视觉抖动与噪声；
    - 目标快速移动时：根据速度 |dx/dt| 自动提高截止频率，延迟瞬间归零、指哪跟哪。
    """

    def __init__(self, min_cutoff: float = 1.2, beta: float = 0.08, d_cutoff: float = 1.0):
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)
        self._x_prev: Optional[float] = None
        self._dx_prev: float = 0.0

    @staticmethod
    def _alpha(dt: float, cutoff: float) -> float:
        tau = 1.0 / (2.0 * math.pi * max(1e-3, cutoff))
        return 1.0 / (1.0 + tau / max(1e-4, dt))

    def reset(self):
        self._x_prev = None
        self._dx_prev = 0.0

    def update(self, x: float, dt: float) -> float:
        if self._x_prev is None:
            self._x_prev = float(x)
            self._dx_prev = 0.0
            return self._x_prev
        # 异常单帧跳变门限（防抬手/瞬间误检引发尖峰爆冲）
        raw_dx = clamp(x - self._x_prev, -0.16, 0.16)
        x_gated = self._x_prev + raw_dx
        dx = raw_dx / max(1e-4, dt)
        a_d = self._alpha(dt, self.d_cutoff)
        dx_hat = a_d * dx + (1.0 - a_d) * self._dx_prev
        cutoff = self.min_cutoff + self.beta * abs(dx_hat) * 60.0
        a_x = self._alpha(dt, cutoff)
        x_hat = a_x * x_gated + (1.0 - a_x) * self._x_prev
        self._x_prev = x_hat
        self._dx_prev = dx_hat
        return x_hat


def clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, float(val)))


@dataclass
class DetectionObservation:
    """单帧视觉检测结果（归一化坐标 [0.0, 1.0]，与具体检测器/平台解耦）。"""

    detected: bool = False
    cx: float = 0.5                 # 目标中心（优先人脸/鼻子）X，0=最左，1=最右
    cy: float = 0.5                 # 目标中心 Y，0=最上，1=最下
    box_w: float = 0.0              # 目标框归一化宽度
    box_h: float = 0.0              # 目标框归一化高度
    # 可选骨骼关键点（来自 MediaPipe Pose 或 MaixPy YOLOv8-Pose）
    nose_y: Optional[float] = None
    shoulder_y: Optional[float] = None
    confidence: float = 0.0
    timestamp: float = field(default_factory=time.monotonic)


@dataclass
class AlertTrigger:
    """状态机输出的异常初筛事件（供后续调用 MiniCPM-V 二次复核与看板上报）。"""

    event_type: str
    severity: str
    local_summary: str
    duration_sec: float
    timestamp: float


class DualAxisPidTracker:
    """
    双轴云台 PD + 滞回双死区追踪器（专为真机闭环防震荡优化）。
    坐标系约定：
    - Pan: 15°(最右) ~ 90°(正中) ~ 165°(最左)
    - Tilt: 45°(低头) ~ 90°(平视) ~ 135°(抬头)
    滞回双死区原理：
    - 处于 LOCKED 状态时，只有目标偏离超过 start_deadband (默认 ±12%) 才重新唤醒追踪；
    - 处于 TRACKING 状态时，目标回到 stop_deadband (默认 ±6%) 内立刻锁死不动，彻底消除居中来回抽搐。
    """

    def __init__(
        self,
        pan_min: float = 9.0,
        pan_max: float = 171.0,
        tilt_min: float = 45.0,
        tilt_max: float = 135.0,
        deadband: float = 0.06,
        start_deadband: float = 0.12,
        kp_pan: float = 42.0,
        kd_pan: float = 3.5,
        kp_tilt: float = 32.0,
        kd_tilt: float = 2.8,
        max_step_deg: float = 2.2,
        ema_alpha: float = 0.25,
        invert_pan: bool = False,
        invert_tilt: bool = False,
        lost_center_sec: float = 8.0,
    ):
        self.pan_min = pan_min
        self.pan_max = pan_max
        self.tilt_min = tilt_min
        self.tilt_max = tilt_max
        self.deadband = deadband
        self.start_deadband = max(deadband, start_deadband)
        self.kp_pan = kp_pan
        self.kd_pan = kd_pan
        self.kp_tilt = kp_tilt
        self.kd_tilt = kd_tilt
        self.max_step_deg = max_step_deg
        self.ema_alpha = ema_alpha
        self.invert_pan = invert_pan
        self.invert_tilt = invert_tilt
        self.lost_center_sec = lost_center_sec

        self.pan = 90.0
        self.tilt = 90.0
        self._smooth_cx: Optional[float] = None
        self._smooth_cy: Optional[float] = None
        self._filter_x = OneEuroFilter(min_cutoff=1.2, beta=0.08, d_cutoff=1.0)
        self._filter_y = OneEuroFilter(min_cutoff=1.2, beta=0.08, d_cutoff=1.0)
        self._prev_ex = 0.0
        self._prev_ey = 0.0
        self._pan_tracking = False
        self._tilt_tracking = False
        self._last_seen_ts: Optional[float] = None
        self._last_update_ts: Optional[float] = None

    def reset(self):
        self.pan = 90.0
        self.tilt = 90.0
        self._smooth_cx = None
        self._smooth_cy = None
        self._filter_x.reset()
        self._filter_y.reset()
        self._prev_ex = 0.0
        self._prev_ey = 0.0
        self._pan_tracking = False
        self._tilt_tracking = False
        self._last_seen_ts = None
        self._last_update_ts = None

    def update(self, obs: DetectionObservation) -> Tuple[float, float, Dict]:
        """输入当前帧检测结果，输出新的目标 (pan, tilt) 与调试信息。"""
        now = obs.timestamp
        dt = 0.04 if self._last_update_ts is None else max(0.01, min(0.25, now - self._last_update_ts))
        self._last_update_ts = now

        if not obs.detected:
            self._pan_tracking = False
            self._tilt_tracking = False
            if self._last_seen_ts is not None and (now - self._last_seen_ts) >= self.lost_center_sec:
                self.pan += clamp(90.0 - self.pan, -1.5, 1.5)
                self.tilt += clamp(90.0 - self.tilt, -1.5, 1.5)
                state = "auto_center"
            else:
                state = "hold"
            return round(self.pan, 1), round(self.tilt, 1), {"state": state, "ex": 0.0, "ey": 0.0}

        self._last_seen_ts = now
        # 方案 A：使用 One Euro Filter 速度自适应平滑（慢动强防抖、快动零滞后）
        self._filter_x.beta = max(0.02, self.ema_alpha * 0.16)
        self._filter_y.beta = max(0.02, self.ema_alpha * 0.16)
        self._smooth_cx = self._filter_x.update(obs.cx, dt)
        self._smooth_cy = self._filter_y.update(obs.cy, dt)

        # 偏差：目标偏左(cx < 0.5) -> ex > 0；目标偏上(cy < 0.5) -> ey > 0
        ex = 0.5 - self._smooth_cx
        ey = 0.5 - self._smooth_cy
        if self.invert_pan:
            ex = -ex
        if self.invert_tilt:
            ey = -ey

        dex = clamp((ex - self._prev_ex) / dt, -2.5, 2.5)
        dey = clamp((ey - self._prev_ey) / dt, -2.5, 2.5)
        self._prev_ex = ex
        self._prev_ey = ey

        # 滞回双死区判定（防居中来回抽搐）
        if self._pan_tracking:
            if abs(ex) <= self.deadband:
                self._pan_tracking = False
        else:
            if abs(ex) >= self.start_deadband:
                self._pan_tracking = True

        if self._tilt_tracking:
            if abs(ey) <= self.deadband:
                self._tilt_tracking = False
        else:
            if abs(ey) >= self.start_deadband:
                self._tilt_tracking = True

        # 抗微分冲击 PD：仅在误差正在缩小（靠近中心）时施加阻尼刹车，杜绝目标突变时的微分尖峰爆冲
        d_pan = 0.0
        d_tilt = 0.0
        if self._pan_tracking:
            eff_ex = ex - (self.deadband * 0.75 if ex > 0 else -self.deadband * 0.75)
            d_brake_x = (self.kd_pan * dex) if (ex * dex < 0.0) else 0.0
            vel_pan = self.kp_pan * eff_ex + d_brake_x
            d_pan = clamp(vel_pan * dt, -self.max_step_deg, self.max_step_deg)
        if self._tilt_tracking:
            eff_ey = ey - (self.deadband * 0.75 if ey > 0 else -self.deadband * 0.75)
            d_brake_y = (self.kd_tilt * dey) if (ey * dey < 0.0) else 0.0
            vel_tilt = self.kp_tilt * eff_ey + d_brake_y
            d_tilt = clamp(vel_tilt * dt, -self.max_step_deg, self.max_step_deg)

        self.pan = clamp(self.pan + d_pan, self.pan_min, self.pan_max)
        self.tilt = clamp(self.tilt + d_tilt, self.tilt_min, self.tilt_max)

        state = "locked" if (not self._pan_tracking and not self._tilt_tracking) else "tracking"
        return round(self.pan, 1), round(self.tilt, 1), {
            "state": state,
            "ex": round(ex, 3),
            "ey": round(ey, 3),
            "d_pan": round(d_pan, 2),
            "d_tilt": round(d_tilt, 2),
            "smooth_cx": round(self._smooth_cx, 3),
            "smooth_cy": round(self._smooth_cy, 3),
        }


class PostureSentryStateMachine:
    """
    端侧 0-Token 异常初筛状态机：
    1. 正常基线自校准：前 1.5 秒采集用户端正坐姿时的头部高度 baseline_y；
    2. 低头/驼背初筛：头部显著下沉（超过 slouch_drop_ratio）或鼻-肩距明显缩短并持续 slouch_sec；
    3. 疑似跌倒/俯倒初筛：头部位置骤降到画面下方（> fall_y_threshold）并持续 fall_sec；
    4. 离座超时初筛：持续无人超过 away_sec；
    5. 内置冷却机制，避免同一异常反复刷屏调用云端大模型。
    """

    def __init__(
        self,
        slouch_drop_ratio: float = 0.11,
        slouch_sec: float = 4.5,
        fall_y_threshold: float = 0.78,
        fall_sec: float = 1.8,
        away_sec: float = 10.0,
        cooldown_sec: float = 15.0,
    ):
        self.slouch_drop_ratio = slouch_drop_ratio
        self.slouch_sec = slouch_sec
        self.fall_y_threshold = fall_y_threshold
        self.fall_sec = fall_sec
        self.away_sec = away_sec
        self.cooldown_sec = cooldown_sec

        self.baseline_y: Optional[float] = None
        self._calib_samples: List[float] = []

        self._slouch_since: Optional[float] = None
        self._fall_since: Optional[float] = None
        self._away_since: Optional[float] = None
        self._last_alert_ts: Dict[str, float] = {}
        self.current_status = "校准坐姿基线中..."

    def recalibrate(self):
        """手动重新校准端正坐姿基线。"""
        self.baseline_y = None
        self._calib_samples.clear()
        self._slouch_since = None
        self._fall_since = None
        self.current_status = "重新校准坐姿基线中..."

    def _can_fire(self, key: str, now: float) -> bool:
        last = self._last_alert_ts.get(key)
        return last is None or (now - last) >= self.cooldown_sec

    def _mark_fired(self, key: str, now: float):
        self._last_alert_ts[key] = now

    def update(self, obs: DetectionObservation) -> Tuple[Optional[AlertTrigger], Dict]:
        """处理单帧观测，返回 (是否触发异常初筛事件, 状态详情)。"""
        now = obs.timestamp
        head_y = obs.nose_y if obs.nose_y is not None else obs.cy

        if not obs.detected:
            self._slouch_since = None
            self._fall_since = None
            if self._away_since is None:
                self._away_since = now
            away_dur = now - self._away_since
            self.current_status = f"未检测到人物 ({away_dur:.1f}s)"
            if away_dur >= self.away_sec and self._can_fire("away", now):
                self._mark_fired("away", now)
                return (
                    AlertTrigger(
                        event_type="离座超时提醒",
                        severity="info",
                        local_summary=f"端侧 0-Token 持续 {away_dur:.1f}s 未检测到人物在工位",
                        duration_sec=round(away_dur, 1),
                        timestamp=now,
                    ),
                    self.get_debug(now),
                )
            return None, self.get_debug(now)

        # 检测到人，清空离座计时
        self._away_since = None

        # 阶段 1：自动采集前 12 帧作为端正坐姿基线
        if self.baseline_y is None:
            self._calib_samples.append(head_y)
            if len(self._calib_samples) >= 12:
                sorted_s = sorted(self._calib_samples)
                self.baseline_y = sorted_s[len(sorted_s) // 2]
                self.current_status = "坐姿正常（基线已锁定）"
            else:
                self.current_status = f"校准坐姿基线 ({len(self._calib_samples)}/12)"
            return None, self.get_debug(now)

        drop = head_y - self.baseline_y
        # 若有双肩关键点，检查鼻子是否非常贴近肩膀（严重低头）
        neck_compressed = False
        if obs.nose_y is not None and obs.shoulder_y is not None:
            neck_gap = obs.shoulder_y - obs.nose_y
            neck_compressed = neck_gap < 0.08

        # 规则 A：疑似跌倒/伏案骤降
        if head_y >= self.fall_y_threshold or drop >= 0.28:
            if self._fall_since is None:
                self._fall_since = now
            fall_dur = now - self._fall_since
            self.current_status = f"疑似伏倒/跌倒 ({fall_dur:.1f}s/{self.fall_sec}s)"
            if fall_dur >= self.fall_sec and self._can_fire("fall", now):
                self._mark_fired("fall", now)
                return (
                    AlertTrigger(
                        event_type="疑似跌倒 / 突然俯倒",
                        severity="critical",
                        local_summary=f"端侧检测到头部位置骤降至画面 {int(head_y * 100)}% 处并持续 {fall_dur:.1f}s，触发云端复核",
                        duration_sec=round(fall_dur, 1),
                        timestamp=now,
                    ),
                    self.get_debug(now),
                )
            return None, self.get_debug(now)
        else:
            self._fall_since = None

        # 规则 B：持续低头/驼背久坐
        if drop >= self.slouch_drop_ratio or neck_compressed:
            if self._slouch_since is None:
                self._slouch_since = now
            slouch_dur = now - self._slouch_since
            self.current_status = f"低头/驼背预警 ({slouch_dur:.1f}s/{self.slouch_sec}s)"
            if slouch_dur >= self.slouch_sec and self._can_fire("slouch", now):
                self._mark_fired("slouch", now)
                return (
                    AlertTrigger(
                        event_type="持续低头 / 驼背久坐",
                        severity="warning",
                        local_summary=f"端侧检测到头部较基线下沉 {int(drop * 100)}% 并持续 {slouch_dur:.1f}s，触发二次复核",
                        duration_sec=round(slouch_dur, 1),
                        timestamp=now,
                    ),
                    self.get_debug(now),
                )
            return None, self.get_debug(now)

        # 坐姿正常，缓慢跟踪微调基线（适应正常呼吸与微动）
        self._slouch_since = None
        self.baseline_y = 0.99 * self.baseline_y + 0.01 * head_y
        self.current_status = "坐姿正常 · 0-Token 守门中"
        return None, self.get_debug(now)

    def get_debug(self, now: float) -> Dict:
        return {
            "status": self.current_status,
            "baseline_y": None if self.baseline_y is None else round(self.baseline_y, 3),
            "slouch_progress": 0.0 if self._slouch_since is None else round(min(1.0, (now - self._slouch_since) / self.slouch_sec), 2),
            "fall_progress": 0.0 if self._fall_since is None else round(min(1.0, (now - self._fall_since) / self.fall_sec), 2),
            "away_progress": 0.0 if self._away_since is None else round(min(1.0, (now - self._away_since) / self.away_sec), 2),
        }


class UdpGimbalClient:
    """超低延迟 UDP 云台追踪客户端，供松果 CAM 与电脑模拟器共用。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 8081):
        self.host = host
        self.port = int(port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._seq = 0

    def send_target(self, pan: float, tilt: float, local_frames: int = 1, speed_dps: Optional[float] = None):
        self._seq += 1
        payload = {"p": round(pan, 1), "t": round(tilt, 1), "seq": self._seq}
        if local_frames > 0:
            payload["lf"] = int(local_frames)
        if speed_dps is not None:
            payload["speed"] = round(float(speed_dps), 1)
        self._sock.sendto(json.dumps(payload, separators=(",", ":")).encode("utf-8"), (self.host, self.port))

    def send_relative(self, d_pan: float, d_tilt: float, local_frames: int = 1, speed_dps: Optional[float] = None):
        """发送相对角度增量（dp/dt），彻底杜绝云台点头/摇头屏蔽期后的积分饱和爆发。"""
        self._seq += 1
        payload = {"dp": round(d_pan, 2), "dt": round(d_tilt, 2), "seq": self._seq}
        if local_frames > 0:
            payload["lf"] = int(local_frames)
        if speed_dps is not None:
            payload["speed"] = round(float(speed_dps), 1)
        self._sock.sendto(json.dumps(payload, separators=(",", ":")).encode("utf-8"), (self.host, self.port))

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass
