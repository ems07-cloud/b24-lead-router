"""Веб-приложение: приём веб-хука Битрикс24, проверка «не взяли в работу» по времени и отчёт в браузере."""
from __future__ import annotations

import asyncio
import hmac
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from html import escape
from typing import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from .bitrix import Bitrix, BitrixError
from .config import DAYS, Settings
from .db import DB
from .router import Router, is_working, local

DAY_RU = dict(zip(DAYS, ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]))
KIND = {"assign": ("назначен", "ok"), "reassign": ("передан дальше", "warn"),
        "taken": ("взят в работу", "ok"), "stop": ("остановлено", "bad")}

CSS = """
:root{--bg:#f4f6fa;--card:#fff;--ink:#1d2433;--mute:#667085;--line:#e3e7ef;--accent:#2f6fed;--ok:#15803d;--warn:#b45309;--bad:#b42318}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.45 "Segoe UI",system-ui,sans-serif}
main{max-width:1300px;margin:0 auto;padding:20px 24px}
header{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:8px}
h1{font-size:26px;margin:0}h2{font-size:20px;margin:22px 0 10px}
nav a{color:var(--accent);text-decoration:none;margin-left:18px;font-weight:600}nav a.on{color:var(--ink);border-bottom:2px solid var(--accent)}
.sub{color:var(--mute);margin:2px 0 0}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-top:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 18px}
.card b{display:block;font-size:34px;line-height:1.1}.card span{color:var(--mute);font-size:15px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{padding:10px 14px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}
th{background:#eef1f7;font-size:14px;color:var(--mute);text-transform:uppercase;letter-spacing:.03em}
tr:last-child td{border-bottom:0}.num{text-align:right;font-variant-numeric:tabular-nums}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px;background:#c2c8d4}.dot.on{background:#22a45d}
.bar{display:inline-block;height:10px;background:var(--accent);border-radius:5px;margin-right:8px;vertical-align:middle}
.tag{display:inline-block;padding:1px 10px;border-radius:12px;font-size:14px;font-weight:600;white-space:nowrap}
.tag.ok{background:#dcf5e5;color:var(--ok)}.tag.warn{background:#fdecc8;color:var(--warn)}.tag.bad{background:#fde1de;color:var(--bad)}
.rule{background:var(--card);border:1px solid var(--line);border-left:5px solid var(--accent);border-radius:8px;padding:10px 16px;margin:8px 0}
.rule small,.mute{color:var(--mute)}code{background:#eef1f7;padding:1px 6px;border-radius:5px;font-size:15px}
"""


def page(title: str, active: str, body: str, sub: str = "") -> HTMLResponse:
    nav = "".join(f'<a href="{u}"{" class=on" if k == active else ""}>{t}</a>'
                  for k, u, t in (("r", "/", "Отчёт"), ("j", "/journal", "Правила и журнал")))
    return HTMLResponse(f"<!doctype html><html lang=ru><meta charset=utf-8><title>{title}</title>"
                        f"<meta name=viewport content='width=device-width,initial-scale=1'><style>{CSS}</style>"
                        f"<main><header><div><h1>{title}</h1><p class=sub>{sub}</p></div><nav>{nav}</nav></header>{body}</main></html>")


def money(v: float) -> str:
    return f"{v:,.0f} ₽".replace(",", " ") if v else "—"


def create_app(cfg: Settings, bitrix: Bitrix, clock: Callable[[], datetime] | None = None,
               run_ticker: bool = False) -> FastAPI:
    clock = clock or (lambda: datetime.now(timezone.utc))
    db = DB(cfg.db_path)
    svc = Router(cfg, db, bitrix, clock)

    @asynccontextmanager
    async def lifespan(_app):
        async def loop():
            while True:
                await asyncio.sleep(60)
                await asyncio.to_thread(svc.check_stale)
        task = asyncio.create_task(loop()) if run_ticker else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Распределение лидов Битрикс24", lifespan=lifespan)
    app.state.router = svc

    @app.post("/hook/bitrix24")
    async def hook(request: Request):
        form = await request.form()
        token = str(form.get("auth[application_token]", ""))
        if not cfg.app_token or not hmac.compare_digest(token.encode(), cfg.app_token.encode()):
            raise HTTPException(403, "неверный токен приложения")
        lead_id = str(form.get("data[FIELDS][ID]", "")).strip()
        if str(form.get("event", "")).upper() != "ONCRMLEADADD" or not lead_id.isdigit():
            return {"result": "ignored"}
        try:
            return await asyncio.to_thread(svc.handle_new_lead, lead_id)
        except BitrixError as e:     # ничего не записано — повторный веб-хук отработает как первый
            raise HTTPException(502, f"Битрикс24 не ответил: {e}")

    @app.post("/tick")
    async def tick():
        return {"events": await asyncio.to_thread(svc.check_stale)}

    @app.get("/", response_class=HTMLResponse)
    def report():
        now, stats = clock(), db.stats()
        waiting: dict[int, int] = {}
        for r in db.waiting():
            waiting[r["manager_id"]] = waiting.get(r["manager_id"], 0) + 1
        total = sum(s.get("received", 0) for s in stats.values()) or 1
        handed = sum(s.get("handed", 0) for s in stats.values())
        leads = db.conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        taken = sum(s.get("taken", 0) for s in stats.values())
        cards = "".join(f'<div class=card><b>{v}</b><span>{t}</span></div>' for v, t in (
            (leads, "лидов распределено"), (taken, "взято в работу"),
            (sum(waiting.values()), f"ждут реакции (до {cfg.reassign_after_minutes} мин)"), (handed, "передано дальше")))
        rows = ""
        for m in cfg.managers:
            s = stats.get(m.id, {})
            n = s.get("received", 0)
            on = is_working(cfg, m, now)
            rows += (f'<tr><td><span class="dot{" on" if on else ""}"></span>{escape(m.name)}'
                     f'<br><span class=mute>{"сейчас на смене" if on else "не на смене"}, вес {m.weight}</span></td>'
                     f'<td class=num><span class=bar style="width:{int(150 * n / total)}px"></span><b>{n}</b></td>'
                     f'<td class=num>{s.get("taken", 0)}</td><td class=num>{waiting.get(m.id, 0)}</td>'
                     f'<td class=num>{s.get("handed", 0)}</td></tr>')
        body = (f'<div class=cards>{cards}</div><h2>Кто сколько получил</h2><table><tr><th>Менеджер<th class=num>Получено лидов'
                f'<th class=num>Взято в работу<th class=num>Ждёт реакции<th class=num>Передано дальше</tr>{rows}</table>'
                f'<p class=mute>«Передано дальше» — лиды, которые менеджер не взял в работу за {cfg.reassign_after_minutes} мин: '
                f'они ушли следующему и тоже посчитаны в его «Получено».</p>')
        return page("Распределение лидов", "r", body, f"Сейчас {local(cfg, None, now):%d.%m.%Y %H:%M} (UTC+{cfg.utc_offset:g})")

    @app.get("/journal", response_class=HTMLResponse)
    def journal():
        steps = ('<div class=rule><b>Порядок выбора менеджера.</b> 1) повторное обращение с тем же телефоном — прежнему менеджеру, '
                 'если он на смене; 2) правила ниже сверху вниз; 3) общая очередь по весам среди тех, кто на смене; '
                 f'4) если никого нет — дежурному ({escape(cfg.name(cfg.fallback_manager))}). '
                 f'Не взяли за {cfg.reassign_after_minutes} мин — следующему.</div>')
        rules = ""
        for i, r in enumerate(cfg.rules, 1):
            cond = []
            if r.sources:
                cond.append("источник: " + ", ".join(f"<code>{escape(s)}</code>" for s in r.sources))
            if r.min_amount is not None:
                cond.append(f"сумма от {money(r.min_amount)}")
            if r.max_amount is not None:
                cond.append(f"сумма до {money(r.max_amount)}")
            rules += (f'<div class=rule><b>{i}. {escape(r.name)}</b><br><small>если {" и ".join(cond) or "любой лид"} '
                      f'→ {", ".join(escape(cfg.name(x)) for x in r.managers)}</small></div>')
        sched = "".join(f'<tr><td>{escape(m.name)}<td class=num>{m.weight}<td>' +
                        ", ".join(f"{DAY_RU[d]} {m.schedule[d]}" for d in DAYS if d in m.schedule) + "</tr>"
                        for m in cfg.managers)
        log = ""
        for d in db.decisions():
            label, cls = KIND.get(d["kind"], (d["kind"], "ok"))
            t = local(cfg, None, datetime.fromtimestamp(d["ts"], timezone.utc))
            to = escape(cfg.name(d["manager_id"]))
            if d["kind"] == "reassign":
                to = f'{escape(cfg.name(d["from_manager_id"]))} → <b>{to}</b>'
            log += (f'<tr><td>{t:%d.%m %H:%M}<td>№{escape(d["lead_id"])} {escape(d["title"] or "")}'
                    f'<br><span class=mute>{money(d["amount"])} · {escape(d["source"] or "—")}</span>'
                    f'<td><span class="tag {cls}">{label}</span><td>{to}<td>{escape(d["reason"])}</tr>')
        body = (f'<h2>Правила из настроек</h2>{steps}{rules}<h2>Менеджеры и графики</h2><table><tr><th>Менеджер<th class=num>Вес<th>График</tr>{sched}</table>'
                f'<h2>Журнал решений: лид → кому и почему</h2><table><tr><th>Время<th>Лид<th>Что<th>Кому<th>Почему</tr>{log}</table>')
        return page("Правила и журнал решений", "j", body, "Всё, что решил сервис, с причиной каждого решения")

    return app
