# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Transgenia (Centrum Transgenia SAS)
"""The mass mailing tools: compact reads, and a draft writer that never sends.

Every case runs through the server (Layer A, then the guarded session) against a
scripted Odoo, so what a test sees is what an agent gets, and ``session.calls`` is
everything that reached Odoo.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from policy_fakes import (
    FIELDS,
    REASON,
    SEP,
    ScriptedSession,
    call,
    guarded,
    policy,
    refused,
    server,
)

from odoo_mcp.errors import CompatError, OdooFault, PolicyEnvelopeError
from odoo_mcp.policy.model import Policy
from odoo_mcp.policy.texts import TIER_HINTS
from odoo_mcp.registry import registry
from odoo_mcp.tools import marketing, marketing_draft

OVERVIEW, TRACES = "odoo_mailing_overview", "odoo_mailing_trace_summary"
AUDIENCE, DRAFT = "odoo_mailing_audience_check", "odoo_mailing_draft_write"
FULL = Policy(profile_name="full")
OPENED = {"mailing.mailing": {"create": True, "write": True, "reason": REASON}}
SEND_METHODS = ("action_send_mail", "action_launch", "action_schedule", "action_test",
                "send_mail_test", "action_put_in_queue")
OLD = "<p>cuerpo anterior</p>"
HTML = ("<div><p>Hola<span t-if='object.x_tg_saludo'>, <span t-out='object.x_tg_saludo'>"
        "nombre</span></span>:</p><p>Texto del correo.</p></div>")


def _mailing(record_id: int = 7, **changes: Any) -> dict[str, Any]:
    row = {"id": record_id, "name": f"E2 {record_id}", "subject": "Asunto", "preview": False,
           "state": "draft", "mailing_model_real": "res.partner",
           "mailing_domain": "[('lang', '=', 'es_MX')]", "total": 3, "sent": 0, "delivered": 0,
           "opened_ratio": 0.0, "clicks_ratio": 0.0, "replied_ratio": 0.0, "bounced_ratio": 0.0,
           "sent_date": False, "schedule_date": False, "schedule_type": "now",
           "email_from": "equipo@example.com", "reply_to": False,
           "mail_server_id": [3, "Mailgun"], "campaign_id": [53, "E2"],
           "body_arch": OLD, "body_html": OLD}
    return {**row, **changes}


class Mailings:
    """The mailing.mailing table of a scripted Odoo: search_read, read, copy and write."""

    def __init__(self, *rows: dict[str, Any], sanitize: Any = None, copy_state: str = "draft",
                 copy_as_list: bool = False) -> None:
        self.rows = {row["id"]: dict(row) for row in rows}
        self.sanitize, self.copy_state, self.copy_as_list = sanitize, copy_state, copy_as_list
        self.writes: list[dict[str, Any]] = []

    def session(self, version: int = 19, **kwargs: Any) -> ScriptedSession:
        results = {("mailing.mailing", name): getattr(self, name)
                   for name in ("search_read", "read", "copy", "write")}
        return ScriptedSession(version=version, results={**results, **kwargs.pop("results", {})},
                               **kwargs)

    @staticmethod
    def _pick(row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
        return {"id": row["id"], **{name: row[name] for name in fields if name in row}}

    def search_read(self, args: Any, kwargs: Any, ids: Any) -> list[dict[str, Any]]:
        rows = sorted(self.rows.values(), key=lambda row: -row["id"])[:kwargs["limit"]]
        return [self._pick(row, kwargs["fields"]) for row in rows]

    def read(self, args: Any, kwargs: Any, ids: Any) -> list[dict[str, Any]]:
        return [self._pick(self.rows[i], kwargs["fields"]) for i in args[0] if i in self.rows]

    def copy(self, args: Any, kwargs: Any, ids: Any) -> Any:
        source, new = self.rows[args[0][0]], max(self.rows) + 1
        self.rows[new] = {**source, "id": new, "name": f"{source['name']} (copy)",
                          "state": self.copy_state}
        return [new] if self.copy_as_list else new

    def write(self, args: Any, kwargs: Any, ids: Any) -> bool:
        record_ids, values = args
        self.writes.append(dict(values))
        stored = dict(values)
        if self.sanitize and "body_html" in stored:
            stored["body_html"] = self.sanitize(stored["body_html"])
        for record_id in record_ids:
            self.rows[record_id].update(stored)
        return True


def _ok(srv: Any, tool: str, **args: Any) -> dict[str, Any]:
    error, text = call(srv, tool, **args)
    assert not error, text
    assert OLD not in text and HTML not in text  # no tool returns a body
    return json.loads(text)


def _refusal(srv: Any, tool: str, **args: Any) -> str:
    error, text = call(srv, tool, **args)
    assert error, text
    assert OLD not in text and HTML not in text
    return text


def _digest(text: str) -> dict[str, Any]:
    return {"length": len(text), "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def test_the_four_tools_are_registered_with_their_mappings() -> None:
    reads = {OVERVIEW: [("read", "mailing.mailing")], TRACES: [("read", "mailing.trace")],
             AUDIENCE: [("read", "mailing.mailing")]}
    for name, fixed in reads.items():
        tool = registry.get(name)
        assert tool.read_only and list(tool.access.fixed) == fixed and not tool.access.internal
    assert registry.get(AUDIENCE).access.arg_ops == ("read",)
    draft = registry.get(DRAFT)
    assert not draft.read_only and draft.destructive is True
    assert set(draft.access.fixed) == {(op, "mailing.mailing") for op in ("read", "write", "create")}
    # no method call is declared, so the guarded session refuses any (envelope test below)
    assert draft.access.dynamic is None and not draft.access.internal and not draft.access.arg_ops


# --- odoo_mailing_overview ----------------------------------------------------------------

def test_overview_asks_only_for_the_fields_this_version_has_and_never_for_a_body() -> None:
    lacking = {name: info for name, info in FIELDS["mailing.mailing"].items()
               if name not in ("clicks_ratio", "schedule_date")}
    store = Mailings(
        _mailing(7), _mailing(8, total=0),
        _mailing(9, state="done", total=741, sent=741, delivered=700, opened_ratio=31.5,
                 sent_date="2026-12-01 16:00:00", reply_to="efrain@example.com", preview="Vista"))
    session = store.session(version=14, fields={"mailing.mailing": lacking})
    out = _ok(server(session), OVERVIEW, ids=[7, 8, 9], domain=[["state", "!=", "cancel"]],
              limit=500)
    args, kwargs, _ids = session.call("mailing.mailing", "search_read")
    assert args == [[["id", "in", [7, 8, 9]], ["state", "!=", "cancel"]]]
    assert kwargs["limit"] == 50 and kwargs["order"] == "id desc"  # the cap, the default order
    assert not {"clicks_ratio", "schedule_date", "body_arch", "body_html"} & set(kwargs["fields"])
    assert out["dropped_fields"] == {
        "clicks_ratio": "field 'clicks_ratio' is not available on Odoo 14.0",
        "schedule_date": "field 'schedule_date' is not available on Odoo 14.0"}
    link = {"mail_server": {"id": 3, "name": "Mailgun"}, "campaign": {"id": 53, "name": "E2"}}
    draft = {"name": "E2 7", "subject": "Asunto", "state": "draft", "model": "res.partner",
             "email_from": "equipo@example.com", **link}
    assert out["count"] == 3 and out["mailings"] == [
        {"id": 9, **draft, "name": "E2 9", "state": "done", "total": 741, "sent": 741,
         "delivered": 700, "opened_ratio": 31.5, "sent_date": "2026-12-01 16:00:00",
         "reply_to": "efrain@example.com"},
        {"id": 8, **draft, "name": "E2 8", "total": 0},  # empty and zero left out, total kept
        {"id": 7, **draft, "total": 3}]
    assert session.sent() == [("mailing.mailing", "search_read")]


def test_overview_defaults_and_a_version_or_an_instance_without_mass_mailing() -> None:
    session = Mailings(*(_mailing(i) for i in range(1, 15))).session()
    out = _ok(server(session), OVERVIEW)
    assert out["count"] == 10 and "dropped_fields" not in out  # default limit, every field
    assert session.call("mailing.mailing", "search_read")[0] == [[]]
    old = ScriptedSession(version=12)
    assert _refusal(server(old), OVERVIEW).startswith(
        "feature 'mass_mailing_models' is not available on Odoo 12")
    assert old.calls == [] and old.metadata == []
    missing = ScriptedSession(failing={"mailing.mailing"})
    assert "ensure the 'mass_mailing' module" in _refusal(server(missing), OVERVIEW)
    assert missing.calls == []


# --- odoo_mailing_trace_summary ---------------------------------------------------------

STATUS = {"sent": 40, "outgoing": 12, "bounce": 2}
FAILURE = {False: 42, "mail_smtp": 10, "mail_bl": 2}


def _traces(version: int) -> ScriptedSession:
    counts = {"trace_status": STATUS, "failure_type": FAILURE}

    def classic(args: Any, kwargs: Any, ids: Any) -> list[dict[str, Any]]:
        (field,) = args[2]
        return [{field: value, f"{field}_count": count, "__domain": []}
                for value, count in counts[field].items()]

    def formatted(args: Any, kwargs: Any, ids: Any) -> list[dict[str, Any]]:
        (field,) = kwargs["groupby"]
        return [{field: value, "__count": count, "__extra_domain": [[field, "=", value]]}
                for value, count in counts[field].items()]

    return ScriptedSession(version=version, results={
        ("mailing.trace", "read_group"): classic,
        ("mailing.trace", "formatted_read_group"): formatted,
        ("mailing.trace", "search_count"): 10})


@pytest.mark.parametrize(("version", "method"), [(15, "read_group"), (17, "read_group"),
                                                 (19, "formatted_read_group")])
def test_trace_summary_groups_in_the_database(version: int, method: str) -> None:
    session = _traces(version)
    out = _ok(server(session), TRACES, mailing_id=211)
    assert out == {"mailing_id": 211, "total": 54, "by_status": STATUS,
                   "by_failure": {"mail_smtp": 10, "mail_bl": 2}, "outgoing_with_failure": 10}
    assert session.sent() == [("mailing.trace", method)] * 2 + [("mailing.trace", "search_count")]
    assert session.call("mailing.trace", method)[0][0] == [["mass_mailing_id", "=", 211]]
    assert session.call("mailing.trace", "search_count")[0] == [[
        ["mass_mailing_id", "=", 211], ["trace_status", "=", "outgoing"],
        ["failure_type", "!=", False]]]


def test_trace_summary_is_not_supported_before_trace_status() -> None:
    session = _traces(14)
    assert _refusal(server(session), TRACES, mailing_id=211) == (
        f"feature 'mailing_trace_status' is not available on Odoo 14{SEP}mailing.trace has "
        "trace_status from Odoo 15; on 13 and 14 group its 'state' field with odoo_read_group")
    assert session.calls == [] and session.metadata == []
    # a 15+ whose mailing.trace has no trace_status: the same refusal, nothing guessed
    odd = _traces(16)
    odd.fields["mailing.trace"] = {"mass_mailing_id": {"type": "many2one"},
                                   "state": {"type": "selection"}}
    assert "mailing.trace has no field 'trace_status'" in _refusal(server(odd), TRACES,
                                                                  mailing_id=211)
    assert odd.calls == []
    assert "mailing_id must hold positive record ids" in _refusal(server(_traces(17)), TRACES,
                                                                 mailing_id=0)


# --- odoo_mailing_audience_check -----------------------------------------------------------

AUDIENCES = {"es_MX": [1, 2, 3, 4], "en_US": [4, 5, 6], "pt_BR": [7, 8]}
FLAGS = {"email": 1, "is_blacklisted": 2, "message_bounce": 0}
CONTACT = {**FIELDS["res.partner"], "is_blacklisted": {"type": "boolean"},
           "message_bounce": {"type": "integer"}}


def _audience(*rows: dict[str, Any], flags: bool = True) -> ScriptedSession:
    rows = rows or tuple(_mailing(i, mailing_domain=f"[('lang', '=', '{lang}')]")
                         for i, lang in zip((7, 8, 9), AUDIENCES))
    return Mailings(*rows).session(
        fields={"res.partner": CONTACT} if flags else None,
        results={("res.partner", "search"): lambda args, kwargs, ids: AUDIENCES[args[0][0][2]],
                 ("res.partner", "search_count"): lambda args, kwargs, ids: FLAGS[args[0][-1][0]]})


def test_audience_check_counts_and_finds_what_two_mailings_share() -> None:
    session = _audience()
    out = _ok(server(session), AUDIENCE, model="res.partner", mailing_ids=[7, 8, 9, 7])
    flags = {"without_email": 1, "blacklisted": 2, "bounced": 0}
    assert out == {"model": "res.partner", "pairs_checked": 3,
                   "mailings": [{"id": 7, "count": 4, **flags}, {"id": 8, "count": 3, **flags},
                                {"id": 9, "count": 2, **flags}],
                   "overlaps": [{"mailings": [7, 8], "count": 1, "sample_ids": [4]}]}
    searches = [(a, k) for model, method, a, k, _i in session.calls if method == "search"]
    assert searches[0] == ([[["lang", "=", "es_MX"]]], {"limit": marketing.AUDIENCE_LIMIT + 1})
    counted = [a[0] for model, method, a, _k, _i in session.calls if method == "search_count"]
    assert counted[:3] == [
        [["lang", "=", "es_MX"], "|", ["email", "=", False], ["email", "=", ""]],
        [["lang", "=", "es_MX"], ["is_blacklisted", "=", True]],
        [["lang", "=", "es_MX"], ["message_bounce", ">", 0]]]
    # a mailing without a domain text has no recipient in Odoo: nothing is searched for it
    blank = _audience(_mailing(7, mailing_domain=False), _mailing(8, mailing_domain=" "),
                      _mailing(9, mailing_domain="[('lang', '=', 'pt_BR')]"))
    out = _ok(server(blank), AUDIENCE, model="res.partner", mailing_ids=[7, 8, 9])
    assert out["mailings"] == [{"id": 7, "count": 0, "no_domain": True},
                               {"id": 8, "count": 0, "no_domain": True},
                               {"id": 9, "count": 2, **flags}]
    assert out["overlaps"] == [] and blank.sent("search") == [("res.partner", "search")]
    # a model without the blacklist and bounce fields: those counts are left out
    plain = _ok(server(_audience(flags=False)), AUDIENCE, model="res.partner", mailing_ids=[9])
    assert plain["mailings"] == [{"id": 9, "count": 2, "without_email": 1}]
    assert plain["pairs_checked"] == 0 and plain["overlaps"] == []


def test_audience_overlap_samples_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(AUDIENCES, "es_MX", list(range(1, 41)))
    monkeypatch.setitem(AUDIENCES, "en_US", list(range(11, 61)))
    for sample, shown in ((None, 5), (2, 2), (99, 20), (0, 0)):
        args = {"model": "res.partner", "mailing_ids": [7, 8]}
        out = _ok(server(_audience()), AUDIENCE, **(args if sample is None
                                                    else {**args, "sample": sample}))
        assert out["overlaps"] == [{"mailings": [7, 8], "count": 30,
                                    "sample_ids": list(range(11, 11 + shown))}]


def test_audience_over_the_hard_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(marketing, "AUDIENCE_LIMIT", 3)
    session = _audience()
    text = _refusal(server(session), AUDIENCE, model="res.partner", mailing_ids=[7, 8])
    assert text.startswith("the audience of mailing 7 is over 3 records")
    assert session.call("res.partner", "search")[1] == {"limit": 4}


@pytest.mark.parametrize("domain", [
    "[('name', '=', open({path!r}, 'w').write('x'))]",
    "[('id', 'in', __import__('pathlib').Path({path!r}).write_text('x'))]",
    "[('create_date', '>=', context_today())]", "[('user_id', '=', uid)]",
    "[('id', 'in', [i for i in range(9)])]", "[('name', '=', 'a'",
])
def test_a_domain_that_is_not_a_literal_is_refused_and_never_executed(
        tmp_path: Path, domain: str) -> None:
    target = tmp_path / "executed.txt"
    session = _audience(_mailing(7, mailing_domain=domain.format(path=str(target))), _mailing(8))
    text = _refusal(server(session), AUDIENCE, model="res.partner", mailing_ids=[7, 8])
    assert text.startswith("mailing_domain of mailing 7 is not a literal domain, so it was not "
                           "evaluated")
    assert not target.exists()
    assert session.sent() == [("mailing.mailing", "read")]  # no audience was searched


def test_parse_domain_reads_literals_only() -> None:
    assert marketing.parse_domain(
        "[('a', '=', 1), '|', ('b', 'in', (1, 2)), ('c.d', '!=', False)]", "x") == [
            ["a", "=", 1], "|", ["b", "in", [1, 2]], ["c.d", "!=", False]]
    assert marketing.parse_domain(" [] ", "x") == []  # every record, written out
    for empty in (False, None, "", "  "):  # Odoo reads these as no recipient: never as []
        with pytest.raises(CompatError, match="x is not a domain text of 1 to 20000"):
            marketing.parse_domain(empty, "x")
    for text in ("{'a': 1}", "[1, 2]", "'text'", "[('a', '=')]", "[('a', 1, 2)]", "7"):
        with pytest.raises(CompatError, match="x is not a search domain"):
            marketing.parse_domain(text, "x")
    with pytest.raises(CompatError, match="x is not a domain text of 1 to 20000"):
        marketing.parse_domain("[" + " " * 20_000 + "]", "x")


def test_audience_check_refuses_another_model_a_missing_mailing_and_a_withheld_field() -> None:
    session = _audience(_mailing(7), _mailing(9, mailing_model_real="mailing.contact"))
    args = {"model": "res.partner"}
    assert _refusal(server(session), AUDIENCE, mailing_ids=[7, 9], **args).startswith(
        "mailing 9 is sent to 'mailing.contact', not 'res.partner'")
    assert _refusal(server(session), AUDIENCE, mailing_ids=[7, 99], **args).startswith(
        "mailing(s) [99] not found")
    assert ("res.partner", "search") not in session.sent()
    # a stored domain is checked like any other: the guarded session refuses a withheld field
    secret = _audience(_mailing(7, mailing_domain="[('signup_token', '!=', False)]"))
    text = _refusal(server(secret), AUDIENCE, mailing_ids=[7], **args)
    assert "permission policy" in text and "signup_token" in text
    assert ("res.partner", "search") not in secret.sent()


# --- odoo_mailing_draft_write ----------------------------------------------------------------

CHANGES = {"name": "E2 ES C-level", "subject": "Tu acceso", "preview": "Vista previa",
           "body_html": HTML, "mailing_domain": "[('lang', '=', 'es_MX')]", "campaign_id": 53,
           "mail_server_id": 3, "email_from": "Equipo <equipo@example.com>",
           "reply_to": "efrain@example.com"}
SHOWN = {"state": "draft", "name": "E2 ES C-level", "subject": "Tu acceso", "total": 3}
QWEB = {"sent": 1, "body_arch": 1, "body_html": 1}


@pytest.mark.parametrize("p", [FULL, policy(models=OPENED)], ids=["full", "opened"])
def test_draft_write_sends_one_write_with_both_bodies_and_returns_a_verification(
        p: Policy) -> None:
    store = Mailings(_mailing(7))
    session = store.session()
    out = _ok(server(session, p=p), DRAFT, mailing_id=7, **CHANGES)
    written = {key: value for key, value in CHANGES.items() if key != "body_html"}
    assert store.writes == [{**written, "body_arch": HTML, "body_html": HTML}]  # one write
    assert session.call("mailing.mailing", "write")[0][0] == [7]
    assert session.sent() == [("mailing.mailing", "read"), ("mailing.mailing", "write"),
                              ("mailing.mailing", "read")]
    assert out == {
        "id": 7, **SHOWN, "preview": "Vista previa", "body_arch": _digest(HTML),
        "body_html": _digest(HTML), "arch_equals_html": True, "body_sent": _digest(HTML),
        "t_if": QWEB, "t_out": QWEB,
        "changed_fields": ["body_arch", "body_html", "email_from", "name", "preview",
                           "reply_to", "subject"]}


def test_draft_write_shows_what_the_sanitizer_did_to_the_stored_body() -> None:
    stripped = Mailings(_mailing(7), sanitize=lambda html: html.replace(
        " t-if='object.x_tg_saludo'", ""))
    out = _ok(server(stripped.session(), p=FULL), DRAFT, mailing_id=7, body_html=HTML)
    assert out["t_if"] == {"sent": 1, "body_arch": 1, "body_html": 0} and out["t_out"] == QWEB
    assert out["arch_equals_html"] is False and out["body_html"] != out["body_sent"]
    assert out["body_arch"] == out["body_sent"] == _digest(HTML)
    # a sanitizer that only changes whitespace: other bytes, the same body
    spaced = Mailings(_mailing(7), sanitize=lambda html: html.replace(" ", "\n  ") + "\n")
    out = _ok(server(spaced.session(), p=FULL), DRAFT, mailing_id=7, body_html=HTML)
    assert out["arch_equals_html"] is True and out["body_html"] != out["body_arch"]


@pytest.mark.parametrize("as_list", [False, True], ids=["id", "list of one id"])
def test_copy_from_duplicates_then_writes_the_new_draft(as_list: bool) -> None:
    store = Mailings(_mailing(7, state="done"), copy_as_list=as_list)
    session = store.session()
    out = _ok(server(session, p=FULL), DRAFT, copy_from=7, name="E2 EN", subject="Your access",
              body_html=HTML)
    assert out["id"] == 8 and out["copied_from"] == 7 and out["state"] == "draft"
    assert (out["name"], out["subject"]) == ("E2 EN", "Your access")
    assert session.sent() == [("mailing.mailing", "copy"), ("mailing.mailing", "read"),
                              ("mailing.mailing", "write"), ("mailing.mailing", "read")]
    assert session.call("mailing.mailing", "copy")[0] == [[7]]
    assert session.call("mailing.mailing", "write")[0][0] == [8]
    assert store.rows[7] == _mailing(7, state="done")  # the source is not touched
    # copy_from alone: a duplicate, nothing written, no body counted as sent
    alone = Mailings(_mailing(7, state="done"))
    out = _ok(server(alone.session(), p=FULL), DRAFT, copy_from=7)
    assert alone.writes == [] and out["changed_fields"] == [] and "body_sent" not in out
    assert out["id"] == 8 and out["t_out"] == {"body_arch": 0, "body_html": 0}


@pytest.mark.parametrize(("args", "said"), [
    ({"name": "x"}, "pass exactly one of 'mailing_id' and 'copy_from'"),
    ({"mailing_id": 7, "copy_from": 7, "name": "x"}, "pass exactly one of"),
    ({"mailing_id": 7, "subject": "Solo asunto"}, "'subject' needs 'name' in the same call"),
    ({"mailing_id": 7, "body_html": "<p>Hola {{ object.name }}</p>"}, "t-out"),
    ({"copy_from": 7, "body_html": "<a t-attf-href='/x/{{ object.id }}'>x</a>"}, "t-out"),
    ({"mailing_id": 7}, "nothing to write"),
    ({"mailing_id": 0, "name": "x"}, "mailing_id must hold positive record ids"),
    ({"mailing_id": 7, "campaign_id": 0}, "campaign_id must hold positive record ids"),
    ({"mailing_id": 7, "mailing_domain": "[('id', 'in', list(range(9)))]"},
     "mailing_domain is not a literal domain"),
    ({"mailing_id": 7, "mailing_domain": ""}, "mailing_domain is not a domain text"),
    ({"mailing_id": 7, "state": "done"}, "unexpected property 'state'"),
    ({"mailing_id": 7, "schedule_date": "2026-12-24 10:00:00"}, "unexpected property"),
])
def test_draft_write_refusals_reach_odoo_with_nothing(args: dict[str, Any], said: str) -> None:
    store = Mailings(_mailing(7))
    session = store.session()
    assert said in _refusal(server(session, p=FULL), DRAFT, **args)
    assert session.calls == [] and session.metadata == [] and store.rows[7] == _mailing(7)


@pytest.mark.parametrize("state", ["in_queue", "sending", "done"])
def test_only_a_draft_is_written(state: str) -> None:
    store = Mailings(_mailing(7, state=state))
    session = store.session()
    text = _refusal(server(session, p=FULL), DRAFT, mailing_id=7, name="x", body_html=HTML)
    assert text.startswith(f"mailing 7 is in state '{state}', not 'draft'")
    assert session.sent() == [("mailing.mailing", "read")] and store.writes == []
    # a copy that does not come out as a draft is left as it is, and named
    odd = Mailings(_mailing(7), copy_state=state)
    session = odd.session()
    text = _refusal(server(session, p=FULL), DRAFT, copy_from=7, name="x")
    assert f"mailing 8 is in state '{state}', not 'draft'" in text
    assert "mailing 8 was created as a copy of 7; nothing was written to it" in text
    assert odd.writes == [] and ("mailing.mailing", "write") not in session.sent()


def test_a_field_this_odoo_lacks_or_the_policy_withholds_is_refused_before_a_copy() -> None:
    old = {name: info for name, info in FIELDS["mailing.mailing"].items() if name != "preview"}
    session = Mailings(_mailing(7)).session(version=13, fields={"mailing.mailing": old})
    assert "field 'preview' is not available on Odoo 13.0" in _refusal(
        server(session, p=FULL), DRAFT, copy_from=7, name="x", preview="Vista")
    assert session.calls == []
    out = _ok(server(session, p=FULL), DRAFT, mailing_id=7, name="x")  # shown fields adapt
    assert "preview" not in out and "preview" not in session.call("mailing.mailing", "read")[1][
        "fields"]
    withheld = policy(models=OPENED, fields={"withhold": ["mailing.mailing.reply_to"]})
    session = Mailings(_mailing(7)).session()
    text = _refusal(server(session, p=withheld), DRAFT, copy_from=7, reply_to="a@example.com")
    assert "fields.withhold" in text and session.calls == []


def test_an_odoo_error_is_cut_short_and_names_the_copy() -> None:
    def fault(args: Any, kwargs: Any, ids: Any) -> Any:
        raise OdooFault(f"ValidationError: the value is not valid\nFailing row contains ({HTML})")

    session = Mailings(_mailing(7)).session(results={("mailing.mailing", "write"): fault})
    text = _refusal(server(session, p=FULL), DRAFT, copy_from=7, name="x", body_html=HTML)
    assert text == ("Odoo refused a step on mailing 8: ValidationError: the value is not valid"
                    f"{SEP}mailing 8 was created as a copy of 7; correct the values and call "
                    "again with mailing_id 8")


def test_the_draft_writer_needs_the_outbound_tier_opened() -> None:
    for profile, hidden in (("readonly", True), ("standard", True), ("builder", True),
                            ("full", False)):
        assert Policy(profile_name=profile).tool_visible(registry.get(DRAFT)) is not hidden
    store = Mailings(_mailing(7))
    session = store.session()
    for p, op in ((Policy(), "write"),
                  (policy(models={"mailing.mailing": {"write": True, "reason": REASON}}),
                   "create")):
        assert _refusal(server(session, p=p), DRAFT, mailing_id=7, name="x") == refused(
            op, "mailing.mailing", "tier:outbound", TIER_HINTS["outbound"], layer="A")
    assert "ODOO_READONLY=1" in _refusal(server(session, p=FULL, readonly=True), DRAFT,
                                         mailing_id=7, name="x")
    assert session.calls == [] and store.writes == []
    # the read tools stay listed and working in every profile: mailing.* is readable
    for profile in ("readonly", "standard", "builder", "full"):
        p = Policy(profile_name=profile)
        assert all(p.tool_visible(registry.get(name)) for name in (OVERVIEW, TRACES, AUDIENCE))
        assert _ok(server(store.session(), p=p), OVERVIEW)["count"] == 1


def test_no_tool_ever_calls_a_method_that_sends_schedules_or_tests() -> None:
    store = Mailings(_mailing(7), _mailing(8, state="done"))
    session = store.session(results={
        ("res.partner", "search"): [1, 2], ("res.partner", "search_count"): 0,
        ("mailing.trace", "formatted_read_group"): [], ("mailing.trace", "search_count"): 0})
    srv = server(session, p=FULL)
    _ok(srv, OVERVIEW)
    _ok(srv, TRACES, mailing_id=7)
    _ok(srv, AUDIENCE, model="res.partner", mailing_ids=[7, 8])
    _ok(srv, DRAFT, mailing_id=7, **CHANGES)
    _ok(srv, DRAFT, copy_from=8, **CHANGES)
    _refusal(srv, DRAFT, mailing_id=8, name="x")
    methods = {method for _model, method in session.sent()}
    assert methods == {"search_read", "formatted_read_group", "search_count", "read", "search",
                       "write", "copy"}
    # what was written: never the state or the schedule
    assert store.writes and all(
        not {"state", "schedule_date", "schedule_type"} & set(values) for values in store.writes)
    assert [row["state"] for row in store.rows.values()] == ["draft", "done", "draft"]
    for module in (marketing, marketing_draft):  # the names are not even in the source
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert not [name for name in SEND_METHODS if name in source]
    # and the mapping declares no call: the guarded session refuses one, profile full included
    for tool, args in ((DRAFT, {"mailing_id": 7, "name": "x"}), (OVERVIEW, {})):
        raw = store.session()
        g, _scope = guarded(tool, args, p=FULL, session=raw)
        for method in SEND_METHODS:
            with pytest.raises(PolicyEnvelopeError):
                g.execute("mailing.mailing", method, [[7]])
        assert raw.calls == []
