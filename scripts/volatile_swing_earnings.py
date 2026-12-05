#!/usr/bin/env python
"""Operator entry: earnings report dates for the volatile_swing earnings guard (docs/runbooks/strategy-backtesting.md).

Commands: fetch (SEC EDGAR, network, contact User-Agent) and build (offline). Research only, not financial advice.
"""
from __future__ import annotations

import sys

from trading_research.backtesting.volatile_swing_earnings import main

if __name__ == "__main__":
    sys.exit(main())
