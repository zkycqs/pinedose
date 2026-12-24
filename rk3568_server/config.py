# -*- coding: utf-8 -*-
"""
PineSentry RK3568 统一后端配置模块。
所有敏感项（如飞书 Webhook）均通过环境变量注入，代码中严禁包含任何密钥。
"""

import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.path.join(BASE_DIR, "data")
SNAPSHOT_DIR = os.path.join(DATA_DIR, "snapshots")
DB_PATH = os.path.join(DATA_DIR, "pinesentry.db")

# 服务监听配置
HOST = os.environ.get("PINESENTRY_HOST", "0.0.0.0")
PORT = int(os.environ.get("PINESENTRY_PORT", "8080"))
UDP_PORT = int(os.environ.get("PINESENTRY_UDP_PORT", "8081"))

# 舵机驱动模式：auto（检测到硬件 PWM 自动启用，否则回退 mock）| pwm | mock
DRIVER_MODE = os.environ.get("PINESENTRY_DRIVER", "auto").strip().lower()

# LubanCat-2 V2 40Pin 硬件 PWM 节点（Pin 8 = PWM12_M0, Pin 10 = PWM13_M0）
PAN_PWM_CHIP = os.environ.get("PINESENTRY_PAN_CHIP", "/sys/class/pwm/pwmchip3")
TILT_PWM_CHIP = os.environ.get("PINESENTRY_TILT_CHIP", "/sys/class/pwm/pwmchip4")

# 5 项稳定性规范参数
PWM_PERIOD_NS = 20_000_000          # 50Hz 舵机周期（20ms）
SAFE_MIN_US = 600                   # 安全最小脉宽（μs，防打齿）
SAFE_MAX_US = 2400                  # 安全最大脉宽（μs，防打齿）

PAN_MIN_DEG = 9.0                   # Pan 左右软限位最小值（对应 600μs 物理防打齿极限）
PAN_MAX_DEG = 171.0                 # Pan 左右软限位最大值（对应 2400μs 物理防打齿极限）
PAN_CENTER_DEG = 90.0

TILT_MIN_DEG = 45.0                 # Tilt 上下软限位最小值
TILT_MAX_DEG = 135.0                # Tilt 上下软限位最大值
TILT_CENTER_DEG = 90.0

STAGGER_DELAY_SEC = float(os.environ.get("PINESENTRY_STAGGER_SEC", "0.4"))   # 错峰归中间隔（400ms）
SLEW_RATE_DPS = float(os.environ.get("PINESENTRY_SLEW_DPS", "90.0"))         # 最大角速度（°/s）
CONTROL_LOOP_HZ = 50.0                                                       # 控制斜坡刷新频率

# 省流统计估算口径（按单帧高清图送入视觉多模态大模型约消耗 ~850 tokens 估算）
ESTIMATED_TOKENS_PER_FRAME = int(os.environ.get("PINESENTRY_TOKENS_PER_FRAME", "850"))

# 飞书自定义机器人 Webhook（可选，通过环境变量配置）
FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
