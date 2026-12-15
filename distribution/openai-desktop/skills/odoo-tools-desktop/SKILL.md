---
name: odoo-tools-desktop
description: Diagnose the user's local read-only Odoo connection and count records with the bundled Odoo Tools MCP server in ChatGPT Desktop.
---

Use this plugin's MCP tools in a locally executed chat. Start with `odoo_version` and report the observed Odoo series and the compatibility rules applied. Confirm the database or company with the user if their request is ambiguous. If edition detection is inconclusive, keep it unknown.

For an access check, ask which model to verify. Check the read operation where permitted and use the empty-by-design filter `[["id","=",0]]` with fields `["id"]`. This demonstrates that the call was accepted. For a business count use `odoo_search_count` with the agreed domain and return the actual tool result. Report a refusal or missing connection as such.

Configuration belongs in the user's local terminal or local secret manager. Refer to the package README when the connection is unavailable. Never request a credential in chat.
