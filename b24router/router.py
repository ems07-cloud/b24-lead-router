"""Главная логика: кому отдать лид и когда передать дальше. Время подставляется снаружи (clock)."""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from .bitrix import Bitrix, BitrixError
from .config import DAYS, Manager, Rule, Settings
from .db import DB

log = logging.getLogger("b24router")


def norm_phone(p: str) -> str:
    return re.sub(r"\D", "", p or "")[-10:]


def local(cfg: Settings, m: Manager | None, now: datetime) -> datetime:
    off = m.utc_offset if m and m.utc_offset is not None else cfg.utc_offset
    return now.astimezone(timezone(timedelta(hours=off)))


def is_working(cfg: Settings, m: Manager, now: datetime) -> bool:
    t = local(cfg, m, now)
    span = m.schedule.get(DAYS[t.weekday()])
    if not span:
        return False
    start, end = span.split("-")
    return start.strip() <= t.strftime("%H:%M") < end.strip()


def rule_matches(r: Rule, source: str, amount: float) -> bool:
    return ((not r.sources or source in r.sources)
            and (r.min_amount is None or amount >= r.min_amount)
            and (r.max_amount is None or amount < r.max_amount))


def choose(cfg: Settings, pool: list[Manager], load: dict[int, int]) -> Manager:
    """Очередь с весами: берём того, у кого меньше всего лидов на единицу веса."""
    return min(pool, key=lambda m: (load.get(m.id, 0) / m.weight, cfg.managers.index(m)))


def pick(cfg: Settings, now: datetime, source: str, amount: float, prev: int | None,
         load: dict[int, int], exclude: set[int]) -> tuple[int | None, str]:
    """Возвращает (id менеджера, причина). None — отдать некому."""
    free = [m for m in cfg.managers if m.id not in exclude and is_working(cfg, m, now)]
    notes: list[str] = []
    if prev is not None:
        pm = cfg.manager(prev)
        if pm and pm.id not in exclude:
            if pm in free:
                return pm.id, f"повторное обращение — прежнему менеджеру {pm.name}"
            notes.append(f"прежний менеджер {pm.name} сейчас не работает")
    for r in cfg.rules:
        if not rule_matches(r, source, amount):
            continue
        pool = [m for m in free if m.id in r.managers]
        if pool:
            return choose(cfg, pool, load).id, "; ".join([f"правило «{r.name}»", *notes])
        notes.append(f"по правилу «{r.name}» нет свободных менеджеров (не на смене или уже пробовали)")
    if free:
        return choose(cfg, free, load).id, "; ".join(["общая очередь по весам", *notes])
    fb = cfg.manager(cfg.fallback_manager)
    if fb and fb.id not in exclude:
        return fb.id, "; ".join(["никто не на смене — дежурному", *notes])
    return None, "; ".join(["передать больше некому", *notes])


class Router:
    def __init__(self, cfg: Settings, db: DB, bitrix: Bitrix, clock: Callable[[], datetime]):
        self.cfg, self.db, self.b24, self.clock = cfg, db, bitrix, clock
        self.lock = threading.Lock()

    def _load_today(self, now: datetime) -> dict[int, int]:
        midnight = local(self.cfg, None, now).replace(hour=0, minute=0, second=0, microsecond=0)
        return self.db.received_since(int(midnight.timestamp()))

    def handle_new_lead(self, lead_id: str) -> dict:
        """Веб-хук ONCRMLEADADD: дочитать лид, выбрать менеджера, записать в Битрикс24 и в журнал."""
        with self.lock:
            if self.db.lead(lead_id):
                return {"result": "duplicate"}      # повторный веб-хук ничего не меняет
            lead = self.b24.get_lead(lead_id)
            now = self.clock()
            amount = _num(lead.get("OPPORTUNITY"))
            source = str(lead.get("SOURCE_ID") or "")
            phones = sorted({p for p in (norm_phone(x.get("VALUE", "")) for x in lead.get("PHONE") or []) if p})
            prev = self.db.previous_manager(phones, lead_id)
            manager_id, reason = pick(self.cfg, now, source, amount, prev["manager_id"] if prev else None,
                                      self._load_today(now), set())
            self.b24.assign(lead_id, manager_id)    # если Битрикс24 не ответил — в журнал ничего не пишем
            ts = int(now.timestamp())
            self.db.save_lead(lead_id, manager_id, str(lead.get("STATUS_ID") or ""), ts, [manager_id])
            self.db.add_phones(lead_id, phones)
            self.db.log(ts, lead_id, "assign", manager_id, None, reason, str(lead.get("TITLE") or ""), amount, source)
            return {"result": "assigned", "manager_id": manager_id, "reason": reason}

    def check_stale(self) -> list[dict]:
        """Вызывается раз в минуту: лиды, которые не взяли в работу за N минут, передаём следующему."""
        events = []
        with self.lock:
            now = self.clock()
            limit = now - timedelta(minutes=self.cfg.reassign_after_minutes)
            for row in self.db.waiting():
                if row["assigned_at"] > int(limit.timestamp()):
                    continue
                try:
                    events.append(self._review(row, now))
                except BitrixError as e:
                    log.warning("лид %s: проверка отложена, Битрикс24 не ответил: %s", row["lead_id"], e)
        return [e for e in events if e]

    def _review(self, row, now: datetime) -> dict | None:
        lead_id, ts = row["lead_id"], int(now.timestamp())
        lead = self.b24.get_lead(lead_id)
        title, amount, source = str(lead.get("TITLE") or ""), _num(lead.get("OPPORTUNITY")), str(lead.get("SOURCE_ID") or "")
        cur = row["manager_id"]
        if str(lead.get("ASSIGNED_BY_ID")) != str(cur):
            self.db.set_state(lead_id, "manual")
            self.db.log(ts, lead_id, "stop", cur, None, "ответственного сменили вручную — больше не следим", title, amount, source)
            return {"lead_id": lead_id, "event": "manual"}
        if str(lead.get("STATUS_ID")) != row["status_at_assign"]:
            self.db.set_state(lead_id, "taken")
            self.db.log(ts, lead_id, "taken", cur, None,
                        f"статус изменился ({row['status_at_assign']} → {lead.get('STATUS_ID')}) — лид в работе",
                        title, amount, source)
            return {"lead_id": lead_id, "event": "taken"}
        tried = json.loads(row["tried"])
        new_id, reason = pick(self.cfg, now, source, amount, None, self._load_today(now), set(tried))
        mins = self.cfg.reassign_after_minutes
        if new_id is None:
            self.db.set_state(lead_id, "exhausted")
            self.db.log(ts, lead_id, "stop", cur, None,
                        f"у менеджера {self.cfg.name(cur)} лид не взят в работу за {mins} мин; {reason}", title, amount, source)
            return {"lead_id": lead_id, "event": "exhausted"}
        self.b24.assign(lead_id, new_id)
        why = f"у менеджера {self.cfg.name(cur)} лид не взят в работу за {mins} мин — передан дальше; {reason}"
        self.db.save_lead(lead_id, new_id, row["status_at_assign"], ts, tried + [new_id])
        self.db.log(ts, lead_id, "reassign", new_id, cur, why, title, amount, source)
        try:
            self.b24.comment(lead_id, f"Автораспределение: {why}")
        except BitrixError as e:
            log.warning("комментарий в ленту лида %s не записан: %s", lead_id, e)
        return {"lead_id": lead_id, "event": "reassign", "manager_id": new_id}


def _num(v) -> float:
    try:
        return float(str(v).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        return 0.0
