# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Transgenia (Centrum Transgenia SAS)
"""Importing this package registers all generic tools on the shared registry."""

from . import crud, export, i18n, meta, online, report, studio

# Keep the order of registered tools when attachments imports online's size limit.
# isort: split
from . import attachments

# The mass mailing tools come last: marketing uses crud's read_group, and
# marketing_draft the helpers of marketing.
# isort: split
from . import marketing, marketing_draft

__all__ = ["attachments", "crud", "export", "i18n", "marketing", "marketing_draft", "meta",
           "online", "report", "studio"]
