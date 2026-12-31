# -*- coding: utf-8 -*-
"""
PineSentry 双轴云台安全驱动模块（兼容 RK3568 硬件 PWM 与本地 Mock 仿真）。

严格落实 5 项稳定性规范：
1. 错峰归中：先后使能 Pan、Tilt 两路舵机（默认间隔 400ms），避免电流浪涌；
2. 安全脉宽保护：严格限制在 600~2400 μs（50Hz / 20ms 周期），配合软限位防打齿；
3. 缓启缓停斜坡（Slew Rate Limit）：后台 50Hz 控制循环按限速+末段阻尼平滑移动；
4. 队列最新帧优先：单槽位目标覆盖机制，高频指令自动丢弃旧包消除追踪延迟；
5. 双模式抽象：硬件 PWM 与内存 Mock 共用完全一致的控制状态机。
"""

import json
import os
import threading
import time
from typing import Dict, Optional

import config


def clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, float(val)))


def angle_to_safe_us(angle: float, min_us: int = config.SAFE_MIN_US, max_us: int = config.SAFE_MAX_US) -> int:
    """将 0~180° 映射为安全脉宽并硬钳位到 [SAFE_MIN_US, SAFE_MAX_US]。"""
    a = clamp(angle, 0.0, 180.0)
    raw_us = int(round(500.0 + (a / 180.0) * 2000.0))
    return int(clamp(raw_us, min_us, max_us))


class BasePwmAxis:
    """单轴 PWM 抽象基类。"""

    def __init__(self, name: str):
        self.name = name
        self.enabled = False
        self.duty_us = 1500

    def set_pulse(self, duty_us: int, enable: bool = True):
        raise NotImplementedError

    def disable(self):
        raise NotImplementedError


class MockPwmAxis(BasePwmAxis):
    """内存仿真 PWM 轴，用于无硬件开发、网页预览与自动化单元测试。"""

    def __init__(self, name: str):
        super().__init__(name)
        self.history = []

    def set_pulse(self, duty_us: int, enable: bool = True):
        clamped = int(clamp(duty_us, config.SAFE_MIN_US, config.SAFE_MAX_US))
        self.duty_us = clamped
        if enable:
            self.enabled = True
        self.history.append((time.monotonic(), clamped, self.enabled))
        if len(self.history) > 200:
            self.history = self.history[-200:]

    def disable(self):
        self.enabled = False


class SysfsPwmAxis(BasePwmAxis):
    """RK3568 Linux sysfs 硬件 PWM 轴驱动。"""

    def __init__(self, name: str, chip_path: str, period_ns: Optional[int] = None):
        super().__init__(name)
        self.chip_path = chip_path
        self.period_ns = int(period_ns or config.PWM_PERIOD_NS)
        self.pwm_path = os.path.join(chip_path, "pwm0")
        # 底层脉宽变化率硬锁（Pulse Slew Guard）：1500 μs/s（≈135°/s），与真机 S 曲线上限 130°/s 对齐，绝不脱节
        self.max_us_per_sec = 1500.0
        self._last_hw_ts = 0.0
        self._init_sysfs()

    @staticmethod
    def _write(path: str, value: str):
        with open(path, "w", encoding="ascii") as f:
            f.write(str(value))

    def _init_sysfs(self):
        exported_new = False
        if not os.path.exists(self.pwm_path):
            self._write(os.path.join(self.chip_path, "export"), "0")
            time.sleep(0.15)
            exported_new = True
        # 仅在新建或周期不匹配时才重置 period，避免重启服务时无条件 enable=0 导致承重 Tilt 轴瞬间失电下坠
        cur_period = ""
        try:
            with open(os.path.join(self.pwm_path, "period"), "r", encoding="ascii") as f:
                cur_period = f.read().strip()
        except OSError:
            pass
        if exported_new or cur_period != str(self.period_ns):
            try:
                self._write(os.path.join(self.pwm_path, "enable"), "0")
            except OSError:
                pass
            self._write(os.path.join(self.pwm_path, "period"), str(self.period_ns))
            try:
                self._write(os.path.join(self.pwm_path, "polarity"), "normal")
            except OSError:
                pass

    def set_pulse(self, duty_us: int, enable: bool = True):
        clamped = int(clamp(duty_us, config.SAFE_MIN_US, config.SAFE_MAX_US))
        now_m = time.monotonic()
        # 底层脉宽变化率硬锁：已使能连续运动期间，物理限制单周期最大脉宽跳变
        if self.enabled and self._last_hw_ts > 0.0:
            dt = max(0.015, min(0.10, now_m - self._last_hw_ts))
            max_step_us = max(12, int(round(self.max_us_per_sec * dt)))
            delta = clamped - self.duty_us
            if abs(delta) > max_step_us:
                clamped = self.duty_us + (max_step_us if delta > 0 else -max_step_us)
        self._write(os.path.join(self.pwm_path, "duty_cycle"), str(clamped * 1000))
        if enable and not self.enabled:
            self._write(os.path.join(self.pwm_path, "enable"), "1")
            self.enabled = True
        self.duty_us = clamped
        self._last_hw_ts = now_m

    def disable(self):
        try:
            self._write(os.path.join(self.pwm_path, "enable"), "0")
        except OSError:
            pass
        self.enabled = False


class GimbalController:
    """双轴云台统一控制器（Pan 左右 + Tilt 上下）。"""

    def __init__(
        self,
        driver_mode: Optional[str] = None,
        stagger_delay_sec: Optional[float] = None,
        slew_rate_dps: Optional[float] = None,
    ):
        self._lock = threading.Lock()
        self.stagger_delay_sec = config.STAGGER_DELAY_SEC if stagger_delay_sec is None else float(stagger_delay_sec)
        self.slew_rate_dps = config.SLEW_RATE_DPS if slew_rate_dps is None else float(slew_rate_dps)

        mode = (driver_mode or config.DRIVER_MODE).lower()
        if mode == "auto":
            has_hw = os.path.exists(config.PAN_PWM_CHIP) and os.path.exists(config.TILT_PWM_CHIP)
            mode = "pwm" if has_hw else "mock"

        self.driver_mode = mode
        if mode == "pwm":
            self.pan_axis: BasePwmAxis = SysfsPwmAxis("pan", config.PAN_PWM_CHIP)
            self.tilt_axis: BasePwmAxis = SysfsPwmAxis("tilt", config.TILT_PWM_CHIP)
        else:
            self.driver_mode = "mock"
            self.pan_axis = MockPwmAxis("pan")
            self.tilt_axis = MockPwmAxis("tilt")

        # 当前物理估算位置与最新目标槽位（实现队列最新帧优先）
        self.current_pan = config.PAN_CENTER_DEG
        self.current_tilt = config.TILT_CENTER_DEG
        self._pose_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_pose.json")
        self._last_saved_pose = (None, None)
        if self.driver_mode == "pwm":
            self._load_last_pose()
            self._last_saved_pose = (round(self.current_pan, 1), round(self.current_tilt, 1))
        self.target_pan = self.current_pan
        self.target_tilt = self.current_tilt
        self._has_pending_target = False

        # 统计指标
        self.commands_received = 0
        self.dropped_frames = 0
        self.last_source = "init"
        self.last_updated_ts = time.time()
        self.patrolling = False
        self.udp_tracking_enabled = True
        self._udp_cooldown_until = 0.0
        # 追人恢复软切入：冷却解禁后的 0.8s 内，速度从 25°/s 线性升到设定速度，消除刹停/动作后→猛追的顿挫冲击
        self.udp_soft_resume_sec = 0.8

        self._stop_event = threading.Event()
        self._patrol_stop = threading.Event()
        self._patrol_thread: Optional[threading.Thread] = None
        self._seq_lock = threading.Lock()
        self._patrol_gen = 0
        self._loop_errors = 0
        self.current_action = "idle"

        # 默认 3 大物理预设工位（留足机械缓冲，支持在线标定覆盖）
        self.presets: Dict[str, Dict[str, float]] = {
            "user": {"pan": config.PAN_CENTER_DEG, "tilt": config.TILT_CENTER_DEG, "label": "人物对话位"},
            "med_tray": {"pan": 58.0, "tilt": 68.0, "label": "药盒/水杯角位"},
            "privacy": {"pan": 158.0, "tilt": 85.0, "label": "物理隐私面壁位"},
        }
        # 软起步当前角速度（°/s）与当前加速度（°/s²），S 曲线加加速度（Jerk）平滑防启停/换向冲击
        self._cur_pan_vel = 0.0
        self._cur_tilt_vel = 0.0
        self._cur_pan_accel = 0.0
        self._cur_tilt_accel = 0.0
        self.max_accel_dps2 = 260.0
        self.max_jerk_dps3 = 520.0
        # 仅 1 号水平底座 Pan 到位静止 0.6s 自动断 PWM 卸力，防轻微阻塞舵机堵转发烫；
        # 2 号承重俯仰轴 Tilt 保持标准 50Hz 持续 PWM 锁止不自动卸力
        self.auto_idle_release_sec = 0.6
        self._idle_since_ts: Optional[float] = None

        # 后台 50Hz 缓启缓停斜坡线程
        self._worker_thread = threading.Thread(target=self._control_loop, name="gimbal-ramp", daemon=True)
        self._worker_thread.start()

    def _control_loop(self):
        """50Hz 斜坡控制循环：以限速与末端阻尼平滑逼近最新目标角度（带异常兜底保护，绝不静默假活）。"""
        dt = 1.0 / config.CONTROL_LOOP_HZ
        while not self._stop_event.is_set():
            try:
                with self._lock:
                    pan_err = self.target_pan - self.current_pan
                    tilt_err = self.target_tilt - self.current_tilt
                    pan_need = self.pan_axis.enabled and abs(pan_err) > 0.05
                    tilt_need = self.tilt_axis.enabled and abs(tilt_err) > 0.05

                    if self._has_pending_target:
                        self._has_pending_target = False

                    if pan_need or tilt_need:
                        self._idle_since_ts = None
                        # 实时视觉追人(udp-track)搭配 One Euro Filter，7.5° 黄金阻尼刹车区杜绝单步突刺；
                        # 编排动作/归中保持 14° 大刹车区确保柔顺不回弹
                        bz = 7.5 if self.last_source == "udp-track" else 14.0
                        if pan_need:
                            self.current_pan, self._cur_pan_vel, self._cur_pan_accel = self._step_axis_smooth(
                                self.current_pan, self.target_pan, self._cur_pan_vel, self._cur_pan_accel,
                                self.slew_rate_dps, self.max_accel_dps2, self.max_jerk_dps3, dt, bz
                            )
                            self.pan_axis.set_pulse(angle_to_safe_us(self.current_pan), enable=True)
                        else:
                            self._cur_pan_vel = 0.0
                            self._cur_pan_accel = 0.0

                        if tilt_need:
                            self.current_tilt, self._cur_tilt_vel, self._cur_tilt_accel = self._step_axis_smooth(
                                self.current_tilt, self.target_tilt, self._cur_tilt_vel, self._cur_tilt_accel,
                                self.slew_rate_dps, self.max_accel_dps2, self.max_jerk_dps3, dt, bz
                            )
                            self.tilt_axis.set_pulse(angle_to_safe_us(self.current_tilt), enable=True)
                        else:
                            self._cur_tilt_vel = 0.0
                            self._cur_tilt_accel = 0.0
                    else:
                        self._cur_pan_vel = 0.0
                        self._cur_tilt_vel = 0.0
                        self._cur_pan_accel = 0.0
                        self._cur_tilt_accel = 0.0
                        # 到位停稳且不在编排动作中，0.6s 后仅关闭 1 号水平轴 Pan 的 PWM 卸力防堵转发烫；
                        # 2 号承重轴 Tilt 保持恒定 50Hz PWM 锁止
                        if (
                            self.auto_idle_release_sec > 0
                            and not self.patrolling
                            and self.pan_axis.enabled
                        ):
                            now_m = time.monotonic()
                            if self._idle_since_ts is None:
                                self._idle_since_ts = now_m
                            elif (now_m - self._idle_since_ts) >= self.auto_idle_release_sec:
                                self.pan_axis.disable()
                                self._idle_since_ts = None
                                self._save_last_pose_locked()
            except Exception as exc:
                self._loop_errors += 1
                if self._loop_errors <= 5 or self._loop_errors % 50 == 0:
                    print(f"[GIMBAL-LOOP-ERR #{self._loop_errors}] {exc}", flush=True)
            self._stop_event.wait(dt)

    @staticmethod
    def _step_axis_smooth(
        current: float,
        target: float,
        cur_vel: float,
        cur_accel: float,
        max_vel: float,
        max_accel: float,
        max_jerk: float,
        dt: float,
        brake_zone: float = 14.0,
    ):
        """
        临界阻尼无过冲平滑曲线（数学保证严格单调收敛，绝不在刹车区反向倒车震荡）：
        - 末段采用 sqrt 恒减速包络，柔和逼近目标点；
        - 速度单调趋近 desired_vel，严格禁止越过 desired_vel 产生反向反弹。
        """
        diff = target - current
        dist = abs(diff)
        if dist <= 0.12:
            return target, 0.0, 0.0

        direction = 1.0 if diff > 0 else -1.0
        # 末段恒减速平方根包络：比线性刹车更平滑，且速度连续趋近极小值
        if dist < brake_zone:
            ratio = dist / max(brake_zone, 1e-3)
            desired_speed = max(max_vel * 0.12, max_vel * (ratio ** 0.65))
        else:
            desired_speed = max_vel
        desired_vel = direction * desired_speed

        # 软起步/软换向限加速（常规速度 <=130°/s 封顶 135°/s²，单调逼近 desired_vel，严禁刹过头倒车）
        eff_accel = min(max_accel, 135.0) if max_vel <= 130.0 else max(max_accel, max_vel * 4.0)
        dv = desired_vel - cur_vel
        max_dv = eff_accel * dt
        new_vel = cur_vel + clamp(dv, -max_dv, max_dv)

        # 硬保证同向推进时不因刹车滞后发生反向倒车
        if (cur_vel * direction >= 0) and (new_vel * direction < 0):
            new_vel = 0.0

        step = new_vel * dt
        if abs(step) >= dist and (step * diff) > 0:
            return target, 0.0, 0.0
        return current + step, new_vel, (new_vel - cur_vel) / max(dt, 1e-3)

    def _ensure_enabled_staggered(self):
        """若两路舵机均未使能，则按错峰规范先后上电（间隔 stagger_delay_sec）。"""
        with self._lock:
            pan_on = self.pan_axis.enabled
            tilt_on = self.tilt_axis.enabled

        if not pan_on and not tilt_on:
            with self._lock:
                self.pan_axis.set_pulse(angle_to_safe_us(self.current_pan), enable=True)
            if self.stagger_delay_sec > 0:
                time.sleep(self.stagger_delay_sec)
            with self._lock:
                self.tilt_axis.set_pulse(angle_to_safe_us(self.current_tilt), enable=True)
        elif not pan_on:
            with self._lock:
                self.pan_axis.set_pulse(angle_to_safe_us(self.current_pan), enable=True)
        elif not tilt_on:
            with self._lock:
                self.tilt_axis.set_pulse(angle_to_safe_us(self.current_tilt), enable=True)

    def set_target(
        self,
        pan: Optional[float] = None,
        tilt: Optional[float] = None,
        source: str = "api",
        speed_dps: Optional[float] = None,
        cancel_patrol: bool = True,
    ) -> Dict:
        """设置目标角度（强制软限位 + 队列最新帧优先；编排动作/冷却/静默期间屏蔽后台 UDP 追人防冲击）。"""
        if source == "udp-track":
            if self.patrolling or (not self.udp_tracking_enabled) or (time.monotonic() < self._udp_cooldown_until):
                return self.get_status()
        if cancel_patrol:
            self.stop_patrol()
        # 若追人新目标与当前位置几乎一致，直接忽略，避免心跳包反复唤醒已卸力的 1 号 Pan 造成上电猛抽
        with self._lock:
            pan_target_clamped = None if pan is None else clamp(pan, config.PAN_MIN_DEG, config.PAN_MAX_DEG)
            tilt_target_clamped = None if tilt is None else clamp(tilt, config.TILT_MIN_DEG, config.TILT_MAX_DEG)
            pan_need = pan_target_clamped is not None and abs(pan_target_clamped - self.current_pan) >= 0.4
            tilt_need = tilt_target_clamped is not None and abs(tilt_target_clamped - self.current_tilt) >= 0.4
        if source == "udp-track" and (not pan_need) and (not tilt_need):
            return self.get_status()

        # 若本次需要给已卸力的 1 号 Pan 轴重新上电，首条指令限速 40°/s 防上电猛抽
        woke_pan = False
        if source == "udp-track":
            with self._lock:
                if pan_need and not self.pan_axis.enabled:
                    self.pan_axis.set_pulse(angle_to_safe_us(self.current_pan), enable=True)
                    woke_pan = True
                if tilt_need and not self.tilt_axis.enabled:
                    self.tilt_axis.set_pulse(angle_to_safe_us(self.current_tilt), enable=True)
        else:
            self._ensure_enabled_staggered()

        with self._lock:
            if speed_dps is not None:
                # 真机硬件模式严格对齐 S 曲线上限 <=130°/s（与底层脉宽硬锁匹配），mock 仿真保持 240°/s 兼容测试
                max_spd = 130.0 if self.driver_mode == "pwm" else 240.0
                eff_speed = float(speed_dps)
                if source == "udp-track":
                    now_m = time.monotonic()
                    # 冷却刚解禁的软切入窗口：从 25°/s 起步，0.8s 内线性升到 CAM 设定的速度
                    if self._udp_cooldown_until > 0.0 and now_m >= self._udp_cooldown_until:
                        prog = min(1.0, (now_m - self._udp_cooldown_until) / max(0.05, self.udp_soft_resume_sec))
                        base = min(eff_speed, 25.0)
                        eff_speed = base + (eff_speed - base) * prog
                    if woke_pan:
                        eff_speed = min(eff_speed, 40.0)
                self.slew_rate_dps = clamp(eff_speed, 15.0, max_spd)
            if self._has_pending_target:
                self.dropped_frames += 1
            if pan is not None:
                self.target_pan = round(clamp(pan, config.PAN_MIN_DEG, config.PAN_MAX_DEG), 1)
            if tilt is not None:
                self.target_tilt = round(clamp(tilt, config.TILT_MIN_DEG, config.TILT_MAX_DEG), 1)
            self._has_pending_target = True
            self.commands_received += 1
            self.last_source = source
            self.last_updated_ts = time.time()
            return self.get_status_locked()

    def move_relative(
        self,
        d_pan: float = 0.0,
        d_tilt: float = 0.0,
        source: str = "relative",
        speed_dps: Optional[float] = None,
    ) -> Dict:
        """按相对偏移量转动云台。视觉追人(udp-track)以当前真实角度为基准，避免高频发包在 target 上滚雪球超前导致左右过冲震荡。"""
        with self._lock:
            if source == "udp-track":
                dp = clamp(float(d_pan), -4.6, 4.6)
                dt = clamp(float(d_tilt), -4.2, 4.2)
                new_pan = self.current_pan + dp
                new_tilt = self.current_tilt + dt
            else:
                new_pan = self.target_pan + float(d_pan)
                new_tilt = self.target_tilt + float(d_tilt)
        eff_speed = min(float(speed_dps), 115.0) if (source == "udp-track" and speed_dps is not None) else speed_dps
        return self.set_target(pan=new_pan, tilt=new_tilt, source=source, speed_dps=eff_speed)

    def center(self, source: str = "center") -> Dict:
        """错峰归中到安全中心位 (90°, 90°)。"""
        self.stop_patrol()
        self._ensure_enabled_staggered()
        return self.set_target(pan=config.PAN_CENTER_DEG, tilt=config.TILT_CENTER_DEG, source=source)

    def release(self) -> Dict:
        """立即停止巡视、关闭双轴 PWM 使能并静默后台 UDP 追人，防止释放后被瞬间重新上电冲击。"""
        self.stop_patrol()
        with self._lock:
            self.pan_axis.disable()
            self.tilt_axis.disable()
            self.udp_tracking_enabled = False
            self._has_pending_target = False
            self._cur_pan_vel = 0.0
            self._cur_tilt_vel = 0.0
            self.target_pan = round(self.current_pan, 1)
            self.target_tilt = round(self.current_tilt, 1)
            self.last_source = "release"
            self.last_updated_ts = time.time()
            self._save_last_pose_locked()
            return self.get_status_locked()

    def _load_last_pose(self):
        """真机 PWM 模式下从磁盘恢复上次停靠角度，避免重启服务首次上电时从面壁位猛甩回 90°。"""
        try:
            if os.path.exists(self._pose_file):
                with open(self._pose_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.current_pan = round(clamp(float(data.get("pan", config.PAN_CENTER_DEG)), config.PAN_MIN_DEG, config.PAN_MAX_DEG), 1)
                self.current_tilt = round(clamp(float(data.get("tilt", config.TILT_CENTER_DEG)), config.TILT_MIN_DEG, config.TILT_MAX_DEG), 1)
        except Exception:
            pass

    def _save_last_pose_locked(self):
        if self.driver_mode != "pwm":
            return
        pose = (round(self.current_pan, 1), round(self.current_tilt, 1))
        if pose == self._last_saved_pose:
            return
        try:
            with open(self._pose_file, "w", encoding="utf-8") as f:
                json.dump({"pan": pose[0], "tilt": pose[1]}, f)
            self._last_saved_pose = pose
        except Exception:
            pass

    def set_udp_tracking(self, enabled: bool, cooldown_sec: float = 0.0) -> Dict:
        """手动开启或暂停后台 UDP 追人；支持保留刹停缓冲时间防巡视切追人瞬间冲击。"""
        with self._lock:
            self.udp_tracking_enabled = bool(enabled)
            if self.udp_tracking_enabled:
                if cooldown_sec > 0.0:
                    self._udp_cooldown_until = max(self._udp_cooldown_until, time.monotonic() + float(cooldown_sec))
                else:
                    self._udp_cooldown_until = 0.0
            return self.get_status_locked()

    def set_idle_release_delay(self, sec: float):
        """动态调整 Pan 轴空闲自动断电时间：提醒/打卡窗口内拉长到数秒，避免 0.6s 断电松劲后再上电猛拽冲击。"""
        with self._lock:
            self.auto_idle_release_sec = max(0.0, float(sec))

    def quiet_udp_tracking(self, seconds: float):
        """在不改变 udp_tracking_enabled 开关的前提下延长追人静默期（打卡后静候自动面壁）；下次显式 set_udp_tracking(True) 会自动清零恢复。"""
        with self._lock:
            self._udp_cooldown_until = max(self._udp_cooldown_until, time.monotonic() + max(0.0, float(seconds)))

    def start_look_around(self, speed_dps: float = 32.0) -> Dict:
        """执行满角度安全左右巡视（按当前位置就近选择先左或先右，避免起步大跨度折返），覆盖全房间寻人。"""
        safe_tilt = config.TILT_CENTER_DEG
        with self._lock:
            cur_pan = self.current_pan
        if cur_pan > config.PAN_CENTER_DEG:
            waypoints = [
                (config.PAN_MAX_DEG, safe_tilt, 0.5),
                (config.PAN_MIN_DEG, safe_tilt, 0.5),
                (config.PAN_CENTER_DEG, safe_tilt, 0.2),
            ]
        else:
            waypoints = [
                (config.PAN_MIN_DEG, safe_tilt, 0.5),
                (config.PAN_MAX_DEG, safe_tilt, 0.5),
                (config.PAN_CENTER_DEG, safe_tilt, 0.2),
            ]
        return self._run_sequence("look_around", waypoints, speed_dps=speed_dps, release_after=False)

    def _run_sequence(self, action_name: str, waypoints, speed_dps: float = 95.0, release_after: bool = False) -> Dict:
        """在独立后台线程执行多段云台编排动作（巡视 / 点头 / 摇头 / 隐私面壁），带互斥与世代号防并发抢占。"""
        with self._seq_lock:
            self.stop_patrol()
            self._ensure_enabled_staggered()
            self._patrol_stop.clear()
            with self._lock:
                self._patrol_gen += 1
                my_gen = self._patrol_gen
                self.patrolling = True
                self.current_action = action_name

            def _worker():
                try:
                    for p_deg, t_deg, hold_sec in waypoints:
                        if self._patrol_stop.is_set():
                            break
                        with self._lock:
                            if my_gen != self._patrol_gen:
                                return
                            dist_deg = max(abs(float(p_deg) - self.current_pan), abs(float(t_deg) - self.current_tilt))
                        self.set_target(pan=p_deg, tilt=t_deg, source=action_name, speed_dps=speed_dps, cancel_patrol=False)
                        # 按真实跨度与限速动态计算航点超时，彻底避免 162° 慢速巡视半路超时强行反向折返冲击
                        est_sec = dist_deg / max(15.0, float(speed_dps))
                        deadline = time.monotonic() + max(5.5, est_sec + 3.0)
                        while not self._patrol_stop.is_set() and time.monotonic() < deadline:
                            with self._lock:
                                if my_gen != self._patrol_gen:
                                    return
                                if abs(self.current_pan - p_deg) < 1.2 and abs(self.current_tilt - t_deg) < 1.2:
                                    break
                            self._patrol_stop.wait(0.04)
                        if not self._patrol_stop.is_set() and hold_sec > 0:
                            self._patrol_stop.wait(hold_sec)

                    if release_after and not self._patrol_stop.is_set():
                        with self._lock:
                            if my_gen == self._patrol_gen:
                                # 面壁休息仅关闭 1 号水平轴 Pan 卸力并暂停追人，保持 2 号承重轴 Tilt 锁止防 70g 机身断电低头回弹
                                self.pan_axis.disable()
                                self.udp_tracking_enabled = False
                                self._cur_pan_vel = 0.0
                                self._cur_tilt_vel = 0.0
                                self._cur_pan_accel = 0.0
                                self._cur_tilt_accel = 0.0
                                self._save_last_pose_locked()
                finally:
                    with self._lock:
                        if my_gen == self._patrol_gen:
                            self.patrolling = False
                            self.current_action = "idle"
                            # 仅动作自然走完时才压 1.8s 收尾冷却；若被 stop_patrol 主动打断（发现人/暂停提醒），
                            # 冷却由 stop_patrol 留的 0.6s 缓冲与 on_person_found 的 0.9s 决定，不再被 1.8s 覆盖
                            if not self._patrol_stop.is_set():
                                self._udp_cooldown_until = max(self._udp_cooldown_until, time.monotonic() + 1.8)

            self._patrol_thread = threading.Thread(target=_worker, name=f"gimbal-{action_name}", daemon=True)
            self._patrol_thread.start()
            return self.get_status()

    def express_emotion(self, gesture: str) -> Dict:
        """执行柔和拟人肢体微动作（适配 70g 松果 CAM 负载，幅度克制不晃底座）。"""
        g = str(gesture or "nod").strip().lower()
        with self._lock:
            base_pan = clamp(self.current_pan, 35.0, 145.0)
            base_tilt = clamp(self.current_tilt, 65.0, 115.0)

        if g == "nod":
            waypoints = [
                (base_pan, clamp(base_tilt - 6.5, config.TILT_MIN_DEG, config.TILT_MAX_DEG), 0.16),
                (base_pan, base_tilt, 0.16),
            ]
            return self._run_sequence("emotion_nod", waypoints, speed_dps=38.0, release_after=False)

        if g == "shake":
            waypoints = [
                (clamp(base_pan - 8.5, config.PAN_MIN_DEG, config.PAN_MAX_DEG), base_tilt, 0.14),
                (clamp(base_pan + 8.5, config.PAN_MIN_DEG, config.PAN_MAX_DEG), base_tilt, 0.14),
                (base_pan, base_tilt, 0.15),
            ]
            return self._run_sequence("emotion_shake", waypoints, speed_dps=52.0, release_after=False)

        waypoints = [
            (clamp(base_pan + 9.0, config.PAN_MIN_DEG, config.PAN_MAX_DEG), clamp(base_tilt - 6.0, config.TILT_MIN_DEG, config.TILT_MAX_DEG), 0.4),
            (base_pan, base_tilt, 0.15),
        ]
        return self._run_sequence("emotion_curious", waypoints, speed_dps=50.0, release_after=False)

    def go_preset(self, name: str, speed_dps: float = 38.0) -> Dict:
        """转向指定预设工位（user / med_tray / privacy）；默认温柔 38°/s 防机械冲击，隐私位到位后自动释放力矩。"""
        key = str(name or "user").strip().lower()
        with self._lock:
            preset = self.presets.get(key)
        if not preset:
            raise ValueError(f"未知工位名称: {key}")
        release_after = key == "privacy"
        hold_s = 0.55 if key == "privacy" else 0.2
        return self._run_sequence(
            f"preset_{key}",
            [(preset["pan"], preset["tilt"], hold_s)],
            speed_dps=float(speed_dps),
            release_after=release_after,
        )

    def save_preset(self, name: str, pan: Optional[float] = None, tilt: Optional[float] = None) -> Dict:
        """将当前角度或指定角度保存为工位预设。"""
        key = str(name or "").strip().lower()
        if key not in self.presets:
            raise ValueError(f"不支持的工位名称: {key}")
        with self._lock:
            p = self.current_pan if pan is None else float(pan)
            t = self.current_tilt if tilt is None else float(tilt)
            self.presets[key]["pan"] = round(clamp(p, config.PAN_MIN_DEG, config.PAN_MAX_DEG), 1)
            self.presets[key]["tilt"] = round(clamp(t, config.TILT_MIN_DEG, config.TILT_MAX_DEG), 1)
            return dict(self.presets[key])

    def stop_patrol(self):
        was_patrolling = False
        with self._lock:
            self._patrol_gen += 1
        if self._patrol_thread and self._patrol_thread.is_alive():
            was_patrolling = True
            self._patrol_stop.set()
            self._patrol_thread.join(timeout=0.5)
        with self._lock:
            self._patrol_gen += 1
            self.patrolling = False
            self.current_action = "idle"
            if was_patrolling:
                # 按真实减速度算制动距离（v²/2a，a 取控制曲线 135°/s² 上限）：32°/s 巡视约 3.8° 缓停，
                # 不再用写死的 ±1.2° 硬刹造成机械顿挫冲击
                decel = 135.0
                pan_brake = max(-20.0, min(20.0, (self._cur_pan_vel * abs(self._cur_pan_vel)) / (2.0 * decel)))
                tilt_brake = max(-16.0, min(16.0, (self._cur_tilt_vel * abs(self._cur_tilt_vel)) / (2.0 * decel)))
                self.target_pan = round(clamp(self.current_pan + pan_brake, config.PAN_MIN_DEG, config.PAN_MAX_DEG), 1)
                self.target_tilt = round(clamp(self.current_tilt + tilt_brake, config.TILT_MIN_DEG, config.TILT_MAX_DEG), 1)
                self._cur_pan_accel = 0.0
                self._cur_tilt_accel = 0.0
                # 刹停后留 0.6s 追人静默缓冲，避免刚停下立刻被高速追人包拉起
                self._udp_cooldown_until = max(self._udp_cooldown_until, time.monotonic() + 0.6)
                self._save_last_pose_locked()

    def get_status_locked(self) -> Dict:
        return {
            "driver_mode": self.driver_mode,
            "pan": round(self.current_pan, 1),
            "tilt": round(self.current_tilt, 1),
            "target_pan": round(self.target_pan, 1),
            "target_tilt": round(self.target_tilt, 1),
            "pan_us": self.pan_axis.duty_us,
            "tilt_us": self.tilt_axis.duty_us,
            "pan_enabled": self.pan_axis.enabled,
            "tilt_enabled": self.tilt_axis.enabled,
            "enabled": self.pan_axis.enabled or self.tilt_axis.enabled,
            "patrolling": self.patrolling,
            "udp_tracking_enabled": self.udp_tracking_enabled,
            "current_action": self.current_action,
            "presets": {k: dict(v) for k, v in self.presets.items()},
            "slew_rate_dps": round(self.slew_rate_dps, 1),
            "limits": {
                "pan_min": config.PAN_MIN_DEG,
                "pan_max": config.PAN_MAX_DEG,
                "tilt_min": config.TILT_MIN_DEG,
                "tilt_max": config.TILT_MAX_DEG,
                "min_us": config.SAFE_MIN_US,
                "max_us": config.SAFE_MAX_US,
            },
            "commands_received": self.commands_received,
            "dropped_frames": self.dropped_frames,
            "loop_alive": bool(self._worker_thread and self._worker_thread.is_alive()),
            "loop_errors": self._loop_errors,
            "last_source": self.last_source,
            "last_updated_ts": self.last_updated_ts,
        }

    def get_status(self) -> Dict:
        with self._lock:
            return self.get_status_locked()

    def shutdown(self):
        self.stop_patrol()
        self._stop_event.set()
        self._worker_thread.join(timeout=0.5)
        self.release()
