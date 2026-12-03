# SPDX-License-Identifier: MIT
"""Build a local marketplace and a reproducible OpenAI desktop-only candidate, without credentials."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
NAME = "odoo-tools-desktop"
MARKET = "transgenia-odoo-lab"


def encoded(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def source(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a source file: {path.name}")
    data = path.read_bytes()
    return data if path.suffix == ".png" else data.replace(b"\r\n", b"\n")


def package_files(root: Path, command: str) -> tuple[str, dict[str, bytes]]:
    if command not in ("python", "python3"):
        raise ValueError("Select the bare Python command available to the desktop app.")
    package = root / "distribution" / "openai-desktop"
    upstream = json.loads(source(root / ".claude-plugin" / "plugin.json"))
    version = upstream["version"]
    meta = {"name": NAME, "version": version, "description": "Read-only access to your Odoo instance from ChatGPT Desktop.",
            "author": {"name": "Transgenia"}}
    ui = {"displayName": "Odoo Tools Desktop", "developerName": "Transgenia", "category": "Productivity",
          "shortDescription": "Read your Odoo ERP locally",
          "longDescription": "Inspect the Odoo version, verify an authorized read and count matching records in a local chat.",
          "defaultPrompt": "Verify my Odoo connection with Odoo Tools Desktop.",
          "websiteURL": upstream["homepage"], "supportURL": upstream["supportUrl"],
          "privacyPolicyURL": upstream["privacyPolicyUrl"], "termsOfServiceURL": upstream["termsOfServiceUrl"],
          "logo": "./assets/icon.png", "composerIcon": "./assets/icon.png"}
    portable = {"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json", **meta,
                "extensions": {"com.openai": {"interface": ui}}}
    spec = {"$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json", "mcpServers": {
        NAME: {"type": "stdio", "command": command, "args": ["-I", "-B", "${PLUGIN_ROOT}/desktop.py"],
               "cwd": "${PLUGIN_ROOT}"}}}
    files = {"plugin.json": encoded(portable), "mcp.json": encoded(spec),
             ".codex-plugin/plugin.json": encoded({**meta, "interface": ui, "mcpServers": "./mcp.json", "skills": "./skills/"}),
             "desktop.py": source(package / "desktop.py"), "README.md": source(package / "README.md"),
             "assets/icon.png": source(root / "distribution/directory/.claude-plugin/icon.png"),
             f"skills/{NAME}/SKILL.md": source(package / "skills" / NAME / "SKILL.md"),
             "server/run_stdio.py": source(root / "server" / "run_stdio.py")}
    for legal in ("LICENSE", "NOTICE", "PRIVACY.md", "TERMS-OF-USE.en.md", "TERMS-OF-USE.es.md"):
        files[legal] = source(root / legal)
    for path in sorted((root / "server/src/odoo_mcp").rglob("*.py")):
        files[path.relative_to(root).as_posix()] = source(path)
    if "server/src/odoo_mcp/server.py" not in files:
        raise ValueError("Bundled MCP server missing.")
    return version, files


def build(root: Path, destination: Path, command: str) -> tuple[Path, Path, str]:
    version, files = package_files(root, command)
    market = destination / "marketplace"
    plugin = market / "plugins" / NAME
    catalog = {"name": MARKET, "interface": {"displayName": "Transgenia Odoo Desktop"},
               "plugins": [{"name": NAME, "source": {"source": "local", "path": f"./plugins/{NAME}"},
                            "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}, "category": "Productivity"}]}
    catalog_path = market / ".agents/plugins/marketplace.json"
    if market.exists():
        expected = {(plugin / name).relative_to(market) for name in files} | {catalog_path.relative_to(market)}
        if any(p.is_symlink() or (p.is_file() and p.relative_to(market) not in expected) for p in market.rglob("*")):
            raise ValueError("Use a fresh output directory: this marketplace contains other files.")
    for name, data in files.items():
        target = plugin / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_bytes(encoded(catalog))
    archive = destination / f"{NAME}-{version}-{command}.zip"
    with ZipFile(archive, "w") as out:
        for name in sorted(files):
            info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            out.writestr(info, files[name], compress_type=ZIP_DEFLATED, compresslevel=9)
    return market, archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=ROOT / "dist/openai-desktop")
    parser.add_argument("--python-command", choices=("python", "python3"), default="python" if os.name == "nt" else "python3")
    args = parser.parse_args()
    market, archive, digest = build(ROOT, args.out_dir.resolve(), args.python_command)
    print(f"Marketplace: {market}\nPackage: {archive}\nSHA-256: {digest}")


if __name__ == "__main__":
    main()
