# Odoo Tools for ChatGPT Desktop

Local, read-only Odoo diagnostics and queries. The package includes the Standard Python MCP server. It runs on the user's computer over stdio and connects to the Odoo database they configure. ChatGPT itself and a hosted Odoo database may require network access. The package does not depend on a Transgenia MCP endpoint.

## Build and install a private pilot

From the repository root, with Python 3.9 or newer:

```text
python scripts/build_openai_desktop.py --out-dir dist/openai-desktop
codex plugin marketplace add ./dist/openai-desktop/marketplace
codex plugin add odoo-tools-desktop@transgenia-odoo-lab
```

The builder prints the marketplace path and ZIP digest. It uses the executable name `python` by default on Windows and `python3` elsewhere. Use `--python-command python3` or `--python-command python` to match the executable available to the desktop app. A clean desktop installation requires that executable on PATH.

## Configure your instance

On Windows, open PowerShell as the same Windows user who runs ChatGPT:

```powershell
python .\dist\openai-desktop\marketplace\plugins\odoo-tools-desktop\desktop.py --configure
```

Enter the instance origin, database, login and credential at the local prompts. Use a dedicated Odoo account with the read access and companies required for your task. The hidden prompt stores the connection together in an encrypted DPAPI profile for this Windows user. Rerun the same command to replace it. The profile is local to this product; it does not read Claude's settings. To remove it, delete the specific `profile.dpapi` file in `%LOCALAPPDATA%\Transgenia\OdooTools\ChatGPTDesktop`. Uninstall the plugin separately using the host's plugin manager.

Alternatively, a local secret manager or host launcher can provide `ODOO_TOOLS_DESKTOP_URL`, `ODOO_TOOLS_DESKTOP_DB`, `ODOO_TOOLS_DESKTOP_LOGIN`, and either `ODOO_TOOLS_DESKTOP_API_KEY` or `ODOO_TOOLS_DESKTOP_PASSWORD` to the plugin process. Use API keys on Odoo versions that support them and a dedicated account password only for older installations that require it. An explicit environment profile must be complete; it takes precedence over the saved Windows profile. An optional absolute `ODOO_TOOLS_DESKTOP_POLICY_FILE` can further narrow access. Generic Odoo environment variables are not used as connection defaults. Keep credentials outside manifests, chats and distributable archives.

## Verify in ChatGPT

Open a **local** Work chat in the desktop app, choose **Odoo Tools Desktop** under Plugins, and ask it to call `odoo_version` followed by `odoo_search_count` on a named model and an agreed filter. Confirm the result in Odoo with the same identity and company. Hidden records follow Odoo's rules. The OpenAI package enforces the Standard read-only profile and supplies the Standard server with credentials only in its child process.

## Distribution

The ZIP is a local candidate for the desktop-only path. Public local-MCP submissions require OpenAI approval for the submitting organization and review; this builder does not register, upload or publish a listing. Prepare a clean installation test, sample account and review materials for the chosen OS and editions before submission. See [OpenAI desktop-only submissions](https://developers.openai.com/plugins/deploy/desktop-only) and [submission requirements](https://developers.openai.com/plugins/deploy/submission).
