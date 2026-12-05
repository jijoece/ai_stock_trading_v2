"""SEC 8-K Item 2.02 report dates for the volatile_swing earnings guard (fetch, build, loader, CLI)."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from trading_research.backtesting import volatile_swing_earnings as cli
from trading_research.evidence_providers import sec_earnings_dates as sec
from trading_research.evidence_providers.earnings_export import EarningsExportError
from trading_research.evidence_providers.errors import ProviderError
from trading_research.strategies.earnings_dates import load_earnings_dates, load_report_dates_csv
from trading_research.strategies.earnings_surprise import EarningsSurpriseError

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
SINCE = date(2017, 1, 1)
OK = SimpleNamespace(rate_limited=False)
INDEX = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
         "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "Berkshire Hathaway"}}


def _arrays(*filings):
    """filings: (form, items, acceptance, filing_date)."""
    return {"form": [f[0] for f in filings], "items": [f[1] for f in filings],
            "acceptanceDateTime": [f[2] for f in filings], "filingDate": [f[3] for f in filings]}


RECENT = _arrays(
    ("8-K", "2.02,9.01", "2024-02-01T21:30:33.000Z", "2024-02-01"),   # 16:30 ET -> 2024-02-01
    ("4", "", "2024-01-20T22:00:00.000Z", "2024-01-20"),
    ("8-K", "5.07", "2024-01-10T21:00:00.000Z", "2024-01-10"),
)
OLDER = _arrays(
    ("8-K/A", "2.02", "2020-01-01T02:30:00.000Z", "2019-12-31"),     # 21:30 ET on 2019-12-31
    ("10-Q", "", "2019-11-01T20:00:00.000Z", "2019-11-01"),
)


class FakeSec:
    def __init__(self, responses):
        self.responses = responses
        self.calls: list[str] = []

    def get_json(self, url, *, params=None, operation="", symbol=""):
        self.calls.append(url)
        found = self.responses[url]
        if isinstance(found, Exception):
            raise found
        return found, OK


def _main_doc(files):
    return {"name": "Apple Inc.", "filings": {"recent": RECENT, "files": files}}


def _responses(files=None, older=OLDER):
    files = files if files is not None else [
        {"name": "CIK0000320193-submissions-001.json", "filingFrom": "2015-01-01", "filingTo": "2019-12-31"},
        {"name": "CIK0000320193-submissions-002.json", "filingFrom": "2005-01-01", "filingTo": "2014-12-31"},
    ]
    return {
        sec.SEC_TICKER_INDEX_URL: INDEX,
        "https://data.sec.gov/submissions/CIK0000320193.json": _main_doc(files),
        "https://data.sec.gov/submissions/CIK0000320193-submissions-001.json": older,
    }


def test_fetch_reads_older_pages_back_to_since_and_keeps_only_8k(tmp_path):
    http = FakeSec(_responses())
    summary = sec.fetch_sec_filing_history(http, ["AAPL", "GONEX"], tmp_path, since=SINCE, now=NOW)
    assert summary.complete and summary.no_cik == ("GONEX",) and summary.saved == 1
    assert not any(url.endswith("-002.json") for url in http.calls)  # ends before `since`: not fetched
    doc = json.loads((tmp_path / "sec-history" / "AAPL.json").read_text())
    assert doc["since"] == "2017-01-01" and doc["older_pages_read"] == 1 and doc["entity_name"] == "Apple Inc."
    assert doc["filings"]["form"] == ["8-K", "8-K", "8-K/A"]


def test_fetch_maps_dotted_tickers_and_skips_saved_files(tmp_path):
    responses = _responses()
    responses["https://data.sec.gov/submissions/CIK0001067983.json"] = _main_doc([])
    http = FakeSec(responses)
    assert sec.fetch_sec_filing_history(http, ["AAPL", "BRK.B"], tmp_path, since=SINCE, now=NOW).saved == 2
    again = sec.fetch_sec_filing_history(FakeSec({}), ["AAPL", "BRK.B"], tmp_path, since=SINCE, now=NOW)
    assert again.already_saved == 2 and again.requested == 0 and again.complete
    # A file saved from a later `since` does not reach far enough back and is fetched again.
    deeper = FakeSec(_responses())
    sec.fetch_sec_filing_history(deeper, ["AAPL"], tmp_path, since=date(2016, 1, 1), now=NOW)
    assert any(url.endswith("CIK0000320193.json") for url in deeper.calls)


def test_a_failed_older_page_saves_nothing_for_that_symbol(tmp_path):
    responses = _responses()
    responses["https://data.sec.gov/submissions/CIK0000320193-submissions-001.json"] = ProviderError("boom")
    summary = sec.fetch_sec_filing_history(FakeSec(responses), ["AAPL"], tmp_path, since=SINCE, now=NOW)
    assert summary.failed == {"AAPL": "ProviderError"} and summary.remaining == 1 and not summary.complete
    assert not (tmp_path / "sec-history" / "AAPL.json").exists()


def _fetched(tmp_path):
    sec.fetch_sec_filing_history(FakeSec(_responses()), ["AAPL"], tmp_path, since=SINCE, now=NOW)


def test_build_uses_item_2_02_acceptance_dates_on_the_new_york_calendar(tmp_path):
    _fetched(tmp_path)
    rows, summary = sec.build_earnings_dates(tmp_path, ["AAPL", "MSFT"], start=SINCE, end=date(2026, 11, 27),
                                             today=NOW.date())
    assert [(r.symbol, r.report_date) for r in rows] == [("AAPL", date(2019, 12, 31)), ("AAPL", date(2024, 2, 1))]
    assert summary["symbols_without_file"] == 1 and summary["symbols_with_dates"] == 1
    clipped, _ = sec.build_earnings_dates(tmp_path, ["AAPL"], start=date(2020, 1, 1), end=date(2026, 11, 27),
                                          today=NOW.date())
    assert [r.report_date for r in clipped] == [date(2024, 2, 1)]


def test_build_fails_closed_on_an_acceptance_outside_edgar_hours(tmp_path):
    older = _arrays(("8-K", "2.02", "2019-06-01T08:00:00.000Z", "2019-06-01"))  # 04:00 ET
    sec.fetch_sec_filing_history(FakeSec(_responses(older=older)), ["AAPL"], tmp_path, since=SINCE, now=NOW)
    with pytest.raises(EarningsExportError, match="AAPL: .*outside EDGAR"):
        sec.build_earnings_dates(tmp_path, ["AAPL"], start=SINCE, end=date(2026, 11, 27), today=NOW.date())


def test_written_csv_round_trips_through_both_loaders(tmp_path):
    _fetched(tmp_path)
    rows, _ = sec.build_earnings_dates(tmp_path, ["AAPL"], start=SINCE, end=date(2026, 11, 27), today=NOW.date())
    out = tmp_path / "dates.csv"
    sec.write_dates_csv(rows, out, validate=load_report_dates_csv)
    assert out.read_text().splitlines()[0] == "symbol,report_date,source,captured_at"
    dates, covered = load_earnings_dates(out)
    assert dates == {"AAPL": (date(2019, 12, 31), date(2024, 2, 1))} and covered == frozenset({"AAPL"})


def test_the_intraday_gap_csv_is_still_accepted(tmp_path):
    path = tmp_path / "earnings.csv"
    path.write_text(
        "symbol,fiscal_period,report_date,timing,release_time,eps_estimate,eps_actual,source,captured_at\n"
        "ADBE,report-2025-12-10,2025-12-10,pm,16:05:55,5.4,5.5,x,2026-11-26T09:21:05+00:00\n"
    )
    assert load_earnings_dates(path) == ({"ADBE": (date(2025, 12, 10),)}, frozenset({"ADBE"}))


@pytest.mark.parametrize("body, message", [
    ("symbol,report_date\nAAPL,2024-02-01\n", "unrecognised earnings CSV header"),
    ("symbol,report_date,source,captured_at\nAAPL,2024-02-01,s,2026-01-01T00:00:00+00:00\n"
     "AAPL,2024-02-01,s,2026-01-01T00:00:00+00:00\n", "duplicate"),
    ("symbol,report_date,source,captured_at\nAAPL,2024-02-01,s,2026-01-01T00:00:00\n", "timezone-aware"),
    ("symbol,report_date,source,captured_at\naapl,2024-02-01,s,2026-01-01T00:00:00+00:00\n", "invalid symbol"),
    ("symbol,report_date,source,captured_at\nAAPL,2024-13-01,s,2026-01-01T00:00:00+00:00\n", "malformed report_date"),
    ("symbol,report_date,source,captured_at\nAAPL,2024-02-01,,2026-01-01T00:00:00+00:00\n", "blank field"),
])
def test_malformed_date_csvs_are_rejected(tmp_path, body, message):
    path = tmp_path / "bad.csv"
    path.write_text(body)
    with pytest.raises(EarningsSurpriseError, match=message):
        load_earnings_dates(path)


def test_cli_fetch_exits_3_while_work_is_left_and_build_writes_the_csv(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "snapshot_symbols", lambda path, benchmark="SPY": ["AAPL"])
    responses = _responses()
    responses["https://data.sec.gov/submissions/CIK0000320193-submissions-001.json"] = ProviderError("boom")
    raw = tmp_path / "raw"
    assert cli.main(["fetch", "--snapshot", "s.json", "--raw-dir", str(raw)], http_client=FakeSec(responses), now=NOW) == 3
    assert cli.main(["fetch", "--snapshot", "s.json", "--raw-dir", str(raw)], http_client=FakeSec(_responses()), now=NOW) == 0
    out = tmp_path / "dates.csv"
    capsys.readouterr()
    assert cli.main(["build", "--snapshot", "s.json", "--raw-dir", str(raw), "--end", "2026-11-27",
                     "--out", str(out)], now=NOW) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["rows"] == 2 and len(result["earnings_csv_sha256"]) == 64 and out.exists()


def test_cli_fetch_refuses_without_a_contact_user_agent(monkeypatch, capsys):
    monkeypatch.setattr(cli, "snapshot_symbols", lambda path, benchmark="SPY": ["AAPL"])
    assert cli.main(["fetch", "--snapshot", "s.json"], sec_user_agent="anonymous") == 2
    assert "MISSING_CREDENTIALS" in capsys.readouterr().out
