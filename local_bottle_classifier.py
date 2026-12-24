# -*- coding: utf-8 -*-
"""
PineDose 本地毫秒级药瓶初判器（方案 2 v2：严格排除暖光皮肤误报）。
基于真机松果 CAM 实测标定：
- 室内暖光手指皮肤：H≈15°~35°, S≈0.40~0.58 -> 严格排除在橙黄之外，彻底杜绝空手/举手误触发摇头爆冲！
- 唯一白名单正确药瓶（葡萄糖酸锌片）：底部深绿横条 H∈[76°,155°], S>=0.20, V∈[0.16,0.75] + 白瓶盖/白瓶身 -> 秒判 open_med
- 橙黄标签错药瓶（Vitamin D3 太阳图案）：高亮金黄 H∈[36°,54°], S>=0.52, V>=0.48 + 白瓶身 + 无绿条 -> 秒判 wrong_bottle
- 其他（空手、水杯、暗光模糊瓶）-> unsure，交由云端 MiniCPM-V-4.7-35B-A3B 兜底复核。
"""

import io
import time
from typing import Dict

import numpy as np
from PIL import Image


def _extract_features(roi: Image.Image) -> Dict[str, float]:
    arr = np.asarray(roi.resize((128, 128), Image.BILINEAR), dtype=np.float32) / 255.0
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    diff = mx - mn
    s = np.where(mx > 1e-5, diff / np.maximum(mx, 1e-5), 0.0)
    v = mx

    h = np.zeros_like(mx)
    m = diff > 1e-5
    mr = m & (mx == r)
    mg = m & (mx == g)
    mb = m & (mx == b)
    h[mr] = (60.0 * ((g[mr] - b[mr]) / diff[mr])) % 360.0
    h[mg] = 60.0 * ((b[mg] - r[mg]) / diff[mg]) + 120.0
    h[mb] = 60.0 * ((r[mb] - g[mb]) / diff[mb]) + 240.0

    # 1. 纯亮金黄/深橙黄（H >= 36° 严格避开暖光手掌皮肤 H=15°~35°！）
    pure_yellow_orange = (h >= 36.0) & (h <= 55.0) & (s >= 0.52) & (v >= 0.48)
    # 2. 深绿横条（正确药瓶唯一强特征：H=76°~155°，皮肤与木桌绝对不可能落入此区间）
    green_band = (h >= 76.0) & (h <= 155.0) & (s >= 0.20) & (v >= 0.16) & (v <= 0.78)
    # 3. 白色/浅灰白瓶盖与瓶身
    white_body = (s <= 0.16) & (v >= 0.54)

    return {
        "yellow": float(pure_yellow_orange.mean()),
        "green": float(green_band.mean()),
        "white": float(white_body.mean()),
    }


def classify_hand_crop_jpeg(crop_jpeg_bytes: bytes, full_jpeg_bytes: bytes = None) -> Dict:
    """结合手部特写（以及可选全景中下部胸前持物区）执行 0 皮肤误报的本地毫秒级双瓶初判。"""
    t0 = time.monotonic()
    candidates = []
    if crop_jpeg_bytes:
        try:
            im = Image.open(io.BytesIO(crop_jpeg_bytes)).convert("RGB")
            w, h0 = im.size
            candidates.append(im.crop((int(w * 0.05), int(h0 * 0.05), int(w * 0.95), int(h0 * 0.95))))
        except Exception:
            pass
    # 同步扫描全景画面下半中央区域（防止手腕裁剪框偏右截漏瓶身底部绿条）
    if full_jpeg_bytes:
        try:
            fim = Image.open(io.BytesIO(full_jpeg_bytes)).convert("RGB")
            fw, fh = fim.size
            candidates.append(fim.crop((int(fw * 0.22), int(fh * 0.35), int(fw * 0.85), int(fh * 0.98))))
        except Exception:
            pass

    if not candidates:
        return {
            "action": "unsure",
            "confidence": 0.0,
            "observed_item": "",
            "reason": "无有效图像",
            "metrics": {"elapsed_ms": 0},
        }

    feats = [_extract_features(c) for c in candidates]
    # 绿条特征取各视角最大值（只要在手部或胸前看到明显绿条+白瓶身，就认出蓝绿正确药瓶）
    p_green = max(f["green"] for f in feats)
    p_white = max(f["white"] for f in feats)
    # 金黄错药标仅看手部特写（避免全景背景杂物干扰）
    p_yellow = feats[0]["yellow"]
    p_hand_white = feats[0]["white"]
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    metrics = {
        "yellow": round(p_yellow * 100.0, 2),
        "green": round(p_green * 100.0, 2),
        "white": round(p_white * 100.0, 2),
        "elapsed_ms": elapsed_ms,
    }

    # 规则 A（最高优先级）：蓝绿正确药瓶（有明显深绿横条 + 白色瓶身/瓶盖）
    if p_green >= 0.008 and p_white >= 0.08:
        conf = min(0.98, 0.78 + p_green * 6.0)
        return {
            "action": "open_med",
            "confidence": round(conf, 2),
            "observed_item": "蓝绿标签正确药瓶（葡萄糖酸锌片）",
            "reason": f"端侧{elapsed_ms}ms秒判：深绿标+白瓶(绿{metrics['green']}%/白{metrics['white']}%)",
            "metrics": metrics,
        }

    # 规则 B（严格防皮肤误报）：橙黄错药瓶（必须纯亮金黄 H>=36° + 强白瓶身 + 无绿条）
    if p_yellow >= 0.014 and p_hand_white >= 0.12 and p_green < 0.002:
        conf = min(0.96, 0.75 + p_yellow * 6.0)
        return {
            "action": "wrong_bottle",
            "confidence": round(conf, 2),
            "observed_item": "橙黄标签错药瓶",
            "reason": f"端侧{elapsed_ms}ms秒判：亮金黄标+白瓶(黄{metrics['yellow']}%/白{round(p_hand_white*100,1)}%)",
            "metrics": metrics,
        }

    return {
        "action": "unsure",
        "confidence": 0.0,
        "observed_item": "",
        "reason": f"端侧{elapsed_ms}ms转云端复核(绿{metrics['green']}%/黄{metrics['yellow']}%/白{metrics['white']}%)",
        "metrics": metrics,
    }
