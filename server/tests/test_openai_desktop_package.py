# SPDX-License-Identifier: MIT
"""The desktop package uses the same server, and selects only desktop-specific credentials."""
import importlib.util
import json
import os
import secrets
import struct
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[2]


def module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


package = module(ROOT / "scripts/build_openai_desktop.py")
desktop = module(ROOT / "distribution/openai-desktop/desktop.py")


def test_archive_matches_the_local_marketplace_and_is_reproducible(tmp_path):
    market, archive, digest = package.build(ROOT, tmp_path, "python")
    _, second, second_digest = package.build(ROOT, tmp_path / "second", "python")
    assert archive.read_bytes() == second.read_bytes() and digest == second_digest
    with ZipFile(archive) as bundle:
        names = set(bundle.namelist())
        assert names == {p.relative_to(market / "plugins" / package.NAME).as_posix()
                         for p in (market / "plugins" / package.NAME).rglob("*") if p.is_file()}
        assert {"plugin.json", "mcp.json", "desktop.py", "server/run_stdio.py", "LICENSE", "NOTICE"} <= names
        assert not any(".dpapi" in n or ".env" in n or n.startswith(("tests/", ".git/")) for n in names)
        spec = json.loads(bundle.read("mcp.json"))["mcpServers"][package.NAME]
        assert spec["command"] == "python" and spec["type"] == "stdio"
        assert spec["args"][-1] == "${PLUGIN_ROOT}/desktop.py" and "env" not in spec
        assert json.loads(bundle.read("plugin.json"))["version"] == json.loads(
            (ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"]
        ui = json.loads(bundle.read("plugin.json"))["extensions"]["com.openai"]["interface"]
        assert len(ui["shortDescription"]) <= 30 and 0 < len(ui["displayName"]) <= 30
        assert all(ui[k].startswith("https://") for k in ("websiteURL", "supportURL", "privacyPolicyURL", "termsOfServiceURL"))
        icon = bundle.read(ui["logo"].removeprefix("./"))
        assert icon == (ROOT / "distribution/directory/.claude-plugin/icon.png").read_bytes()
        assert icon.startswith(b"\x89PNG\r\n\x1a\n") and struct.unpack(">II", icon[16:24]) == (512, 512)
        assert bundle.read("server/src/odoo_mcp/tools/meta.py") == package.source(ROOT / "server/src/odoo_mcp/tools/meta.py")
    (market / "plugins" / package.NAME / "private.env").touch()
    with pytest.raises(ValueError, match="fresh output"):
        package.build(ROOT, tmp_path, "python")


def test_explicit_profile_does_not_mix_with_other_hosts():
    settings = {"URL": "https://example.invalid", "DB": "demo", "LOGIN": "demo", "API_KEY": "synthetic"}
    env = {desktop.PREFIX + key: val for key, val in settings.items()}
    env.update({"ODOO_URL": "https://unrelated.invalid", "ODOO_PASSWORD": secrets.token_urlsafe(12),
                "ODOO_POLICY": "full", "ODOO_POLICY_FILE": "other-policy", "PATH": "synthetic-path"})
    profile = desktop.load_profile(env)
    child = desktop.child_env(profile, env)
    assert child["ODOO_URL"] == settings["URL"] and child["ODOO_API_KEY"] == settings["API_KEY"]
    assert child["ODOO_POLICY"] == "readonly" and child["ODOO_READONLY"] == "1"
    assert child["ODOO_MCP_CLIENT"] == "openai-desktop"
    assert not {"ODOO_PASSWORD", "ODOO_POLICY_FILE"} & child.keys()
    del env[desktop.PREFIX + "API_KEY"]
    with pytest.raises(desktop.ProfileError):
        desktop.load_profile(env)


@pytest.mark.parametrize("url", ["http://example.invalid", "https://u:p@example.invalid",
                                 "https://example.invalid/path", "https://example.invalid/?key=value"])
def test_refuse_unsafe_origins(url):
    with pytest.raises(desktop.ProfileError):
        desktop.validate({"URL": url, "DB":"demo", "LOGIN":"reader", "PASSWORD":"synthetic"})


def test_legacy_account_and_linux_runtime_name():
    cfg = desktop.validate({"URL": "http://127.0.0.1:8888", "DB": "demo", "LOGIN": "reader", "PASSWORD": "synthetic"})
    assert desktop.child_env(cfg,{})["ODOO_PASSWORD"] == "synthetic"
    _, files = package.package_files(ROOT, "python3")
    assert json.loads(files["mcp.json"])["mcpServers"][package.NAME]["command"] == "python3"


def test_ci_runner_preserves_windows_tls_environment(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    smoke = module(ROOT / "scripts/smoke_openai_desktop.py")
    for spelling in ("SYSTEMROOT", "SystemRoot"):
        clean = smoke.runtime_environment({spelling: "system", "PaTh": "bin", "unrelated": "drop"})
        assert clean == {spelling: "system", "PaTh": "bin"}


def test_unconfigured_discovery_never_inherits_another_products_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    foreign = {"ODOO_API_KEY": "synthetic", "ODOO_URL": "https://other.invalid"}
    assert desktop.load_profile(foreign) is None
    child = desktop.child_env(None, foreign)
    assert "ODOO_API_KEY" not in child and "ODOO_URL" not in child
    assert child["ODOO_READONLY"] == "1"


def test_installed_package_offline_handshake_with_no_odoo_settings(tmp_path):
    market, _, _ = package.build(ROOT, tmp_path / "out", "python")
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "test", "version": "1"}, "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP") if k in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), LOCALAPPDATA=str(tmp_path))
    run = subprocess.run([sys.executable, "-I", "-B", str(market / "plugins" / package.NAME / "desktop.py")],
                         input="".join(json.dumps(m) + "\n" for m in messages), capture_output=True, text=True,
                         env=env, check=True, timeout=20)
    replies = {row["id"]: row["result"] for row in map(json.loads, run.stdout.splitlines())}
    names = {t["name"] for t in replies[2]["tools"]}
    assert {"odoo_version", "odoo_search_count"} <= names
    assert not {"odoo_write", "odoo_create", "odoo_unlink", "odoo_execute"} & names


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI roundtrip")
def test_windows_private_profile_roundtrip(tmp_path,monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    profile = {"URL":"https://synthetic.invalid","DB":"synthetic_db","LOGIN":"synthetic_login","API_KEY":"synthetic_value"}
    desktop.save_profile(profile)
    assert desktop.load_profile({}) == profile
    assert b"synthetic_value" not in desktop.vault_path().read_bytes()
