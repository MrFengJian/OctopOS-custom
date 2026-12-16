"""Shared MiniApp table storage limits.

Kept outside ``octop.infra.apps`` so the SQL repo layer can enforce the limits
without importing the domain package (whose ``__init__`` imports the service).
"""

from __future__ import annotations

MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20_000
