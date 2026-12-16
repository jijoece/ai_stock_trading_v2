"""Delisted-name CIK matching (plan V3) and its use by the SEC 8-K fetch. Fixture text and fakes only."""
from __future__ import annotations

import csv
import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from trading_research.backtesting import volatile_swing_earnings as cli
from trading_research.backtesting.sector_data import load_sector_csv
from trading_research.evidence_providers import sec_cik_lookup as lookup
from trading_research.evidence_providers import sec_earnings_dates as sec
from trading_research.strategies.earnings_dates import load_report_dates_csv

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
SINCE = date(2017, 1, 1)
OK = SimpleNamespace(rate_limited=False)

LOOKUP_TEXT = "\n".join((
    "TWITTER, INC.:0001418091:",
    "TWITTER INC:0001418091:",        # same CIK twice: still unique
    "ACME HOLDINGS CORP:0000000111:",
    "ACME CORPORATION:0000000222:",   # normalizes to the same name under another CIK
    "A: COLON CO:0000000333:",
    "not a lookup line",
    "BAD CIK INC:abc:",
))
INDEX = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}
ASSETS = (
    ("AAPL", "Apple Inc. Common Stock", "active"),
    ("LIVE", "Live Corp Common Stock", "active"),          # active, unknown to the ticker index
    ("TWTR", "Twitter, Inc. Common Stock", "inactive"),
    ("ACME", "Acme Group, Inc. Common Stock", "inactive"),
    ("GONE", "Gone Forever Inc.", "inactive"),
)


def _submissions(name: str, sic: str = "", description: str = ""):
    return {
        "name": name, "sic": sic, "sicDescription": description,
        "filings": {"recent": {
            "form": ["8-K"], "items": ["2.02"], "acceptanceDateTime": ["2021-02-09T21:30:00.000Z"],
            "filingDate": ["2021-02-09"],
        }, "files": []},
    }


class FakeSec:
    def __init__(self):
        self.calls: list[str] = []
        self.responses = {
            sec.SEC_TICKER_INDEX_URL: INDEX,
            "https://data.sec.gov/submissions/CIK0000320193.json": _submissions("Apple Inc.", "3571", "Computers"),
            "https://data.sec.gov/submissions/CIK0001418091.json": _submissions("TWITTER, INC.", "7370", "Services"),
        }

    def get_json(self, url, *, params=None, operation="", symbol=""):
        self.calls.append(url)
        return self.responses[url], OK


def _assets_csv(tmp_path):
    path = tmp_path / "assets.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["symbol", "name", "exchange", "status", "class", "captured_at"])
        for symbol, name, status in ASSETS:
            writer.writerow([symbol, name, "NASDAQ", status, "us_equity", "2026-11-29T00:00:00Z"])
    return path


@pytest.mark.parametrize(("raw", "expected"), [
    ("Twitter, Inc. Common Stock", "TWITTER"),
    ("  u.s.   Steel Corp. ", "US STEEL"),
    ("Macy's, Inc.", "MACYS"),
    ("AT&T Inc.", "AT T"),
    ("Widget Holdings Group, Ltd. Class A Common Stock", "WIDGET"),
    ("Widget Corporation PLC Class C", "WIDGET"),
    ("Costco Wholesale", "COSTCO WHOLESALE"),   # a suffix is a whole trailing word, not a substring
    ("Group Co", "GROUP"),                       # never reduced to nothing
    ("", ""),
])
def test_name_normalization(raw, expected):
    assert lookup.normalize_name(raw) == expected


def test_parse_and_match_unique_ambiguous_and_none():
    index = lookup.parse_cik_lookup(LOOKUP_TEXT)
    assert index["TWITTER"] == frozenset({"0001418091"})
    assert index["A COLON"] == frozenset({"0000000333"})
    assert "BAD CIK" not in index
    matches = lookup.map_names(
        {"TWTR": "Twitter, Inc.", "ACME": "Acme, Inc.", "GONE": "Gone Forever Inc.", "NONAME": ""}, index,
    )
    assert matches["TWTR"] == lookup.CikMatch("0001418091", "exact_unique")
    assert matches["ACME"] == lookup.CikMatch(None, "ambiguous")
    assert matches["GONE"] == matches["NONAME"] == lookup.CikMatch(None, "none")
    assert list(matches) == sorted(matches)


def test_load_cik_lookup_refuses_a_missing_or_empty_file(tmp_path):
    with pytest.raises(lookup.CikLookupError):
        lookup.load_cik_lookup(tmp_path / "missing.txt")
    (tmp_path / "empty.txt").write_text("nothing here\n")
    with pytest.raises(lookup.CikLookupError):
        lookup.load_cik_lookup(tmp_path / "empty.txt")


def test_fetch_maps_only_unique_delisted_names_and_reports_counts(tmp_path, capsys):
    (tmp_path / "cik.txt").write_text(LOOKUP_TEXT, encoding="latin-1")
    raw, sic_out = tmp_path / "raw", tmp_path / "sic.csv"
    argv = [
        "fetch", "--assets-csv", str(_assets_csv(tmp_path)), "--raw-dir", str(raw),
        "--delisted-cik-lookup", str(tmp_path / "cik.txt"), "--sic-out", str(sic_out),
    ]
    http = FakeSec()
    assert cli.main(argv, http_client=http, now=NOW) == 0
    out = json.loads(capsys.readouterr().out)
    expected = {
        "by_match_kind": {"exact_unique": 1, "ambiguous": 1, "none": 1},
        "by_listing": {
            "active": {"ticker_index": 1, "not_looked_up": 1},
            "delisted": {"ticker_index": 0, "exact_unique": 1, "ambiguous": 1, "none": 1},
        },
    }
    assert out["cik_match"] == expected and out["no_cik"] == ["ACME", "GONE", "LIVE"] and out["saved"] == 2
    doc = json.loads((raw / "sec-history" / "TWTR.json").read_text())
    assert doc["cik"] == "0001418091" and doc["cik_source"] == "cik-lookup-data"
    assert "cik_source" not in json.loads((raw / "sec-history" / "AAPL.json").read_text())
    assert load_sector_csv(sic_out) == {"AAPL": "35", "TWTR": "73"} and out["sic_rows"] == 2

    # A rerun requests no saved symbol again and reports the same counts.
    again = FakeSec()
    assert cli.main(argv, http_client=again, now=NOW) == 0
    assert json.loads(capsys.readouterr().out)["cik_match"] == expected
    assert again.calls == [sec.SEC_TICKER_INDEX_URL]

    # The mapped symbol reaches the dates CSV with the unchanged schema.
    rows, _ = sec.build_earnings_dates(raw, ["AAPL", "TWTR", "GONE"], start=SINCE, end=NOW.date(), today=NOW.date())
    dates = tmp_path / "dates.csv"
    sec.write_dates_csv(rows, dates, validate=load_report_dates_csv)
    assert dates.read_text().splitlines()[0] == "symbol,report_date,source,captured_at"
    assert {r.symbol for r in rows} == {"AAPL", "TWTR"}


def test_without_the_flag_delisted_symbols_stay_unmapped_and_no_report_is_printed(tmp_path, capsys):
    argv = ["fetch", "--assets-csv", str(_assets_csv(tmp_path)), "--raw-dir", str(tmp_path / "raw")]
    assert cli.main(argv, http_client=FakeSec(), now=NOW) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["no_cik"] == ["ACME", "GONE", "LIVE", "TWTR"] and "cik_match" not in out and "sic_out" not in out


def test_sic_out_refetches_files_saved_without_a_sic(tmp_path):
    sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW)
    path = tmp_path / "sec-history" / "AAPL.json"
    doc = json.loads(path.read_text())
    del doc["sic"]
    path.write_text(json.dumps(doc))
    assert sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW).already_saved == 1
    again = sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW, require_sic=True)
    assert again.saved == 1 and json.loads(path.read_text())["sic"] == "3571"


@pytest.mark.parametrize("stale_sic", ["", "n/a", None, 3571])
def test_sic_out_refetches_files_saved_with_an_empty_or_invalid_sic(tmp_path, stale_sic):
    sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW)
    path = tmp_path / "sec-history" / "AAPL.json"
    doc = json.loads(path.read_text())
    doc["sic"] = stale_sic
    path.write_text(json.dumps(doc))
    assert sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW).already_saved == 1
    again = sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW, require_sic=True)
    assert again.saved == 1 and again.already_saved == 0
    assert json.loads(path.read_text())["sic"] == "3571"
    # A usable SIC code is complete: no further refresh.
    third = sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW, require_sic=True)
    assert third.saved == 0 and third.already_saved == 1


def test_sic_out_takes_secs_own_missing_sic_as_final_and_reports_it(tmp_path):
    http = FakeSec()
    http.responses["https://data.sec.gov/submissions/CIK0000320193.json"] = _submissions("Apple Inc.")
    first = sec.fetch_sec_filing_history(http, ["AAPL"], tmp_path, since=SINCE, now=NOW, require_sic=True)
    doc = json.loads((tmp_path / "sec-history" / "AAPL.json").read_text())
    assert first.saved == 1 and doc["sic"] == "" and doc[sec.SIC_ABSENT_AT_SEC] is True
    assert first.complete and first.no_sic == ("AAPL",)
    assert first.as_dict()["no_sic"] == ["AAPL"] and first.as_dict()["no_sic_count"] == 1
    # Fetching again cannot add a code SEC does not have: the file stays done and the run is complete.
    calls = len(http.calls)
    again = sec.fetch_sec_filing_history(http, ["AAPL"], tmp_path, since=SINCE, now=NOW, require_sic=True)
    assert again.saved == 0 and again.already_saved == 1 and again.complete and again.no_sic == ("AAPL",)
    assert len(http.calls) == calls


def test_a_file_saved_with_a_sic_carries_no_absent_flag_and_no_sic_is_only_reported_under_require_sic(tmp_path):
    plain = sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW)
    assert sec.SIC_ABSENT_AT_SEC not in json.loads((tmp_path / "sec-history" / "AAPL.json").read_text())
    assert plain.no_sic is None and "no_sic" not in plain.as_dict()
    sic = sec.fetch_sec_filing_history(FakeSec(), ["AAPL"], tmp_path, since=SINCE, now=NOW, require_sic=True)
    assert sic.no_sic == () and sic.as_dict()["no_sic_count"] == 0


def test_cik_lookup_flag_needs_the_asset_csv(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "snapshot_symbols", lambda path: ["AAPL"])
    argv = ["fetch", "--snapshot", "s.json", "--delisted-cik-lookup", str(tmp_path / "cik.txt")]
    http = FakeSec()
    assert cli.main(argv, http_client=http, now=NOW) == 2 and not http.calls
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INVALID_ARGUMENT"
