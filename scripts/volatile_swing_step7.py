#!/usr/bin/env python
"""Operator entry for the volatile_swing Step 5 tooling (docs/runbooks/strategy-backtesting.md).

Commands: fetch (credentialed Alpaca market-data GET), sweep (in-sample grid), check-freeze, oos (the single
out-of-sample run). The operator runs all of them; Claude does not. Research only, not financial advice.
"""
from __future__ import annotations

import sys

from trading_research.backtesting.volatile_swing_step7 import main

if __name__ == "__main__":
    sys.exit(main())
