"""Unit tests for typed NSE_INDEX instrument parsing, resolution, and nullable index bars."""

from __future__ import annotations

import json
from datetime import date

import pytest

from fuzzy_journey.data.instruments import (
    InstrumentResolutionError,
    WatchlistError,
    parse_index_master,
    parse_instrument_master,
    resolve_index_instrument,
    resolve_index_instrument_by_key,
    resolve_instrument,
)
from fuzzy_journey.data.models import (
    INDEX_VOLUME_OBSERVED_POSITIVE,
    INDEX_VOLUME_OMITTED,
    INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER,
)
from fuzzy_journey.data.providers.base import ProviderContractError
from fuzzy_journey.data.providers.upstox import (
    parse_index_historical_response,
    validate_index_historical_request,
)
from fuzzy_journey.data.storage.nifty50_store import (
    INSTRUMENT_KIND_INDEX,
    CanonicalCandleV2,
)

SAMPLE_BOD = [
    {
        "segment": "NSE_INDEX",
        "name": "Nifty 50",
        "exchange": "NSE",
        "instrument_type": "INDEX",
        "instrument_key": "NSE_INDEX|Nifty 50",
        "exchange_token": "26000",
        "trading_symbol": "NIFTY",
        "cas_eligible": True,  # Provider quirk — must NOT enter IndexInstrumentRecord!
    },
    {
        "segment": "NSE_EQ",
        "name": "RELIANCE INDUSTRIES LTD",
        "exchange": "NSE",
        "instrument_type": "EQ",
        "instrument_key": "NSE_EQ|INE002A01018",
        "isin": "INE002A01018",
        "trading_symbol": "RELIANCE",
        "tick_size": 5.0,
        "lot_size": 1,
        "exchange_token": "2885",
        "cas_eligible": True,
    },
]


def test_equity_and_index_parsers_and_resolvers_are_mutually_exclusive() -> None:
    raw = json.dumps(SAMPLE_BOD).encode("utf-8")
    equities, total_eq = parse_instrument_master(
        raw, source_url="https://assets.upstox.com/test", downloaded_at="2027-01-02T00:00:00+00:00"
    )
    indices, total_idx = parse_index_master(
        raw, source_url="https://assets.upstox.com/test", downloaded_at="2027-01-02T00:00:00+00:00"
    )
    assert total_eq == total_idx == 2
    assert len(equities) == 1 and equities[0].trading_symbol == "RELIANCE"
    assert len(indices) == 1 and indices[0].instrument_key == "NSE_INDEX|Nifty 50"

    # IndexRecord carries zero equity-only fields.
    assert not hasattr(indices[0], "isin")
    assert not hasattr(indices[0], "tick_size")
    assert not hasattr(indices[0], "lot_size")
    assert not hasattr(indices[0], "cas_eligible")

    # Equity resolver rejects index; index resolver rejects equity.
    with pytest.raises(InstrumentResolutionError):
        resolve_instrument("NIFTY", equities)
    with pytest.raises(InstrumentResolutionError):
        resolve_index_instrument("RELIANCE", indices)
    with pytest.raises(InstrumentResolutionError):
        resolve_index_instrument_by_key("NSE_EQ|INE002A01018", indices)
    with pytest.raises(InstrumentResolutionError):
        resolve_index_instrument("Missing Index", indices)

    resolved = resolve_index_instrument("Nifty 50", indices)
    assert resolved.instrument_key == "NSE_INDEX|Nifty 50"
    assert resolved.trading_symbol == "NIFTY"

    # Duplicate index key fails closed.
    dup_raw = json.dumps([SAMPLE_BOD[0], SAMPLE_BOD[0]]).encode("utf-8")
    with pytest.raises(WatchlistError, match="Duplicate"):
        parse_index_master(
            dup_raw,
            source_url="https://assets.upstox.com/test",
            downloaded_at="2027-01-02T00:00:00+00:00",
        )


def test_index_historical_request_boundaries_and_nullable_volume_oi() -> None:
    # 1-month cap and 1-day request both enforced.
    assert validate_index_historical_request(
        instrument_key="NSE_INDEX|Nifty 50",
        interval="5m",
        from_date=date(2027, 1, 1),
        to_date=date(2027, 1, 1),
    ) == ("minutes", "5")
    with pytest.raises(ProviderContractError, match="one-month"):
        validate_index_historical_request(
            instrument_key="NSE_INDEX|Nifty 50",
            interval="5m",
            from_date=date(2026, 1, 1),
            to_date=date(2026, 2, 1),
        )
    with pytest.raises(ProviderContractError, match="NSE_INDEX"):
        validate_index_historical_request(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2027, 1, 1),
            to_date=date(2027, 1, 1),
        )

    # Provider zero placeholders become None (never fabricated zero share volume!).
    body = json.dumps(
        {
            "status": "success",
            "data": {
                "candles": [
                    ["2027-01-01T09:15:00+05:30", 25206.3, 25218.15, 25138.8, 25197.35, 0, 0],
                    ["2027-01-01T09:20:00+05:30", 25197.0, 25210.0, 25190.0, 25205.0, None, None],
                    ["2027-01-01T09:25:00+05:30", 25205.0, 25215.0, 25200.0, 25210.0, 1234, 5],
                ]
            },
        }
    ).encode("utf-8")
    bars, _ = parse_index_historical_response(body)
    assert bars[0].volume is None
    assert bars[0].volume_availability == INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER
    assert bars[0].open_interest is None
    assert bars[0].oi_availability == INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER
    assert bars[1].volume is None and bars[1].volume_availability == INDEX_VOLUME_OMITTED
    assert bars[2].volume == 1234 and bars[2].volume_availability == INDEX_VOLUME_OBSERVED_POSITIVE

    # EQUITY rejects None volume; INDEX accepts None volume.
    with pytest.raises(ValueError, match="EQUITY candle volume"):
        CanonicalCandleV2(
            instrument_kind="EQUITY",
            exchange="NSE",
            segment="NSE_EQ",
            instrument_key="NSE_EQ|INE002A01018",
            trading_symbol="RELIANCE",
            interval="5m",
            bar_start_utc="2027-01-01T03:45:00+00:00",
            bar_end_utc="2027-01-01T03:50:00+00:00",
            exchange_local_date="2027-01-01",
            exchange_local_time="09:15:00",
            original_source_timestamp="2027-01-01T09:15:00+05:30",
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=None,
            open_interest=None,
            volume_availability=INDEX_VOLUME_OMITTED,
            oi_availability=INDEX_VOLUME_OMITTED,
            session_class="continuous",
            session_classification_version="2.0",
            session_schedule_id="test",
            provider="upstox",
            source_raw_sha256="a" * 64,
            source_record_index=0,
            ingested_at_utc="2027-01-02T00:00:00+00:00",
            corporate_action_adjustment_status="unconfirmed",
            normalization_version="2.0",
        )
    idx_candle = CanonicalCandleV2(
        instrument_kind=INSTRUMENT_KIND_INDEX,
        exchange="NSE",
        segment="NSE_INDEX",
        instrument_key="NSE_INDEX|Nifty 50",
        trading_symbol="NIFTY",
        interval="5m",
        bar_start_utc="2027-01-01T03:45:00+00:00",
        bar_end_utc="2027-01-01T03:50:00+00:00",
        exchange_local_date="2027-01-01",
        exchange_local_time="09:15:00",
        original_source_timestamp="2027-01-01T09:15:00+05:30",
        open=25206.3,
        high=25218.15,
        low=25138.8,
        close=25197.35,
        volume=None,
        open_interest=None,
        volume_availability=INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER,
        oi_availability=INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER,
        session_class="continuous",
        session_classification_version="1.0",
        session_schedule_id="nse_index_nifty50_cas_revised_v1",
        provider="upstox",
        source_raw_sha256="b" * 64,
        source_record_index=0,
        ingested_at_utc="2027-01-02T00:00:00+00:00",
        corporate_action_adjustment_status="not_applicable",
        normalization_version="2.0",
    )
    assert idx_candle.volume is None
