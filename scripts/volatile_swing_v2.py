#!/usr/bin/env python
"""Operator entry for the volatile-swing v2 research tooling (docs/runbooks/strategy-backtesting.md).

Commands: sweep (in-sample, registered variants), check-freeze, holdout (the single run from 2024 onward).
The operator runs all of them; Claude does not. Research only, not financial advice.
"""
from __future__ import annotations

import sys

from trading_research.backtesting.volatile_swing_v2 import main

if __name__ == "__main__":
    sys.exit(main())
