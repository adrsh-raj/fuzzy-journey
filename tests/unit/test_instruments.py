"""Unit tests for Upstox BOD instrument master parsing and symbol/key resolution."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from fuzzy_journey.data.instruments import (
    InstrumentResolutionError,
    WatchlistError,
    load_watchlist,
    parse_instrument_master,
    resolve_instrument,
    resolve_instrument_by_key,
    resolve_watchlist,
)
from fuzzy_journey.data.models import InstrumentRecord

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLE_RECORDS = [
    {
        "segment": "NSE_EQ",
        "name": "RELIANCE INDUSTRIES LTD",
        "exchange": "NSE",
        "isin": "INE002A01018",
        "instrument_type": "EQ",
        "instrument_key": "NSE_EQ|INE002A01018",
        "lot_size": 1,
        "exchange_token": "2885",
        "tick_size": 5.0,
        "trading_symbol": "RELIANCE",
    },
    {
        "segment": "NSE_FO",
        "name": "RELIANCE FUT",
        "exchange": "NSE",
        "isin": "INE002A01018",
        "instrument_type": "FUT",
        "instrument_key": "NSE_FO|12345",
        "lot_size": 250,
        "exchange_token": "12345",
        "tick_size": 5.0,
        "trading_symbol": "RELIANCE",
    },
    {
        "segment": "BSE_EQ",
        "name": "RELIANCE INDUSTRIES LTD",
        "exchange": "BSE",
        "isin": "INE002A01018",
        "instrument_type": "EQ",
        "instrument_key": "BSE_EQ|INE002A01018",
        "lot_size": 1,
        "exchange_token": "500325",
        "tick_size": 5.0,
        "trading_symbol": "RELIANCE",
    },
    {
        "segment": "NSE_EQ",
        "name": "SOME DEBT SECURITY",
        "exchange": "NSE",
        "isin": "INE000X00001",
        "instrument_type": "N1",
        "instrument_key": "NSE_EQ|INE000X00001",
        "lot_size": 1,
        "exchange_token": "99999",
        "tick_size": 1.0,
        "trading_symbol": "DEBT1",
    },
    {
        "segment": "NSE_EQ",
        "name": "INFOSYS LIMITED",
        "exchange": "NSE",
        "isin": "INE009A01021",
        "instrument_type": "EQ",
        "instrument_key": "NSE_EQ|INE009A01021",
        "lot_size": 1,
        "exchange_token": "1594",
        "tick_size": 5.0,
        "trading_symbol": "INFY",
    },
]


@pytest.mark.unit
def test_parse_gzipped_instrument_master_filters_nse_eq_only() -> None:
    raw = gzip.compress(json.dumps(SAMPLE_RECORDS).encode("utf-8"))
    records, total_raw = parse_instrument_master(
        raw,
        source_url="https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
        downloaded_at="2026-12-31T14:00:00+00:00",
    )

    assert total_raw == 5
    assert len(records) == 2
    assert {r.instrument_key for r in records} == {
        "NSE_EQ|INE002A01018",
        "NSE_EQ|INE009A01021",
    }
    reliance = resolve_instrument("reliance", records)
    assert reliance.instrument_key == "NSE_EQ|INE002A01018"
    assert reliance.isin == "INE002A01018"
    assert reliance.tick_size == 5.0
    assert reliance.lot_size == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "NSE_FO|12345",
        "NSE_INDEX|Nifty 50",
        "BSE_EQ|INE002A01018",
        "NSE_EQ|BAD",
        "NSE_EQ|INE000X00001",  # Debt instrument sharing NSE_EQ| prefix, not EQ.
        "NSE_EQ|INE999A99999",  # Valid format but absent from master.
    ],
)
def test_resolve_instrument_by_key_rejects_non_eq_unknown_and_malformed_keys(
    bad_key: str,
) -> None:
    raw = json.dumps(SAMPLE_RECORDS).encode("utf-8")
    records, _ = parse_instrument_master(
        raw,
        source_url="https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
        downloaded_at="2026-12-31T14:00:00+00:00",
        is_gzipped=False,
    )
    with pytest.raises(InstrumentResolutionError):
        resolve_instrument_by_key(bad_key, records)

    resolved = resolve_instrument_by_key("NSE_EQ|INE002A01018", records)
    assert resolved.trading_symbol == "RELIANCE"


@pytest.mark.unit
def test_parse_instrument_master_rejects_duplicate_instrument_key() -> None:
    duplicate = [SAMPLE_RECORDS[0], dict(SAMPLE_RECORDS[0])]
    with pytest.raises(WatchlistError, match="Duplicate instrument_key"):
        parse_instrument_master(
            json.dumps(duplicate).encode("utf-8"),
            source_url="https://example.test/NSE.json.gz",
            downloaded_at="2026-12-31T14:00:00+00:00",
            is_gzipped=False,
        )


@pytest.mark.unit
def test_resolve_instrument_rejects_missing_and_ambiguous_symbols() -> None:
    rec1 = InstrumentRecord(
        trading_symbol="DUPSYM",
        name="Dup One",
        isin="INE111A01011",
        instrument_key="NSE_EQ|INE111A01011",
        exchange="NSE",
        segment="NSE_EQ",
        instrument_type="EQ",
        tick_size=5.0,
        lot_size=1,
        exchange_token="1",
        source="https://example.test",
        downloaded_at="2026-12-31T00:00:00+00:00",
    )
    rec2 = InstrumentRecord(
        trading_symbol="DUPSYM",
        name="Dup Two",
        isin="INE222A01022",
        instrument_key="NSE_EQ|INE222A01022",
        exchange="NSE",
        segment="NSE_EQ",
        instrument_type="EQ",
        tick_size=5.0,
        lot_size=1,
        exchange_token="2",
        source="https://example.test",
        downloaded_at="2026-12-31T00:00:00+00:00",
    )

    with pytest.raises(InstrumentResolutionError, match="No NSE_EQ/EQ match"):
        resolve_instrument("UNKNOWN", [rec1])
    with pytest.raises(InstrumentResolutionError, match="Ambiguous"):
        resolve_instrument("DUPSYM", [rec1, rec2])

    resolved, unresolved = resolve_watchlist(["DUPSYM", "MISSING"], [rec1, rec2])
    assert resolved == {}
    assert set(unresolved) == {"DUPSYM", "MISSING"}


@pytest.mark.unit
def test_load_repo_watchlist_yaml() -> None:
    symbols = load_watchlist(REPO_ROOT / "configs" / "instruments.yaml")
    assert symbols == (
        "RELIANCE",
        "HDFCBANK",
        "ICICIBANK",
        "INFY",
        "TCS",
        "SBIN",
        "BHARTIARTL",
        "LT",
        "AXISBANK",
        "KOTAKBANK",
    )


@pytest.mark.unit
def test_load_watchlist_rejects_wrong_segment_and_duplicates(tmp_path: Path) -> None:
    bad_seg = tmp_path / "bad_seg.yaml"
    bad_seg.write_text(
        "exchange: NSE\nsegment: NSE_FO\ninstrument_type: EQ\nsymbols:\n  - RELIANCE\n",
        encoding="utf-8",
    )
    with pytest.raises(WatchlistError, match="NSE_EQ"):
        load_watchlist(bad_seg)

    dup = tmp_path / "dup.yaml"
    dup.write_text(
        "exchange: NSE\nsegment: NSE_EQ\ninstrument_type: EQ\nsymbols:\n  - INFY\n  - infy\n",
        encoding="utf-8",
    )
    with pytest.raises(WatchlistError, match="Duplicate symbol"):
        load_watchlist(dup)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_field", "expected_value", "expected_status"),
    [
        ({"cas_eligible": True}, True, "eligible"),
        ({"cas_eligible": False}, False, "not_eligible"),
        ({}, None, "missing"),
        ({"cas_eligible": None}, None, "missing"),
        ({"cas_eligible": "true"}, None, "malformed"),
        ({"cas_eligible": 1}, None, "malformed"),
        ({"cas_eligible": 0}, None, "malformed"),
        ({"cas_eligible": ["yes"]}, None, "malformed"),
    ],
)
def test_parse_instrument_master_cas_eligible_tri_state(
    raw_field: dict[str, object],
    expected_value: bool | None,
    expected_status: str,
) -> None:
    entry: dict[str, object] = {
        "segment": "NSE_EQ",
        "name": "TEST EQUITY LTD",
        "exchange": "NSE",
        "isin": "INE123A01012",
        "instrument_type": "EQ",
        "instrument_key": "NSE_EQ|INE123A01012",
        "lot_size": 1,
        "exchange_token": "42",
        "tick_size": 5.0,
        "trading_symbol": "TESTEQ",
        **raw_field,
    }
    records, total = parse_instrument_master(
        json.dumps([entry]).encode("utf-8"),
        source_url="https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
        downloaded_at="2026-12-31T14:00:00+00:00",
        is_gzipped=False,
    )
    assert total == 1
    assert len(records) == 1
    record = records[0]
    assert record.cas_eligible is expected_value
    assert record.cas_eligible_status == expected_status
    serialized = record.to_dict()
    assert serialized["cas_eligible"] is expected_value
    assert serialized["cas_eligible_status"] == expected_status
