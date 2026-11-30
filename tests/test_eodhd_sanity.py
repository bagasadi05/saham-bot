"""Offline unit tests for EODHD primary price provider and fundamental sanity quarantine."""
from __future__ import annotations

import datetime as dt
import email.message
import urllib.error

import numpy as np
import pytest
import yfinance as yf

from core import data, fundamental
from tests.conftest import make_prices


def _sample_eodhd_rows(n: int = 5) -> list[dict]:
    today = dt.date.today()
    return [
        {
            "date": (today - dt.timedelta(days=n - i)).isoformat(),
            "open": 9000.0 + i * 50,
            "high": 9100.0 + i * 50,
            "low": 8950.0 + i * 50,
            "close": 9050.0 + i * 50,
            "adjusted_close": (9050.0 + i * 50) * 0.5,
            "volume": 2_000_000,
        }
        for i in range(n)
    ]


# ------------------------------------------------ 1. EODHD Primary Provider ---

def test_eodhd_primary_when_api_key_set_skips_yahoo(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(data, "_MAX_RETRIES", 1)
    monkeypatch.setenv("EODHD_API_KEY", "test-eodhd-key")
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    data.clear_cache()

    yf_called = {"n": 0}

    def fail_if_called(*_a, **_k):
        yf_called["n"] += 1
        raise AssertionError("Yahoo should not be called when EODHD primary succeeds")

    monkeypatch.setattr(data.yf, "download", fail_if_called)

    urls: list[str] = []

    def fake_get_json(url, timeout=15):
        urls.append(url)
        return _sample_eodhd_rows(5)

    monkeypatch.setattr(data, "_http_get_json", fake_get_json)

    assert data.is_eodhd_primary_enabled("BBCA.JK") is True
    df = data.fetch_history("BBCA", "1mo")
    assert df is not None and len(df) == 5
    assert yf_called["n"] == 0
    assert len(urls) == 1 and "eodhd.com/api/eod/BBCA.JK" in urls[0]
    assert df.attrs["provider"] == "eodhd"
    assert df.attrs["provenance"] == "live"
    assert df.attrs["adjusted"] is True
    assert float(df["close"].iloc[-1]) == (9050.0 + 4 * 50) * 0.5


def test_yahoo_remains_default_when_eodhd_key_unset(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(data, "_MAX_RETRIES", 1)
    monkeypatch.delenv("EODHD_API_KEY", raising=False)
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    data.clear_cache()

    eod_called = {"n": 0}
    monkeypatch.setattr(
        data,
        "_http_get_json",
        lambda *_a, **_k: eod_called.__setitem__("n", eod_called["n"] + 1),
    )

    yf_df = make_prices(np.linspace(8000, 8500, 10)).rename(columns=str.title)
    monkeypatch.setattr(data.yf, "download", lambda *_a, **_k: yf_df.copy())

    assert data.is_eodhd_primary_enabled("BBCA.JK") is False
    df = data.fetch_history("BBCA", "1mo")
    assert df is not None and not df.empty
    assert eod_called["n"] == 0
    assert df.attrs["provider"] == "yfinance"
    assert df.attrs["provenance"] == "live"


def test_eodhd_failure_and_cooldown_gracefully_fallback_to_yahoo(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(data, "_MAX_RETRIES", 1)
    monkeypatch.setattr(data, "_EODHD_COOLDOWN_SEC", 600)
    monkeypatch.setenv("EODHD_API_KEY", "quota-exceeded-key")
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    data.clear_cache()

    eod_calls = {"n": 0}

    def raise_429(url, timeout=15):
        eod_calls["n"] += 1
        raise urllib.error.HTTPError(
            url, 429, "Too Many Requests", email.message.Message(), None
        )

    monkeypatch.setattr(data, "_http_get_json", raise_429)
    yf_df = make_prices(np.linspace(4500, 4800, 10)).rename(columns=str.title)
    monkeypatch.setattr(data.yf, "download", lambda *_a, **_k: yf_df.copy())

    # First call tries EODHD -> 429 -> activates cooldown -> falls back to Yahoo
    df1 = data.fetch_history("BBRI", "1mo")
    assert df1 is not None and not df1.empty
    assert df1.attrs["provider"] == "yfinance"
    assert df1.attrs["provenance"] == "fallback"
    assert eod_calls["n"] == 1
    assert data.is_eodhd_cooled_down() is True
    assert data.is_eodhd_primary_enabled("BBRI.JK") is False

    # Second ticker during cooldown skips EODHD completely and uses Yahoo
    df2 = data.fetch_history("BMRI", "1mo")
    assert df2 is not None and not df2.empty
    assert df2.attrs["provider"] == "yfinance"
    assert eod_calls["n"] == 1

    # clear_cache resets cooldown
    data.clear_cache()
    assert data.is_eodhd_cooled_down() is False


def test_eodhd_primary_skipped_for_index_and_weekly(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(data, "_MAX_RETRIES", 1)
    monkeypatch.setenv("EODHD_API_KEY", "test-key")
    data.clear_cache()

    eod_calls = {"n": 0}
    monkeypatch.setattr(
        data,
        "_http_get_json",
        lambda *_a, **_k: eod_calls.__setitem__("n", eod_calls["n"] + 1),
    )
    yf_df = make_prices(np.linspace(7000, 7200, 10)).rename(columns=str.title)
    monkeypatch.setattr(data.yf, "download", lambda *_a, **_k: yf_df.copy())

    idx_df = data.fetch_history("^JKSE", "1mo", raw_symbol=True)
    wk_df = data.fetch_weekly("BBCA", "1y")
    assert idx_df is not None and wk_df is not None
    assert eod_calls["n"] == 0
    assert idx_df.attrs["provider"] == "yfinance"
    assert wk_df.attrs["provider"] == "yfinance"


def test_eodhd_fundamentals_fetch_and_crosscheck(monkeypatch):
    monkeypatch.setenv("EODHD_API_KEY", "test-key")
    data.clear_cache()

    def fake_fund_json(url, timeout=15):
        assert "eodhd.com/api/fundamentals/BBCA.JK" in url
        return {
            "General": {"Name": "Bank Central Asia", "Sector": "Financial Services", "CurrencyCode": "IDR"},
            "Highlights": {
                "MarketCapitalization": 1_200_000_000_000_000,
                "PERatio": 22.0,
                "ReturnOnEquityTTM": 0.21,
                "ProfitMargin": 0.45,
                "DividendYield": 0.03,
                "EarningsShare": 430.0,
            },
            "Valuation": {"PriceBookMRQ": 4.2, "EnterpriseValueEbitda": 15.0},
        }

    monkeypatch.setattr(data, "_http_get_json", fake_fund_json)
    eod_f = data.fetch_eodhd_fundamentals("BBCA")
    assert eod_f is not None
    assert eod_f["per"] == 22.0
    assert eod_f["pbv"] == 4.2
    assert eod_f["roe"] == 21.0
    assert eod_f["source"] == "eodhd"

    # Cross-check catches big discrepancy on PER while agreeing on PBV/ROE
    cc = fundamental.crosscheck_fundamentals_eodhd(
        {"per": 8.0, "pbv": 4.0, "roe": 20.5, "roe_unit": "pct"},
        eod_f,
        tolerance_pct=35.0,
    )
    assert cc["checked"] is True
    assert len(cc["discrepancies"]) == 1
    assert "PER" in cc["discrepancies"][0]


def test_eodhd_fundamentals_403_does_not_cooldown_price_provider(monkeypatch):
    monkeypatch.setattr(data, "_EODHD_COOLDOWN_SEC", 600)
    monkeypatch.setenv("EODHD_API_KEY", "eod-only-key")
    data.clear_cache()

    def raise_403(url, timeout=15):
        raise urllib.error.HTTPError(url, 403, "Forbidden", email.message.Message(), None)

    monkeypatch.setattr(data, "_http_get_json", raise_403)
    assert data.fetch_eodhd_fundamentals("BBCA") is None
    assert data._is_fallback_cooled_down("eodhd_fundamentals") is True
    # Price provider must remain active!
    assert data.is_eodhd_cooled_down() is False


# ----------------------------------------- 2. Fundamental Sanity Quarantine ---

def test_sanity_quarantines_extreme_low_and_negative_per():
    # SRTG-style one-off gain PER 1.77 must NOT be scored as cheap (+15)
    srtg = {"symbol": "SRTG", "per": 1.77, "pbv": 0.9, "roe": 12.0, "roe_unit": "pct"}
    checked = fundamental.sanity_check_fundamentals(srtg)
    assert checked["per"] is None
    assert "per" in checked["quarantined_fields"]
    assert any("1.77" in flg and "2,0x" in flg for flg in checked["sanity_flags"])

    sc = fundamental.score_fundamentals(srtg)
    assert "per" in sc["quarantined_fields"]
    assert sc["sanity_flags"]
    assert not any("PER 1.8 — murah" in n for n in sc["notes"])
    assert any("Anomali data" in n and "1.77" in n for n in sc["notes"])

    # Negative PER quarantined
    neg = fundamental.sanity_check_fundamentals({"per": -6.5})
    assert neg["per"] is None
    assert "per" in neg["quarantined_fields"]
    assert any("negatif" in flg.lower() for flg in neg["sanity_flags"])


def test_sanity_quarantines_absurd_current_ratio():
    # CR 5107 must NOT be praised as "Current ratio sehat"
    bad_cr = {
        "sector": "Industrials",
        "per": 12.0,
        "pbv": 1.5,
        "roe": 15.0,
        "roe_unit": "pct",
        "current_ratio": 5107.0,
        "ocf": 500e9,
        "fcf": 300e9,
    }
    checked = fundamental.sanity_check_fundamentals(bad_cr)
    assert checked["current_ratio"] is None
    assert "current_ratio" in checked["quarantined_fields"]
    assert any("5107" in flg for flg in checked["sanity_flags"])

    cf = fundamental.analyze_cashflow_quality(bad_cr)
    assert cf["current_ratio"] is None
    assert not any("Current ratio sehat" in s for s in cf["strengths"])
    assert any("5107" in flg for flg in cf["sanity_flags"])


def test_sanity_quarantines_fcf_exceeding_ocf_by_over_20pct():
    # FCF > 1.20 * OCF when OCF > 0 => accounting/currency mismatch
    mismatch = {
        "sector": "Energy",
        "per": 10.0,
        "pbv": 1.4,
        "ocf": 1_000e9,
        "fcf": 1_350e9,
        "market_cap": 10_000e9,
    }
    checked = fundamental.sanity_check_fundamentals(mismatch)
    assert checked["fcf"] is None
    assert "fcf" in checked["quarantined_fields"]
    assert any("FCF" in flg and "OCF" in flg for flg in checked["sanity_flags"])

    cf = fundamental.analyze_cashflow_quality(mismatch)
    assert cf["fcf"] is None
    assert not any("Free cash flow (FCF) positif" in s for s in cf["strengths"])

    # Within 20% tolerance should NOT be quarantined
    ok = fundamental.sanity_check_fundamentals({"ocf": 1_000e9, "fcf": 1_150e9})
    assert ok["fcf"] == 1_150e9
    assert ok["sanity_flags"] == []


def test_sanity_quarantines_pbv_and_roe_extremes():
    extreme = {
        "pbv": 145.0,
        "roe": 210.0,
        "roe_unit": "pct",
    }
    checked = fundamental.sanity_check_fundamentals(extreme)
    assert checked["pbv"] is None
    assert checked["roe"] is None
    assert set(checked["quarantined_fields"]) == {"pbv", "roe"}

    sc = fundamental.score_fundamentals(extreme)
    # Quarantined ROE 210% must not earn "+15 profitabilitas bagus"
    assert not any("profitabilitas bagus" in n for n in sc["notes"])
    assert sc["base_pct"] == 0

    # PBV <= 0 and ROE < -150% also quarantined
    low_ext = fundamental.sanity_check_fundamentals({"pbv": 0.0, "roe": -175.0, "roe_unit": "pct"})
    assert low_ext["pbv"] is None
    assert low_ext["roe"] is None
    assert set(low_ext["quarantined_fields"]) == {"pbv", "roe"}


def test_sanity_quarantines_nan_and_inf_and_wires_into_fetch(monkeypatch):
    direct = fundamental.sanity_check_fundamentals({
        "per": float("nan"),
        "pbv": float("inf"),
        "roe": float("-inf"),
        "current_ratio": 2.0,
    })
    assert direct["per"] is None
    assert direct["pbv"] is None
    assert direct["roe"] is None
    assert direct["current_ratio"] == 2.0
    assert set(direct["quarantined_fields"]) == {"per", "pbv", "roe"}
    assert len(direct["sanity_flags"]) == 3

    # Wired into _fetch_uncached / fetch_fundamentals
    class _AnomalousTicker:
        info = {
            "longName": "PT Anomali Tbk",
            "sector": "Industrials",
            "trailingPE": 1.5,
            "priceToBook": 250.0,
            "returnOnEquity": 0.14,
            "currentRatio": 5107.0,
            "operatingCashflow": float("nan"),
        }
        quarterly_income_stmt = None

    fundamental.clear_cache()
    monkeypatch.setattr(yf, "Ticker", lambda _s: _AnomalousTicker())
    got = fundamental.fetch_fundamentals("SRTG")
    fundamental.clear_cache()
    assert got is not None
    assert got["per"] is None
    assert got["pbv"] is None
    assert got["current_ratio"] is None
    assert got["ocf"] is None
    assert got["roe"] == pytest.approx(14.0)
    assert {"per", "pbv", "current_ratio", "ocf"}.issubset(set(got["quarantined_fields"]))
    assert len(got["sanity_flags"]) >= 4

    # Idempotency check
    again = fundamental.sanity_check_fundamentals(got)
    assert again["sanity_flags"] == got["sanity_flags"]
    assert again["quarantined_fields"] == got["quarantined_fields"]


def test_sanity_clean_fundamentals_have_no_flags():
    clean_in = {
        "sector": "Consumer Defensive",
        "per": 14.5,
        "pbv": 2.4,
        "roe": 18.0,
        "roe_unit": "pct",
        "current_ratio": 2.2,
        "ocf": 4_000e9,
        "fcf": 3_100e9,
    }
    checked = fundamental.sanity_check_fundamentals(clean_in)
    assert checked["sanity_flags"] == []
    assert checked["quarantined_fields"] == []
    assert checked["per"] == 14.5
    assert checked["current_ratio"] == 2.2
    assert checked["fcf"] == 3_100e9
