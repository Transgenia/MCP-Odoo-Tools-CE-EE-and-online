# SPDX-License-Identifier: MIT
"""Read-only local entry point. Use --configure on Windows to set a user-bound DPAPI profile."""
from __future__ import annotations

import argparse
import ctypes
import getpass
import json
import os
import subprocess
import sys
import tempfile
import warnings
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit

PREFIX = "ODOO_TOOLS_DESKTOP_"
KEYS = ("URL", "DB", "LOGIN", "API_KEY", "PASSWORD", "POLICY_FILE")
OS_ENV = ("PATH", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TMPDIR", "TMP",
          "TEMP", "SystemRoot", "WINDIR", "COMSPEC", "LANG", "LC_ALL", "SSL_CERT_FILE")


class ProfileError(ValueError):
    pass


def validate(profile):
    if (not isinstance(profile, dict) or set(profile) - set(KEYS)
            or not all(isinstance(value, str) for value in profile.values())):
        raise ProfileError("Invalid desktop profile.")
    if not all(profile.get(k, "").strip() for k in ("URL", "DB", "LOGIN")):
        raise ProfileError("Configure the Odoo URL, database and login for this desktop profile.")
    parsed = urlsplit(profile["URL"])
    local = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path not in ("", "/")
            or (parsed.scheme != "https" and not (local and parsed.scheme == "http"))):
        raise ProfileError("Use a bare HTTPS Odoo origin (HTTP is supported only on loopback).")
    if bool(profile.get("API_KEY")) == bool(profile.get("PASSWORD")):
        raise ProfileError("Provide exactly one Odoo credential in this desktop profile.")
    policy = profile.get("POLICY_FILE")
    if policy and not Path(policy).is_absolute():
        raise ProfileError("Use an absolute path for a desktop permission policy.")
    return profile


def vault_path():
    if os.name != "nt" or not os.environ.get("LOCALAPPDATA"):
        raise ProfileError("Use desktop-specific environment variables supplied by your local secret manager.")
    return Path(os.environ["LOCALAPPDATA"]) / "Transgenia" / "OdooTools" / "ChatGPTDesktop" / "profile.dpapi"


def dpapi(data, *, protect):
    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    incoming = Blob(len(data), buf)
    outgoing = Blob()
    crypto = ctypes.windll.crypt32
    transform = crypto.CryptProtectData if protect else crypto.CryptUnprotectData
    if not transform(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
        raise ProfileError("Windows could not open or protect this user's desktop credential.")
    try:
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        ctypes.windll.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        ctypes.windll.kernel32.LocalFree(outgoing.data)


def save_profile(profile):
    encrypted = dpapi(json.dumps(validate(profile)).encode(), protect=True)
    path = vault_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(encrypted)
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def load_profile(environ):
    supplied = {k: environ[PREFIX + k] for k in KEYS if environ.get(PREFIX + k)}
    if supplied:
        return validate(supplied)
    if os.name != "nt":
        return None
    path = vault_path()
    if not path.is_file():
        return None
    return validate(json.loads(dpapi(path.read_bytes(), protect=False)))


def child_env(profile, environ):
    child = {k: environ[k] for k in OS_ENV if environ.get(k)}
    if profile is not None:
        child.update({"ODOO_" + k: v for k, v in validate(profile).items() if v})
    child.update(ODOO_POLICY="readonly", ODOO_READONLY="1", ODOO_MCP_CLIENT="openai-desktop",
                 ODOO_AUDIT_DIR="stderr", PYTHONIOENCODING="utf-8")
    return child


def configure():
    path = vault_path()
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ProfileError("Configuration requires an interactive terminal with hidden credential entry.")
    if path.exists() and input("Replace the saved ChatGPT Desktop Odoo profile? [y/N] ").strip().lower() != "y":
        return
    profile = {k: input(prompt).strip() for k, prompt in
               (("URL", "Odoo origin: "), ("DB", "Database: "), ("LOGIN", "Odoo login: "))}
    mode = input("Credential (API key by default; enter 'password' for an older Odoo): ").strip().lower()
    if mode not in ("", "key", "password"):
        raise ProfileError("Choose key or password.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        profile["PASSWORD" if mode == "password" else "API_KEY"] = getpass.getpass("Odoo credential (hidden): ")
    save_profile(profile)
    print("Profile protected for this Windows user. Start a new local Work chat to connect.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configure", action="store_true")
    args = parser.parse_args()
    if args.configure:
        configure()
        return 0
    config = load_profile(os.environ)
    entry = Path(__file__).resolve().parent / "server" / "run_stdio.py"
    return subprocess.call([sys.executable, "-I", "-B", str(entry)], env=child_env(config, os.environ))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ProfileError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError, EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("Desktop profile unavailable. Verify your local settings.", file=sys.stderr)
        sys.exit(2)
