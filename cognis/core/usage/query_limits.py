"""Interactive usage query limits.

A slow dashboard is preferable to a refused one: these bound runaway reads and
response size, not ordinary history growth.
"""

from __future__ import annotations

# Per SQL statement, set for the request transaction.
STATEMENT_TIMEOUT = "15s"
# Rows (groups, strata, owner-days, epochs) one aggregate read may return.
MAX_RESULT_ROWS = 10_000
