"""Демонстрация без аккаунтов: вместо Битрикс24 — имитация, лиды и менеджеры вымышленные, время «прокручено».
Запуск:  python demo.py   →  отчёт на http://127.0.0.1:8091/ , правила и журнал — /journal"""
import os
import tempfile
from datetime import datetime, timedelta, timezone

import uvicorn
from fastapi.testclient import TestClient

from b24router import config
from b24router.app import create_app
from b24router.bitrix import Bitrix
from b24router.fake_bitrix import FakeBitrix

MSK = timezone(timedelta(hours=3))
NOW = [datetime(2026, 12, 2, 8, 30, tzinfo=MSK)]       # среда, 08:30 по Москве
LEADS = [  # (минут от начала, id, название, сумма, источник, телефон)
    (0, 1001, "Заявка с сайта: интернет-магазин", 45000, "WEB", "+7 999 000-11-01"),
    (5, 1002, "ООО «Северный ветер»: запрос КП", 450000, "WEB", "+7 999 000-11-02"),
    (20, 1003, "Звонок: доработка CRM", 12000, "CALL", "+7 999 000-11-22"),
    (40, 1004, "ИП Громов: интеграция с 1С", 80000, "WEB", "+7 999 000-33-44"),
    (45, 1005, "Звонок: чат-бот для записи", 25000, "CALL", "+7 999 000-55-66"),
    (50, 1006, "ООО «Рассвет»: портал для клиентов", 520000, "WEB", "+7 999 000-77-88"),
    (60, 1007, "Повторно: доработка CRM", 30000, "WEB", "8 (999) 000-11-22"),
    (70, 1008, "Заявка с сайта: лендинг", 60000, "WEB", "+7 999 000-99-00"),
    (110, 1009, "ООО «Тихий берег»: автоматизация склада", 150000, "WEB", "+7 999 000-12-34"),
]


def build(db_path=None):
    cfg = config.load(os.path.join(os.path.dirname(__file__), "config.example.toml"))
    cfg.db_path = db_path or os.path.join(tempfile.mkdtemp(), "demo.sqlite3")
    cfg.webhook_url, cfg.app_token = "https://example.bitrix24.ru/rest/1/demo/", "demo-token"
    fake = FakeBitrix()
    app = create_app(cfg, Bitrix(cfg.webhook_url, fake.client()), clock=lambda: NOW[0].astimezone(timezone.utc))
    c = TestClient(app)
    start = NOW[0]

    def goto(minutes):
        NOW[0] = start + timedelta(minutes=minutes)

    def hook(lead_id):  # исходящий веб-хук Битрикс24 присылает только ID лида
        c.post("/hook/bitrix24", data={"event": "ONCRMLEADADD", "data[FIELDS][ID]": str(lead_id),
                                       "auth[application_token]": cfg.app_token})
    events = {  # минута -> что произошло: лиды, которые менеджеры взяли в работу, и проверка «не взяли ли»
        80: [1001, 1002, 1004, 1006, 1007], 100: [1003, 1008], 120: [1005]}
    timeline = sorted([(l[0], "lead", l) for l in LEADS] + [(m, "tick", None) for m in events],
                      key=lambda x: (x[0], x[1] == "tick"))
    for minute, kind, row in timeline:
        goto(minute)
        if kind == "lead":
            _, lid, title, amount, source, phone = row
            fake.add_lead(lid, title, amount, source, phone)
            hook(lid)
            if lid == 1007:
                hook(lid)                              # Битрикс24 прислал тот же веб-хук ещё раз — ничего не меняется
        else:
            for lid in events[minute]:
                fake.leads[str(lid)]["STATUS_ID"] = "IN_PROCESS"
            c.post("/tick")
    return app


if __name__ == "__main__":
    uvicorn.run(build(), host="127.0.0.1", port=8091, log_level="warning")
