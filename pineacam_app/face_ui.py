# -*- coding: utf-8 -*-
"""
PineDose 松果 CAM 机身小屏拟人灵动大眼睛表情渲染器（纯 MaixPy image 硬件绘制，< 3ms/帧）。

支持 5 种实时联动表情：
- normal   : 发光青蓝电子大眼，眼球随人脸坐标实时转动 + 定时自然眨眼
- searching: 好奇大眼左右扫视张望 + 琥珀色横幅 SEARCHING
- happy    : 翠绿弯弯开心笑眼 (^ ^) + 粉色腮红 + GOOD JOB!
- alert    : 鲜红警报斜眉眼 (> <) + 红色警报框 WRONG MED!
- sleep    : 温柔淡紫闭合睡眼 (- -) + 呼吸感 Zzz + PRIVACY SLEEP
"""

import math
import time as pytime
from maix import image


# 预设配色（高对比度深黑底 + 霓虹发亮眼）
COL_BG = image.Color.from_rgb(6, 10, 18)
COL_CYAN = image.Color.from_rgb(56, 224, 255)
COL_CYAN_DIM = image.Color.from_rgb(18, 92, 128)
COL_GREEN = image.Color.from_rgb(34, 235, 138)
COL_RED = image.Color.from_rgb(255, 68, 88)
COL_AMBER = image.Color.from_rgb(255, 188, 42)
COL_PURPLE = image.Color.from_rgb(167, 139, 250)
COL_PINK = image.Color.from_rgb(244, 114, 182)
COL_WHITE = image.Color.from_rgb(248, 250, 252)
COL_MUTED = image.Color.from_rgb(100, 116, 139)


class RobotFaceRenderer:
    """在 640x480 画布上绘制 60fps 丝滑拟人机器人大眼睛，点击屏幕可随时切回实景。"""

    def __init__(self, width: int = 640, height: int = 480):
        self.w = int(width)
        self.h = int(height)
        self._canvas = image.Image(self.w, self.h, image.Format.FMT_RGB888)
        self._next_blink_ts = pytime.monotonic() + 3.0
        self._blink_end_ts = 0.0
        self._gaze_x = 0.0
        self._gaze_y = 0.0

    def _draw_rounded_eye(self, img, cx: int, cy: int, rw: int, rh: int, col):
        """用重叠圆角矩形 + 圆绘制精致发光电子眼。"""
        r = min(rw // 2, rh // 2, 34)
        x0 = cx - rw // 2
        y0 = cy - rh // 2
        if rh <= 18:
            img.draw_rect(x0, cy - max(4, rh // 2), rw, max(8, rh), color=col, thickness=-1)
            return
        # 中心十字矩形
        img.draw_rect(x0 + r, y0, rw - 2 * r, rh, color=col, thickness=-1)
        img.draw_rect(x0, y0 + r, rw, rh - 2 * r, color=col, thickness=-1)
        # 四个圆角
        img.draw_circle(x0 + r, y0 + r, r, color=col, thickness=-1)
        img.draw_circle(x0 + rw - r, y0 + r, r, color=col, thickness=-1)
        img.draw_circle(x0 + r, y0 + rh - r, r, color=col, thickness=-1)
        img.draw_circle(x0 + rw - r, y0 + rh - r, r, color=col, thickness=-1)

    def render(
        self,
        mood: str = "normal",
        target_cx: float = 0.5,
        target_cy: float = 0.5,
        detected: bool = False,
        status_text: str = "",
    ):
        """渲染一帧机器人表情脸，返回可直出 disp.show() 的 image.Image。"""
        now = pytime.monotonic()
        img = self._canvas
        img.draw_rect(0, 0, self.w, self.h, color=COL_BG, thickness=-1)

        # 平滑眼球视线追踪（镜像自然感：人在画面左边时机器人向左看）
        if mood == "searching":
            want_gx = math.sin(now * 2.6) * 44.0
            want_gy = -8.0
        elif detected and mood == "normal":
            want_gx = max(-42.0, min(42.0, (0.5 - target_cx) * 115.0))
            want_gy = max(-30.0, min(30.0, (target_cy - 0.5) * 90.0))
        else:
            want_gx = 0.0
            want_gy = 0.0
        self._gaze_x = self._gaze_x * 0.72 + want_gx * 0.28
        self._gaze_y = self._gaze_y * 0.72 + want_gy * 0.28

        # 自然眨眼动画（仅 normal / searching）
        blink_scale = 1.0
        if mood in ("normal", "searching"):
            if now >= self._next_blink_ts and self._blink_end_ts <= now:
                self._blink_end_ts = now + 0.16
                self._next_blink_ts = now + 3.2 + (now % 2.1)
            if now < self._blink_end_ts:
                prog = (self._blink_end_ts - now) / 0.16
                blink_scale = max(0.08, abs(prog - 0.5) * 2.0)

        lx = int(self.w * 0.30 + self._gaze_x)
        rx = int(self.w * 0.70 + self._gaze_x)
        ey = int(self.h * 0.45 + self._gaze_y)

        if mood == "happy":
            # 翠绿弯弯开心笑眼 (^ ^) + 粉色腮红
            for cx in (lx, rx):
                img.draw_line(cx - 56, ey + 24, cx, ey - 32, color=COL_GREEN, thickness=14)
                img.draw_line(cx, ey - 32, cx + 56, ey + 24, color=COL_GREEN, thickness=14)
                img.draw_circle(cx - 56, ey + 24, 7, color=COL_GREEN, thickness=-1)
                img.draw_circle(cx + 56, ey + 24, 7, color=COL_GREEN, thickness=-1)
                img.draw_circle(cx, ey - 32, 7, color=COL_GREEN, thickness=-1)
                # 腮红
                img.draw_circle(cx, ey + 72, 16, color=COL_PINK, thickness=-1)
            # 微笑小嘴
            img.draw_line(self.w // 2 - 34, ey + 84, self.w // 2, ey + 104, color=COL_GREEN, thickness=8)
            img.draw_line(self.w // 2, ey + 104, self.w // 2 + 34, ey + 84, color=COL_GREEN, thickness=8)
            banner_col = COL_GREEN
            banner_txt = status_text or "GOOD JOB! CHECKED IN"

        elif mood == "alert":
            # 鲜红警报斜眉叉叉眼 (> <) + 闪烁红框
            if int(now * 6) % 2 == 0:
                img.draw_rect(8, 8, self.w - 16, self.h - 16, color=COL_RED, thickness=8)
            # 左眼 >
            img.draw_line(lx - 48, ey - 36, lx + 38, ey, color=COL_RED, thickness=14)
            img.draw_line(lx + 38, ey, lx - 48, ey + 36, color=COL_RED, thickness=14)
            # 右眼 <
            img.draw_line(rx + 48, ey - 36, rx - 38, ey, color=COL_RED, thickness=14)
            img.draw_line(rx - 38, ey, rx + 48, ey + 36, color=COL_RED, thickness=14)
            # 警报波浪嘴
            img.draw_rect(self.w // 2 - 42, ey + 86, 84, 14, color=COL_RED, thickness=-1)
            banner_col = COL_RED
            banner_txt = status_text or "WRONG BOTTLE! STOP"

        elif mood == "sleep":
            # 温柔淡紫闭合睡眼 (- -) + 呼吸漂浮 Zzz
            dy = int(math.sin(now * 1.8) * 6)
            for cx in (lx, rx):
                img.draw_rect(cx - 58, ey + dy, 116, 14, color=COL_PURPLE, thickness=-1)
                img.draw_circle(cx - 58, ey + dy + 7, 7, color=COL_PURPLE, thickness=-1)
                img.draw_circle(cx + 58, ey + dy + 7, 7, color=COL_PURPLE, thickness=-1)
            img.draw_string(self.w - 150, 74 + dy, "Z", color=COL_PURPLE, scale=2.2, thickness=3)
            img.draw_string(self.w - 110, 48 - dy, "z", color=COL_PURPLE, scale=1.7, thickness=2)
            img.draw_string(self.w - 82, 30 + dy, "z", color=COL_MUTED, scale=1.3, thickness=2)
            banner_col = COL_PURPLE
            banner_txt = status_text or "PRIVACY SLEEP MODE"

        else:
            # normal / searching：发光圆角电子大眼睛 + 白色灵动高光
            eye_col = COL_AMBER if mood == "searching" else COL_CYAN
            eh = max(14, int(136 * blink_scale))
            ew = 116
            for cx in (lx, rx):
                self._draw_rounded_eye(img, cx, ey, ew, eh, eye_col)
                if blink_scale > 0.45:
                    # 灵动高光点
                    img.draw_circle(cx + 22, ey - 26, 16, color=COL_WHITE, thickness=-1)
                    img.draw_circle(cx - 18, ey + 28, 7, color=COL_WHITE, thickness=-1)
            # 淡淡微笑小弧线
            if mood == "normal":
                img.draw_line(self.w // 2 - 22, ey + 96, self.w // 2, ey + 106, color=COL_CYAN_DIM, thickness=6)
                img.draw_line(self.w // 2, ey + 106, self.w // 2 + 22, ey + 96, color=COL_CYAN_DIM, thickness=6)
            banner_col = COL_AMBER if mood == "searching" else COL_CYAN
            banner_txt = status_text or ("SEARCHING FOR YOU..." if mood == "searching" else "PINEDOSE GUARDING")

        # 底部状态条 + 触屏切实景提示
        img.draw_rect(0, self.h - 54, self.w, 54, color=image.Color.from_rgb(14, 21, 36), thickness=-1)
        img.draw_line(0, self.h - 54, self.w, self.h - 54, color=banner_col, thickness=2)
        img.draw_string(22, self.h - 38, banner_txt[:34], color=banner_col, scale=1.35, thickness=2)
        img.draw_string(self.w - 148, self.h - 36, "TAP: CAM", color=COL_MUTED, scale=1.1, thickness=2)
        return img
