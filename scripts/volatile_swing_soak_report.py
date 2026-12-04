#!/usr/bin/env python
"""Read-only D19 soak report for the volatile_swing Alpaca paper book (docs/volatile-swing-plan.md Step 6B).

Reads the book's database read-only and, optionally, daily-bar snapshots already on disk (--bars-snapshot) for
session opens. No network, no broker, no credentials. Exit status 0 means D19 PASS, 1 FAIL, 2 an input error.
See docs/runbooks/strategy-paper-testing.md. Paper evidence only, not financial advice.
"""
from __future__ import annotations

import sys

from trading_research.forward_testing.volatile_swing_soak import main

if __name__ == "__main__":
    sys.exit(main())
