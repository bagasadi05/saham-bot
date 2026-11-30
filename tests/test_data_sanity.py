"""Offline unit & regression tests for data sanity gating, SRTG exclusion, and EODHD/Yahoo cross-source checks."""
from __future__ import annotations

import datetime as dt
import email.message
import logging
import urllib.error

import numpy as np
import pandas as pd
import pytest
import yfinance as yf

from core import cek, data, data_quality, eodhd, fundamental
from tests.conftest import make_prices


def _base_clean_fund(**overrides) -> dict:
    """Normal, healthy Indonesian stock fundamentals for baseline tests."""
    base = {
        "symbol": "TLKM",
        "name": "PT Telkom Indonesia Tbk",
        "sector": "Communication Services",
        "currency": "IDR",
        "price_currency": "IDR",
        "close": 3100.0,
        "price": 3100.0,
        "per": 11.5,
        "pbv": 1.8,
        "roe": 16.0,
        "roe_unit": "pct",
        "margin": 0.17,
        "div_yield": 0.045,
        "debt_eq": 45.0,
        "current_ratio": 1.9,
        "ocf": 10e12,
        "fcf": 6e12,
        "ebitda": 15e12,
        "ev_ebitda": 7.5,
        "net_income": 8e12,
        "market_cap": 300e12,
    }
    base.update(overrides)
    return base


def _sample_cek_res(close: float = 3100.0, quality: dict | None = None) -> dict:
    res: dict = {
        "ticker": "SRTG",
        "snap": {"close": close, "volume": 5_000_000, "ret1d": 0.5, "ret20d": 2.0},
        "score": {"pct": 30},
        "weekly": {"direction": "naik", "pct_vs_ma": 3.5},
    }
    if quality is not None:
        res["quality"] = quality
    return res


def _sample_eodhd_ohlcv_rows(n: int = 5) -> list[dict]:
    today = dt.date.today()
    return [
        {
            "date": (today - dt.timedelta(days=n - i)).isoformat(),
            "open": 3050.0 + i * 10,
            "high": 3120.0 + i * 10,
            "low": 3020.0 + i * 10,
            "close": 3100.0 + i * 10,
            "adjusted_close": 3100.0 + i * 10,
            "volume": 2_500_000,
        }
        for i in range(n)
    ]


# ------------------------------------ (a) Absurd patterns -> DATA_ERROR ---


@pytest.mark.parametrize(
    "case_name,overrides,expected_field",
    [
        ("per_negative", {"per": -12.5}, "per"),
        ("per_over_1000", {"per": 1500.0}, "per"),
        ("pbv_negative", {"pbv": -1.2}, "pbv"),
        ("pbv_over_50", {"pbv": 75.0}, "pbv"),
        ("cr_over_100", {"current_ratio": 150.0}, "current_ratio"),
        ("fcf_over_2x_ocf", {"ocf": 2.0e12, "fcf": 5.0e12}, "fcf"),
        ("fcf_pos_when_ocf_neg", {"ocf": -1.0e12, "fcf": 2.0e12}, "fcf"),
        ("ev_ebitda_neg_with_pos_ebitda", {"ev_ebitda": -4.5, "ebitda": 15e12}, "ev_ebitda"),
        ("price_zero", {"price": 0.0}, "price"),
        ("price_negative", {"price": -50.0}, "price"),
        ("close_zero", {"close": 0.0}, "close"),
        ("close_negative", {"close": -100.0}, "close"),
    ],
)
def test_absurd_fundamental_patterns_trigger_data_error_and_exclude_scoring(
    case_name: str, overrides: dict, expected_field: str
):
    payload = _base_clean_fund(**overrides)

    checked = fundamental.sanity_check_fundamentals(payload)
    assert checked["status"] == "DATA_ERROR", case_name
    assert checked["data_error"] is True, case_name
    assert checked["excluded"] is True, case_name
    assert expected_field in checked["quarantined_fields"], case_name
    assert checked[expected_field] is None, case_name
    assert checked["data_error_flags"], case_name

    scored = fundamental.score_fundamentals(payload)
    assert scored["score"] is None, case_name
    assert scored["pct"] is None, case_name
    assert scored["excluded"] is True, case_name
    assert scored["data_error"] is True, case_name
    assert scored["status"] == "DATA_ERROR", case_name
    assert scored["label"] == "DATA_ERROR", case_name
    assert scored["data_error_flags"], case_name


def test_ohlcv_consecutive_zero_volume_triggers_data_error():
    today = dt.date(2026, 6, 15)
    idx = pd.bdate_range(end=today, periods=40)
    df = pd.DataFrame(
        {
            "open": np.full(40, 1000.0),
            "high": np.full(40, 1020.0),
            "low": np.full(40, 990.0),
            "close": np.full(40, 1000.0),
            "volume": np.full(40, 1_000_000.0),
        },
        index=idx,
    )
    # 3 consecutive days of zero volume -> DATA_ERROR
    df.iloc[20:23, df.columns.get_loc("volume")] = 0.0

    q = data_quality.check(df, today=today)
    assert q["ok"] is False
    assert q["status"] == "DATA_ERROR"
    assert q["data_error"] is True
    assert q["flags"]["consecutive_zero_volume"] == 3
    assert any("DATA_ERROR" in n for n in q["notes"])
    assert "DATA_ERROR" in data_quality.summary_line(q)

    # cek.build surfaces OHLCV DATA_ERROR
    res = _sample_cek_res(close=1000.0, quality=q)
    out = cek.build(
        res=res,
        fund=None,
        fund_raw=_base_clean_fund(close=1000.0, price=1000.0),
        nsent=None,
        bandar_row=None,
        agenda=None,
        agenda_days=None,
        peers=None,
        value_avg20=10e9,
    )
    assert out["status"] == "DATA_ERROR"
    assert out["data_error"] is True
    assert any("DATA_ERROR" in w for w in out["warnings"])


def test_ohlcv_two_consecutive_zero_volume_bars_not_data_error():
    today = dt.date(2026, 6, 15)
    idx = pd.bdate_range(end=today, periods=40)
    df = pd.DataFrame(
        {
            "open": np.full(40, 1000.0),
            "high": np.full(40, 1020.0),
            "low": np.full(40, 990.0),
            "close": np.full(40, 1000.0),
            "volume": np.full(40, 1_000_000.0),
        },
        index=idx,
    )
    df.iloc[10:12, df.columns.get_loc("volume")] = 0.0

    q = data_quality.check(df, today=today)
    assert q["status"] == "OK"
    assert q["data_error"] is False
    assert "consecutive_zero_volume" not in q["flags"]
    assert q["flags"]["volume_nol"] == 2


def test_ohlcv_non_positive_price_triggers_data_error():
    today = dt.date(2026, 6, 15)
    idx = pd.bdate_range(end=today, periods=40)
    df = pd.DataFrame(
        {
            "open": np.full(40, 1000.0),
            "high": np.full(40, 1020.0),
            "low": np.full(40, 990.0),
            "close": np.full(40, 1000.0),
            "volume": np.full(40, 1_000_000.0),
        },
        index=idx,
    )
    df.iloc[-1, df.columns.get_loc("close")] = 0.0

    q = data_quality.check(df, today=today)
    assert q["status"] == "DATA_ERROR"
    assert q["data_error"] is True
    assert q["flags"]["non_positive_price"] == 1


# ------------------------------------ (b) SRTG Regression Test ---


def test_srtg_regression_excluded_in_score_fundamentals_and_cek_build():
    srtg_raw = {
        "symbol": "SRTG",
        "name": "PT Saratoga Investama Sedaya Tbk",
        "sector": "Industrials",
        "currency": "IDR",
        "close": 2000.0,
        "price": 2000.0,
        "per": 1.77,
        "pbv": 0.75,
        "roe": 18.0,
        "roe_unit": "pct",
        "current_ratio": 5107.0,
        "ev_ebitda": -5.0,
        "ebitda": 5e12,
        "fcf": 8.88e12,
        "ocf": 2.86e12,
        "market_cap": 27e12,
    }

    # 1. score_fundamentals() must exclude SRTG (NOT 100/100 and NOT 0)
    scored = fundamental.score_fundamentals(srtg_raw)
    assert scored["status"] == "DATA_ERROR"
    assert scored["data_error"] is True
    assert scored["excluded"] is True
    assert scored["score"] is None
    assert scored["pct"] is None
    assert scored["score"] != 100
    assert scored["score"] != 0
    assert {"per", "current_ratio", "ev_ebitda", "fcf"}.issubset(
        set(scored["quarantined_fields"])
    )

    # 2. cek.build() must flag DATA_ERROR and exclude SRTG from valuation scoring
    res = _sample_cek_res(close=2000.0)
    cek_out = cek.build(
        res=res,
        fund=scored,
        fund_raw=srtg_raw,
        nsent={"pct": 25.0, "n": 3, "label": "POSITIF"},
        bandar_row={"ForeignNet": 10e9},
        agenda=None,
        agenda_days=None,
        peers=None,
        value_avg20=12e9,
    )
    assert cek_out["status"] == "DATA_ERROR"
    assert cek_out["data_error"] is True
    assert cek_out["fundamental_excluded"] is True
    assert cek_out["fundamental_status"] == "DATA_ERROR"
    val_item = next(it for it in cek_out["items"] if it["key"] == "valuasi")
    assert val_item["status"] == "bad"
    assert "DATA_ERROR" in val_item["headline"]
    assert any("DATA_ERROR" in w for w in cek_out["warnings"])

    # Verify valuation added 0 points (compare against same inputs with no fundamentals)
    cek_no_fund = cek.build(
        res=res,
        fund=None,
        fund_raw=None,
        nsent={"pct": 25.0, "n": 3, "label": "POSITIF"},
        bandar_row={"ForeignNet": 10e9},
        agenda=None,
        agenda_days=None,
        peers=None,
        value_avg20=12e9,
    )
    assert cek_out["points"] == cek_no_fund["points"]


# ------------------------------------ (c) Normal Stock Numbers ---


def test_normal_stock_passes_sanity_and_gets_valid_numeric_score():
    normal = _base_clean_fund(
        per=11.5,
        pbv=1.8,
        current_ratio=1.9,
        ocf=10e12,
        fcf=6e12,
        ev_ebitda=7.5,
        ebitda=15e12,
        close=3100.0,
        price=3100.0,
    )

    checked = fundamental.sanity_check_fundamentals(normal)
    assert checked["status"] == "OK"
    assert checked["data_error"] is False
    assert checked["excluded"] is False
    assert checked["sanity_flags"] == []
    assert checked["data_error_flags"] == []
    assert checked["quarantined_fields"] == []

    scored = fundamental.score_fundamentals(normal)
    assert scored["status"] == "OK"
    assert scored["data_error"] is False
    assert scored["excluded"] is False
    assert isinstance(scored["score"], (int, float))
    assert isinstance(scored["pct"], (int, float))
    assert -100 <= scored["score"] <= 100

    # Positive OHLCV passes data_quality.check cleanly
    today = dt.date(2026, 6, 15)
    idx = pd.bdate_range(end=today, periods=40)
    df = pd.DataFrame(
        {
            "open": np.linspace(3000.0, 3090.0, 40),
            "high": np.linspace(3030.0, 3120.0, 40),
            "low": np.linspace(2980.0, 3070.0, 40),
            "close": np.linspace(3010.0, 3100.0, 40),
            "volume": np.full(40, 12_000_000.0),
        },
        index=idx,
    )
    q = data_quality.check(df, today=today)
    assert q["ok"] is True
    assert q["status"] == "OK"
    assert q["data_error"] is False

    # cek.build succeeds cleanly with normal stock
    cek_out = cek.build(
        res=_sample_cek_res(close=3100.0, quality=q),
        fund=scored,
        fund_raw=normal,
        nsent={"pct": 25.0, "n": 4, "label": "POSITIF"},
        bandar_row={"ForeignNet": 15e9},
        agenda=None,
        agenda_days=None,
        peers=None,
        value_avg20=25e9,
    )
    assert cek_out["status"] == "OK"
    assert cek_out["data_error"] is False
    assert cek_out["fundamental_excluded"] is False
    assert cek_out["fundamental_status"] == "OK"


# --- (d) EODHD Primary + Yahoo Fallback + Cross-Source Warnings + Redaction ---


def test_compare_sources_flags_over_5pct_discrepancy_on_close_per_pbv():
    primary = {"source": "eodhd", "close": 3100.0, "per": 12.0, "pbv": 2.0}
    secondary_diff = {"source": "yfinance", "close": 3400.0, "per": 14.0, "pbv": 2.5}

    warnings = eodhd.compare_sources(primary, secondary_diff, threshold_pct=5.0)
    assert len(warnings) == 3
    joined = " | ".join(warnings)
    assert "Harga Close" in joined
    assert "PER" in joined
    assert "PBV" in joined
    assert "EODHD vs Yahoo" in joined

    # Within <= 5% tolerance produces no warnings
    secondary_close = {"source": "yfinance", "close": 3150.0, "per": 12.4, "pbv": 2.08}
    assert eodhd.compare_sources(primary, secondary_close, threshold_pct=5.0) == []


def test_fetch_fundamentals_eodhd_primary_and_cross_source_warnings(monkeypatch):
    monkeypatch.setenv("EODHD_API_KEY", "fake-test-token-12345")
    fundamental.clear_cache()
    assert eodhd.has_api_key() is True

    eod_payload = {
        "General": {"Name": "PT Telkom Indonesia Tbk", "Sector": "Communication Services", "CurrencyCode": "IDR"},
        "Technicals": {"Close": 3100.0},
        "Highlights": {
            "PERatio": 11.5,
            "ReturnOnEquityTTM": 0.16,
            "ProfitMargin": 0.17,
            "DividendYield": 0.045,
            "EBITDA": 15e12,
            "OperatingCashFlowTTM": 10e12,
            "FreeCashFlowTTM": 6e12,
            "CurrentRatioMRQ": 1.9,
            "MarketCapitalization": 300e12,
        },
        "Valuation": {"PriceBookMRQ": 1.8, "EnterpriseValueEbitda": 7.5},
    }
    monkeypatch.setattr(eodhd, "_http_get_json", lambda url, timeout=12.0: eod_payload)

    class _YahooDiffTicker:
        info = {
            "longName": "PT Telkom Indonesia Tbk",
            "sector": "Communication Services",
            "currency": "IDR",
            "currentPrice": 3500.0,  # >5% diff vs 3100
            "trailingPE": 14.5,      # >5% diff vs 11.5
            "priceToBook": 2.4,      # >5% diff vs 1.8
            "returnOnEquity": 0.16,
        }
        quarterly_income_stmt = None

    monkeypatch.setattr(yf, "Ticker", lambda _s: _YahooDiffTicker())

    got = fundamental.fetch_fundamentals("TLKM")
    fundamental.clear_cache()

    assert got is not None
    assert got["source"] == "eodhd"
    assert got["status"] == "OK"
    assert got["data_error"] is False
    cs_warns = got.get("cross_source_warnings") or []
    assert len(cs_warns) == 3
    joined = " | ".join(cs_warns)
    assert "Harga Close" in joined
    assert "PER" in joined
    assert "PBV" in joined

    # cek.build surfaces cross_source_warnings into warnings
    cek_out = cek.build(
        res=_sample_cek_res(close=3100.0),
        fund=None,
        fund_raw=got,
        nsent=None,
        bandar_row=None,
        agenda=None,
        agenda_days=None,
        peers=None,
        value_avg20=10e9,
    )
    for w in cs_warns:
        assert w in cek_out["warnings"]


def test_fetch_fundamentals_falls_back_to_yahoo_when_eodhd_fails(monkeypatch):
    monkeypatch.setenv("EODHD_API_KEY", "fake-failing-token-999")
    fundamental.clear_cache()

    monkeypatch.setattr(eodhd, "fetch_fundamentals", lambda _t: None)

    class _YahooOkTicker:
        info = {
            "longName": "PT Bank Central Asia Tbk",
            "sector": "Financial Services",
            "currency": "IDR",
            "currentPrice": 9500.0,
            "trailingPE": 21.0,
            "priceToBook": 4.2,
            "returnOnEquity": 0.21,
        }
        quarterly_income_stmt = None

    monkeypatch.setattr(yf, "Ticker", lambda _s: _YahooOkTicker())

    got = fundamental.fetch_fundamentals("BBCA")
    fundamental.clear_cache()

    assert got is not None
    assert got["source"] == "yfinance"
    assert got["per"] == pytest.approx(21.0)
    assert got["pbv"] == pytest.approx(4.2)


def test_fetch_history_eodhd_primary_and_yahoo_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(data, "_MAX_RETRIES", 1)
    monkeypatch.setenv("EODHD_API_KEY", "fake-ohlcv-key-777")
    data.clear_cache()

    # EODHD primary succeeds -> Yahoo skipped
    monkeypatch.setattr(
        data, "_http_get_json", lambda url, timeout=15: _sample_eodhd_ohlcv_rows(5)
    )
    monkeypatch.setattr(
        data.yf,
        "download",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Yahoo should not be called")),
    )
    df_primary = data.fetch_history("TLKM", "1mo")
    assert df_primary is not None and len(df_primary) == 5
    assert df_primary.attrs["provider"] == "eodhd"

    # EODHD fails -> automatic Yahoo fallback
    data.clear_cache()
    monkeypatch.setattr(
        data,
        "_http_get_json",
        lambda url, timeout=15: (_ for _ in ()).throw(RuntimeError("EODHD unavailable")),
    )
    yf_df = make_prices(np.linspace(3000, 3150, 10)).rename(columns=str.title)
    monkeypatch.setattr(data.yf, "download", lambda *_a, **_k: yf_df.copy())
    df_fallback = data.fetch_history("TLKM", "1mo")
    assert df_fallback is not None and not df_fallback.empty
    assert df_fallback.attrs["provider"] == "yfinance"


def test_eodhd_errors_never_leak_api_token_in_logs(monkeypatch, caplog):
    fake_secret = "SUPER_SECRET_FAKE_TOKEN_XYZ987"
    monkeypatch.setenv("EODHD_API_KEY", fake_secret)

    def _raise_http_with_token(url: str, timeout: float = 12.0):
        raise urllib.error.HTTPError(
            url, 401, f"Unauthorized for {url}", email.message.Message(), None
        )

    def _raise_runtime_with_token(url: str, timeout: float = 12.0):
        raise RuntimeError(f"Connection failed for {url}")

    with caplog.at_level(logging.WARNING, logger="sahambuddy.eodhd"):
        monkeypatch.setattr(eodhd, "_http_get_json", _raise_http_with_token)
        assert eodhd.fetch_eod_ohlcv("BBCA") is None
        assert eodhd.fetch_fundamentals("BBCA") is None

        monkeypatch.setattr(eodhd, "_http_get_json", _raise_runtime_with_token)
        assert eodhd.fetch_eod_ohlcv("BBCA") is None
        assert eodhd.fetch_fundamentals("BBCA") is None

    logged_text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert logged_text
    assert fake_secret not in logged_text
    assert f"api_token={fake_secret}" not in logged_text
