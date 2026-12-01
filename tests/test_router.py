"""Проверки без живого Битрикс24: он заменён имитацией, время подставляется (без sleep)."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from b24router import config
from b24router.app import create_app
from b24router.bitrix import Bitrix
from b24router.config import Manager, Rule, Settings
from b24router.fake_bitrix import FakeBitrix

MSK = timezone(timedelta(hours=3))
WORKDAY = {d: "09:00-18:00" for d in ("mon", "tue", "wed", "thu", "fri")}
T0 = datetime(2026, 12, 2, 11, 0, tzinfo=MSK)   # среда, 11:00 по Москве


def make_cfg(tmp_path, **kw) -> Settings:
    base = dict(
        webhook_url="https://b24.example/rest/1/key/", app_token="apptoken", db_path=str(tmp_path / "r.sqlite3"),
        reassign_after_minutes=15, fallback_manager=14,
        managers=[Manager(11, "Анна", 1, WORKDAY), Manager(12, "Игорь", 1, WORKDAY), Manager(14, "Дежурный", 1, WORKDAY)],
        rules=[])
    base.update(kw)
    return Settings(**base)


class Env:
    def __init__(self, cfg):
        self.cfg, self.now, self.fake = cfg, T0, FakeBitrix()
        self.app = create_app(cfg, Bitrix(cfg.webhook_url, self.fake.client()), clock=lambda: self.now.astimezone(timezone.utc))
        self.c = TestClient(self.app)
        self.db = self.app.state.router.db

    def lead(self, lead_id, **kw):
        self.fake.add_lead(lead_id, **kw)
        return self.hook(lead_id)

    def hook(self, lead_id, token="apptoken", event="ONCRMLEADADD"):
        return self.c.post("/hook/bitrix24", data={"event": event, "data[FIELDS][ID]": str(lead_id),
                                                   "auth[application_token]": token})

    def owner(self, lead_id):
        return int(self.fake.leads[str(lead_id)]["ASSIGNED_BY_ID"])

    def after(self, minutes):
        self.now += timedelta(minutes=minutes)
        return self.c.post("/tick").json()["events"]

    def kinds(self, lead_id):
        return [r["kind"] for r in reversed(self.db.decisions()) if r["lead_id"] == str(lead_id)]


@pytest.fixture
def env(tmp_path):
    return Env(make_cfg(tmp_path))


def test_new_lead_is_read_and_assigned(env):
    r = env.lead(1, amount=5000, phone="+7 999 000-11-22")
    assert r.json()["result"] == "assigned"
    assert [m for m, _ in env.fake.calls] == ["crm.lead.get", "crm.lead.update"]
    assert env.fake.calls[1][1] == {"id": "1", "fields": {"ASSIGNED_BY_ID": 11}}
    assert env.owner(1) == 11


def test_wrong_token_is_rejected(env):
    env.fake.add_lead(1)
    assert env.hook(1, token="чужой").status_code == 403
    assert env.fake.calls == []
    assert env.hook(1, token="").status_code == 403       # пустой токен тоже не пускаем


def test_other_events_and_bad_ids_are_ignored(env):
    env.fake.add_lead(1)
    assert env.hook(1, event="ONCRMLEADUPDATE").json()["result"] == "ignored"
    assert env.hook("abc").json()["result"] == "ignored"
    assert env.fake.calls == []


def test_repeated_webhook_changes_nothing(env):
    env.lead(1)
    n_calls = len(env.fake.calls)
    assert env.hook(1).json()["result"] == "duplicate"
    assert len(env.fake.calls) == n_calls and env.kinds(1) == ["assign"]


def test_round_robin_with_weights(tmp_path):
    cfg = make_cfg(tmp_path, managers=[Manager(11, "Анна", 2, WORKDAY), Manager(12, "Игорь", 1, WORKDAY)], fallback_manager=11)
    e = Env(cfg)
    for i in range(1, 7):
        e.lead(i)
    owners = [e.owner(i) for i in range(1, 7)]
    assert owners.count(11) == 4 and owners.count(12) == 2


def test_manager_outside_working_hours_is_skipped(tmp_path):
    cfg = make_cfg(tmp_path, managers=[Manager(11, "Анна", 1, WORKDAY), Manager(12, "Игорь", 1, {"sat": "10:00-14:00"}),
                                       Manager(14, "Дежурный", 1, WORKDAY)])
    e = Env(cfg)
    for i in range(1, 5):
        e.lead(i)
    assert {e.owner(i) for i in range(1, 5)} == {11, 14}


def test_personal_timezone_of_manager(tmp_path):
    ekb = Manager(13, "Мария", 1, {"wed": "10:00-19:00"}, utc_offset=5)
    cfg = make_cfg(tmp_path, managers=[ekb, Manager(14, "Дежурный", 1, {"sat": "10:00-12:00"})], fallback_manager=14)
    e = Env(cfg)
    e.now = datetime(2026, 12, 2, 8, 30, tzinfo=MSK)    # 10:30 в Екатеринбурге — на смене
    e.lead(1)
    e.now = datetime(2026, 12, 2, 7, 30, tzinfo=MSK)    # 9:30 в Екатеринбурге — ещё нет
    e.lead(2)
    assert (e.owner(1), e.owner(2)) == (13, 14)


def test_big_amount_goes_to_senior_by_rule(tmp_path):
    e = Env(make_cfg(tmp_path, rules=[Rule("Крупные", [11], min_amount=300000)]))
    e.lead(1, amount=300000)
    e.lead(2, amount=299999)
    e.lead(3, amount=10)
    assert e.owner(1) == 11 and e.owner(2) == 12          # 2-й — по общей очереди, у Анны уже есть лид
    assert "правило «Крупные»" in e.db.decisions()[2]["reason"]


def test_rule_falls_back_to_queue_when_senior_is_off(tmp_path):
    cfg = make_cfg(tmp_path, managers=[Manager(11, "Анна", 1, {"sat": "10:00-14:00"}), Manager(12, "Игорь", 1, WORKDAY)],
                   rules=[Rule("Крупные", [11], min_amount=300000)], fallback_manager=12)
    e = Env(cfg)
    e.lead(1, amount=900000)
    assert e.owner(1) == 12
    assert "по правилу «Крупные»" in e.db.decisions()[0]["reason"]


def test_rule_by_source(tmp_path):
    e = Env(make_cfg(tmp_path, rules=[Rule("Звонки", [12], sources=["CALL"])]))
    e.lead(1, source="WEB")
    e.lead(2, source="CALL")
    e.lead(3, source="CALL")
    assert (e.owner(2), e.owner(3)) == (12, 12) and e.owner(1) == 11


def test_repeat_phone_goes_to_previous_manager(env):
    env.lead(1, phone="+7 999 000-11-22")
    env.lead(2, phone="+7 999 000-33-44")
    env.lead(3, phone="8 (999) 000-11-22")                # тот же номер, записанный иначе
    assert env.owner(3) == env.owner(1)
    assert "повторное обращение" in env.db.decisions()[0]["reason"]


def test_repeat_phone_but_previous_is_off_duty_uses_queue(tmp_path):
    cfg = make_cfg(tmp_path, managers=[Manager(11, "Анна", 1, {"wed": "09:00-12:00"}), Manager(12, "Игорь", 1, WORKDAY)],
                   fallback_manager=12)
    e = Env(cfg)
    e.lead(1, phone="+7 999 000-11-22")
    assert e.owner(1) == 11
    e.now = T0 + timedelta(hours=2)                       # 13:00 — Анна уже ушла
    e.lead(2, phone="+7 999 000-11-22")
    assert e.owner(2) == 12 and "прежний менеджер Анна сейчас не работает" in e.db.decisions()[0]["reason"]


def test_nobody_on_shift_goes_to_duty_manager(env):
    env.now = datetime(2026, 12, 6, 12, 0, tzinfo=MSK)    # воскресенье
    env.lead(1)
    assert env.owner(1) == 14 and "никто не на смене" in env.db.decisions()[0]["reason"]


def test_not_taken_lead_moves_to_next_manager_after_n_minutes(env):
    env.lead(1)
    assert env.owner(1) == 11
    assert env.after(14) == []                            # 14 минут — ещё рано
    assert env.owner(1) == 11
    ev = env.after(2)                                     # 16 минут
    assert ev == [{"lead_id": "1", "event": "reassign", "manager_id": 12}]
    assert env.owner(1) == 12 and env.kinds(1) == ["assign", "reassign"]
    assert "не взят в работу за 15 мин" in env.fake.comments[0]


def test_lead_taken_in_work_is_left_alone(env):
    env.lead(1)
    env.fake.leads["1"]["STATUS_ID"] = "IN_PROCESS"
    assert env.after(20)[0]["event"] == "taken"
    assert env.owner(1) == 11 and env.kinds(1) == ["assign", "taken"]
    assert env.after(60) == []                            # больше не проверяем


def test_manual_reassignment_stops_tracking(env):
    env.lead(1)
    env.fake.leads["1"]["ASSIGNED_BY_ID"] = "12"          # руководитель переназначил вручную
    assert env.after(20)[0]["event"] == "manual"
    assert env.owner(1) == 12 and env.after(60) == []


def test_handover_stops_when_everyone_tried(env):
    env.lead(1)
    for _ in range(2):
        env.after(16)
    assert env.owner(1) == 14                             # Анна → Игорь → дежурный
    assert env.after(16)[0]["event"] == "exhausted"
    assert env.after(16) == [] and env.owner(1) == 14


def test_bitrix_failure_records_nothing_and_retry_works(env):
    env.fake.add_lead(1)
    env.fake.fail_get = True
    assert env.hook(1).status_code == 502
    env.fake.fail_get = False
    env.fake.fail_update = True
    assert env.hook(1).status_code == 502
    assert env.db.lead("1") is None and env.db.decisions() == []
    env.fake.fail_update = False
    assert env.hook(1).json()["result"] == "assigned"


def test_report_and_journal_pages(env):
    env.lead(1, title="Заявка с сайта", amount=450000)
    env.after(16)
    home, journal = env.c.get("/").text, env.c.get("/journal").text
    assert "Анна" in home and "Игорь" in home
    assert "Заявка с сайта" in journal and "не взят в работу за 15 мин" in journal


def test_config_validation_and_example_file(tmp_path):
    cfg = config.load("config.example.toml")
    assert len(cfg.managers) == 4 and cfg.rules[0].min_amount == 300000
    with pytest.raises(ValueError):
        config.validate(make_cfg(tmp_path, fallback_manager=99))
    with pytest.raises(ValueError):
        config.validate(make_cfg(tmp_path, rules=[Rule("x", [77])]))
