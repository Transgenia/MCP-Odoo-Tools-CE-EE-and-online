# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Transgenia (Centrum Transgenia SAS)
"""Private attachment preflight, creation, duplicate checks and readback."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from typing import Any

import pytest
from fake_odoo_http import FakeOdoo, version_payload
from policy_fakes import KEY, ScriptedSession, call, policy, server

from odoo_mcp.audit import AuditLog
from odoo_mcp.config import Settings
from odoo_mcp.errors import OdooFault, TransportError
from odoo_mcp.server import McpServer

PRE = "odoo_attachment_preflight"
UPLOAD = "odoo_attachment_upload_verified"
RAW = b"fake-private-invoice"
B64 = base64.b64encode(RAW).decode("ascii")
SHA = hashlib.sha256(RAW).hexdigest()
CHECKSUM = hashlib.sha1(RAW, usedforsecurity=False).hexdigest()
ARGS = {"model": "res.partner", "res_id": 3, "filename": "sample.pdf",
        "content_base64": B64, "sha256": SHA}
STORED = {"id": 51, "name": "sample.pdf", "type": "binary", "public": False,
          "res_field": False, "res_model": "res.partner", "res_id": 3,
          "file_size": len(RAW), "checksum": CHECKSUM}


def _session(version: int = 19, **kwargs: Any) -> ScriptedSession:
    inspect = "has_access" if version >= 18 else "check_access_rights"
    return ScriptedSession(version=version, results={
        ("ir.attachment", inspect): True, ("res.partner", inspect): True,
    }, **kwargs)


def _ok(srv: McpServer, tool: str, **args: Any) -> dict[str, Any]:
    error, text = call(srv, tool, **args)
    assert not error, text
    assert B64 not in text and RAW.decode() not in text
    return json.loads(text)


@pytest.mark.parametrize(("version", "transport"), [(17, "jsonrpc"), (19, "json2")])
def test_preflight_then_create_and_verify_over_http(version: int, transport: str) -> None:
    fake = FakeOdoo()
    creates = []
    checks = []
    domains = []

    def orm(model: str, method: str, body: dict[str, Any]) -> Any:
        if method in ("check_access_rights", "has_access"):
            checks.append((model, body))
            return True
        if method == "search_count":
            return 0
        if method == "read":
            return [{"id": 3}]
        if method == "create":
            creates.append((model, body["vals_list"]))
            return [51] if version >= 18 else 51
        if method == "search_read":
            domains.append(body["domain"])
            if creates:
                row = STORED | {"datas": B64}
                return [{k: row[k] for k in body["fields"]}]
            return []
        return {}

    def legacy(model: str, method: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        if method == "create":
            return orm(model, method, {"vals_list": args[0]})
        if method == "search_read":
            return orm(model, method, {"domain": args[0], **kwargs})
        if method == "check_access_rights":
            return orm(model, method, {"operation": args[0], **kwargs})
        return orm(model, method, kwargs)

    try:
        fake.serve_version(f"{version}.0", [version, 0, 0, "final", 0, ""])
        fake.serve_json2(orm)
        fake.serve_jsonrpc(legacy, version=version_payload(
            f"{version}.0", [version, 0, 0, "final", 0, ""]))
        srv = McpServer(Settings(url=fake.url, db="db", login="admin", api_key=KEY, timeout=5,
                                 transport_pref=transport))
        pre = _ok(srv, PRE, **{k: v for k, v in ARGS.items() if k != "sha256"})
        assert pre["status"] == "new" and pre["sha256"] == SHA and pre["can_upload"]
        assert creates == [] and B64 not in str(fake.seen)
        assert pre["access_scope"] == ("record" if version >= 18 else "model")
        added = _ok(srv, UPLOAD, **ARGS)
        assert added["status"] == "created" and added["attachment_id"] == 51
        assert added["private"] and added["size"] == len(RAW)
        assert _ok(srv, UPLOAD, **(ARGS | {"filename": "again.pdf"}))["status"] == "duplicate"
        assert _ok(srv, PRE, **ARGS)["status"] == "duplicate"
        assert creates == [("ir.attachment", {
            "res_model": "res.partner", "res_id": 3, "res_field": False, "public": False,
            "type": "binary", "name": "sample.pdf", "mimetype": "application/pdf", "datas": B64,
        })]
        assert [(m, body["operation"]) for m, body in checks[:2]] == [
            ("ir.attachment", "create"), ("res.partner", "write")]
        if version >= 18:
            assert [entry[1]["ids"] for entry in checks[:2]] == [[], [3]]
        assert len(domains) == 8
        for domain in domains:
            for term in [["res_model", "=", "res.partner"], ["res_id", "=", 3],
                         ["res_field", "=", False], ["checksum", "=", CHECKSUM]]:
                assert term in domain
        assert ["file_size", "=", len(RAW)] in domains[-1]
    finally:
        fake.close()


@pytest.mark.parametrize("change", [
    {"res_id": 0}, {"res_id": True}, {"filename": "../a.txt"}, {"filename": "a\\b.txt"},
    {"filename": "a\x00b"}, {"filename": "."}, {"filename": ""}, {"filename": "a" * 256},
    {"filename": "C:stream"}, {"content_base64": "YQ==\n"}, {"content_base64": "Yf=="},
    {"content_base64": ""}, {"sha256": "0" * 64}, {"public": True}, {"path": "/tmp/example"},
])
def test_invalid_files_do_not_reach_odoo(change: dict[str, Any]) -> None:
    session = _session()
    error, text = call(server(session), UPLOAD, **(ARGS | change))
    assert error and not session.calls and B64 not in text


def test_maximum_size_and_missing_sha() -> None:
    session = _session()
    srv = server(session)
    args = {k: v for k, v in ARGS.items() if k != "sha256"}
    assert call(srv, UPLOAD, **args)[0]
    raw = b"\x00" * (5 * 1024 * 1024)
    args["content_base64"] = base64.b64encode(raw + b"x").decode("ascii")
    assert call(srv, PRE, **args)[0] and not session.calls
    args["content_base64"] = base64.b64encode(raw).decode("ascii")
    assert _ok(srv, PRE, **args)["size"] == len(raw)


@pytest.mark.parametrize("tool", [PRE, UPLOAD])
def test_duplicate_check_can_pin_the_fallback_transport(tool: str) -> None:
    session = _session(active="jsonrpc(auto)")

    def after_fallback(*_: Any) -> list[Any]:
        # The JSON-RPC read lost its reply and succeeded over XML-RPC.
        session.transport.active = "xmlrpc"
        return []

    session.results[("ir.attachment", "search_read")] = after_fallback
    error, text = call(server(session), tool, **ARGS)
    assert session.sent("search_read") and not session.sent("create")
    if tool == PRE:
        assert not error
        assert json.loads(text)["write_transport_supported"] is False
        assert json.loads(text)["can_upload"] is False
    else:
        assert error and "requires JSON-RPC or JSON-2" in text


@pytest.mark.parametrize("name", ["datas", "mimetype", "checksum"])
def test_withheld_attachment_fields_are_policy_refusals(
    name: str, caplog: pytest.LogCaptureFixture,
) -> None:
    session = _session()
    p = policy(fields={"withhold": [f"ir.attachment.{name}"]})
    srv = server(session, p=p, audit=AuditLog("stderr"))
    with caplog.at_level(logging.INFO, logger="odoo_mcp.audit"):
        error, text = call(srv, UPLOAD, **ARGS)
    assert error and f"field '{name}' of 'ir.attachment'" in text and "fields.withhold" in text
    event, = [json.loads(r.getMessage()) for r in caplog.records if r.name == "odoo_mcp.audit"]
    assert (event["decision"], event["status"], event["rule"], event["layer"]) == (
        "deny", "refused", "field", "B")
    assert B64 not in caplog.text and B64 not in text
    assert _ok(srv, PRE, **ARGS)["can_upload"] is False
    assert not session.sent("create")


@pytest.mark.parametrize("case", ["parent", "create", "unreadable", "policy", "readonly",
                                  "disabled", "xmlrpc"])
def test_access_before_create(case: str) -> None:
    session = _session(active="xmlrpc" if case == "xmlrpc" else "json2")
    p = policy()
    if case in ("parent", "create"):
        target = "res.partner" if case == "parent" else "ir.attachment"
        session.results[(target, "has_access")] = False
    if case == "unreadable":
        session.results[("res.partner", "read")] = []
    if case == "policy":
        p = policy(models={"res.partner": {"write": False}})
    if case == "readonly":
        p = policy(readonly=True)
    if case == "disabled":
        p = policy(tools={"disabled": [UPLOAD]})
    srv = server(session, p=p)
    assert call(srv, UPLOAD, **ARGS)[0] and not session.sent("create")
    if case in ("readonly", "policy", "disabled"):
        assert not session.calls
    if case != "unreadable":
        pre = _ok(srv, PRE, **ARGS)
        assert pre["can_upload"] is False
        assert pre["write_transport_supported"] == (case != "xmlrpc")


@pytest.mark.parametrize("change", [
    {"checksum": "0" * 40}, {"res_id": 4}, {"res_model": "res.users"},
    {"res_field": "image"}, {"type": "url"}, {"public": True}, {"file_size": 5_242_881},
])
def test_conflicting_file_not_read_or_replaced(change: dict[str, Any]) -> None:
    session = _session()
    session.results[("ir.attachment", "search_read")] = [STORED | change]
    assert call(server(session), UPLOAD, **ARGS)[0]
    assert len(session.sent("search_read")) == 1
    assert not session.sent("create")


@pytest.mark.parametrize("case", ["ambiguous", "move", "bytes", "size", "response"])
def test_reject_ambiguous_or_changed_duplicates(case: str) -> None:
    session = _session()
    changed: dict[str, Any] = STORED | {"datas": B64}
    if case == "move":
        changed["res_id"] = 4
    if case == "bytes":
        changed["datas"] = "bm90IHRoZSBmaWxl"
    if case == "size":
        changed["file_size"] += 1
    if case == "response":
        changed.pop("datas")
    replies = iter([[STORED, STORED] if case == "ambiguous" else [STORED], [changed]])
    session.results[("ir.attachment", "search_read")] = lambda *_: next(replies)
    assert call(server(session), UPLOAD, **ARGS)[0] and not session.sent("create")


@pytest.mark.parametrize("stage", ["preflight", "create", "readback", "mismatch"])
def test_unknown_outcomes_are_not_replayed_or_echoed(stage: str, caplog: Any) -> None:
    session = _session()

    def crash(*_: Any) -> None:
        raise TransportError(B64)

    def find(*_: Any) -> Any:
        if stage == "preflight" or (stage == "readback" and session.sent("create")):
            raise OdooFault(B64)
        if session.sent("create"):
            return [STORED | {"id": 102}]
        return []

    session.results[("ir.attachment", "search_read")] = find
    if stage == "create":
        session.results[("ir.attachment", "create")] = crash
    error, text = call(server(session), UPLOAD, **ARGS)
    assert error and B64 not in text and B64 not in caplog.text
    assert len(session.sent("create")) == (0 if stage == "preflight" else 1)
    if stage != "preflight":
        assert "before any retry" in text
