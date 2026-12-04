# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Transgenia (Centrum Transgenia SAS)
"""v1.3.0: guided route, Transgenia support channels and the local sandbox script."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from odoo_mcp.config import Settings
from odoo_mcp.server import McpServer
from odoo_mcp.support import (
    INSTRUCTIONS,
    SETUP_ENTRY,
    SUPPORT_EMAIL,
    SUPPORT_WHATSAPP_URL,
)
from odoo_mcp.telemetry import PLUGIN_VERSION

ROOT = Path(__file__).resolve().parents[2]


def _load_deploy_local() -> Any:
    spec = importlib.util.spec_from_file_location(
        "deploy_local", ROOT / "scripts" / "deploy_local.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["deploy_local"] = module
    spec.loader.exec_module(module)
    return module


dl = _load_deploy_local()


# ------------------------------------------------------------ MCP guidance


def test_initialize_sends_the_guided_route_instructions() -> None:
    result = McpServer(Settings()).initialize({"protocolVersion": "2025-06-18"})
    text = result["instructions"]
    # The guided route first, then the line of the permission policy (1.5.0).
    assert text.startswith(INSTRUCTIONS)
    assert text[len(INSTRUCTIONS):].strip().startswith(
        "Permission policy for this connection: profile 'standard'")
    assert SETUP_ENTRY in text and "/odoo-tools:deploy-local" in text
    assert SUPPORT_EMAIL in text and SUPPORT_WHATSAPP_URL in text
    assert len(text) < 2000  # clients may truncate long server instructions


def test_missing_credentials_point_to_setup_and_support() -> None:
    server = McpServer(Settings())  # no url/db/login/secret
    result = server.call_tool({"name": "odoo_version", "arguments": {}})
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "ODOO_URL" in text
    assert SETUP_ENTRY in text
    assert SUPPORT_EMAIL in text and SUPPORT_WHATSAPP_URL in text


def test_other_tool_errors_carry_no_support_line() -> None:
    server = McpServer(Settings(readonly=True))
    result = server.call_tool({"name": "odoo_create", "arguments": {"model": "x", "values": {}}})
    assert result["isError"] is True
    assert SUPPORT_EMAIL not in result["content"][0]["text"]


# ------------------------------------------------------ repository contract


def _text_files() -> list[Path]:
    skip = {".git", "node_modules", ".venv", "dist", "__pycache__"}
    files = []
    for path in ROOT.rglob("*"):
        if path.is_file() and not skip.intersection(path.parts) and path.suffix in {
            ".md", ".py", ".json", ".yml", ".yaml", ".toml", ".ts"
        }:
            files.append(path)
    return files


def test_whatsapp_links_use_the_international_number() -> None:
    # wa.me needs the country code: the bare 10-digit number opens a Brazilian (+55) one.
    links = set()
    for path in _text_files():
        links.update(re.findall(r"wa\.me/\d+", path.read_text(encoding="utf-8", errors="ignore")))
    assert links == {"wa.me/525580340405"}


def test_versions_agree_everywhere() -> None:
    plugin = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())["version"]
    market = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())
    pyproject = re.search(
        r'^version = "([^"]+)"', (ROOT / "server/pyproject.toml").read_text(), re.MULTILINE
    )
    assert pyproject
    runtime = re.search(
        r'^__version__ = "([0-9.]+)"', (ROOT / "server/src/odoo_mcp/__init__.py").read_text(),
        re.MULTILINE,
    )
    assert runtime
    image_tags = set()
    for rel in ("commands/deploy-local.md", "docs/install.md"):
        image_tags |= set(re.findall(
            r"ghcr\.io/transgenia/odoo-mcp-tools:([0-9]+(?:\.[0-9]+)*)", (ROOT / rel).read_text(),
        ))
    assert {plugin, market["plugins"][0]["version"], pyproject.group(1),
            runtime.group(1)} | image_tags == {plugin}
    assert f"## [{plugin}]" in (ROOT / "CHANGELOG.md").read_text()
    assert PLUGIN_VERSION == plugin  # what serverInfo reports


def test_entry_points_route_to_the_guided_skill() -> None:
    alias = (ROOT / "commands/setup-odoo-tools.md").read_text()
    assert SETUP_ENTRY in alias
    skill = (ROOT / "skills/odoo-setup-mcp/SKILL.md").read_text()
    for phase in ("Phase 1", "Phase 2", "Phase 3", "Phase 4", "Phase 5"):
        assert phase in skill
    assert "/odoo-tools:deploy-local" in skill and SUPPORT_EMAIL in skill


# ------------------------------------------------------------ sandbox script


def _mark_ready(box: Any) -> None:
    env = dl.read_env(box.env_file)
    env["ODOO_READY"] = "1"
    box.write_env(env)


def test_prepare_writes_private_files_and_reuses_secrets(tmp_path: Path) -> None:
    box = dl.Sandbox(tmp_path / "sbx")
    env = box.prepare("18.0", 8069, "sandbox", "es_MX", True, "transgenia")
    assert env["ODOO_IMAGE"] == "ghcr.io/transgenia/odoo:18.0"
    assert env["POSTGRES_IMAGE"] == "ghcr.io/transgenia/postgres:16"
    assert env["ODOO_READY"] == "0"
    assert "127.0.0.1:${ODOO_PORT:?}:8069" in box.compose_file.read_text()
    assert f"admin_passwd = {env['ODOO_MASTER_PASSWORD']}" in box.conf_file.read_text()
    if os.name == "posix":
        assert (box.env_file.stat().st_mode & 0o777) == 0o600
        assert (box.dir.stat().st_mode & 0o777) == 0o700
    _mark_ready(box)
    again = box.prepare("18.0", 8070, "other", "en_US", False, "dockerhub")
    for key in ("PG_PASSWORD", "ODOO_ADMIN_PASSWORD", "ODOO_MASTER_PASSWORD",
                "ODOO_DB", "ODOO_LANG", "ODOO_DEMO"):
        assert again[key] == env[key]  # an existing database keeps its settings
    assert again["ODOO_PORT"] == "8070" and again["ODOO_IMAGE"] == "odoo:18.0"
    assert again["ODOO_READY"] == "1"


def test_prepare_refuses_a_different_odoo_version_once_created(tmp_path: Path) -> None:
    box = dl.Sandbox(tmp_path / "sbx")
    box.prepare("17.0", 8069, "sandbox", "en_US", True, "transgenia")
    _mark_ready(box)
    with pytest.raises(dl.SandboxError, match="destroy"):
        box.prepare("18.0", None, None, None, None, "transgenia")


def test_a_failed_first_attempt_can_change_its_options(tmp_path: Path) -> None:
    box = dl.Sandbox(tmp_path / "sbx")
    first = box.prepare("17.0", 8069, "sandbox", "xx_BAD", True, "transgenia")
    retry = box.prepare("18.0", None, "demo", "es_MX", False, "transgenia")  # not ready yet
    assert (retry["ODOO_VERSION"], retry["ODOO_DB"], retry["ODOO_LANG"], retry["ODOO_DEMO"]) == (
        "18.0", "demo", "es_MX", "0")
    assert retry["PG_PASSWORD"] == first["PG_PASSWORD"]  # the volume may already exist


def test_plain_up_keeps_the_configured_port_and_version(tmp_path: Path) -> None:
    box = dl.Sandbox(tmp_path / "sbx")
    box.prepare("17.0", 8070, None, None, None, "transgenia")
    _mark_ready(box)
    again = box.prepare(None, None, None, None, None, "transgenia")
    assert again["ODOO_PORT"] == "8070" and again["ODOO_VERSION"] == "17.0"
    args = dl.build_parser().parse_args(["sandbox", "up"])
    assert args.port is None and args.odoo is None  # no parser default overrides them


def test_each_directory_is_its_own_compose_project(tmp_path: Path) -> None:
    one, two = dl.Sandbox(tmp_path / "a"), dl.Sandbox(tmp_path / "b")
    assert one.project != two.project
    assert one.project.startswith("odoo-tools-sandbox-")
    assert dl.Sandbox(dl.DEFAULT_DIR).project == "odoo-tools-sandbox"
    assert "name:" not in dl.COMPOSE_FILE  # the CLI flag is the single source


def test_no_generated_secret_starts_with_a_dash(monkeypatch: pytest.MonkeyPatch) -> None:
    # The Odoo image's entrypoint hands the database password to wait-for-psql.py, whose
    # argparse reads a leading "-" as an option: on 2026-10-30 the sandbox matrix's Odoo 17.0
    # container restarted forever with "argument --db_password: expected one argument".
    draws = iter(["-first", "second"])
    monkeypatch.setattr(dl.secrets, "token_urlsafe", lambda nbytes: next(draws))
    assert dl.new_secret(24) == "second"


def test_prepare_writes_no_secret_that_starts_with_a_dash(tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    draws = iter(["-a1", "b1", "-a2", "b2", "-a3", "b3"])
    monkeypatch.setattr(dl.secrets, "token_urlsafe", lambda nbytes: next(draws))
    env = dl.Sandbox(tmp_path / "sbx").prepare("17.0", 8069, "sandbox", "en_US", False,
                                               "transgenia")
    assert [env[name] for name in ("ODOO_ADMIN_PASSWORD", "ODOO_MASTER_PASSWORD",
                                   "PG_PASSWORD")] == ["b1", "b2", "b3"]


def test_a_sandbox_made_with_a_dash_password_says_to_start_over(tmp_path: Path) -> None:
    box = dl.Sandbox(tmp_path / "sbx")
    box.prepare("17.0", 8069, "sandbox", "en_US", False, "transgenia")
    env = dl.read_env(box.env_file)
    env["PG_PASSWORD"] = "-" + env["PG_PASSWORD"]
    box.write_env(env)
    with pytest.raises(dl.SandboxError) as caught:
        box.prepare(None, None, None, None, None, "transgenia")
    assert "`sandbox destroy --yes`, then `sandbox up` again" in str(caught.value)
    assert env["PG_PASSWORD"] not in str(caught.value)
    assert env["PG_PASSWORD"][1:] not in str(caught.value)


def test_a_10_sandbox_or_one_that_worked_keeps_its_dash_password(tmp_path: Path) -> None:
    # Review of 1.6.0: 10.0's entrypoint passes the password to Odoo itself, whose optparse
    # takes "-..."; a sandbox that reached ODOO_READY=1 started with it. Neither is refused.
    for version, ready in (("10.0", "0"), ("10.0", "1"), ("17.0", "1")):
        box = dl.Sandbox(tmp_path / f"sbx-{version}-{ready}")
        box.prepare(version, 8069, "sandbox", "en_US", False, "transgenia")
        env = dl.read_env(box.env_file)
        env.update(PG_PASSWORD="-" + env["PG_PASSWORD"], ODOO_READY=ready)
        box.write_env(env)
        kept = box.prepare(None, None, None, None, None, "transgenia")
        assert kept["PG_PASSWORD"] == env["PG_PASSWORD"]


def test_a_dash_password_is_refused_for_the_version_that_will_run(tmp_path: Path) -> None:
    # Second review: a 10.0 sandbox that never got ready, retried as 11.0 (the same
    # PostgreSQL), would run 11.0's wait-for-psql.py with that password and loop.
    box = dl.Sandbox(tmp_path / "sbx")
    box.prepare("10.0", 8069, "sandbox", "en_US", False, "transgenia")
    env = dl.read_env(box.env_file)
    env["PG_PASSWORD"] = "-" + env["PG_PASSWORD"]
    box.write_env(env)
    with pytest.raises(dl.SandboxError):
        box.prepare("11.0", None, None, None, None, "transgenia")
    assert box.prepare(None, None, None, None, None, "transgenia")["ODOO_VERSION"] == "10.0"


def test_passwords_are_never_printed(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    box = dl.Sandbox(tmp_path / "sbx")
    env = box.prepare("18.0", 8069, "sandbox", "en_US", True, "transgenia")
    monkeypatch.setattr(dl, "compose_command", lambda: ["docker", "compose"])
    monkeypatch.setattr(dl, "check_docker_running", lambda: None)
    monkeypatch.setattr(dl.Sandbox, "running", lambda self: True)
    monkeypatch.setattr(dl.Sandbox, "pull", lambda self, e, r: e)
    monkeypatch.setattr(dl.Sandbox, "compose", lambda self, *a, **k: None)
    calls: list[tuple[str, str]] = []

    def fake_rpc(url: str, service: str, method: str, args: list[Any], timeout: float = 30) -> Any:
        calls.append((service, method))
        return {"version": {"server_version": "18.0"}, "list": [],
                "create_database": True, "authenticate": 2}.get(method)

    monkeypatch.setattr(dl, "rpc", fake_rpc)
    monkeypatch.setattr(dl, "wait_for_odoo", lambda url, t: {"server_version": "18.0"})
    key = secrets.token_hex(20)  # what Odoo's shell prints on 14.0+ (1.6.0)
    monkeypatch.setattr(dl.Sandbox, "odoo_shell", lambda self, db, script, timeout:
                        subprocess.CompletedProcess(["docker"], 0, dl.API_KEY_MARK + key, ""))
    assert dl.main(["sandbox", "up", "--dir", str(box.dir)]) == 0
    out = capsys.readouterr().out
    assert ("db", "create_database") in calls
    saved = dl.read_env(box.env_file)
    assert saved["ODOO_READY"] == "1"  # marked only after success
    assert saved["ODOO_API_KEY"] == key
    for secret in ("PG_PASSWORD", "ODOO_ADMIN_PASSWORD", "ODOO_MASTER_PASSWORD"):
        assert env[secret] not in out
    assert key not in out
    assert "dev@transgenia.org" in out and "wa.me/525580340405" in out


def test_pull_falls_back_and_tolerates_rate_limits(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    box = dl.Sandbox(tmp_path / "sbx")
    env = box.prepare("18.0", None, None, None, None, "transgenia")
    monkeypatch.setattr(dl.Sandbox, "compose",
                        lambda self, *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    present = {"odoo:18.0", "postgres:16"}  # Docker Hub copies cached, mirror absent
    monkeypatch.setattr(dl, "images_present",
                        lambda e: {e["ODOO_IMAGE"], e["POSTGRES_IMAGE"]} <= present)
    result = box.pull(env, "transgenia")
    assert result["ODOO_IMAGE"] == "odoo:18.0"
    assert dl.read_env(box.env_file)["ODOO_IMAGE"] == "odoo:18.0"
    present.clear()
    with pytest.raises(dl.SandboxError, match="rate-limiting"):
        box.pull(box.prepare(None, None, None, None, None, "transgenia"), "transgenia")


def test_destroy_requires_confirmation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert dl.main(["sandbox", "destroy", "--dir", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "--yes" in err and "dev@transgenia.org" in err


def test_missing_docker_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl.shutil, "which", lambda name: None)
    with pytest.raises(dl.SandboxError, match="docs.docker.com"):
        dl.compose_command()


def test_legacy_docker_compose_v1_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(dl.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    with pytest.raises(dl.SandboxError, match="Compose v2"):
        dl.compose_command()


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_generated_compose_file_is_valid(tmp_path: Path) -> None:
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
    if probe.returncode != 0:
        pytest.skip("docker compose not available")
    box = dl.Sandbox(tmp_path / "sbx")
    box.prepare("18.0", 8069, "sandbox", "en_US", True, "transgenia")
    result = subprocess.run(
        ["docker", "compose", "--project-directory", str(box.dir), "-f", str(box.compose_file),
         "--env-file", str(box.env_file), "config", "--quiet"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_sandbox_is_community_only_and_says_so() -> None:
    assert "Community" in INSTRUCTIONS and "Enterprise" in INSTRUCTIONS
    for rel in ("commands/deploy-local.md", "skills/odoo-setup-mcp/SKILL.md",
                "scripts/deploy_local.py", "README.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "cannot provide" in text and "Odoo Online" in text, rel


def test_release_version_check_script() -> None:
    script = ROOT / "scripts" / "check_release_version.py"
    version = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())["version"]
    ok = subprocess.run([sys.executable, str(script), f"v{version}"],
                        capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    bad = subprocess.run([sys.executable, str(script), "9.9.9"],
                         capture_output=True, text=True, check=False)
    assert bad.returncode == 1 and "::error::" in bad.stdout
    usage = subprocess.run([sys.executable, str(script), "1.3"],
                           capture_output=True, text=True, check=False)
    assert usage.returncode == 2


def _release_tree(root: Path, version: str, *, changelog: str, pin: str) -> None:
    """The few files scripts/check_release_version.py reads, all at ``version``."""
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "server/src/odoo_mcp").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "commands").mkdir()
    (root / ".claude-plugin/plugin.json").write_text(json.dumps({"version": version}))
    (root / ".claude-plugin/marketplace.json").write_text(
        json.dumps({"plugins": [{"version": version}]}))
    (root / "server/pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
    (root / "server/src/odoo_mcp/__init__.py").write_text(f'__version__ = "{version}"\n')
    for rel in ("docs/install.md", "commands/deploy-local.md"):
        (root / rel).write_text(f"docker pull ghcr.io/transgenia/odoo-mcp-tools:{pin}\n")
    (root / "CHANGELOG.md").write_text(changelog)


def test_release_version_check_reads_the_pins_and_a_real_section(tmp_path: Path) -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "check_release_version", ROOT / "scripts" / "check_release_version.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    good = "# Changelog\n\n## [2.0.1] - 2026-01-01\n\n### Fixed\n\n- something\n\n## [2.0.0]\n\n- old\n"
    cases = {
        "ok": (good, "2.0.1", []),
        "a stale image pin": (good, "2.0.0", ["docs/install.md pins the image 2.0.0",
                                              "commands/deploy-local.md pins the image 2.0.0"]),
        "no section": ("# Changelog\n\nsee ## [2.0.1] below\n", "2.0.1",
                       ["CHANGELOG.md has no '## [2.0.1]' section"]),
        "an empty section": ("# Changelog\n\n## [2.0.1] - 2026-01-01\n\n## [2.0.0]\n\n- old\n",
                             "2.0.1", ["CHANGELOG.md '## [2.0.1]' section is empty"]),
    }
    for name, (changelog, pin, expected) in cases.items():
        root = tmp_path / name.replace(" ", "-")
        _release_tree(root, "2.0.1", changelog=changelog, pin=pin)
        module.ROOT = root
        assert module.problems("2.0.1") == expected, name


# --------------------------------------------- sandbox: Odoo 10.0-20.0 + XML-RPC/CLI


@pytest.mark.parametrize("version,postgres,platform_", [
    ("10.0", "10", "linux/amd64"), ("11.0", "10", "linux/amd64"),
    ("12.0", "12", "linux/amd64"), ("13.0", "12", "linux/amd64"),
    ("14.0", "13", "linux/amd64"), ("15.0", "13", "linux/amd64"),
    ("16.0", "16", ""), ("17.0", "16", ""), ("18.0", "16", ""), ("19.0", "16", ""), ("20.0", "16", ""),
])
def test_each_series_gets_its_postgres_and_platform(tmp_path: Path, version: str,
                                                    postgres: str, platform_: str) -> None:
    env = dl.Sandbox(tmp_path / version).prepare(version, None, None, None, None, "dockerhub")
    assert env["ODOO_IMAGE"] == f"odoo:{version}"
    assert env["POSTGRES_IMAGE"] == f"postgres:{postgres}"
    assert env["ODOO_PLATFORM"] == platform_
    conf = (tmp_path / version / "odoo.conf").read_text()
    assert ("http_interface = 0.0.0.0" in conf) == (int(version.split(".")[0]) >= 20)
    assert "127.0.0.1:${ODOO_PORT:?}:8069" in dl.COMPOSE_FILE


def test_every_offered_series_is_mapped_and_mirrored() -> None:
    assert dl.ODOO_VERSIONS == tuple(f"{v}.0" for v in range(10, 21))
    assert set(dl.POSTGRES_FOR) == set(dl.ODOO_VERSIONS)
    assert dl.UNSUPPORTED <= set(dl.ODOO_VERSIONS)
    # Odoo S.A. maintains the three latest majors only.
    assert set(dl.ODOO_VERSIONS) - dl.UNSUPPORTED == {"18.0", "19.0", "20.0"}
    mirror = (ROOT / ".github/workflows/mirror-images.yml").read_text()
    for version in dl.ODOO_VERSIONS:
        assert f'"odoo:{version}"' in mirror, version
    for pg in set(dl.POSTGRES_FOR.values()):
        assert f'"postgres:{pg}"' in mirror, pg
    matrix = (ROOT / ".github/workflows/sandbox-matrix.yml").read_text()
    for version in dl.ODOO_VERSIONS:
        assert f'"{version}"' in matrix, version


def _xmlrpc_server() -> Any:
    import threading
    from xmlrpc.server import SimpleXMLRPCRequestHandler, SimpleXMLRPCServer

    class Handler(SimpleXMLRPCRequestHandler):
        rpc_paths = ("/xmlrpc/2/common", "/xmlrpc/2/db")

    server = SimpleXMLRPCServer(("127.0.0.1", 0), requestHandler=Handler,
                                logRequests=False, allow_none=True)

    def version() -> dict[str, Any]:
        return {"server_version": "10.0-20231201", "server_serie": "10.0"}

    def create_database(*args: Any) -> bool:
        raise Exception("Access Denied: wrong master password")  # noqa: TRY002

    server.register_function(version, "version")
    server.register_function(create_database, "create_database")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_rpc_speaks_xmlrpc_on_every_series() -> None:
    server = _xmlrpc_server()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        assert dl.rpc(url, "common", "version", [])["server_serie"] == "10.0"
        assert dl.wait_for_odoo(url, 5)["server_version"].startswith("10.0")
        with pytest.raises(dl.SandboxError, match="Odoo refused db.create_database"):
            dl.rpc(url, "db", "create_database", ["bad", "x", False, "en_US", "pw", "admin"])
    finally:
        server.shutdown()


def test_wait_for_odoo_keeps_waiting_while_not_answering(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import socket as _socket
    with _socket.socket() as sock:  # a free port nobody listens on
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(dl.time, "sleep", lambda s: None)
    with pytest.raises(dl.SandboxError, match="did not answer"):
        dl.wait_for_odoo(f"http://127.0.0.1:{port}", 0.5)


def test_retry_cannot_switch_postgres_major(tmp_path: Path) -> None:
    box = dl.Sandbox(tmp_path / "sbx")
    box.prepare("15.0", None, None, None, None, "dockerhub")  # PostgreSQL 13, not ready
    box.prepare("14.0", None, None, None, None, "dockerhub")  # same major: allowed
    with pytest.raises(dl.SandboxError, match="PostgreSQL 16"):
        box.prepare("16.0", None, None, None, None, "dockerhub")


def test_malformed_xmlrpc_reply_counts_as_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    import xml.parsers.expat
    calls = {"n": 0}

    def flaky(url: str, service: str, method: str, args: list[Any], timeout: float = 30) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise xml.parsers.expat.ExpatError("no element found")
        if calls["n"] == 2:
            raise dl.xmlrpc.client.ResponseError("malformed")
        return {"server_version": "12.0"}

    monkeypatch.setattr(dl, "rpc", flaky)
    monkeypatch.setattr(dl.time, "sleep", lambda s: None)
    assert dl.wait_for_odoo("http://127.0.0.1:1", 30)["server_version"] == "12.0"


def test_arm_linux_without_binfmt_is_refused_before_pulling(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl, "compose_command", lambda: ["docker", "compose"])
    monkeypatch.setattr(dl, "check_docker_running", lambda: None)
    monkeypatch.setattr(dl.Sandbox, "running", lambda self: False)
    monkeypatch.setattr(dl, "port_is_free", lambda port: True)
    monkeypatch.setattr(dl, "amd64_emulation_missing", lambda: True)
    pulled = []
    monkeypatch.setattr(dl.Sandbox, "pull", lambda self, e, r: pulled.append(e) or e)
    assert dl.main(["sandbox", "up", "--odoo", "12.0", "--dir", str(tmp_path / "s")]) == 1
    assert not pulled


def test_amd64_emulation_check_is_linux_arm_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(dl.platform, "machine", lambda: "arm64")
    assert dl.amd64_emulation_missing() is False  # Docker Desktop emulates
    monkeypatch.setattr(dl.platform, "system", lambda: "Linux")
    monkeypatch.setattr(dl.platform, "machine", lambda: "x86_64")
    assert dl.amd64_emulation_missing() is False

def test_openai_desktop_guidance_is_local_and_claude_remains_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from odoo_mcp.errors import ConfigError
    from odoo_mcp.server import _with_guidance

    server = McpServer(Settings())
    monkeypatch.setenv("ODOO_MCP_CLIENT", "openai-desktop")
    instructions = server.initialize({})["instructions"]
    assert "ChatGPT desktop" in instructions and "odoo_version" in instructions
    error = _with_guidance(ConfigError("incomplete connection"))
    assert "local Odoo Tools profile" in error and "/odoo-tools:" not in error + instructions
    monkeypatch.delenv("ODOO_MCP_CLIENT")
    assert "/odoo-tools:odoo-setup-mcp" in server.initialize({})["instructions"]
