"""Настройки: один файл config.toml. Секреты можно переопределить переменными окружения."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


@dataclass
class Manager:
    id: int
    name: str
    weight: int = 1
    schedule: dict[str, str] = field(default_factory=dict)   # "mon" -> "09:00-18:00"
    utc_offset: float | None = None


@dataclass
class Rule:
    name: str
    managers: list[int]
    sources: list[str] = field(default_factory=list)
    min_amount: float | None = None
    max_amount: float | None = None


@dataclass
class Settings:
    webhook_url: str = ""
    app_token: str = ""
    db_path: str = "router.sqlite3"
    utc_offset: float = 3
    reassign_after_minutes: int = 15
    fallback_manager: int = 0
    managers: list[Manager] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)

    def manager(self, manager_id: int) -> Manager | None:
        return next((m for m in self.managers if m.id == manager_id), None)

    def name(self, manager_id: int | None) -> str:
        m = self.manager(manager_id) if manager_id else None
        return m.name if m else (f"id {manager_id}" if manager_id else "—")


def validate(cfg: Settings) -> Settings:
    ids = [m.id for m in cfg.managers]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("в настройках нужен хотя бы один менеджер, id не должны повторяться")
    if cfg.fallback_manager not in ids:
        raise ValueError("fallback_manager должен быть одним из менеджеров")
    for m in cfg.managers:
        if m.weight < 1:
            raise ValueError(f"вес менеджера {m.name} должен быть 1 или больше")
        for day, span in m.schedule.items():
            if day not in DAYS or "-" not in span:
                raise ValueError(f"неверный график у {m.name}: {day} = {span}")
    for r in cfg.rules:
        if not set(r.managers) <= set(ids):
            raise ValueError(f"в правиле «{r.name}» есть неизвестный менеджер")
    return cfg


def load(path: str | os.PathLike = "config.toml") -> Settings:
    raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    b = raw.get("bitrix24", {})
    return validate(Settings(
        webhook_url=os.getenv("B24_WEBHOOK_URL", b.get("webhook_url", "")),
        app_token=os.getenv("B24_APP_TOKEN", b.get("app_token", "")),
        db_path=raw.get("db_path", "router.sqlite3"),
        utc_offset=float(raw.get("utc_offset", 3)),
        reassign_after_minutes=int(raw.get("reassign_after_minutes", 15)),
        fallback_manager=int(raw.get("fallback_manager", 0)),
        managers=[Manager(**m) for m in raw.get("managers", [])],
        rules=[Rule(**r) for r in raw.get("rules", [])],
    ))
