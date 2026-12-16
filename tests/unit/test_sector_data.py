"""SIC sector groups (plan V2): the CSV the SEC fetch writes and its loader."""
from __future__ import annotations

import json

import pytest

from trading_research.backtesting.models import BacktestError
from trading_research.backtesting.sector_data import SECTOR_BASIS, load_sector_csv, sic_group
from trading_research.evidence_providers import sec_earnings_dates as sec

HEADER = sec.SIC_CSV_VERSION_LINE + "\nsymbol,cik,sic,sic_description,captured_at\n"


def _write(tmp_path, body: str, header: str = HEADER):
    path = tmp_path / "sic.csv"
    path.write_text(header + body, encoding="utf-8")
    return path


@pytest.mark.parametrize(("sic", "group"), [
    ("3571", "35"), ("7372", "73"), ("800", "08"), ("0100", "01"), ("", None), ("0000", None), (" 6022 ", "60"),
])
def test_sic_group_is_the_two_digit_major_group(sic, group):
    assert sic_group(sic) == group


def test_loader_omits_symbols_without_a_sic(tmp_path):
    path = _write(tmp_path, "BBB,1,3571,Computers,t\nAAA,2,800,Forestry,t\nCCC,3,,,t\n")
    assert load_sector_csv(path) == {"AAA": "08", "BBB": "35"}
    assert SECTOR_BASIS == "current classification applied historically"


@pytest.mark.parametrize(("body", "header"), [
    ("AAA,1,35X1,,t\n", HEADER),
    ("AAA,1,12345,,t\n", HEADER),
    (",1,3571,,t\n", HEADER),
    ("AAA,1,3571,,t\nAAA,1,7372,,t\n", HEADER),
    ("AAA,1,3571,,t\n", "symbol,cik,sic,sic_description,captured_at\n"),  # no version line
    ("AAA,3571\n", sec.SIC_CSV_VERSION_LINE + "\nsymbol,sic\n"),
])
def test_loader_fails_closed_on_a_malformed_file(tmp_path, body, header):
    with pytest.raises(BacktestError):
        load_sector_csv(_write(tmp_path, body, header))


def test_loader_reports_a_missing_file(tmp_path):
    with pytest.raises(BacktestError, match="cannot read"):
        load_sector_csv(tmp_path / "missing.csv")


def test_writer_round_trips_and_skips_unknown_sic(tmp_path):
    raw = tmp_path / "raw"
    (raw / sec.RAW_KIND).mkdir(parents=True)
    for symbol, sic in (("BBB", "3571"), ("AAA", "7372"), ("CCC", "")):
        (raw / sec.RAW_KIND / f"{symbol}.json").write_text(json.dumps({
            "schema": sec.RAW_SCHEMA, "symbol": symbol, "cik": "0000000001", "sic": sic,
            "sic_description": "Services, Misc", "fetched_at": "2026-11-30T12:00:00+00:00",
        }))
    out = tmp_path / "out" / "sic.csv"
    assert sec.write_sic_csv(raw, ["CCC", "BBB", "AAA", "NOFILE"], out, validate=load_sector_csv) == 2
    lines = out.read_text().splitlines()
    assert lines[:2] == [sec.SIC_CSV_VERSION_LINE, "symbol,cik,sic,sic_description,captured_at"]
    assert lines[2] == 'AAA,0000000001,7372,"Services, Misc",2026-11-30T12:00:00+00:00'
    assert load_sector_csv(out) == {"AAA": "73", "BBB": "35"}
