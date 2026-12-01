"""Клиент Битрикс24 через входящий веб-хук: crm.lead.get, crm.lead.update, комментарий в ленту."""
from __future__ import annotations

import httpx


class BitrixError(RuntimeError):
    pass


class Bitrix:
    def __init__(self, webhook_url: str, http: httpx.Client | None = None):
        self.base = webhook_url.rstrip("/")
        self.http = http or httpx.Client(timeout=15)

    def _call(self, method: str, payload: dict) -> object:
        try:
            r = self.http.post(f"{self.base}/{method}.json", json=payload)
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise BitrixError(f"{method}: {e}") from e
        if "error" in data:   # Битрикс24 отвечает {"error": "...", "error_description": "..."}
            raise BitrixError(f"{method}: {data['error']} {data.get('error_description', '')}".strip())
        return data.get("result")

    def get_lead(self, lead_id: str) -> dict:
        lead = self._call("crm.lead.get", {"id": lead_id})
        if not isinstance(lead, dict):
            raise BitrixError("crm.lead.get: пустой ответ")
        return lead

    def assign(self, lead_id: str, manager_id: int) -> None:
        self._call("crm.lead.update", {"id": lead_id, "fields": {"ASSIGNED_BY_ID": manager_id}})

    def comment(self, lead_id: str, text: str) -> None:
        self._call("crm.timeline.comment.add",
                   {"fields": {"ENTITY_ID": lead_id, "ENTITY_TYPE": "lead", "COMMENT": text}})
