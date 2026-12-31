# -*- coding: utf-8 -*-
"""
PineDose「眼见为实」服药与微健康督导核心业务模块（SQLite 持久化）。

核心防呆闭环：
1. 药盒/补剂/喝水计划管理（支持 OCR/VLM 一照自动建计划）；
2. 防吃错药核验（校验瓶身外观特征与当前计划是否一致）；
3. 防糊涂重吃拦截（同药品在防重吃冷却窗口内自动拦阻并报出上次服药证据时间）；
4. 眼见为实视觉打卡（必须亲眼确认吞咽/饮水才记为完成并留存抓拍证据）；
5. 随时语音自查“我今天吃过药了吗 / 喝了几杯水”。
"""

import datetime
import os
import sqlite3
import threading
from typing import Dict, List, Optional

import config


DEFAULT_PLANS = [
    {
        "name": "日常降压药",
        "category": "medicine",
        "dosage": "每日 2 次 · 每次 1 片（饭后温水送服）",
        "bottle_hint": "白色药瓶 / 白色瓶盖",
        "schedule_times": "08:30,19:30",
        "daily_target": 2,
        "dup_guard_minutes": 180,
    },
    {
        "name": "睡前降脂药",
        "category": "medicine",
        "dosage": "每晚睡前 · 每次 1 片",
        "bottle_hint": "深色小药瓶 / 药盒",
        "schedule_times": "21:30",
        "daily_target": 1,
        "dup_guard_minutes": 360,
    },
    {
        "name": "日常主动喝水",
        "category": "water",
        "dosage": "每次至少喝 150ml 温水",
        "bottle_hint": "桌面保温杯 / 玻璃水杯",
        "schedule_times": "09:30,11:00,14:00,15:30,17:00,19:00,20:30,21:30",
        "daily_target": 8,
        "dup_guard_minutes": 15,
    },
]


class PineDoseManager:
    """线程安全的 PineDose 日程、防呆核验与视觉证据管理器。"""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or config.DB_PATH
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _now() -> datetime.datetime:
        return datetime.datetime.now()

    @staticmethod
    def _today_str() -> str:
        return datetime.datetime.now().strftime("%Y-%m-%d")

    @staticmethod
    def _now_str() -> str:
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _init_db(self):
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS med_plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    category TEXT NOT NULL DEFAULT 'medicine',
                    dosage TEXT NOT NULL DEFAULT '',
                    bottle_hint TEXT NOT NULL DEFAULT '',
                    schedule_times TEXT NOT NULL DEFAULT '',
                    daily_target INTEGER NOT NULL DEFAULT 1,
                    dup_guard_minutes INTEGER NOT NULL DEFAULT 180,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS intake_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date_str TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    plan_id INTEGER,
                    plan_name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'medicine',
                    status TEXT NOT NULL,
                    observed_bottle TEXT NOT NULL DEFAULT '',
                    vlm_verdict TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    feishu_sent INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gimbal_presets (
                    name TEXT PRIMARY KEY,
                    pan REAL NOT NULL,
                    tilt REAL NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            count = conn.execute("SELECT COUNT(*) AS c FROM med_plans").fetchone()["c"]
            if count == 0:
                now = self._now_str()
                for item in DEFAULT_PLANS:
                    conn.execute(
                        """
                        INSERT INTO med_plans (
                            name, category, dosage, bottle_hint, schedule_times,
                            daily_target, dup_guard_minutes, active, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                        """,
                        (
                            item["name"],
                            item["category"],
                            item["dosage"],
                            item["bottle_hint"],
                            item["schedule_times"],
                            item["daily_target"],
                            item["dup_guard_minutes"],
                            now,
                        ),
                    )
            conn.commit()

    def load_presets(self) -> Dict[str, Dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT name, pan, tilt, label FROM gimbal_presets").fetchall()
        return {r["name"]: {"pan": float(r["pan"]), "tilt": float(r["tilt"]), "label": r["label"]} for r in rows}

    def save_preset(self, name: str, pan: float, tilt: float, label: str = ""):
        now = self._now_str()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO gimbal_presets (name, pan, tilt, label, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET pan=excluded.pan, tilt=excluded.tilt, updated_at=excluded.updated_at
                """,
                (name, float(pan), float(tilt), label, now),
            )
            conn.commit()

    def add_or_update_plan(
        self,
        name: str,
        category: str = "medicine",
        dosage: str = "",
        bottle_hint: str = "",
        schedule_times: str = "09:00",
        daily_target: int = 1,
        dup_guard_minutes: int = 180,
    ) -> Dict:
        """新增或更新服药/补剂计划（支持 OCR 拍药盒自动入库）。"""
        name = str(name).strip()
        if not name:
            raise ValueError("计划名称不能为空")
        now = self._now_str()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO med_plans (
                    name, category, dosage, bottle_hint, schedule_times,
                    daily_target, dup_guard_minutes, active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(name) DO UPDATE SET
                    category=excluded.category,
                    dosage=excluded.dosage,
                    bottle_hint=excluded.bottle_hint,
                    schedule_times=excluded.schedule_times,
                    daily_target=excluded.daily_target,
                    dup_guard_minutes=excluded.dup_guard_minutes,
                    active=1
                """,
                (
                    name,
                    str(category or "medicine").strip(),
                    str(dosage or "").strip(),
                    str(bottle_hint or "").strip(),
                    str(schedule_times or "").strip(),
                    max(1, int(daily_target)),
                    max(0, int(dup_guard_minutes)),
                    now,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM med_plans WHERE name = ?", (name,)).fetchone()
        return dict(row)

    def delete_plan(self, plan_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM med_plans WHERE id = ?", (int(plan_id),))
            conn.commit()
            return cur.rowcount > 0

    def _find_plan_locked(self, conn: sqlite3.Connection, plan_name: str, plan_id: Optional[int] = None):
        if plan_id is not None:
            row = conn.execute("SELECT * FROM med_plans WHERE id = ?", (int(plan_id),)).fetchone()
            if row:
                return row
        if plan_name:
            row = conn.execute("SELECT * FROM med_plans WHERE name = ?", (plan_name,)).fetchone()
            if row:
                return row
            row = conn.execute("SELECT * FROM med_plans WHERE name LIKE ? LIMIT 1", (f"%{plan_name}%",)).fetchone()
            if row:
                return row
        return None

    def verify_intake(
        self,
        plan_name: str = "",
        plan_id: Optional[int] = None,
        observed_bottle: str = "",
        bottle_mismatch: bool = False,
        swallowed: bool = True,
        vlm_verdict: str = "",
        image_url: str = "",
        bypass_dup_guard: bool = False,
    ) -> Dict:
        """
        执行「眼见为实」核心核验逻辑：
        - 情况 A：bottle_mismatch=True -> 触发「防吃错药拦阻」，返回 action='shake'
        - 情况 B：同药在 dup_guard_minutes 内已核验过 -> 触发「防重吃拦阻」，返回 action='shake'
        - 情况 C：swallowed=False -> 提示尚未亲眼看到吞咽/喝水，不计入完成
        - 情况 D：核验通过 -> 写入 verified 证据，返回 action='nod'（开心点头表扬）
        """
        today = self._today_str()
        now_dt = self._now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        with self._lock, self._connect() as conn:
            plan = self._find_plan_locked(conn, plan_name.strip(), plan_id=plan_id)
            p_id = plan["id"] if plan else None
            p_name = plan["name"] if plan else (plan_name.strip() or "临时服药/饮水")
            p_cat = plan["category"] if plan else "medicine"
            p_hint = plan["bottle_hint"] if plan else ""
            dup_min = int(plan["dup_guard_minutes"]) if plan else 180

            # 1. 防吃错药核验
            if bottle_mismatch:
                verdict = vlm_verdict or (
                    f"防吃错拦阻：检测到手中物品为「{observed_bottle or '非目标药瓶'}」，"
                    f"与计划「{p_name}」特征（{p_hint or '指定瓶身'}）不符，已语音叫停！"
                )
                cur = conn.execute(
                    """
                    INSERT INTO intake_logs (
                        date_str, created_at, plan_id, plan_name, category,
                        status, observed_bottle, vlm_verdict, image_url, feishu_sent
                    ) VALUES (?, ?, ?, ?, ?, 'wrong_bottle_blocked', ?, ?, ?, 0)
                    """,
                    (today, now_str, p_id, p_name, p_cat, observed_bottle, verdict, image_url),
                )
                conn.commit()
                return {
                    "ok": True,
                    "status": "wrong_bottle_blocked",
                    "action": "shake",
                    "confirmed": False,
                    "message": "拿错啦，换蓝绿瓶！",
                    "log_id": cur.lastrowid,
                    "vlm_verdict": verdict,
                    "plan_name": p_name,
                    "category": p_cat,
                }

            # 2. 防糊涂重吃检查（跨零点生效：不再按 date_str 过滤，避免 23:50 服药后 00:10 重吃漏拦）
            if not bypass_dup_guard and dup_min > 0:
                last_ok = conn.execute(
                    """
                    SELECT created_at FROM intake_logs
                    WHERE plan_name = ? AND status = 'verified'
                    ORDER BY id DESC LIMIT 1
                    """,
                    (p_name,),
                ).fetchone()
                if last_ok:
                    last_dt = datetime.datetime.strptime(last_ok["created_at"], "%Y-%m-%d %H:%M:%S")
                    diff_min = (now_dt - last_dt).total_seconds() / 60.0
                    if 0 <= diff_min < dup_min:
                        last_hm = last_dt.strftime("%H:%M")
                        day_tag = "今日" if last_dt.strftime("%Y-%m-%d") == today else "昨晚"
                        verdict = vlm_verdict or (
                            f"防重吃拦阻：{day_tag} {last_hm}（约 {int(diff_min)} 分钟前）已视觉核验服用过「{p_name}」，"
                            f"冷却保护 {dup_min} 分钟内禁止重复服用。"
                        )
                        cur = conn.execute(
                            """
                            INSERT INTO intake_logs (
                                date_str, created_at, plan_id, plan_name, category,
                                status, observed_bottle, vlm_verdict, image_url, feishu_sent
                            ) VALUES (?, ?, ?, ?, ?, 'duplicate_blocked', ?, ?, ?, 0)
                            """,
                            (today, now_str, p_id, p_name, p_cat, observed_bottle, verdict, image_url),
                        )
                        conn.commit()
                        return {
                            "ok": True,
                            "status": "duplicate_blocked",
                            "action": "shake",
                            "confirmed": False,
                            "message": "刚吃过啦，别重复吃。",
                            "log_id": cur.lastrowid,
                            "vlm_verdict": verdict,
                            "plan_name": p_name,
                            "category": p_cat,
                        }

            # 3. 尚未亲眼看到吞咽/喝水
            if not swallowed:
                return {
                    "ok": True,
                    "status": "pending_swallow",
                    "action": "curious",
                    "confirmed": False,
                    "message": "拿对了，请喝水送服。",
                    "log_id": None,
                    "vlm_verdict": "等待亲眼确认吞咽/饮水动作",
                    "plan_name": p_name,
                    "category": p_cat,
                }

            # 4. 眼见为实核验通过！
            verdict = vlm_verdict or (
                f"眼见为实核验通过：已亲眼确认完成「{p_name}」"
                + (f"（核对外观：{observed_bottle}）" if observed_bottle else "")
                + "，证据已存档。"
            )
            cur = conn.execute(
                """
                INSERT INTO intake_logs (
                    date_str, created_at, plan_id, plan_name, category,
                    status, observed_bottle, vlm_verdict, image_url, feishu_sent
                ) VALUES (?, ?, ?, ?, ?, 'verified', ?, ?, ?, 0)
                """,
                (today, now_str, p_id, p_name, p_cat, observed_bottle, verdict, image_url),
            )
            conn.commit()
            return {
                "ok": True,
                "status": "verified",
                "action": "nod",
                "confirmed": True,
                "message": "吃药打卡成功！",
                "log_id": cur.lastrowid,
                "vlm_verdict": verdict,
                "plan_name": p_name,
                "category": p_cat,
            }

    def mark_log_feishu_sent(self, log_id: Optional[int], sent: bool = True) -> bool:
        """真实落库更新 intake_logs.feishu_sent 状态，杜绝写死 0。"""
        if not log_id:
            return False
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE intake_logs SET feishu_sent = ? WHERE id = ?",
                (1 if sent else 0, int(log_id)),
            )
            conn.commit()
            return cur.rowcount > 0

    def get_dashboard_data(self) -> Dict:
        """返回大屏与语音自查所需的完整今日计划、进度与防呆统计。"""
        today = self._today_str()
        with self._lock, self._connect() as conn:
            plans = [dict(r) for r in conn.execute("SELECT * FROM med_plans WHERE active = 1 ORDER BY id ASC").fetchall()]
            today_logs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM intake_logs WHERE date_str = ? ORDER BY id DESC",
                    (today,),
                ).fetchall()
            ]
            recent_logs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM intake_logs ORDER BY id DESC LIMIT 25"
                ).fetchall()
            ]

        verified_counts: Dict[str, int] = {}
        last_verified_time: Dict[str, str] = {}
        wrong_blocked = 0
        dup_blocked = 0

        for log in today_logs:
            st = log["status"]
            pname = log["plan_name"]
            if st == "verified":
                verified_counts[pname] = verified_counts.get(pname, 0) + 1
                if pname not in last_verified_time:
                    last_verified_time[pname] = log["created_at"][11:16]
            elif st == "wrong_bottle_blocked":
                wrong_blocked += 1
            elif st == "duplicate_blocked":
                dup_blocked += 1

        med_done = 0
        med_target = 0
        water_done = 0
        water_target = 0

        enriched_plans = []
        for p in plans:
            done_cnt = verified_counts.get(p["name"], 0)
            target_cnt = int(p["daily_target"])
            if p["category"] == "water":
                water_done += done_cnt
                water_target += target_cnt
            else:
                med_done += min(done_cnt, target_cnt)
                med_target += target_cnt

            enriched_plans.append(
                {
                    **p,
                    "today_done": done_cnt,
                    "completed": done_cnt >= target_cnt,
                    "last_verified_hm": last_verified_time.get(p["name"], ""),
                }
            )

        return {
            "date": today,
            "med_done": med_done,
            "med_target": max(1, med_target) if med_target == 0 and enriched_plans else med_target,
            "water_done": water_done,
            "water_target": water_target or 8,
            "wrong_bottle_blocked": wrong_blocked,
            "duplicate_blocked": dup_blocked,
            "total_blocked": wrong_blocked + dup_blocked,
            "plans": enriched_plans,
            "logs": recent_logs,
        }

    def build_voice_history_reply(self) -> str:
        """生成适合 MiniCPM-o 5 直接口播的「我今天吃过药了吗」回答文本。"""
        d = self.get_dashboard_data()
        done_parts = []
        todo_parts = []
        for p in d["plans"]:
            if p["category"] == "water":
                continue
            if p["today_done"] > 0:
                done_parts.append(f"{p['name']}已吃{p['today_done']}次（最近在{p['last_verified_hm']}）")
            if not p["completed"]:
                rem = p["daily_target"] - p["today_done"]
                todo_parts.append(f"{p['name']}还差{rem}次")

        reply = f"今天你喝了{d['water_done']}杯水（目标{d['water_target']}杯）。"
        if done_parts:
            reply += "已视觉确认服用的有：" + "、".join(done_parts) + "。"
        else:
            reply += "今天还没有服药打卡记录。"
        if todo_parts:
            reply += "待完成：" + "、".join(todo_parts) + "。"
        else:
            reply += "今日服药计划已全部完成！"
        return reply

    def get_weekly_report(self, days: int = 7) -> Dict:
        """纯本地 SQLite 近 N 天依从性统计记忆（服药按时率、平均延迟、喝水达标天数、防呆拦阻汇总）。"""
        n_days = max(1, min(30, int(days or 7)))
        now_dt = self._now()
        date_list = [
            (now_dt - datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(n_days - 1, -1, -1)
        ]
        start_date = date_list[0]
        end_date = date_list[-1]

        with self._lock, self._connect() as conn:
            plans = [dict(r) for r in conn.execute("SELECT * FROM med_plans WHERE active = 1 ORDER BY id ASC").fetchall()]
            logs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM intake_logs WHERE date_str >= ? AND date_str <= ? ORDER BY id ASC",
                    (start_date, end_date),
                ).fetchall()
            ]

        med_daily_target = sum(int(p["daily_target"]) for p in plans if p["category"] != "water")
        water_daily_target = sum(int(p["daily_target"]) for p in plans if p["category"] == "water") or 8
        plan_sched_map: Dict[str, List[int]] = {}
        for p in plans:
            mins = []
            for t in str(p.get("schedule_times", "")).split(","):
                t = t.strip()
                if ":" in t:
                    try:
                        hh, mm = map(int, t.split(":", 1))
                        mins.append(hh * 60 + mm)
                    except Exception:
                        pass
            plan_sched_map[p["name"]] = mins

        by_day: Dict[str, Dict] = {}
        for d_str in date_list:
            by_day[d_str] = {
                "date": d_str,
                "label": d_str[5:].replace("-", "/"),
                "med_done_by_plan": {},
                "water_done": 0,
                "wrong_blocked": 0,
                "dup_blocked": 0,
                "delays": [],
            }

        for lg in logs:
            d_str = lg.get("date_str", "")
            if d_str not in by_day:
                continue
            bucket = by_day[d_str]
            st = lg.get("status", "")
            cat = lg.get("category", "medicine")
            pname = lg.get("plan_name", "")
            if st == "verified":
                if cat == "water":
                    bucket["water_done"] += 1
                else:
                    bucket["med_done_by_plan"][pname] = bucket["med_done_by_plan"].get(pname, 0) + 1
                    # 计算实际服药与最近计划时间的延迟（分钟）
                    scheds = plan_sched_map.get(pname) or []
                    if scheds and len(str(lg.get("created_at", ""))) >= 16:
                        try:
                            hm = str(lg["created_at"])[11:16]
                            ah, am = map(int, hm.split(":"))
                            act_m = ah * 60 + am
                            nearest_diff = min((act_m - sm for sm in scheds), key=lambda x: abs(x))
                            if -120 <= nearest_diff <= 360:
                                bucket["delays"].append(nearest_diff)
                        except Exception:
                            pass
            elif st == "wrong_bottle_blocked":
                bucket["wrong_blocked"] += 1
            elif st == "duplicate_blocked":
                bucket["dup_blocked"] += 1

        daily_items = []
        total_med_done = 0
        total_med_target = 0
        total_water_done = 0
        total_wrong = 0
        total_dup = 0
        water_goal_days = 0
        all_delays: List[int] = []

        plan_target_map = {p["name"]: int(p["daily_target"]) for p in plans if p["category"] != "water"}
        for d_str in date_list:
            b = by_day[d_str]
            day_med_done = 0
            for pn, cnt in b["med_done_by_plan"].items():
                cap = plan_target_map.get(pn, cnt)
                day_med_done += min(cnt, cap)
            day_med_target = med_daily_target
            med_rate = round(100.0 * day_med_done / day_med_target, 1) if day_med_target > 0 else 0.0
            water_rate = round(min(100.0, 100.0 * b["water_done"] / water_daily_target), 1) if water_daily_target > 0 else 0.0
            if b["water_done"] >= water_daily_target:
                water_goal_days += 1
            avg_d = round(sum(b["delays"]) / len(b["delays"]), 1) if b["delays"] else None
            all_delays.extend(b["delays"])

            total_med_done += day_med_done
            total_med_target += day_med_target
            total_water_done += b["water_done"]
            total_wrong += b["wrong_blocked"]
            total_dup += b["dup_blocked"]

            daily_items.append({
                "date": d_str,
                "label": b["label"],
                "med_done": day_med_done,
                "med_target": day_med_target,
                "med_rate": med_rate,
                "water_done": b["water_done"],
                "water_target": water_daily_target,
                "water_rate": water_rate,
                "wrong_blocked": b["wrong_blocked"],
                "dup_blocked": b["dup_blocked"],
                "avg_delay_min": avg_d,
            })

        adherence_rate = round(100.0 * total_med_done / total_med_target, 1) if total_med_target > 0 else 0.0
        overall_delay = round(sum(all_delays) / len(all_delays), 1) if all_delays else 0.0

        if total_wrong + total_dup > 0:
            trend_text = f"近{n_days}天吃药完成率 {adherence_rate}%，共拦截 {total_wrong} 次错药与 {total_dup} 次重吃，安全守护在线。"
        elif adherence_rate >= 85.0:
            trend_text = f"近{n_days}天吃药完成率 {adherence_rate}%，服药非常规律，继续保持！"
        elif total_med_done > 0:
            trend_text = f"近{n_days}天吃药完成率 {adherence_rate}%，建议按提醒及时服药与补水。"
        else:
            trend_text = f"近{n_days}天尚无历史服药打卡记录，系统将持续本地统计。"

        return {
            "days": n_days,
            "start_date": start_date,
            "end_date": end_date,
            "adherence_rate": adherence_rate,
            "total_med_done": total_med_done,
            "total_med_target": total_med_target,
            "total_water_done": total_water_done,
            "water_daily_target": water_daily_target,
            "water_goal_days": water_goal_days,
            "total_wrong_blocked": total_wrong,
            "total_dup_blocked": total_dup,
            "total_blocked": total_wrong + total_dup,
            "avg_delay_min": overall_delay,
            "trend_text": trend_text,
            "daily": daily_items,
        }

    def build_weekly_voice_reply(self, days: int = 7) -> str:
        """生成适合直接语音播报的简短近 7 天依从性总结。"""
        w = self.get_weekly_report(days=days)
        rate = int(round(w["adherence_rate"]))
        wdays = w["water_goal_days"]
        blocked = w["total_blocked"]
        base = f"这周吃药完成率百分之{rate}，喝水达标{wdays}天。"
        if blocked > 0:
            return base + f"共拦截{blocked}次错拿或重吃，平时注意看瓶身哦。"
        if rate >= 85:
            return base + "非常规律，继续保持！"
        return base + "记得按时吃药喝水哦。"

    def reset_logs(self):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM intake_logs")
            conn.commit()
