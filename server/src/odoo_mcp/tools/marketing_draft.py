# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Transgenia (Centrum Transgenia SAS)
"""Write a mass mailing that is still a draft, and say what Odoo stored.

Over RPC nothing keeps the two bodies of a ``mailing.mailing`` equal: the web
editor writes ``body_arch`` (the editable source) and ``body_html`` (what is
sent) together, a plain ``write`` does not. Through the generic tools an agent
sends the same HTML twice and reads both bodies back to check them. This tool
takes the HTML once, writes both fields in one ``write`` and returns only a
short verification: lengths, hashes and counts, never a body.

It writes drafts only and never sends, schedules or tests a mailing: the values
come from a fixed list without ``state``, ``schedule_date`` or
``schedule_type``, and the mapping declares read, create and write on
``mailing.mailing`` and no method call, so the guarded session refuses any
other call. ``mailing.*`` is in the outbound tier: the tool is listed under
profile ``full``, or once the policy file opens ``mailing.mailing``.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ..compat import assert_capability
from ..errors import CompatError, OdooFault
from ..policy import texts
from ..registry import Access, ToolContext, obj, registry
from .marketing import not_installed, parse_domain, positive, unavailable

# The only fields this tool writes, besides the two bodies.
_TEXT_FIELDS = ("name", "subject", "preview", "mailing_domain", "email_from", "reply_to")
_LINK_FIELDS = ("campaign_id", "mail_server_id")
_BODIES = ("body_arch", "body_html")
_SHOWN = ("state", "name", "subject", "preview", "total")
# xmlrpc.client.Transport can repeat a POST when it loses the reply: a second copy.
_COPY_TRANSPORTS = ("jsonrpc", "json2")
_QWEB = {"t_if": re.compile(r"(?<![\w-])t-if\s*="), "t_out": re.compile(r"(?<![\w-])t-out\s*=")}
_TEXT = {"type": "string"}


def _target(args: dict[str, Any]) -> tuple[bool, int]:
    """(whether to copy, the record id): exactly one of mailing_id and copy_from."""
    given = [key for key in ("mailing_id", "copy_from") if key in args]
    if len(given) != 1:
        raise CompatError(
            "pass exactly one of 'mailing_id' and 'copy_from'",
            remediation="mailing_id writes an existing draft; copy_from duplicates a mailing "
            "and writes the new draft")
    return given[0] == "copy_from", positive(args[given[0]], given[0])


def _values(args: dict[str, Any]) -> dict[str, Any]:
    """What one ``write`` sends; refuses what would send or store something else."""
    if "subject" in args and "name" not in args:
        raise CompatError(
            "'subject' needs 'name' in the same call",
            remediation="Odoo 19 renames the mailing and its UTM source when a write "
            "carries subject without name; pass both")
    if "{{" in args.get("body_html", ""):
        raise CompatError(
            "body_html contains '{{', which a mailing sends as written",
            remediation="the body is rendered with QWeb, not with the '{{ }}' of the "
            "subject: write <t t-out=\"object.name\"/> for a value and #{...} inside a "
            "t-attf-* attribute")
    values = {key: args[key] for key in (*_TEXT_FIELDS, *_LINK_FIELDS) if key in args}
    if "mailing_domain" in values:
        parse_domain(values["mailing_domain"], "mailing_domain")
    for key in _LINK_FIELDS:
        if key in values:
            values[key] = positive(values[key], key)
    if "body_html" in args:  # the same HTML in both, in the same write
        values.update(dict.fromkeys(_BODIES, args["body_html"]))
    return values


def _read_fields(ctx: ToolContext, values: dict[str, Any]) -> list[str]:
    """The fields to read back. Checked before a copy, so that a field this Odoo lacks or
    the policy withholds never leaves a copy behind: one that is written is refused, one
    that is only shown is left out."""
    facts = ctx.session.facts()
    assert_capability("mass_mailing_models", facts)
    try:
        known = ctx.session.fields_get("mailing.mailing", ["type"])
    except OdooFault as exc:
        raise not_installed("mailing.mailing") from exc
    policy = ctx.policy
    fields = []
    for name in dict.fromkeys((*_SHOWN, *_BODIES, *values)):
        written = name in values or name == "state"
        withheld = policy is not None and policy.field_withheld("mailing.mailing", name)
        if name not in known and written:
            raise CompatError(f"mailing.mailing: {unavailable(name, facts)}",
                              remediation="leave it out, or check the fields with "
                              "odoo_fields_get")
        if withheld and written:
            raise texts.field(policy, "write", "mailing.mailing", name, layer="B",
                              by_file=policy.field_withheld_by_file("mailing.mailing", name))
        if name in known and not withheld:
            fields.append(name)
    return fields


def _copy(ctx: ToolContext, source: int) -> int:
    result = ctx.session.execute("mailing.mailing", "copy", [[source]],
                                 transports=_COPY_TRANSPORTS)
    if isinstance(result, (list, tuple)) and len(result) == 1:
        result = result[0]
    if type(result) is not int or result < 1:
        raise CompatError(
            f"the copy of mailing {source} has an unknown outcome",
            remediation="look for a new draft of it in Email Marketing before any retry")
    return result


def _read(ctx: ToolContext, record_id: int, fields: list[str]) -> dict[str, Any]:
    rows = ctx.session.execute("mailing.mailing", "read", [[record_id]], {"fields": fields})
    if not rows or not isinstance(rows[0], dict):
        raise CompatError(f"mailing {record_id} not found",
                          remediation="list the mailings with odoo_mailing_overview")
    return rows[0]


def _stored(value: Any) -> Any:
    """A read value as a write sends it: the id of a many2one, '' for an empty text."""
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return value[0]
    return "" if value is False or value is None else value


def _digest(text: str) -> dict[str, Any]:
    return {"length": len(text),
            "sha256": hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()}


def _verification(record_id: int, sent: Any, before: dict[str, Any], after: dict[str, Any],
                  values: dict[str, Any]) -> dict[str, Any]:
    """What Odoo stored, without the bodies; ``sent`` is the HTML of this call, or None."""
    result: dict[str, Any] = {"id": record_id}
    for name in _SHOWN:
        if name in after and (name == "total" or _stored(after[name]) != ""):
            result[name] = after[name]
    bodies = {name: str(_stored(after[name])) for name in _BODIES if name in after}
    result.update({name: _digest(text) for name, text in bodies.items()})
    if len(bodies) == len(_BODIES):  # compared after whitespace normalisation
        arch, html = (" ".join(text.split()) for text in bodies.values())
        result["arch_equals_html"] = arch == html
    if sent is not None:
        result["body_sent"] = _digest(sent)
    for key, pattern in _QWEB.items():  # a sanitizer that drops them shows here
        counts = {name: len(pattern.findall(text)) for name, text in bodies.items()}
        result[key] = counts if sent is None else {"sent": len(pattern.findall(sent)), **counts}
    result["changed_fields"] = sorted(
        name for name in values if _stored(before.get(name)) != _stored(after.get(name)))
    return result


@registry.tool(
    "odoo_mailing_draft_write",
    "Write a mass mailing in state draft, or duplicate one with copy_from and write the new "
    "draft. body_html is given once and stored in body_arch and body_html by one write; "
    "subject needs name; a body with '{{' is refused (QWeb: use t-out). Never sends, "
    "schedules or tests a mailing, never writes its state or schedule. Returns a "
    "verification without the bodies: state, name, subject, preview, total, length and "
    "sha256 of both stored bodies, arch_equals_html, t-if and t-out counts sent and stored, "
    "changed_fields. An error after a copy names the copy: continue with mailing_id. (write "
    "operation)",
    obj({
        "mailing_id": {"type": "integer", "description": "an existing mailing in state draft"},
        "copy_from": {"type": "integer",
                      "description": "a mailing to duplicate; the copy is written"},
        "name": _TEXT,
        "subject": {"type": "string", "description": "needs name in the same call"},
        "preview": _TEXT,
        "body_html": {"type": "string", "description": "one HTML string, QWeb, without '{{'"},
        "mailing_domain": {"type": "string", "description": "the recipients' domain as a "
                           "literal, e.g. \"[('lang', '=', 'es_MX')]\""},
        "campaign_id": {"type": "integer"},
        "mail_server_id": {"type": "integer"},
        "email_from": _TEXT,
        "reply_to": _TEXT,
    }),
    access=Access(fixed=(("read", "mailing.mailing"), ("write", "mailing.mailing"),
                         ("create", "mailing.mailing"))),
    read_only=False,
    destructive=True,
)
def odoo_mailing_draft_write(ctx: ToolContext, args: dict[str, Any]) -> Any:
    copying, record_id = _target(args)
    values = _values(args)
    if not values and not copying:
        raise CompatError("nothing to write", remediation="pass at least one field to change")
    fields = _read_fields(ctx, values)
    source = record_id
    if copying:
        record_id = _copy(ctx, source)
    made = f"mailing {record_id} was created as a copy of {source}; " if copying else ""
    try:
        before = _read(ctx, record_id, fields)
        if before.get("state") != "draft":
            raise CompatError(
                f"mailing {record_id} is in state '{before.get('state')}', not 'draft'",
                remediation=made + "nothing was written to it" if copying else "only a draft "
                "is written; duplicate the mailing with copy_from to get a new draft")
        if values:
            ctx.session.execute("mailing.mailing", "write", [[record_id], values])
        after = _read(ctx, record_id, fields)
    except OdooFault as exc:
        # Odoo's own words, cut short: an error may quote a value, and no body is returned.
        brief = (str(exc).strip().splitlines() or [""])[0][:200]
        raise CompatError(
            f"Odoo refused a step on mailing {record_id}: {brief}",
            remediation=f"{made}correct the values and call again with mailing_id "
            f"{record_id}") from exc
    result = _verification(record_id, args.get("body_html"), before, after, values)
    if copying:
        result["copied_from"] = source
    return result
