"""Имитация Битрикс24 для тестов и demo.py: хранит лиды в памяти и отвечает в формате REST API."""
from __future__ import annotations

import json

import httpx


class FakeBitrix:
    def __init__(self, leads: dict[str, dict] | None = None):
        self.leads = leads or {}
        self.calls: list[tuple[str, dict]] = []
        self.comments: list[str] = []
        self.fail_get = False
        self.fail_update = False

    def add_lead(self, lead_id, title="Заявка", amount=0, source="WEB", phone="", status="NEW"):
        self.leads[str(lead_id)] = {
            "ID": str(lead_id), "TITLE": title, "STATUS_ID": status, "SOURCE_ID": source,
            "OPPORTUNITY": str(amount), "ASSIGNED_BY_ID": "1",
            "PHONE": [{"ID": "1", "VALUE_TYPE": "WORK", "VALUE": phone, "TYPE_ID": "PHONE"}] if phone else []}

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1].removesuffix(".json")
        body = json.loads(request.content or b"{}")
        self.calls.append((method, body))
        if method == "crm.lead.get":
            lead = self.leads.get(str(body.get("id")))
            if self.fail_get:
                return httpx.Response(503, text="Service Unavailable")
            if not lead:
                return httpx.Response(400, json={"error": "", "error_description": "Not found"})
            return httpx.Response(200, json={"result": lead})
        if method == "crm.lead.update":
            if self.fail_update:
                return httpx.Response(500, json={"error": "INTERNAL", "error_description": "boom"})
            self.leads[str(body["id"])]["ASSIGNED_BY_ID"] = str(body["fields"]["ASSIGNED_BY_ID"])
            return httpx.Response(200, json={"result": True})
        if method == "crm.timeline.comment.add":
            self.comments.append(body["fields"]["COMMENT"])
            return httpx.Response(200, json={"result": 1})
        return httpx.Response(404, json={"error": "ERROR_METHOD_NOT_FOUND"})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))
