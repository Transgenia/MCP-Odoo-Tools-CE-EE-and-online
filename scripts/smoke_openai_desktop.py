# SPDX-License-Identifier: MIT
"""Exercise the built desktop ZIP against an existing disposable deploy-local sandbox."""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

from build_openai_desktop import NAME, ROOT, build
from sandbox_smoke import credential, initialize, read_env, stop_server, tool


def runtime_environment(environ):
    # Windows enumerates SystemRoot as SYSTEMROOT; Python's TLS stack needs it.
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR"}
    return {key: value for key, value in environ.items() if key.upper() in keep}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--expect", required=True, type=int, choices=range(10, 21))
    args = parser.parse_args()
    settings = read_env(args.dir / ".env")
    kind, key, password = credential(settings, args.expect)
    env = runtime_environment(os.environ)
    env.update(ODOO_TOOLS_DESKTOP_URL=f"http://127.0.0.1:{int(settings['ODOO_PORT'])}",
               ODOO_TOOLS_DESKTOP_DB=settings["ODOO_DB"], ODOO_TOOLS_DESKTOP_LOGIN=settings["ODOO_ADMIN_LOGIN"])
    env["ODOO_TOOLS_DESKTOP_API_KEY" if key else "ODOO_TOOLS_DESKTOP_PASSWORD"] = key or password
    with tempfile.TemporaryDirectory(prefix="openai-odoo-smoke-") as temp:
        root = Path(temp)
        env.update(HOME=temp, USERPROFILE=temp, LOCALAPPDATA=temp)
        _, archive, digest = build(ROOT, root/"built", "python" if platform.system() == "Windows" else "python3")
        installed = root/"installed"
        with ZipFile(archive) as bundle:
            bundle.extractall(installed)
        config = json.loads((installed/"mcp.json").read_text(encoding="utf-8"))["mcpServers"][NAME]
        cmd = [config["command"], *(v.replace("${PLUGIN_ROOT}",str(installed)) for v in config["args"])]
        proc = subprocess.Popen(cmd, cwd=installed, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        try:
            initialize(proc)
            version = tool(proc, 2, "odoo_version", {})
            if (version.get("observed_version") != {"major": args.expect, "minor": 0}
                    or version["compatibility"]["rules_major"] != args.expect
                    or not version["compatibility"]["within_documented_majors"]
                    or version["policy"]["profile"] != "readonly"):
                raise SystemExit("Unexpected desktop plugin version diagnostic or permission profile")
            result = tool(proc, 3, "odoo_search_read", {"model": "res.partner", "fields": ["id"], "limit": 1})
            rows = result.get("records") or []
            if len(rows) != 1 or type(rows[0].get("id")) is not int or rows[0]["id"] <= 0:
                raise SystemExit("The sandbox must have one visible seeded partner for the count control")
            for seq, (partner_id, expected) in enumerate(((rows[0]["id"],1),(0,0)),start=4):
                count = tool(proc, seq, "odoo_search_count", {"model":"res.partner","domain":[["id","=",partner_id]]})
                if type(count.get("count")) is not int or count["count"] != expected:
                    raise SystemExit("Desktop count disagrees with the seeded or missing record")
        finally:
            stop_server(proc)
    print(json.dumps({"zip_sha256":digest,"major":args.expect,"credential_kind":kind,"transport":version["transport"],
                      "permission_profile":"readonly","known_count":1,"missing_count":0}))


if __name__ == "__main__":
    main()
