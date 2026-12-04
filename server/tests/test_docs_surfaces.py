# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Transgenia (Centrum Transgenia SAS)
"""The docs must say what each Claude surface does with this plugin's MCP server.

Anthropic's plugin support matrix (https://claude.com/docs/plugins/platform-support)
says Cowork ignores an MCP server that references ``${user_config.*}`` options without
a default ("Cowork doesn't prompt for values") and that chat ignores a plugin's local
MCP server. v1.4.0 documented the server as working in a local Cowork session: a user who
installed the plugin there found "odoo - Runs in each session" with an empty panel and
no form for the connection options.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
_REFERENCE = re.compile(r"\$\{user_config\.([A-Za-z0-9_]+)\}")


def _manifest() -> dict[str, Any]:
    return json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))


def _referenced_options() -> set[str]:
    refs: set[str] = set()
    for server in _manifest().get("mcpServers", {}).values():
        refs.update(_REFERENCE.findall(json.dumps(server)))
    return refs


def test_every_referenced_option_is_declared() -> None:
    # A reference to an undeclared option makes the host drop the server.
    assert _referenced_options() <= set(_manifest()["userConfig"])


def _where_it_works() -> dict[str, list[str]]:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Where it works", 1)[1].split("\n## ", 1)[0]
    rows: dict[str, list[str]] = {}
    for line in section.splitlines():
        if line.startswith("|") and not set(line) <= set("|- "):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            rows[cells[0]] = cells[1:]
    return rows


def test_readme_does_not_promise_the_odoo_tools_where_options_cannot_be_entered() -> None:
    options = _manifest()["userConfig"]
    without_default = [key for key in _referenced_options() if "default" not in options[key]]
    # Cowork ignores the server only while a referenced option has no default. If every
    # option gets one the server may load there: re-check Anthropic's matrix and README.
    assert without_default, "revisit this test and the README section 'Where it works'"
    rows = _where_it_works()
    for surface, cells in rows.items():
        if surface.startswith(("Cowork", "Claude chat")):
            assert cells[0].strip("*").startswith("No"), surface
    assert any(
        surface.startswith("Claude Code") and cells[0].strip("*").startswith("Yes")
        for surface, cells in rows.items()
    )


def test_guided_route_checks_the_surface_before_python() -> None:
    skill = (ROOT / "skills/odoo-setup-mcp/SKILL.md").read_text(encoding="utf-8")
    frontmatter = skill.split("---", 2)[1]
    assert "Runs in each session" in frontmatter  # findable by the symptom users report
    triage = skill.index("Are the Odoo tools loaded on this surface?")
    assert triage < skill.index("### Step 1A")
    # Phase 0 sends a surface without the tools to Phase 0b before any shell probe:
    # Claude chat has no shell.
    phase0 = skill.split("## Phase 0 ", 1)[1].split("## Phase 0b", 1)[0]
    assert "Phase 0b" in phase0 and phase0.index("Phase 0b") < phase0.index("```bash")
    assert "claude plugin configure" in skill and "Cowork" in skill


# Options added after 1.4.1. Each must have a default, so it never adds to the options
# Cowork cannot fill, and the default must be what the server uses when the option is
# unset (config.Settings), so the manifest and the server agree.
NEW_OPTIONS = {"odoo_policy": ("ODOO_POLICY", "standard"),
               "odoo_policy_file": ("ODOO_POLICY_FILE", "")}


def test_every_new_option_has_a_default() -> None:
    from odoo_mcp.config import Settings

    manifest = _manifest()
    options = manifest["userConfig"]
    env = manifest["mcpServers"]["odoo"]["env"]
    defaults = Settings()
    for key, (variable, default) in NEW_OPTIONS.items():
        assert key in options, key
        assert "default" in options[key], key
        assert options[key]["default"] == default, key
        assert options[key]["type"] == "string" and not options[key].get("sensitive"), key
        assert not options[key].get("required"), key
        assert env[variable] == "${user_config." + key + "}"
    assert defaults.policy_profile == NEW_OPTIONS["odoo_policy"][1]
    assert defaults.policy_file == NEW_OPTIONS["odoo_policy_file"][1]
    assert options["odoo_policy"]["title"] == "Permission profile"
    assert options["odoo_policy_file"]["title"] == "Permission policy file (optional)"
    for name in ("readonly", "standard", "builder", "full"):
        assert name in options["odoo_policy"]["description"]
    # The audit folder needs no option: the plugin passes its data folder.
    assert env["ODOO_AUDIT_DIR"] == "${CLAUDE_PLUGIN_DATA}/audit"
    # Every option that has no default predates 1.5.0: the five connection options.
    without_default = {key for key in options if "default" not in options[key]}
    assert without_default == {"odoo_url", "odoo_db", "odoo_login", "odoo_api_key",
                               "odoo_password"}


def test_the_docs_show_the_full_escape() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## Permissions" in readme and "docs/policy.md" in readme
    assert "`full`" in readme.split("## Permissions", 1)[1].split("\n## ", 1)[0]
    release = changelog.split("\n## [1.5.0]", 1)[1].split("\n## [", 1)[0]  # 1.5.0's notes
    assert re.findall(r"^### (.+)$", release, re.MULTILINE)[0] == "Changed (secure defaults)"
    assert "**Permission profile** to `full`" in release


# --- 1.5.1: the tools-missing gate and the listings (the Cowork incident of 2026-10-28)
#
# A Cowork user ran /odoo-doctor: with no Odoo tools loaded, Claude checked Python in
# Cowork's virtual machine (3.13, "Pass") and then sent the user to check their Odoo
# Online plan. Neither could be the cause. Every component that calls the Odoo tools
# now checks first that they loaded.

GATE = "if `odoo_version` is not in your tool list"
_TOOL = re.compile(r"`odoo_[a-z_]+`")
# Exempt, with the reason: the guided route has its own Phase 0 and 0b, the shortcut
# loads it, the doctor's step 0 is the gate itself, and deploy-local and the CLI
# fallback do not need the plugin's MCP tools to start.
_GATE_EXEMPT = {"skills/odoo-setup-mcp/SKILL.md", "commands/setup-odoo-tools.md",
                "commands/odoo-doctor.md", "commands/deploy-local.md",
                "skills/odoo-setup-cli/SKILL.md"}


def _body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    return text.split("---", 2)[2] if text.startswith("---") else text


def test_every_component_that_calls_the_odoo_tools_checks_they_loaded_first() -> None:
    checked = 0
    for pattern in ("skills/*/SKILL.md", "commands/*.md", "agents/*.md"):
        for path in sorted(ROOT.glob(pattern)):
            rel = path.relative_to(ROOT).as_posix()
            body = _body(path)
            first_tool = _TOOL.search(body)
            if rel in _GATE_EXEMPT or not first_tool:
                continue
            assert GATE in body, rel
            assert body.index(GATE) < first_tool.start(), rel
            checked += 1
    assert checked >= 7


def test_the_doctor_checks_the_surface_before_anything_else() -> None:
    text = (ROOT / "commands/odoo-doctor.md").read_text(encoding="utf-8")
    step0, step1 = text.index("## 0."), text.index("## 1.")
    assert step0 < step1 < text.index("`odoo_version`", step1)
    gate = text[step0:step1]
    for phrase in ("Do not run shell commands", "virtual machine", "Odoo side",
                   "odoo-tools session diagnostics:", "**Code** tab",
                   "dev@transgenia.org", "+52 55 8034 0405"):
        assert phrase in gate, phrase
    # the support report runs the server's --diagnose on the plugin's own folders
    assert ('run_stdio.py" --diagnose --diag-dir "${CLAUDE_PLUGIN_DATA}/diagnostics" '
            '--audit-dir "${CLAUDE_PLUGIN_DATA}/audit"') in text
    assert "Never ask for the API key" in text


_SURFACE_NOTE = "in Cowork and Claude chat the skills and commands load without the tools"


def test_both_listings_say_where_the_tools_run() -> None:
    market = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    # A display field set on the marketplace entry is what users see, even when
    # plugin.json sets another one (Claude Code marketplace reference, "Display
    # fields"): in 1.4.1 the surface note was in plugin.json only, under an entry
    # description that hid it.
    for where, description in (("plugin.json", _manifest()["description"]),
                               ("marketplace entry", market["plugins"][0].get("description", ""))):
        assert _SURFACE_NOTE in description, where
        assert "dev@transgenia.org" in description, where


def test_the_readme_says_where_it_runs_before_the_badges() -> None:
    # The directory shows the README as the listing's description.
    head = (ROOT / "README.md").read_text(encoding="utf-8").split("[![", 1)[0]
    for phrase in ("Where it runs", "Code** tab", "Cowork and Claude chat",
                   "dev@transgenia.org"):
        assert phrase in head, phrase


def test_the_manifests_carry_the_directory_listing_fields() -> None:
    manifest = _manifest()
    for key in ("documentationUrl", "supportUrl", "privacyPolicyUrl", "termsOfServiceUrl"):
        assert manifest[key].startswith("https://"), key
    assert (ROOT / manifest["icon"]).is_file()
    for name in ("plugin.json", "marketplace.json"):
        text = (ROOT / ".claude-plugin" / name).read_text(encoding="utf-8")
        assert "—" not in text and "–" not in text, name


# --- 1.6.0: the Claude app's own words for the Cowork case (a Mac user, 2026-10-30)
#
# Claude Desktop reported this plugin's server with the status "not_started" and the
# reason "user_config_unsupported". On the directory's 1.4.0 Claude called that a fault
# between the plugin and the app, to report as a bug, and the user looked for an update.
# It is the case of Anthropic's matrix, which no version changes. A cloud session of the
# Code tab has the plugin synced but none of its options, so the way out is a local
# session. The hooks never name the reason: no hook file may mention "user_config"
# (test_product_rules.test_hooks_never_read_plugin_options_or_credentials).

_STATUS = "user_config_unsupported"
_STATUS_DOCS = ("commands/odoo-doctor.md", "skills/odoo-setup-mcp/SKILL.md", "README.md",
                "docs/install.md", "SUPPORT.md")


def test_the_apps_status_for_the_cowork_case_is_recognised() -> None:
    for rel in _STATUS_DOCS:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert _STATUS in text and "`not_started`" in text, rel
        assert "local session" in text, rel
    doctor = (ROOT / "commands/odoo-doctor.md").read_text(encoding="utf-8")
    step0 = " ".join(doctor[doctor.index("## 0."):doctor.index("## 1.")].split())
    for phrase in (_STATUS, "never present it as a bug to report",
                   "Updating the plugin does not change it", "**A cloud session**",
                   "Do not ask for the options here"):
        assert phrase in step0, phrase
    # the status, as the app showed it, goes in the support report
    assert _STATUS in doctor.split("## 4.", 1)[1]
    # findable by the status the app shows
    assert _STATUS in (ROOT / "skills/odoo-setup-mcp/SKILL.md").read_text(
        encoding="utf-8").split("---", 2)[1]
    assert (ROOT / "evals/cowork-status-report/prompt.md").is_file()


def test_a_cloud_session_is_not_promised_the_odoo_tools() -> None:
    rows = _where_it_works()
    cloud = [cells for surface, cells in rows.items() if "cloud session" in surface]
    assert len(cloud) == 1 and cloud[0][0].strip("*").startswith("No")
    local = [cells for surface, cells in rows.items() if "local session" in surface]
    assert len(local) == 1 and local[0][0].strip("*").startswith("Yes")
    # the hook's notes say "a local session" too: test_session_start_hook.SURFACE


@pytest.mark.parametrize(("path", "start", "end"), [
    ("commands/odoo-doctor.md", "3. **Cowork or Claude chat:**", "4. **A cloud session**"),
    ("skills/odoo-setup-mcp/SKILL.md", "- **2 or 3: Cowork or Claude chat.", "## Phase 1"),
])
def test_empty_cowork_panel_with_a_working_cli(path: str, start: str, end: str) -> None:
    guide = (ROOT / path).read_text(encoding="utf-8")
    route = " ".join(guide.split(start, 1)[1].split(end, 1)[0].lower().split())
    for instruction in ("empty connector panel", "if the cli already works",
                        "existing cli", "same persistent", "local", "same computer",
                        "secure credential store", "without installing another copy"):
        assert instruction in route, instruction


@pytest.mark.parametrize(("path", "section", "target"), [
    ("skills/odoo-setup-cli/SKILL.md", "## Step 4", ".claude/tools/odoo-cli/.env"),
    ("commands/deploy-local.md", "2. Create a credentials file", ".odoo-tools/mcp/odoo.env"),
])
def test_first_setup_leaves_both_credentials_empty_and_preserves_existing_settings(
    tmp_path: Path, path: str, section: str, target: str,
) -> None:
    sh = shutil.which("sh")
    if not sh:
        pytest.skip("a POSIX shell is required to execute the documented snippet")
    setup = (ROOT / path).read_text(encoding="utf-8")
    script = textwrap.dedent(setup.split(section, 1)[1].split("```bash\n", 1)[1].split("```", 1)[0])
    settings = tmp_path / target
    settings.parent.mkdir(parents=True)
    env = {**os.environ, "HOME": tmp_path.as_posix()}
    subprocess.run([sh, "-c", script], env=env, check=True)
    # The CLI and MCP both prefer a nonempty API key. On 10-13 an active
    # placeholder would shadow the only valid credential, the account password.
    lines = settings.read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("ODOO_URL=") for line in lines)
    names = {"ODOO_API_KEY", "ODOO_PASSWORD"}
    assignments = [line.split("=", 1) for line in lines if line.partition("=")[0] in names]
    assert sorted(assignments) == [[name, ""] for name in sorted(names)]
    configured = b"# existing configuration\r\nODOO_DB=existing_sandbox\r\n"
    settings.write_bytes(configured)
    subprocess.run([sh, "-c", script], env=env, check=True)
    assert settings.read_bytes() == configured


# --- 1.6.1: a copy the Claude desktop app loaded (a Windows user, 2026-11-08)
#
# The 1.6.0 support report showed a data folder .../plugins/data/odoo-tools-inline (how
# Claude Code names a copy loaded with --plugin-dir), Python 3.15.1 and no server event.
# Nothing said which copy that was, a terminal's `claude plugin configure` cannot find
# it, models suggested another Python, and the doctor said Cowork always runs commands
# in a virtual machine, while Anthropic documents Cowork sessions on the computer.


def test_an_inline_copy_is_named_where_users_and_claude_look() -> None:
    doctor = (ROOT / "commands/odoo-doctor.md").read_text(encoding="utf-8")
    step0 = " ".join(doctor[doctor.index("## 0."):doctor.index("## 1.")].split())
    # The inline advice is for the desktop app: `claude plugin eval` and developers load
    # the plugin with --plugin-dir too, and unscoped it took over old-copy-answers.
    for phrase in ("odoo-tools-inline", "odoo-tools@inline", "--plugin-dir",
                   "entrypoint=claude-desktop", "may go to a virtual machine",
                   "3.15 included", "never suggest another version"):
        assert phrase in step0, phrase
    assert "go to a virtual machine, not to the user's computer" not in step0
    skill = (ROOT / "skills/odoo-setup-mcp/SKILL.md").read_text(encoding="utf-8")
    assert "odoo-tools-inline" in skill
    assert "3.15 included" in skill.split("---", 2)[1]  # the always-loaded description
    assert "reach a virtual machine, not the user's computer" not in " ".join(skill.split())
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    copies = readme.split("### Two copies of odoo-tools", 1)[1].split("\n## ", 1)[0]
    assert "odoo-tools@inline" in copies and "`copy:`" in copies
    support = (ROOT / "SUPPORT.md").read_text(encoding="utf-8")
    assert "virtual machine, not on your computer" not in support and "`copy:`" in support
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert '"3.14", "3.15"' in ci
    windows = (ROOT / ".github/workflows/windows-launch.yml").read_text(encoding="utf-8")
    assert 'python: "3.15"' in windows
    assert (ROOT / "evals/inline-copy-report/prompt.md").is_file()
def test_standard_connection_probes_only_the_selected_model_with_no_business_rows() -> None:
    for rel in ("commands/odoo-doctor.md", "skills/odoo-setup-mcp/SKILL.md", "skills/odoo-connect/SKILL.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert '"model": "<selected_model>", "domain": [["id", "=", 0]], "fields": ["id"], "limit": 1' in text
        assert '"model": "res.partner", "fields": ["name"]' not in text
        assert "observed_version" in text

    cli_setup = (ROOT / "skills/odoo-setup-cli/SKILL.md").read_text(encoding="utf-8")
    probe = cli_setup.split("node dist/cli.js search '", 1)[1].split("'", 1)[0]
    args = json.loads(probe)
    assert args["model"] == "<selected_model>" and args["fields"] == "id"
    assert json.loads(args["domain"]) == [["id", "=", 0]] and args["limit"] == 1
