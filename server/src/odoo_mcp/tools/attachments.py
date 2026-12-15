# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Transgenia (Centrum Transgenia SAS)
"""Private binary attachments on existing records, with a read-only preflight."""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import re
from typing import Any

from ..compat import method_available, requires_edition, resolve_model
from ..errors import CompatError, PolicyError
from ..policy import texts
from ..registry import Access, Internal, ToolContext, obj, registry
from .online import HARD_MAX_BYTES

_FIELDS = ["id", "name", "res_model", "res_id", "res_field", "type", "public", "checksum", "file_size"]
_ARGS = {
    "model": {"type": "string", "description": "Technical name of the parent model."},
    "res_id": {"type": "integer", "description": "Positive id of the existing parent record."},
    "filename": {"type": "string", "description": "A plain file name without a path."},
    "content_base64": {"type": "string", "description": "Canonical base64, up to 5 MiB decoded."},
    "sha256": {"type": "string", "description": "Expected SHA-256 of the file, 64 hex digits."},
}
_REQUIRED = ["model", "res_id", "filename", "content_base64"]
# xmlrpc.client.Transport can repeat a POST when it loses the reply.
_WRITE_TRANSPORTS = ("jsonrpc", "json2")


def _create_access(call: Any, scope: Any) -> bool:
    """The model-level create check never takes an attachment id or values."""
    if call.method == "has_access":
        return call.args == ["create"] and call.ids == [] and not call.kwargs
    return (call.args == ["create"] and call.ids is None
            and call.kwargs == {"raise_exception": False})


_INSPECT = Internal("ir.attachment", frozenset({"has_access", "check_access_rights"}),
                    check=_create_access, reason="check create rights on attachments")


def _decode(value: Any) -> bytes:
    if isinstance(value, str) and 0 < len(value) <= 4 * ((HARD_MAX_BYTES + 2) // 3):
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError:
            pass
        else:
            if len(raw) <= HARD_MAX_BYTES and base64.b64encode(raw).decode("ascii") == value:
                return raw
    raise CompatError("expected canonical base64 for a non-empty file of at most 5 MiB")


def _verified(ctx: ToolContext, model: str, res_id: int, filename: str,
              content: bytes, created: int | None = None) -> int | None:
    """Find a single match, then check the stored bytes in a second scoped query."""
    # Odoo indexes attachments by SHA-1. Only the full bytes establish equality.
    checksum = hashlib.sha1(content, usedforsecurity=False).hexdigest()
    parent = [["res_model", "=", model], ["res_id", "=", res_id]]
    # The guarded session adds this condition itself in every sealed profile.
    if ctx.policy is None or ctx.policy.profile.rules_off:
        parent.append(["res_field", "=", False])
    matches = [*parent, "|", ["name", "=", filename], ["checksum", "=", checksum]]
    rows = ctx.session.execute("ir.attachment", "search_read", [matches],
                               {"fields": _FIELDS, "limit": 2})
    if rows == [] and created is None:
        return None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise CompatError("missing or ambiguous attachment match on this record")
    row = rows[0]
    key = row.get("id")
    if (type(key) is not int or key <= 0 or row.get("res_model") != model
            or not isinstance(row.get("name"), str) or type(row.get("res_id")) is not int
            or row.get("res_id") != res_id or row.get("res_field") is not False
            or row.get("public") is not False or row.get("type") != "binary"
            or type(row.get("file_size")) is not int or row.get("file_size") != len(content)
            or row.get("checksum") != checksum
            or (created is not None and (key != created or row.get("name") != filename))):
        raise CompatError("attachment conflict: name, ownership, privacy, size or checksum")
    domain = [*parent, ["id", "=", key], ["file_size", "=", len(content)],
              ["type", "=", "binary"], ["public", "=", False], ["checksum", "=", checksum]]
    files = ctx.session.execute("ir.attachment", "search_read", [domain],
                                {"fields": [*_FIELDS, "datas"], "limit": 1})
    if (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict)
            or any(files[0].get(k) != row[k] for k in _FIELDS)
            or _decode(files[0].get("datas")) != content):
        raise CompatError("could not verify the exact private attachment on the selected record")
    return key


def _attachment(ctx: ToolContext, args: dict[str, Any], upload: bool) -> dict[str, Any]:
    name = args["filename"]
    if (not name or not name.isprintable() or name != name.strip()
            or name.endswith(".") or re.search(r'[\\/:*?"<>|]', name)
            or len(name.encode("utf-8")) > 255):
        raise CompatError("expected a plain file name of at most 255 UTF-8 bytes")
    res_id = int(args["res_id"])
    if res_id < 1:
        raise CompatError("res_id must be positive")
    raw = _decode(args["content_base64"])
    digest = hashlib.sha256(raw).hexdigest()
    if (upload or "sha256" in args) and args.get("sha256", "").lower() != digest:
        raise CompatError("file does not match the expected SHA-256")
    facts = ctx.session.facts()
    model = resolve_model(args["model"], facts)
    requires_edition(model, facts)
    if model == "ir.attachment":
        raise CompatError("choose the parent record, not another attachment")
    # The two checks mirror odoo_access_check. On 10–17 the ORM checks record rules
    # during creation because those versions only expose model-level access checks.
    record_level = method_available("has_access", facts)
    if record_level:
        create = ctx.session.execute("ir.attachment", "has_access", ["create"], ids=[])
        write = ctx.session.execute(model, "has_access", ["write"], ids=[res_id])
    else:
        create = ctx.session.execute("ir.attachment", "check_access_rights", ["create"],
                                     {"raise_exception": False})
        write = ctx.session.execute(model, "check_access_rights", ["write"],
                                    {"raise_exception": False})
    rows = ctx.session.execute(model, "read", [[res_id]], {"fields": ["id"]})
    if rows != [{"id": res_id}] or type(rows[0]["id"]) is not int:
        raise CompatError("the parent record is missing or unreadable")
    permitted = create is True and write is True
    withheld = None
    if ctx.policy is not None:
        withheld = next((k for k in [*_FIELDS, "datas", "mimetype"]
                         if ctx.policy.field_withheld("ir.attachment", k)), None)
        if upload and withheld:
            op = "read" if withheld in {"id", "checksum", "file_size"} else "create"
            raise texts.field(ctx.policy, op, "ir.attachment", withheld, layer="B",
                              by_file=ctx.policy.field_withheld_by_file("ir.attachment", withheld))
        permitted = (permitted and ctx.policy.decide("write", model).allowed
                     and ctx.policy.decide("create", "ir.attachment").allowed
                     and "odoo_attachment_upload_verified" not in ctx.policy.disabled
                     and not ctx.policy.readonly and not withheld)
    if upload and not permitted:
        raise CompatError("requires parent write and private attachment create and read access")
    existing = None if withheld else _verified(ctx, model, res_id, name, raw)
    # Even the last read can pin this session to XML-RPC.
    transport_ok = ctx.session.transport.active.split("(")[0] in _WRITE_TRANSPORTS
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    info = {"model": model, "res_id": res_id, "size": len(raw), "sha256": digest,
            "mimetype": mime, "private": True, "attachment_id": existing}
    if not upload:
        return dict(info, status="unavailable" if withheld else "duplicate" if existing else "new",
                    can_upload=permitted and transport_ok and not existing,
                    access_scope="record" if record_level else "model",
                    write_transport_supported=transport_ok)
    if existing:
        return dict(info, status="duplicate")
    if not transport_ok:
        raise CompatError("verified attachment creation requires JSON-RPC or JSON-2")
    values = {"type": "binary", "public": False, "res_field": False, "name": name,
              "datas": args["content_base64"], "mimetype": mime, "res_model": model,
              "res_id": res_id}
    try:
        key = ctx.session.execute("ir.attachment", "create", [values],
                                  transports=_WRITE_TRANSPORTS)
    except PolicyError:
        raise
    except Exception:
        # An Odoo error may echo the whole request. Neither log nor rethrow it.
        key = None
    if type(key) is not int or key < 1:
        raise CompatError("upload outcome unknown. Check this record before any retry")
    try:
        _verified(ctx, model, res_id, name, raw, created=key)
    except Exception:
        # A custom Odoo exception can include the contents of this file.
        verified = False
    else:
        verified = True
    if verified:
        return dict(info, attachment_id=key, status="created")
    raise CompatError(f"attachment {key} created but not verified. Inspect it before any retry")


def _checked(ctx: ToolContext, args: dict[str, Any], upload: bool) -> dict[str, Any]:
    try:
        return _attachment(ctx, args, upload)
    except CompatError:
        raise
    except Exception:
        # Never chain a remote exception into the audit log or the MCP response.
        error = CompatError("attachment checks failed. Verify access and the record in Odoo")
    raise error


@registry.tool(
    "odoo_attachment_preflight",
    "Check the target, privileges, SHA-256 and duplicates for a private binary attachment. "
    "Read-only. Checks record-level write on 18+ and model-level write on older versions. "
    "can_upload requires JSON-RPC or JSON-2. Sends no file content to Odoo.",
    obj(_ARGS, required=_REQUIRED),
    access=Access(arg_ops=("read",), fixed=(("read", "ir.attachment"),), internal=(_INSPECT,)),
)
def odoo_attachment_preflight(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return _checked(ctx, args, False)


@registry.tool(
    "odoo_attachment_upload_verified",
    "Create one private binary on a readable, writable record. Requires the expected SHA-256. "
    "Verifies stored contents. Reuses an exact duplicate and rejects file name conflicts. "
    "Uses JSON-RPC or JSON-2. On uncertainty, inspect the record before retrying.",
    obj(_ARGS, required=[*_REQUIRED, "sha256"]),
    access=Access(arg_ops=("read", "write"), fixed=(("read", "ir.attachment"),
                                                   ("create", "ir.attachment")),
                  internal=(_INSPECT,)),
    read_only=False,
    destructive=False,
)
def odoo_attachment_upload_verified(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return _checked(ctx, args, True)
