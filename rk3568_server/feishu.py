# -*- coding: utf-8 -*-
"""
飞书自定义机器人卡片告警推送模块（基于 Python 标准库 urllib，无外部依赖）。
"""

import json
import urllib.error
import urllib.request
from typing import Dict, Optional

import config


def build_feishu_card(event: Dict, summary: Dict) -> Dict:
    """构造飞书交互式消息卡片。"""
    severity = str(event.get("severity", "info")).lower()
    if severity in ("critical", "high", "alert") or event.get("confirmed"):
        template = "red"
        badge = "🚨 异常确认告警"
    elif severity == "warning":
        template = "orange"
        badge = "⚠️ 哨兵提醒"
    else:
        template = "green"
        badge = "✅ 哨兵记录"

    content_md = (
        f"**事件类型**：{event.get('event_type', '未知')}\n"
        f"**触发来源**：{event.get('source', 'pineacam')}\n"
        f"**端侧初筛**：{event.get('local_summary', '-')}\n"
        f"**大模型复核**：{event.get('vlm_verdict', '-')}\n"
        f"**当前云台姿态**：Pan `{event.get('pan', 90)}°` / Tilt `{event.get('tilt', 90)}°`\n"
        f"**省流统计**：本地 0-Token 守门 `{summary.get('local_frames', 0)}` 帧 ｜ "
        f"Token 节省率 **`{summary.get('token_saving_rate', 100.0)}%`**\n"
        f"**时间**：{event.get('created_at', '-')}"
    )

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"PineSentry · {badge}"},
                "template": template,
            },
            "elements": [
                {"tag": "markdown", "content": content_md},
            ],
        },
    }


def send_feishu_alert(event: Dict, summary: Dict, webhook_url: Optional[str] = None, timeout: float = 5.0) -> Dict:
    """发送飞书告警卡片；未配置 Webhook 时安全跳过并返回原因。"""
    url = (webhook_url or config.FEISHU_WEBHOOK_URL).strip()
    if not url:
        return {"sent": False, "reason": "未配置 FEISHU_WEBHOOK_URL"}

    payload = build_feishu_card(event, summary)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_text = resp.read().decode("utf-8", errors="replace")
            return {"sent": resp.status == 200, "status": resp.status, "response": resp_text[:200]}
    except urllib.error.URLError as exc:
        return {"sent": False, "reason": str(exc)}
    except Exception as exc:
        return {"sent": False, "reason": str(exc)}
