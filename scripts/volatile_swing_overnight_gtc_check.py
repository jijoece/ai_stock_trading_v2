#!/usr/bin/env python
"""OPERATOR ONLY: the overnight GTC stop check on Alpaca paper (volatile_swing Step 6B gate).

Commands: place (regular session; one 1-share OTO GTC order with a stop far below market), observe (a later
session; writes the evidence record the attached-order gate reads), flatten (cancel the stop leg, then sell
the share). Every command places, reads or cancels paper orders through the isolated paper runtime with the
operator's Alpaca paper credentials. The operator runs them; Claude does not. See
docs/runbooks/strategy-paper-testing.md. Paper only, not financial advice.
"""
from __future__ import annotations

import sys

from trading_research.paper_books.overnight_gtc_check import main

if __name__ == "__main__":
    sys.exit(main())
