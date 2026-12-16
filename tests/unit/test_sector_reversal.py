"""sector_reversal scanner, peer comparison, exit rule and controls (docs/volatile-swing-v2-research-plan.md C2).

Offline: synthetic bars and the fixture history source only. No network, broker or model call.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

import pytest
import yaml

from tests.unit._backtest_history_helpers import make_bars
from tests.unit._strategy_test_helpers import failing_screening_result, passing_screening_result
from trading_research.backtesting import volatile_swing_baselines as vb
from trading_research.backtesting.data_provider import FixtureHistoricalDataProvider
from trading_research.backtesting.engine import run_backtest
from trading_research.backtesting.models import (
    BacktestError,
    EntrySignal,
    SignalExitRule,
    signal_exit_holds,
)
from trading_research.backtesting.volatile_universe import AssetMeta, UniverseSessionResult, screen_universe
from trading_research.strategies.backtest_adapter import run_strategy_backtest, signal_exit_rule_from_signal
from trading_research.strategies.config import (
    DEFAULT_STRATEGY_CONFIG_PATH,
    SectorReversalConfig,
    StrategyConfigError,
    load_sector_reversal_config,
    load_strategy_config,
)
from trading_research.strategies.contracts import StrategyContext, StrategyMarketData, StrategyStatus
from trading_research.strategies.controls import BACKTEST_ONLY_STRATEGY_IDS
from trading_research.strategies.sector_reversal import (
    RANK_RAW,
    REASON_BELOW_TREND,
    REASON_NOT_BOTTOM,
    REASON_OWN_RETURN,
    REASON_RAW_CONTROL,
    REASON_SECTOR_UNKNOWN,
    REASON_SETUP,
    REASON_TOO_FEW_PEERS,
    SectorReversalStrategy,
    order_candidates,
    rank_signals,
    raw_loser_signals,
    sector_reversal_backtest_configuration,
    sector_reversal_control_config,
    sector_reversal_cross_sections,
    sector_reversal_eligible_predicate,
    sector_reversal_exit_flags,
    sector_reversal_liquid_universe,
)
from trading_research.strategies.volatile_swing import (
    REASON_EARNINGS_UNCOVERED,
    REASON_EARNINGS_WINDOW,
    REASON_NOT_IN_UNIVERSE,
)

D = Decimal
START = date(2023, 1, 3)
BASE = [50 + 0.2 * i for i in range(225)]
LAST = BASE[-1]
SIGNAL = 229  # index of the signal session in a `_closes` series


def _config(**changes) -> SectorReversalConfig:
    return replace(SectorReversalConfig(enabled=True, atr_screen="none"), **changes)


def _closes(five_day_return: float, *after: float) -> list[float]:
    """An uptrend whose 5-session return at index `SIGNAL` is `five_day_return`; `after` are later closes
    as multiples of `LAST`."""
    return BASE + [LAST] * 4 + [LAST * (1 + five_day_return)] + [LAST * m for m in after]


def _bars(closes, symbol, **kwargs):
    kwargs.setdefault("high_pad", 1.03)
    kwargs.setdefault("low_pad", 0.97)
    return make_bars(symbol, closes, start=START, **kwargs)


def _universe(bars, eligible=None):
    """Every session of `bars`, with every symbol liquid unless `eligible` says otherwise."""
    names = tuple(sorted(bars)) if eligible is None else tuple(eligible)
    days = sorted({bar.session_date for rows in bars.values() for bar in rows})
    return {
        day: UniverseSessionResult(
            session=day, eligible=names, ranks={s: i for i, s in enumerate(names, 1)}, exclusions={},
        )
        for day in days
    }


def _market(returns: dict[str, float]):
    return {symbol: _bars(_closes(value), symbol) for symbol, value in returns.items()}


def _sectors(bars, group="35"):
    return {symbol: group for symbol in bars}


def _session(bars, index=SIGNAL):
    return next(iter(bars.values()))[index].session_date


def _covering_earnings(session: date):
    return (session - timedelta(days=40), session + timedelta(days=60))


def _requests(bars, symbols, index=SIGNAL, screening=None):
    return [
        (symbol, StrategyMarketData(symbol=symbol, bars=bars[symbol]),
         StrategyContext(now=bars[symbol][index].available_at,
                         screening_result=screening or passing_screening_result()))
        for symbol in symbols
    ]


def _strategy(bars, sections, config=None, *, earnings=None, covered=None, **kwargs):
    session = _session(bars)
    return SectorReversalStrategy(
        config or _config(), cross_sections=sections,
        earnings={s: _covering_earnings(session) for s in bars} if earnings is None else earnings,
        earnings_covered=tuple(bars) if covered is None else covered, **kwargs,
    )


# 11 names in one sector: every name has exactly 10 peers.
RETURNS = dict(zip(
    [f"S{i:02d}" for i in range(11)],
    [-0.10, -0.05, -0.02, -0.01, 0.0, 0.01, 0.02, 0.03, 0.04, 0.05, 0.20],
))


# ---- config -------------------------------------------------------------------------------------

def test_committed_config_holds_the_pre_registered_values():
    config = load_sector_reversal_config()
    assert config == SectorReversalConfig(
        enabled=True, lookback_days=5, min_peers=10, bottom_fraction=D("0.10"), trend_sma_days=200,
        atr_period=14, atr_stop_multiple=D("3"), maximum_holding_days=5, risk_fraction=D("0.0075"),
        max_open_positions=6, max_symbol_equity_fraction=D("0.10"), slippage_bps=D("10"),
        stop_slippage_multiplier=D("2"), atr_screen="top20", entry_order="limit_at_signal_close",
    )
    loaded = load_strategy_config()
    assert loaded.sector_reversal == config
    assert "sector_reversal" in BACKTEST_ONLY_STRATEGY_IDS
    assert loaded.backtest_only_controls["sector_reversal"].mode == "backtest"
    assert "sector_reversal" not in loaded.controls and "sector_reversal" not in loaded.research_controls


def _write(tmp_path, mutate):
    raw = yaml.safe_load(DEFAULT_STRATEGY_CONFIG_PATH.read_text())
    mutate(raw)
    path = tmp_path / "strategies.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


@pytest.mark.parametrize("mode", ["shadow", "paper", "live"])
def test_loader_refuses_any_mode_but_backtest(tmp_path, mode):
    path = _write(tmp_path, lambda raw: raw["strategy_controls"]["sector_reversal"].update(mode=mode))
    with pytest.raises(StrategyConfigError, match="sector_reversal"):
        load_sector_reversal_config(path)
    with pytest.raises(StrategyConfigError, match="sector_reversal"):
        load_strategy_config(path)


@pytest.mark.parametrize("mutate, message", [
    (lambda raw: raw.pop("sector_reversal"), "no sector_reversal section"),
    (lambda raw: raw["sector_reversal"].update(surprise=1), "unknown keys"),
    (lambda raw: raw["sector_reversal"].pop("min_peers"), "missing keys"),
    (lambda raw: raw["sector_reversal"].update(atr_screen="top10"), "atr_screen"),
    (lambda raw: raw["sector_reversal"].update(entry_order="at_close"), "entry_order"),
    (lambda raw: raw["sector_reversal"].update(bottom_fraction=0), "bottom_fraction"),
    (lambda raw: raw["sector_reversal"].update(min_peers=0), "min_peers"),
])
def test_loader_fails_closed_on_a_bad_section(tmp_path, mutate, message):
    with pytest.raises(StrategyConfigError, match=message):
        load_sector_reversal_config(_write(tmp_path, mutate))


def test_each_variant_has_its_own_configuration_hash():
    hashes = {
        _config(atr_screen=screen, entry_order=order).configuration_hash
        for screen in ("top20", "none") for order in ("limit_at_signal_close", "next_open")
    }
    assert len(hashes) == 4


# ---- peer comparison ----------------------------------------------------------------------------

def test_the_peer_median_excludes_the_stock_itself():
    bars = _market(RETURNS)
    section = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))[_session(bars)]
    for symbol in RETURNS:
        peers = [value for other, value in section.own.items() if other != symbol]
        assert section.relative[symbol] == section.own[symbol] - median(peers)
    assert section.relative["S00"] == pytest.approx(D("-0.115"), abs=D("0.0001"))


def test_tied_returns_exclude_exactly_one_copy_of_the_stock_itself():
    # Several names share each return, so the value-based exclusion must leave each stock's peers intact.
    tied = {f"S{i:02d}": [-0.12, -0.12, -0.12, -0.04, -0.04, 0.0, 0.0, 0.03, 0.03, 0.03, 0.07, 0.07][i]
            for i in range(12)}
    bars = _market(tied)
    section = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))[_session(bars)]
    assert set(section.relative) == set(tied)
    for symbol in tied:
        peers = [value for other, value in section.own.items() if other != symbol]
        assert section.relative[symbol] == section.own[symbol] - median(peers)


def test_a_sector_with_fewer_than_min_peers_is_skipped():
    bars = _market({**RETURNS, **{f"T{i:02d}": -0.05 - i / 1000 for i in range(10)}})
    sectors = {symbol: "35" if symbol.startswith("S") else "60" for symbol in bars}
    session = _session(bars)
    sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, sectors)
    section = sections[session]
    # Sector 60 has 10 names, so each has 9 peers.
    assert {s for s, reason in section.excluded.items() if reason == REASON_TOO_FEW_PEERS} == {
        f"T{i:02d}" for i in range(10)
    }
    assert set(section.ranked()) == set(RETURNS)
    signal = _strategy(bars, sections).evaluate(*_requests(bars, ["T09"])[0])
    assert signal.status is StrategyStatus.NOT_ELIGIBLE and signal.reason_codes == (REASON_TOO_FEW_PEERS,)


def test_a_symbol_without_a_sector_is_excluded_and_is_nobody_s_peer():
    bars = _market(RETURNS)
    sectors = _sectors(bars)
    del sectors["S10"]
    sections = sector_reversal_cross_sections(_config(min_peers=9), _universe(bars), bars, sectors)
    section = sections[_session(bars)]
    assert section.excluded == {"S10": REASON_SECTOR_UNKNOWN}
    assert "S10" not in section.own and "S10" not in section.relative
    assert section.relative["S00"] == section.own["S00"] - median(
        value for symbol, value in section.own.items() if symbol != "S00"
    )
    signal = _strategy(bars, sections, _config(min_peers=9)).evaluate(*_requests(bars, ["S10"])[0])
    assert signal.reason_codes == (REASON_SECTOR_UNKNOWN,)


def test_peers_are_the_liquid_names_whatever_the_atr_screen():
    bars = _market(RETURNS)
    universe = _universe(bars)
    session = _session(bars)
    every = sector_reversal_cross_sections(_config(), universe, bars, _sectors(bars))[session]
    top = sector_reversal_cross_sections(_config(atr_screen="top20"), universe, bars, _sectors(bars))[session]
    assert top.tradable == universe[session].eligible[:3]  # ceil(0.20 x 11)
    assert every.tradable == universe[session].eligible
    assert top.relative == every.relative and set(top.ranked()) == set(top.tradable)

    # A name outside the liquid set is nobody's peer, but still gets a relative return (a held position).
    liquid = _universe(bars, eligible=[s for s in sorted(bars) if s != "S10"])
    outside = sector_reversal_cross_sections(_config(min_peers=9), liquid, bars, _sectors(bars))[session]
    assert outside.relative["S10"] == outside.own["S10"] - median(
        value for symbol, value in outside.own.items() if symbol != "S10"
    )
    assert "S10" not in outside.tradable


def test_the_screen_prefix_matches_the_top_fraction_screen():
    names = [f"N{chr(ord('A') + i)}" for i in range(12)]  # the screen admits exchange tickers only
    bars = {
        s: _bars([50.0] * 230, s, high_pad=1.01 + 0.005 * i, low_pad=0.99, volumes=[2_000_000] * 230)
        for i, s in enumerate(names)
    }
    meta = {s: AssetMeta(symbol=s, name=f"{s} Inc", exchange="NYSE", status="active") for s in names}
    session = _session(bars)
    liquid = sector_reversal_liquid_universe([session], bars, meta)
    section = sector_reversal_cross_sections(_config(atr_screen="top20"), liquid, bars, _sectors(bars))[session]
    assert section.tradable == screen_universe([session], bars, meta, top_fraction=D("0.20"))[session].eligible
    assert len(liquid[session].eligible) == 12 and len(section.tradable) == 3


# ---- decile cut and entry -----------------------------------------------------------------------

def test_the_bottom_decile_is_a_ceiling_and_ties_break_by_symbol():
    bars = _market({**RETURNS, "S02": -0.05})  # S01 and S02 tie at the cut boundary
    sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))
    section = sections[_session(bars)]
    assert section.relative["S01"] == section.relative["S02"]
    assert section.bottom(D("0.10")) == ("S00", "S01")  # ceil(1.1) = 2

    strategy = _strategy(bars, sections)
    signals = [strategy.evaluate(*r) for r in _requests(bars, sorted(bars, reverse=True))]
    assert [s.symbol for s in rank_signals(signals)] == ["S00", "S01"]
    assert [s.symbol for s in order_candidates(signals, 1)] == ["S00"]
    by_symbol = {s.symbol: s for s in signals}
    assert by_symbol["S02"].reason_codes == (REASON_NOT_BOTTOM,)


def test_an_eligible_signal_carries_the_stop_limit_and_exit_code():
    bars = _market(RETURNS)
    sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))
    signal = _strategy(bars, sections).evaluate(*_requests(bars, ["S00"])[0])
    assert signal.status is StrategyStatus.ELIGIBLE
    assert signal.reason_codes == (
        REASON_SETUP, "entry:bottom_fraction_of_relative_return", "entry:own_return_negative",
        "entry:above_trend_sma", "signal_exit:relative_return_non_negative",
    )
    bar = bars["S00"][SIGNAL]
    assert signal.limit_reference == bar.close and signal.data_as_of == bar.available_at
    assert signal.initial_stop_reference is not None and signal.initial_stop_reference < bar.close
    assert signal.target_reference is None and signal.expected_holding_period == 5
    rule = signal_exit_rule_from_signal(signal)
    assert rule == SignalExitRule(kind="flagged_session")


def test_own_return_and_trend_filters_apply_after_the_cut():
    # Every name is up; the two weakest relative returns are still bought by nobody.
    bars = _market({s: value + 0.2 for s, value in RETURNS.items()})
    sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))
    assert _strategy(bars, sections).evaluate(*_requests(bars, ["S00"])[0]).reason_codes == (REASON_OWN_RETURN,)

    bars = {**_market(RETURNS), "S00": _bars([200 - 0.5 * i for i in range(229)] + [70.0], "S00")}
    sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))
    signals = [_strategy(bars, sections).evaluate(*r) for r in _requests(bars, ["S00", "S01", "S02"])]
    assert signals[0].reason_codes == (REASON_BELOW_TREND,)
    assert signals[1].status is StrategyStatus.ELIGIBLE  # second of the two in the decile
    assert signals[2].reason_codes == (REASON_NOT_BOTTOM,)  # the filtered name's place is not refilled


def test_screening_universe_and_earnings_gates():
    bars = _market(RETURNS)
    sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))
    session = _session(bars)
    request = _requests(bars, ["S00"])[0]

    screened = _requests(bars, ["S00"], screening=failing_screening_result())[0]
    assert _strategy(bars, sections).evaluate(*screened).reason_codes == ("screener_gate_failed:min_market_cap",)
    outside = sector_reversal_cross_sections(
        _config(), _universe(bars, eligible=[s for s in bars if s != "S00"]), bars, _sectors(bars))
    assert _strategy(bars, outside).evaluate(*request).reason_codes == (REASON_NOT_IN_UNIVERSE,)

    blocked = _strategy(bars, sections, earnings={"S00": (
        session - timedelta(days=80), session + timedelta(days=2), session + timedelta(days=90))})
    assert blocked.evaluate(*request).reason_codes == (REASON_SETUP, REASON_EARNINGS_WINDOW)
    uncovered = (REASON_SETUP, REASON_EARNINGS_UNCOVERED)
    assert _strategy(bars, sections, covered=()).evaluate(*request).reason_codes == uncovered
    open_ended = _strategy(bars, sections, earnings={"S00": (session - timedelta(days=40),)})
    assert open_ended.evaluate(*request).reason_codes == uncovered


def test_bars_after_the_signal_session_do_not_change_the_signal():
    calm = {s: _bars(_closes(v, 1.0, 1.0, 1.0), s) for s, v in RETURNS.items()}
    wild = {s: _bars(_closes(v, 0.2, 3.0, 0.5), s) for s, v in RETURNS.items()}
    short = _market(RETURNS)
    signals, sections_at = [], []
    for bars in (short, calm, wild):
        sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))
        sections_at.append(sections[_session(bars)])
        signals.append(_strategy(bars, sections).evaluate(*_requests(bars, ["S00"])[0]))
    assert sections_at[0] == sections_at[1] == sections_at[2]
    assert signals[0] == signals[1] == signals[2] and signals[0].status is StrategyStatus.ELIGIBLE


# ---- exit rule ----------------------------------------------------------------------------------

def _exit_market():
    """S00 sells off into the signal session and is level with its flat peers again 4 sessions later."""
    flat = [1.0] * 6
    bars = {f"S{i:02d}": _bars(_closes(0.0, *flat), f"S{i:02d}") for i in range(1, 11)}
    bars["S00"] = _bars(_closes(-0.06, 0.93, 0.93, 0.93, 1.0, 0.9, 0.9), "S00")
    return bars


def test_exit_flags_mark_the_sessions_with_a_non_negative_relative_return():
    bars = _exit_market()
    sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, _sectors(bars))
    flags = sector_reversal_exit_flags(sections)
    days = [bar.session_date for bar in bars["S00"]]
    assert [days[i] in flags["S00"] for i in range(SIGNAL, SIGNAL + 5)] == [False, False, False, False, True]
    assert sections[days[SIGNAL + 4]].relative["S00"] == 0  # "non-negative" includes exactly 0


@pytest.mark.parametrize("entry_order", ["limit_at_signal_close", "next_open"])
def test_a_recovered_relative_return_sells_at_the_next_open_even_below_entry(entry_order):
    bars = _exit_market()
    config = _config(entry_order=entry_order)
    sections = sector_reversal_cross_sections(config, _universe(bars), bars, _sectors(bars))
    signal = _strategy(bars, sections, config).evaluate(*_requests(bars, ["S00"])[0])
    assert signal.status is StrategyStatus.ELIGIBLE
    series = bars["S00"]
    built = sector_reversal_backtest_configuration(
        config, start_date=series[SIGNAL + 1].session_date, end_date=series[-1].session_date, symbols=("S00",),
        initial_cash=D(100000),
    )

    def run(flags):
        return run_strategy_backtest(
            strategy_id="sector_reversal", signals=(signal,), configuration=built,
            data_provider=FixtureHistoricalDataProvider({"S00": series}), history_start=series[0].session_date,
            signal_exit_flags=flags,
        )

    result = run(sector_reversal_exit_flags(sections))
    buy, sell = result.backtest_result.fills
    assert buy.market_date == series[SIGNAL + 1].session_date
    assert (sell.exit_reason, sell.market_date) == ("SIGNAL_EXIT", series[SIGNAL + 5].session_date)
    assert sell.fill_price < buy.fill_price

    # Without any flag only the time stop is left, and the run has a different identity.
    timed = run({})
    assert timed.backtest_result.fills[-1].exit_reason == "MAXIMUM_HOLDING_PERIOD"
    assert timed.backtest_result.backtest_run_id != result.backtest_result.backtest_run_id
    with pytest.raises(BacktestError, match="signal_exit_flags"):
        run(None)


def test_a_flagged_session_exit_cannot_be_judged_from_bars_alone():
    bars = _bars(_closes(0.0), "S00")
    with pytest.raises(BacktestError, match="exit flags"):
        signal_exit_holds(SignalExitRule(kind="flagged_session"), bars, SIGNAL)
    with pytest.raises(BacktestError, match="no sma_days"):
        SignalExitRule(kind="flagged_session", sma_days=5)
    signal = EntrySignal(
        signal_id="x", symbol="S00", generated_after_session=bars[-3].session_date, limit_price=D("100"),
        quantity_hint=D("1"), signal_exit=SignalExitRule(kind="flagged_session"),
    )
    config = sector_reversal_backtest_configuration(
        _config(), start_date=bars[-2].session_date, end_date=bars[-1].session_date, symbols=("S00",),
        initial_cash=D(100000),
    )
    with pytest.raises(BacktestError, match="signal_exit_flags"):
        run_backtest(configuration=config, data_provider=FixtureHistoricalDataProvider({"S00": bars}),
                     signals=(signal,))


def test_backtest_configuration_carries_the_shared_rules_and_entry_order():
    day = date(2023, 1, 3)
    built = sector_reversal_backtest_configuration(
        _config(entry_order="next_open"), start_date=day, end_date=day, symbols=("S00",), initial_cash=D(100000),
    )
    assert built.entry_order == "next_open"
    assert built.trailing_stop is False and built.use_target is False
    assert (built.atr_period, built.initial_stop_multiple, built.maximum_holding_market_days) == (14, D("3"), 5)
    assert (built.risk_fraction, built.max_open_positions) == (D("0.0075"), 6)
    assert built.max_symbol_equity_fraction == D("0.10")
    assert (built.slippage_bps, built.stop_slippage_multiplier) == (D("10"), D("2"))
    assert built.max_drawdown_fraction == D("0.10")
    assert built.entry_slippage_on_clamped_limit is True and built.drawdown_latch is False


# ---- controls -----------------------------------------------------------------------------------

def _two_sectors():
    """Sector 35 sold off together (X a little more); sector 60 rose while Y fell. By own return X is the
    weakest; relative to peers, Y is."""
    returns = {**{f"A{i:02d}": -0.08 for i in range(10)}, "X": -0.10,
               **{f"B{i:02d}": 0.02 for i in range(10)}, "Y": -0.05}
    bars = _market(returns)
    sectors = {s: "35" if s.startswith("A") or s == "X" else "60" for s in bars}
    return bars, sectors


def test_the_raw_loser_control_differs_only_in_ranking():
    bars, sectors = _two_sectors()
    sections = sector_reversal_cross_sections(_config(), _universe(bars), bars, sectors)
    section = sections[_session(bars)]
    assert set(section.ranked()) == set(section.ranked(RANK_RAW)) == set(bars)

    requests = _requests(bars, sorted(bars))
    strategy = _strategy(bars, sections)
    relative = rank_signals(strategy.evaluate(*r) for r in requests)
    session = _session(bars)
    raw = raw_loser_signals(
        _config(), requests, cross_sections=sections, earnings={s: _covering_earnings(session) for s in bars},
        earnings_covered=tuple(bars),
    )
    assert [s.symbol for s in relative] == ["Y", "X", "A00"]  # ceil(0.10 x 22) = 3
    assert [s.symbol for s in raw] == ["X", "A00", "A01"]

    ours = next(s for s in relative if s.symbol == "X")
    theirs = next(s for s in raw if s.symbol == "X")
    for name in ("limit_reference", "initial_stop_reference", "target_reference", "expected_holding_period",
                 "data_as_of", "strategy_id", "strategy_version"):
        assert getattr(ours, name) == getattr(theirs, name)
    assert signal_exit_rule_from_signal(ours) == signal_exit_rule_from_signal(theirs)
    assert REASON_RAW_CONTROL in theirs.reason_codes and REASON_RAW_CONTROL not in ours.reason_codes
    assert ours.configuration_hash != theirs.configuration_hash
    assert len({s.configuration_hash for s in raw}) == 1


def test_the_random_control_predicate_is_the_ranked_trend_qualified_set():
    bars = {**_market(RETURNS), "S00": _bars([200 - 0.5 * i for i in range(229)] + [70.0], "S00")}
    sectors = _sectors(bars)
    del sectors["S10"]
    config = _config(min_peers=9)
    sections = sector_reversal_cross_sections(config, _universe(bars), bars, sectors)
    predicate = sector_reversal_eligible_predicate(config, sections, bars)
    session = _session(bars)
    assert predicate(session, "S09") is True  # not oversold: the entry signal is not applied
    assert predicate(session, "S00") is False  # below the trend SMA
    assert predicate(session, "S10") is False  # no sector
    assert predicate(bars["S09"][100].session_date, "S09") is False  # not enough history
    assert predicate(session + timedelta(days=30), "S09") is False


def test_the_random_control_uses_the_flagged_exit_and_the_predicate(monkeypatch):
    bars = _exit_market()
    sectors = _sectors(bars)
    config = _config()
    universe = _universe(bars)
    sections = sector_reversal_cross_sections(config, universe, bars, sectors)
    predicate = sector_reversal_eligible_predicate(config, sections, bars)
    flags = sector_reversal_exit_flags(sections)
    session = _session(bars)
    drawn: list = []
    passed: list = []
    real = vb.run_backtest

    def capture(**kwargs):
        drawn.extend(kwargs["signals"])
        passed.append(kwargs["signal_exit_flags"])
        return real(**kwargs)

    monkeypatch.setattr(vb, "run_backtest", capture)
    result = vb.random_entry_baseline(
        universe, bars, {session: 2}, runs=4, seed=7,
        config=sector_reversal_backtest_configuration(
            config, start_date=session, end_date=bars["S00"][-1].session_date, symbols=tuple(sorted(bars)),
            initial_cash=D(100000),
        ),
        strategy_config=sector_reversal_control_config(config), history_start=bars["S00"][0].session_date,
        eligible=predicate, signal_exit_flags=flags,
    )
    assert len(drawn) == 8 and all(predicate(s.generated_after_session, s.symbol) for s in drawn)
    assert all(s.signal_exit == SignalExitRule(kind="flagged_session") for s in drawn)
    assert all(s.maximum_holding_sessions == 5 for s in drawn)
    assert passed == [flags] * 4 and result["runs_with_trades"] == 4
