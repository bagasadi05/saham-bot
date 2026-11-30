"""Klien EODHD (EOD OHLCV & Fundamentals) + pembanding lintas-sumber untuk BEI (.JK).

Keamanan kredensial:
  - API key hanya dibaca dari environment variable `EODHD_API_KEY`.
  - Tidak pernah di-hardcode, dicetak, atau ditulis ke log / pesan galat.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pandas as pd

from core import marketcal

log = logging.getLogger("sahambuddy.eodhd")

_BASE_URL = "https://api.eodhd.com/api"
_DEFAULT_TIMEOUT = 12.0

_PERIOD_DAYS = {
    "1d": 1,
    "5d": 5,
    "1wk": 7,
    "1mo": 30,
    "3mo": 90,
    "6mo": 180,
    "ytd": 180,
    "1y": 365,
    "2y": 730,
    "5y": 1825,
    "10y": 3650,
    "max": 99999,
}

_TOKEN_PARAM_RE = re.compile(r"(api_token|apikey)=([^&\s'\"<>]+)", re.IGNORECASE)


def _get_api_key(api_key: str | None = None) -> str:
    raw = api_key if api_key is not None else os.getenv("EODHD_API_KEY", "")
    return str(raw or "").strip()


def has_api_key() -> bool:
    """True bila `EODHD_API_KEY` terpasang dan tidak kosong di environment."""
    return bool(os.getenv("EODHD_API_KEY", "").strip())


def _redact_secret(text: object, secret: str | None = None) -> str:
    """Hilangkan token API dari URL atau pesan galat sebelum dicatat ke log."""
    s = _TOKEN_PARAM_RE.sub(r"\1=***", str(text or ""))
    if secret:
        s = s.replace(secret, "***")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted and quoted != secret:
            s = s.replace(quoted, "***")
    return s


def _sanitize_http_error(
    exc: urllib.error.HTTPError, secret: str | None = None
) -> urllib.error.HTTPError:
    """Buat ulang HTTPError dengan URL tersanitasi agar api_token tidak bocor."""
    safe_url = _redact_secret(getattr(exc, "filename", ""), secret)
    safe_msg = _redact_secret(getattr(exc, "msg", ""), secret)
    return urllib.error.HTTPError(safe_url, exc.code, safe_msg, exc.hdrs, exc.fp)


def _http_get_json(url: str, timeout: float = _DEFAULT_TIMEOUT) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "SahamBuddy/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _normalize_jk_symbol(symbol: str) -> str | None:
    """Normalisasi 'bbca' / 'BBCA.JK' -> 'BBCA.JK'; tolak indeks atau bursa non-JK."""
    t = str(symbol or "").strip().upper()
    if not t or t.startswith("^"):
        return None
    if "." in t:
        code, suffix = t.split(".", 1)
        if suffix != "JK":
            return None
    else:
        code = t
    if not (code.isascii() and code.isalnum() and 1 <= len(code) <= 10):
        return None
    return f"{code}.JK"


def _period_days(period: str | None) -> int | None:
    if not period:
        return None
    p = str(period).strip().lower()
    if p in _PERIOD_DAYS:
        return _PERIOD_DAYS[p]
    m = re.fullmatch(r"(\d+)(d|wk|mo|y)", p)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    mult = {"d": 1, "wk": 7, "mo": 30, "y": 365}[unit]
    return n * mult


def _finite_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _clip_to_period(df: pd.DataFrame, period: str) -> pd.DataFrame:
    days = _period_days(period)
    if days is None or days >= 90000 or df.empty:
        return df
    cutoff = pd.Timestamp(marketcal.now_wib().date() - timedelta(days=days))
    sub = df[df.index >= cutoff]
    return sub if not sub.empty else df


def _validate_ohlcv(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    if df.empty:
        return df
    df = df[~df.index.duplicated(keep="last")].sort_index()
    bad = (
        df["close"].isna()
        | (df["high"] < df["low"])
        | (df["close"] <= 0)
        | (df["volume"] < 0)
    )
    n_bad = int(bad.sum())
    if n_bad:
        log.warning("%s: %d bar EODHD tidak valid dibuang", symbol, n_bad)
        df = df[~bad]
    return df


def _fetch_eod_ohlcv_impl(
    symbol: str,
    period: str = "1y",
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    api_key: str | None = None,
    http_get: Callable[..., Any] | None = None,
    raise_http_error: bool = False,
) -> pd.DataFrame | None:
    key = _get_api_key(api_key)
    if not key:
        return None
    norm_sym = _normalize_jk_symbol(symbol)
    if not norm_sym:
        return None

    days = _period_days(period) or 365
    start = (marketcal.now_wib().date() - timedelta(days=days + 14)).isoformat()
    qs = urllib.parse.urlencode(
        {
            "api_token": key,
            "fmt": "json",
            "period": "d",
            "from": start,
        }
    )
    url = f"{_BASE_URL}/eod/{urllib.parse.quote(norm_sym)}?{qs}"
    getter = http_get or _http_get_json

    try:
        payload = getter(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        safe_exc = _sanitize_http_error(exc, key)
        if raise_http_error:
            raise safe_exc from None
        log.warning("%s: EODHD OHLCV gagal (HTTP %s)", norm_sym, exc.code)
        return None
    except Exception as exc:
        if raise_http_error:
            raise RuntimeError(_redact_secret(exc, key)) from None
        log.warning("%s: EODHD OHLCV gagal (%s)", norm_sym, _redact_secret(exc, key))
        return None

    if not isinstance(payload, list) or not payload:
        return None

    rows: list[dict[str, float]] = []
    dates: list[pd.Timestamp] = []
    has_adj = False
    for r in payload:
        if not isinstance(r, dict) or not r.get("date"):
            continue
        try:
            o = float(r["open"])
            h = float(r["high"])
            low = float(r["low"])
            c = float(r["close"])
            v = float(r.get("volume", 0) or 0)
        except (KeyError, TypeError, ValueError):
            continue
        adj = r.get("adjusted_close")
        if adj is not None and c > 0:
            adj_f = _finite_float(adj)
            if adj_f is not None and adj_f > 0:
                fac = adj_f / c
                o, h, low, c = o * fac, h * fac, low * fac, adj_f
                has_adj = True
        dates.append(pd.Timestamp(r["date"]))
        rows.append({"open": o, "high": h, "low": low, "close": c, "volume": v})

    if not rows:
        return None

    df = pd.DataFrame(rows, index=pd.DatetimeIndex(dates, name="Date"))
    df = _validate_ohlcv(df, norm_sym)
    df = _clip_to_period(df, period)
    if df.empty:
        return None

    df.attrs["provider"] = "eodhd"
    df.attrs["adjusted"] = has_adj
    df.attrs["interval"] = "1d"
    df.attrs["period"] = period
    df.attrs["repaired_count"] = 0
    return df


def fetch_eod_ohlcv(
    symbol: str, period: str = "1y", *, timeout: float = _DEFAULT_TIMEOUT
) -> pd.DataFrame | None:
    """Ambil OHLCV harian `.JK` dari EODHD (`api.eodhd.com/api/eod/{CODE}.JK`)."""
    return _fetch_eod_ohlcv_impl(symbol, period=period, timeout=timeout)


def _latest_statement(section: Any) -> dict[str, Any]:
    """Ambil entri laporan terbaru dari sub-bagian quarterly atau yearly EODHD."""
    if not isinstance(section, dict):
        return {}
    for bucket in ("quarterly", "yearly"):
        data = section.get(bucket)
        if isinstance(data, dict) and data:
            valid_keys = [k for k, v in data.items() if isinstance(v, dict)]
            if valid_keys:
                latest_key = max(valid_keys)
                return data[latest_key]
    return {}


def _fetch_fundamentals_impl(
    ticker: str,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    api_key: str | None = None,
    http_get: Callable[..., Any] | None = None,
    raise_http_error: bool = False,
) -> dict[str, Any] | None:
    key = _get_api_key(api_key)
    if not key:
        return None
    norm_sym = _normalize_jk_symbol(ticker)
    if not norm_sym:
        return None

    qs = urllib.parse.urlencode({"api_token": key, "fmt": "json"})
    url = f"{_BASE_URL}/fundamentals/{urllib.parse.quote(norm_sym)}?{qs}"
    getter = http_get or _http_get_json

    try:
        payload = getter(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        safe_exc = _sanitize_http_error(exc, key)
        if raise_http_error:
            raise safe_exc from None
        log.warning("%s: EODHD fundamentals gagal (HTTP %s)", norm_sym, exc.code)
        return None
    except Exception as exc:
        if raise_http_error:
            raise RuntimeError(_redact_secret(exc, key)) from None
        log.warning(
            "%s: EODHD fundamentals gagal (%s)", norm_sym, _redact_secret(exc, key)
        )
        return None

    if not isinstance(payload, dict) or not payload:
        return None

    general = payload.get("General") if isinstance(payload.get("General"), dict) else {}
    highlights = (
        payload.get("Highlights") if isinstance(payload.get("Highlights"), dict) else {}
    )
    valuation = (
        payload.get("Valuation") if isinstance(payload.get("Valuation"), dict) else {}
    )
    technicals = (
        payload.get("Technicals") if isinstance(payload.get("Technicals"), dict) else {}
    )
    financials = (
        payload.get("Financials") if isinstance(payload.get("Financials"), dict) else {}
    )

    bs_latest = _latest_statement(financials.get("Balance_Sheet"))
    cf_latest = _latest_statement(financials.get("Cash_Flow"))
    is_latest = _latest_statement(financials.get("Income_Statement"))

    close = (
        _finite_float(technicals.get("Close"))
        or _finite_float(highlights.get("Close"))
        or _finite_float(highlights.get("LastPrice"))
        or _finite_float(general.get("Close"))
        or _finite_float(payload.get("close"))
    )

    per = _finite_float(highlights.get("PERatio"))
    if per is None:
        per = _finite_float(valuation.get("TrailingPE"))

    pbv = _finite_float(valuation.get("PriceBookMRQ"))
    raw_roe = _finite_float(highlights.get("ReturnOnEquityTTM"))
    roe_pct = (
        raw_roe * 100.0 if (raw_roe is not None and abs(raw_roe) < 3.0) else raw_roe
    )

    div_yield = _finite_float(highlights.get("DividendYield"))
    margin = _finite_float(highlights.get("ProfitMargin"))
    market_cap = _finite_float(highlights.get("MarketCapitalization"))
    ebitda = _finite_float(highlights.get("EBITDA"))
    if ebitda is None:
        ebitda = _finite_float(is_latest.get("ebitda"))
    ev_ebitda = _finite_float(valuation.get("EnterpriseValueEbitda"))

    ocf = _finite_float(highlights.get("OperatingCashFlowTTM"))
    if ocf is None:
        ocf = _finite_float(cf_latest.get("totalCashFromOperatingActivities"))
    if ocf is None:
        ocf = _finite_float(cf_latest.get("operatingCashFlow"))

    fcf = _finite_float(highlights.get("FreeCashFlowTTM"))
    if fcf is None:
        fcf = _finite_float(cf_latest.get("freeCashFlow"))
    if fcf is None and ocf is not None:
        capex = _finite_float(cf_latest.get("capitalExpenditures"))
        if capex is not None:
            fcf = ocf - abs(capex)

    cr = _finite_float(highlights.get("CurrentRatioMRQ"))
    if cr is None:
        cr = _finite_float(highlights.get("CurrentRatio"))
    if cr is None:
        curr_assets = _finite_float(bs_latest.get("totalCurrentAssets"))
        curr_liab = _finite_float(bs_latest.get("totalCurrentLiabilities"))
        if curr_assets is not None and curr_liab is not None and curr_liab > 0:
            cr = round(curr_assets / curr_liab, 4)

    total_debt = _finite_float(bs_latest.get("shortLongTermDebtTotal"))
    if total_debt is None:
        total_debt = _finite_float(bs_latest.get("totalDebt"))
    if total_debt is None:
        st_debt = _finite_float(bs_latest.get("shortTermDebt"))
        lt_debt = _finite_float(bs_latest.get("longTermDebt"))
        if st_debt is not None or lt_debt is not None:
            total_debt = (st_debt or 0.0) + (lt_debt or 0.0)

    der = _finite_float(highlights.get("DebtToEquityMRQ"))
    if der is None:
        der = _finite_float(highlights.get("DebtToEquity"))
    if der is None and total_debt is not None:
        equity = _finite_float(bs_latest.get("totalStockholderEquity"))
        if equity is not None and equity > 0:
            der = round(total_debt / equity * 100.0, 4)

    net_income = _finite_float(highlights.get("NetIncomeTTM"))
    if net_income is None:
        net_income = _finite_float(is_latest.get("netIncome"))

    total_cash = _finite_float(bs_latest.get("cash"))
    if total_cash is None:
        total_cash = _finite_float(bs_latest.get("cashAndShortTermInvestments"))

    code = norm_sym.replace(".JK", "").upper()
    out: dict[str, Any] = {
        "symbol": code,
        "name": general.get("Name") or code,
        "sector": general.get("Sector"),
        "currency": str(general.get("CurrencyCode") or "").strip().upper() or "IDR",
        "close": close,
        "market_cap": market_cap,
        "per": per,
        "pbv": pbv,
        "eps": _finite_float(highlights.get("EarningsShare")),
        "roe": roe_pct,
        "roe_unit": "pct",
        "der": der,
        "debt_eq": der,
        "cr": cr,
        "current_ratio": cr,
        "ocf": ocf,
        "fcf": fcf,
        "ebitda": ebitda,
        "ev_ebitda": ev_ebitda,
        "margin": margin,
        "div_yield": div_yield,
        "net_income": net_income,
        "total_cash": total_cash,
        "total_debt": total_debt,
        "source": "eodhd",
    }

    parsed_keys = (
        "close",
        "per",
        "pbv",
        "roe",
        "der",
        "cr",
        "ocf",
        "fcf",
        "ebitda",
        "ev_ebitda",
        "market_cap",
        "div_yield",
    )
    if all(out[k] is None for k in parsed_keys):
        return None
    return out


def fetch_fundamentals(
    ticker: str, *, timeout: float = _DEFAULT_TIMEOUT
) -> dict[str, Any] | None:
    """Ambil data fundamental `.JK` dari EODHD (`api.eodhd.com/api/fundamentals/{CODE}.JK`)."""
    return _fetch_fundamentals_impl(ticker, timeout=timeout)


def _source_label(data: dict[str, Any], default: str) -> str:
    raw = str(data.get("source") or "").strip()
    if not raw:
        return default
    low = raw.lower()
    if low == "eodhd":
        return "EODHD"
    if low in ("yahoo", "yfinance", "yf"):
        return "Yahoo"
    return raw


def compare_sources(
    primary: dict[str, Any] | None,
    secondary: dict[str, Any] | None,
    *,
    threshold_pct: float = 5.0,
) -> list[str]:
    """Bandingkan close, PER, dan PBV antar dua sumber data; kembalikan peringatan selisih > threshold."""
    if not isinstance(primary, dict) or not isinstance(secondary, dict):
        return []
    if not primary or not secondary:
        return []

    src1 = _source_label(primary, "EODHD")
    src2 = _source_label(secondary, "Yahoo")
    warnings: list[str] = []

    metrics = (
        ("close", "Harga Close", ""),
        ("per", "PER", "x"),
        ("pbv", "PBV", "x"),
    )
    for key, label, suffix in metrics:
        v1 = _finite_float(primary.get(key))
        if v1 is None and key == "close":
            v1 = _finite_float(primary.get("price"))
        v2 = _finite_float(secondary.get(key))
        if v2 is None and key == "close":
            v2 = _finite_float(secondary.get("price"))

        if v1 is None or v2 is None or v1 <= 0 or v2 <= 0:
            continue

        diff_pct = abs(v1 - v2) / abs(v1) * 100.0
        if diff_pct > threshold_pct:
            if key == "close":
                warnings.append(
                    f"Selisih {label} antar sumber ({src1} vs {src2}): "
                    f"{v1:,.2f} vs {v2:,.2f} ({diff_pct:.1f}% > {threshold_pct:.1f}%)"
                )
            else:
                warnings.append(
                    f"Selisih {label} antar sumber ({src1} vs {src2}): "
                    f"{v1:.2f}{suffix} vs {v2:.2f}{suffix} ({diff_pct:.1f}% > {threshold_pct:.1f}%)"
                )
    return warnings
