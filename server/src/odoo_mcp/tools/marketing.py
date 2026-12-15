# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Transgenia (Centrum Transgenia SAS)
"""Mass mailing (Email Marketing) read tools: compact answers computed here.

A campaign run through the generic tools pulls verbose records, both bodies of
each mailing and lists of recipient ids into the conversation. These tools do
that work on the server and return counts: one short row per mailing (never a
body), the traces of a mailing grouped by status and by failure, and the size
of the audiences of several mailings with the recipients two of them share.

They read ``mailing.mailing`` and ``mailing.trace`` (Odoo 13+; ``trace_status``
from 15.0) and the recipient model the caller names. The mappings declare reads
only, so the guarded session refuses any other call. The draft writer is in
``marketing_draft``.
"""

from __future__ import annotations

import ast
from typing import Any

from ..compat import assert_capability, requires_edition, resolve_model
from ..errors import CompatError, OdooFault
from ..policy.classify import ShapeError, domain_paths
from ..registry import Access, ToolContext, obj, registry
from .crud import odoo_read_group

OVERVIEW_LIMIT = 50  # rows of one odoo_mailing_overview call
AUDIENCE_LIMIT = 50_000  # recipient ids of one mailing held in memory
SAMPLE_LIMIT = 20  # ids shown for one overlap
DOMAIN_TEXT_LIMIT = 20_000  # characters of a mailing_domain that is parsed

_DOMAIN = {
    "type": "array",
    "description": "Odoo search domain on mailing.mailing, e.g. [[\"state\",\"=\",\"draft\"]]",
}
# The mailing.mailing fields of one overview row, in output order. No body field.
_ROW_FIELDS = ("name", "subject", "state", "mailing_model_real", "total", "sent", "delivered",
               "opened_ratio", "clicks_ratio", "replied_ratio", "bounced_ratio", "sent_date",
               "schedule_date", "email_from", "reply_to", "mail_server_id", "campaign_id")
_ROW_KEYS = {"mailing_model_real": "model", "mail_server_id": "mail_server",
             "campaign_id": "campaign"}
# What odoo_mailing_audience_check counts inside an audience, when the recipient
# model has the field: (result key, field, the domain terms added to the audience).
_AUDIENCE_CHECKS = (
    ("blacklisted", "is_blacklisted", [["is_blacklisted", "=", True]]),
    ("bounced", "message_bounce", [["message_bounce", ">", 0]]),
)
_EMAIL_FIELDS = ("email", "email_from")


def not_installed(model: str) -> CompatError:
    return CompatError(f"{model} is not available on this instance",
                       remediation="ensure the 'mass_mailing' module is installed")


def unavailable(name: str, facts: Any) -> str:
    return f"field '{name}' is not available on Odoo {facts.raw_version or facts.version}"


def positive(value: Any, name: str) -> int:
    if isinstance(value, bool) or int(value) != value or value < 1:
        raise CompatError(f"{name} must hold positive record ids")
    return int(value)


def _lists(value: Any) -> Any:
    """Tuples as lists, at any depth: a literal domain is usually written with tuples."""
    if isinstance(value, (list, tuple)):
        return [_lists(item) for item in value]
    return value


def parse_domain(text: Any, label: str) -> list[Any]:
    """The domain a ``mailing_domain`` text holds, read as a Python literal and never
    evaluated. Odoo reads it the same way (``_parse_mailing_domain``) and takes a text it
    cannot read as no recipient, so an expression (a call, a name such as ``uid``) and
    an empty text are refused here; ``[]`` is every record."""
    remedy = ("write the domain as a literal list, e.g. [('country_id.code', '=', 'MX')], "
              "or [] for every record; expressions such as context_today() or uid are not "
              "evaluated")
    if not isinstance(text, str) or not text.strip() or len(text) > DOMAIN_TEXT_LIMIT:
        raise CompatError(f"{label} is not a domain text of 1 to {DOMAIN_TEXT_LIMIT} "
                          "characters", remediation=remedy)
    try:
        value = ast.literal_eval(text.strip())
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        raise CompatError(f"{label} is not a literal domain, so it was not evaluated",
                          remediation=remedy) from None
    domain = _lists(value)
    try:
        if not isinstance(domain, list):
            raise ShapeError(label, "a domain is not a list")
        domain_paths(domain, method=label)
    except ShapeError as exc:
        raise CompatError(f"{label} is not a search domain ({exc.detail})",
                          remediation=remedy) from None
    return domain


def _empty(name: str, value: Any) -> bool:
    """False, null, empty text and empty lists; a zero statistic too, except ``total``."""
    if value is None or value is False or value == "" or value == []:
        return True
    return (name != "total" and isinstance(value, (int, float))
            and not isinstance(value, bool) and value == 0)


def _row(row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"id": row.get("id")}
    for name in fields:
        value = row.get(name)
        if name.endswith("_id") and isinstance(value, (list, tuple)) and len(value) == 2:
            value = {"id": value[0], "name": value[1]}
        if not _empty(name, value):
            out[_ROW_KEYS.get(name, name)] = value
    return out


@registry.tool(
    "odoo_mailing_overview",
    "List mass mailings (Odoo 13+) as compact rows: id, name, subject, state, recipient "
    "model, total, sent, delivered, ratios, dates, sender, reply-to, mail server and "
    "campaign. Never a body. Empty, false and zero values are left out (total is kept); "
    "dropped_fields names the fields this version lacks. Read-only.",
    obj({
        "ids": {"type": "array", "items": {"type": "integer"},
                "description": "mailing ids; combined with domain when both are given"},
        "domain": _DOMAIN,
        "limit": {"type": "integer", "default": 10, "description": "rows, at most 50"},
        "order": {"type": "string", "default": "id desc"},
    }),
    access=Access(fixed=(("read", "mailing.mailing"),)),
)
def odoo_mailing_overview(ctx: ToolContext, args: dict[str, Any]) -> Any:
    facts = ctx.session.facts()
    assert_capability("mass_mailing_models", facts)
    try:
        known = ctx.session.fields_get("mailing.mailing", ["type"])
    except OdooFault as exc:
        raise not_installed("mailing.mailing") from exc
    fields = [name for name in _ROW_FIELDS if name in known]
    domain = list(args.get("domain") or [])
    if "ids" in args:
        domain = [["id", "in", [positive(i, "ids") for i in args["ids"]]], *domain]
    limit = min(max(int(args.get("limit", 10)), 1), OVERVIEW_LIMIT)
    rows = ctx.session.execute(
        "mailing.mailing", "search_read", [domain],
        {"fields": fields, "limit": limit, "order": args.get("order") or "id desc"})
    result: dict[str, Any] = {"count": len(rows or []),
                              "mailings": [_row(row, fields) for row in rows or []]}
    dropped = {name: unavailable(name, facts) for name in _ROW_FIELDS if name not in known}
    if dropped:
        result["dropped_fields"] = dropped
    return result


def _grouped(ctx: ToolContext, domain: list[Any], field: str) -> tuple[dict[str, int], int]:
    """The traces of ``domain`` counted by ``field`` in the database (crud's read_group,
    classic or formatted by version): the counts by value, and the count of all of them."""
    out = odoo_read_group(ctx, {"model": "mailing.trace", "domain": domain,
                                "fields": [field], "groupby": [field]})
    counts: dict[str, int] = {}
    total = 0
    for group in out.get("groups") or []:
        value, count = group.get(field), int(group.get(f"{field}_count") or 0)
        if isinstance(value, (list, tuple)) and value:
            value = value[0]
        total += count
        if value:
            counts[str(value)] = count
    return counts, total


@registry.tool(
    "odoo_mailing_trace_summary",
    "Count the traces of one mass mailing by trace_status and failure_type, grouped in "
    "the database: total, by_status, by_failure and outgoing_with_failure (traces still "
    "outgoing that carry a failure). Needs Odoo 15+. Read-only.",
    obj({"mailing_id": {"type": "integer"}}, required=["mailing_id"]),
    access=Access(fixed=(("read", "mailing.trace"),)),
)
def odoo_mailing_trace_summary(ctx: ToolContext, args: dict[str, Any]) -> Any:
    facts = ctx.session.facts()
    assert_capability("mass_mailing_models", facts)
    assert_capability("mailing_trace_status", facts)
    mailing_id = positive(args["mailing_id"], "mailing_id")
    try:
        known = ctx.session.fields_get("mailing.trace", ["type"])
    except OdooFault as exc:
        raise not_installed("mailing.trace") from exc
    if "trace_status" not in known:  # the version says 15+, this Odoo says otherwise
        raise CompatError(
            "feature 'mailing_trace_status' is not available on this Odoo: mailing.trace "
            "has no field 'trace_status'",
            remediation="read the fields of mailing.trace with odoo_fields_get and group "
            "its status field with odoo_read_group")
    domain: list[Any] = [["mass_mailing_id", "=", mailing_id]]
    by_status, total = _grouped(ctx, domain, "trace_status")
    result: dict[str, Any] = {"mailing_id": mailing_id, "total": total,
                              "by_status": by_status, "by_failure": {}}
    if "failure_type" not in known:
        result["dropped_fields"] = {"failure_type": unavailable("failure_type", facts)}
        return result
    result["by_failure"] = _grouped(ctx, domain, "failure_type")[0]
    result["outgoing_with_failure"] = ctx.session.execute(
        "mailing.trace", "search_count",
        [[*domain, ["trace_status", "=", "outgoing"], ["failure_type", "!=", False]]])
    return result


def _audience_domains(ctx: ToolContext, recipients: str, facts: Any,
                      mailing_ids: list[int]) -> dict[int, Any]:
    """The parsed ``mailing_domain`` of each mailing, all of them on ``recipients``;
    None for a mailing without a domain text, which Odoo sends to nobody."""
    rows = ctx.session.execute("mailing.mailing", "read", [mailing_ids],
                               {"fields": ["mailing_model_real", "mailing_domain"]})
    found = {row["id"]: row for row in rows or [] if isinstance(row, dict) and "id" in row}
    missing = [i for i in mailing_ids if i not in found]
    if missing:
        raise CompatError(f"mailing(s) {missing} not found",
                          remediation="list the mailings with odoo_mailing_overview")
    domains: dict[int, Any] = {}
    for mailing_id in mailing_ids:
        real = found[mailing_id].get("mailing_model_real")
        if not isinstance(real, str) or resolve_model(real, facts) != recipients:
            raise CompatError(
                f"mailing {mailing_id} is sent to '{real or 'no model'}', not '{recipients}'",
                remediation="call the tool once per recipient model, with model set to it "
                "(model in odoo_mailing_overview)")
        text = found[mailing_id].get("mailing_domain")
        domains[mailing_id] = None if not text or not str(text).strip() else parse_domain(
            text, f"mailing_domain of mailing {mailing_id}")
    return domains


def _audience_checks(known: Any) -> list[tuple[str, list[Any]]]:
    """(result key, extra domain terms) of each count the recipient model allows."""
    email = next((name for name in _EMAIL_FIELDS if name in known), None)
    checks = [("without_email", ["|", [email, "=", False], [email, "=", ""]])] if email else []
    return checks + [(key, terms) for key, field, terms in _AUDIENCE_CHECKS if field in known]


@registry.tool(
    "odoo_mailing_audience_check",
    "Count the audience of 1 to 20 mass mailings on one recipient model and find the "
    "recipients two of them share, without returning the audiences: per mailing count, "
    "without_email, blacklisted and bounced; overlaps gives each pair that shares "
    "recipients, with its count and a few sample ids. Each mailing_domain is read as a "
    "literal, never evaluated (no_domain: none stored, so no recipient). Refuses another "
    "model, a domain that is not a literal and an audience over 50,000 records. Read-only.",
    obj({
        "model": {"type": "string", "description": "the recipient model of the mailings "
                  "(model in odoo_mailing_overview)"},
        "mailing_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1,
                        "maxItems": 20},
        "sample": {"type": "integer", "default": 5,
                   "description": "ids shown per overlap, at most 20"},
    }, required=["model", "mailing_ids"]),
    access=Access(arg_ops=("read",), fixed=(("read", "mailing.mailing"),)),
)
def odoo_mailing_audience_check(ctx: ToolContext, args: dict[str, Any]) -> Any:
    facts = ctx.session.facts()
    assert_capability("mass_mailing_models", facts)
    model = resolve_model(args["model"], facts)
    requires_edition(model, facts)
    mailing_ids = list(dict.fromkeys(positive(i, "mailing_ids") for i in args["mailing_ids"]))
    sample = min(max(int(args.get("sample", 5)), 0), SAMPLE_LIMIT)
    domains = _audience_domains(ctx, model, facts, mailing_ids)
    checks = _audience_checks(ctx.session.fields_get(model, ["type"]))
    audiences: dict[int, set[int]] = {}
    rows: list[dict[str, Any]] = []
    for mailing_id in mailing_ids:
        domain = domains[mailing_id]
        if domain is None:  # no domain text: nothing is searched, as Odoo finds nobody
            audiences[mailing_id] = set()
            rows.append({"id": mailing_id, "count": 0, "no_domain": True})
            continue
        ids = ctx.session.execute(model, "search", [domain], {"limit": AUDIENCE_LIMIT + 1})
        if len(ids) > AUDIENCE_LIMIT:
            raise CompatError(
                f"the audience of mailing {mailing_id} is over {AUDIENCE_LIMIT} records",
                remediation="this tool compares audiences in memory and stops there; count "
                "larger ones with odoo_search_count")
        audiences[mailing_id] = set(ids)
        row: dict[str, Any] = {"id": mailing_id, "count": len(ids)}
        for key, terms in checks:
            row[key] = ctx.session.execute(model, "search_count", [[*domain, *terms]])
        rows.append(row)
    overlaps = []
    for index, first in enumerate(mailing_ids):
        for second in mailing_ids[index + 1:]:
            shared = audiences[first] & audiences[second]
            if shared:
                overlaps.append({"mailings": [first, second], "count": len(shared),
                                 "sample_ids": sorted(shared)[:sample]})
    pairs = len(mailing_ids) * (len(mailing_ids) - 1) // 2
    return {"model": model, "mailings": rows, "pairs_checked": pairs, "overlaps": overlaps}
