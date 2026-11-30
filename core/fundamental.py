"""Data fundamental (PER, PBV, ROE, dividen) + skor valuations sederhana.
Sumber: info Yahoo Finance (data dari laporan keuangan & agregator).

Hasil dicache 6 jam: laporan kuartalan tidak berubah dalam hitungan menit,
padahal `.info` + `quarterly_income_stmt` termasuk panggilan termahal ke Yahoo.
Tanpa cache, satu `/saran` 12 emiten = 24 permintaan jaringan yang sama persis.
"""
from __future__ import annotations

import copy
import json
import math
import os
import threading
from pathlib import Path
import time

import yfinance as yf

from core import data as datamod

_FUND_TTL = int(os.getenv("SAHAMBOT_FUND_TTL", "21600") or 0)  # 6 jam
_STALE_MAX_SEC = max(
    0, int(os.getenv("SAHAMBOT_FUND_STALE_SECONDS", str(48 * 3600)) or 0)
)
_DEFAULT_CACHE_BASE = os.getenv("SAHAMBOT_CACHE", os.path.join("temp", "cache"))
CACHE_DIR = (
    os.getenv("FUND_CACHE_DIR")
    or (os.path.join(_DEFAULT_CACHE_BASE, "fundamental") if _DEFAULT_CACHE_BASE else "")
)
CACHE_VERSION = 2
_fund_cache: dict[str, tuple[float, dict]] = {}
_fund_lock = threading.Lock()


def _finite_float(v) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def normalize_currency(v) -> str:
    """Normalisasi kode mata uang laporan keuangan ('IDR', 'USD', atau 'tidak tersedia')."""
    if v is None:
        return "tidak tersedia"
    s = str(v).strip().upper()
    return s if s else "tidak tersedia"


def normalize_roe(v, unit: str | None = None) -> float | None:
    """Normalisasi ROE ke skala persen.

    - ``unit`` eksplisit ``"pct"`` / ``"percent"`` / ``"%"`` → sudah persen,
      TIDAK dikali 100 lagi (melindungi ROE mikro seperti 0.2% atau 2.5%).
    - ``unit`` eksplisit ``"fraction"`` / ``"ratio"`` / ``"decimal"`` → ×100.
    - ``unit is None`` (dict/cache lama tanpa tag unit) → heuristik kompatibel
      ``abs(f) < 3.0`` dianggap fraksi Yahoo (0.18 → 18%).
    """
    f = _finite_float(v)
    if f is None:
        return None
    if unit is not None:
        u = str(unit).strip().lower()
        if u in ("pct", "percent", "%"):
            return f
        if u in ("fraction", "ratio", "decimal", "dec"):
            return f * 100.0
    return f * 100.0 if abs(f) < 3.0 else f


def build_filing_note(f: dict | None) -> str:
    """Catatan jujur keterlambatan laporan keuangan (POJK 14 / TTM vs tahunan)."""
    raw = f or {}
    src_name = "EODHD" if str(raw.get("source") or "").lower() == "eodhd" else "Yahoo Finance"
    filing_date = raw.get("filing_date")
    as_of = raw.get("as_of")
    if filing_date:
        return f"Tanggal rilis/filing: {filing_date} (data agregator {src_name})"
    if as_of:
        return (
            f"Periode {as_of} (TTM/ringkasan {src_name}; tanggal rilis filing BEI / "
            "POJK 14 tidak tersedia — cek keterlambatan laporan resmi)"
        )
    return (
        f"Tanggal filing/periode laporan tidak tersedia (data TTM vs tahunan {src_name} bisa "
        "tertinggal dari rilis BEI/POJK 14)"
    )


def normalize_margin(v) -> float | None:
    """Normalisasi net profit margin (Yahoo fraksi 0.22 -> 22.0%)."""
    f = _finite_float(v)
    if f is None:
        return None
    return f * 100.0 if abs(f) < 3.0 else f


def normalize_div_yield(v) -> float | None:
    """Normalisasi dividend yield (fraksi 0.04 -> 4.0%)."""
    f = _finite_float(v)
    if f is None:
        return None
    return f * 100.0 if 0 <= f < 1.0 else f


def normalize_der(v) -> float | None:
    """DER dari Yahoo `debtToEquity` sudah berbentuk persen (mis. 45.2 = 45.2%)."""
    return _finite_float(v)


def normalize_payout(v) -> float | None:
    """Normalisasi payout ratio (Yahoo fraksi 0.45 -> 45%, 1.25 -> 125%)."""
    f = _finite_float(v)
    if f is None or f < 0:
        return None
    return f * 100.0 if f <= 5.0 else f


def is_financial_sector(sector: str | None) -> bool:
    """Bank/asuransi/keuangan: DPK dihitung sebagai liabilitas sehingga DER alami tinggi."""
    if not sector:
        return False
    s = str(sector).strip().lower()
    return any(k in s for k in ("financial", "bank", "insurance",
                                "perbankan", "keuangan", "asuransi"))


_NUMERIC_FUND_FIELDS = (
    "per", "pbv", "eps", "div_yield", "roe", "margin", "debt_eq",
    "ocf", "fcf", "net_income", "total_cash", "total_debt",
    "current_ratio", "payout_ratio", "ev_ebitda", "ebitda",
    "market_cap", "price", "close",
)


def _is_non_finite_number(v) -> bool:
    if v is None or isinstance(v, bool):
        return False
    try:
        return not math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _get_eodhd_module():
    """Import lazy core.eodhd agar aman bila modul belum/tidak tersedia."""
    try:
        from core import eodhd as _eodhd
        return _eodhd
    except Exception:
        return None


def compare_fundamental_sources(
    primary: dict | None,
    secondary: dict | None,
    *,
    threshold_pct: float = 5.0,
) -> list[str]:
    """Bandingkan close, PER, dan PBV antar sumber (EODHD vs Yahoo) dengan ambang >5%."""
    eodhd_mod = _get_eodhd_module()
    if eodhd_mod is not None and callable(getattr(eodhd_mod, "compare_sources", None)):
        try:
            res = eodhd_mod.compare_sources(primary, secondary, threshold_pct=threshold_pct)
            return list(res) if isinstance(res, (list, tuple)) else []
        except Exception:
            pass
    if not isinstance(primary, dict) or not isinstance(secondary, dict):
        return []
    warnings: list[str] = []
    checks = (
        ("close", "Harga close", ("close", "price"), ""),
        ("per", "PER", ("per",), "x"),
        ("pbv", "PBV", ("pbv",), "x"),
    )
    for _key, label, aliases, suffix in checks:
        v1 = next(
            (_finite_float(primary.get(a)) for a in aliases if _finite_float(primary.get(a)) is not None),
            None,
        )
        v2 = next(
            (_finite_float(secondary.get(a)) for a in aliases if _finite_float(secondary.get(a)) is not None),
            None,
        )
        if v1 is None or v2 is None or v1 <= 0 or v2 <= 0:
            continue
        diff_pct = abs(v1 - v2) / max(abs(v1), abs(v2)) * 100.0
        if diff_pct > threshold_pct:
            warnings.append(
                f"Selisih {label} antar sumber (EODHD vs Yahoo): "
                f"{v1:.2f}{suffix} vs {v2:.2f}{suffix} ({diff_pct:.1f}% > {threshold_pct:.0f}%)"
            )
    return warnings


def sanity_check_fundamentals(fund: dict | None) -> dict:
    """Validasi kewajaran rasio fundamental & karantina nilai absurd sebelum scoring.

    Aturan DATA_ERROR (mengecualikan emiten dari skor fundamental: ``data_error=True``,
    ``excluded=True``, ``status='DATA_ERROR'``):
      1. Nilai NaN / Inf pada field numerik.
      2. PER < 0 atau PER > 1000.
      3. PBV < 0 atau PBV > 50.
      4. Current Ratio (CR) > 100 atau CR < 0.
      5. FCF > OCF dan FCF > 2 * OCF (saat OCF > 0), atau FCF > 0 saat OCF <= 0 (ekstrem).
      6. EV/EBITDA < 0 padahal EBITDA > 0.
      7. Harga (price / close) <= 0 bila disuplai.
      8. Pola absurd tambahan: ROE di luar -150%..+150%.

    Karantina non-fatal tambahan (tetap dikarantina dari skor tanpa mengarang):
      - 0 <= PER < 2.0 (indikasi one-off gain seperti SRTG PER 1.77).
      - 50 < CR <= 100.
      - 1.20 * OCF < FCF <= 2.0 * OCF saat OCF > 0.
      - PBV == 0.

    Idempoten: aman dipanggil saat fetch maupun saat scoring/forensic.
    """
    clean = copy.deepcopy(fund) if isinstance(fund, dict) else {}
    sanity_flags: list[str] = list(clean.get("sanity_flags") or [])
    quarantined_fields: list[str] = list(clean.get("quarantined_fields") or [])
    quarantined_raw: dict = dict(clean.get("quarantined_raw") or {})
    data_error_flags: list[str] = list(clean.get("data_error_flags") or [])
    prior_data_error = bool(clean.get("data_error"))

    def _quarantine(field: str, message: str, raw_val, *, fatal: bool = False) -> None:
        if message not in sanity_flags:
            sanity_flags.append(message)
        if fatal and message not in data_error_flags:
            data_error_flags.append(message)
        if field not in quarantined_fields:
            quarantined_fields.append(field)
        if _is_non_finite_number(raw_val):
            quarantined_raw[field] = str(raw_val)
        else:
            quarantined_raw[field] = raw_val
        clean[field] = None

    # 1. Nilai NaN / Inf pada field numerik -> DATA_ERROR
    for field in _NUMERIC_FUND_FIELDS:
        if field in clean and _is_non_finite_number(clean[field]):
            raw_v = clean[field]
            _quarantine(
                field,
                f"{field} bernilai non-finit ({raw_v}) — dikarantina dari analisis",
                raw_v,
                fatal=True,
            )

    # 2. PER < 0 atau PER > 1000 -> DATA_ERROR; 0 <= PER < 2.0 -> karantina one-off gain
    per = _finite_float(clean.get("per"))
    if per is not None:
        if per < 0:
            _quarantine(
                "per",
                f"PER {per:.2f}x negatif (laba rugi / anomali) — dikarantina dari skor valuasi",
                per,
                fatal=True,
            )
        elif per > 1000.0:
            _quarantine(
                "per",
                f"PER {per:.2f}x ekstrem (> 1000x; indikasi anomali data) — dikarantina dari skor valuasi",
                per,
                fatal=True,
            )
        elif per < 2.0:
            _quarantine(
                "per",
                f"PER {per:.2f}x terlalu rendah (< 2,0x; indikasi one-off gain / anomali data) — dikarantina dari skor valuasi",
                per,
                fatal=False,
            )

    # 3. Current Ratio: CR > 100 atau CR < 0 -> DATA_ERROR; > 50 -> karantina
    cr = _finite_float(clean.get("current_ratio"))
    if cr is not None:
        if cr > 100.0:
            _quarantine(
                "current_ratio",
                f"Current ratio {cr:.2f}x tidak wajar (> 100x; indikasi anomali neraca/data) — dikarantina",
                cr,
                fatal=True,
            )
        elif cr > 50.0:
            _quarantine(
                "current_ratio",
                f"Current ratio {cr:.2f}x tidak wajar (> 50x; indikasi anomali neraca/data) — dikarantina",
                cr,
                fatal=False,
            )
        elif cr < 0:
            _quarantine(
                "current_ratio",
                f"Current ratio {cr:.2f}x negatif (anomali neraca/data) — dikarantina",
                cr,
                fatal=True,
            )

    # 4. FCF vs OCF: FCF > 2*OCF (OCF > 0) atau FCF > 0 saat OCF <= 0 ekstrem -> DATA_ERROR;
    #    FCF > 1.20*OCF (OCF > 0) -> karantina mismatch akuntansi
    ocf = _finite_float(clean.get("ocf"))
    fcf = _finite_float(clean.get("fcf"))
    if ocf is not None and fcf is not None:
        if ocf > 0 and fcf > ocf and fcf > 2.0 * ocf:
            excess_pct = (fcf / ocf - 1.0) * 100.0
            _quarantine(
                "fcf",
                f"FCF ({fcf:,.0f}) melebihi 2x OCF ({ocf:,.0f}) sebesar {excess_pct:.0f}% (indikasi mismatch akuntansi/mata uang) — dikarantina",
                fcf,
                fatal=True,
            )
        elif ocf > 0 and fcf > ocf * 1.20:
            excess_pct = (fcf / ocf - 1.0) * 100.0
            _quarantine(
                "fcf",
                f"FCF ({fcf:,.0f}) melebihi OCF ({ocf:,.0f}) sebesar {excess_pct:.0f}% (> 20%; indikasi mismatch akuntansi/mata uang) — dikarantina",
                fcf,
                fatal=False,
            )
        elif ocf <= 0 and fcf > 0 and (ocf < 0 or fcf > 1e6):
            _quarantine(
                "fcf",
                f"FCF ({fcf:,.0f}) positif padahal OCF ({ocf:,.0f}) <= 0 (indikasi anomali arus kas/data) — dikarantina",
                fcf,
                fatal=True,
            )

    # 5. PBV < 0 atau PBV > 50 -> DATA_ERROR; PBV == 0 -> karantina
    pbv = _finite_float(clean.get("pbv"))
    if pbv is not None:
        if pbv < 0:
            _quarantine(
                "pbv",
                f"PBV {pbv:.2f}x negatif/nol (ekuitas bermasalah / anomali) — dikarantina dari skor valuasi",
                pbv,
                fatal=True,
            )
        elif pbv == 0:
            _quarantine(
                "pbv",
                f"PBV {pbv:.2f}x negatif/nol (ekuitas bermasalah / anomali) — dikarantina dari skor valuasi",
                pbv,
                fatal=False,
            )
        elif pbv > 50.0:
            _quarantine(
                "pbv",
                f"PBV {pbv:.2f}x ekstrem (> 50x; indikasi mismatch kurs / anomali data) — dikarantina dari skor valuasi",
                pbv,
                fatal=True,
            )

    # 6. EV/EBITDA < 0 padahal EBITDA > 0 -> DATA_ERROR
    ev_ebitda = _finite_float(clean.get("ev_ebitda"))
    ebitda = _finite_float(clean.get("ebitda"))
    if ev_ebitda is not None and ev_ebitda < 0 and ebitda is not None and ebitda > 0:
        _quarantine(
            "ev_ebitda",
            f"EV/EBITDA {ev_ebitda:.2f}x negatif padahal EBITDA positif ({ebitda:,.0f}) — indikasi anomali data (DATA_ERROR)",
            ev_ebitda,
            fatal=True,
        )

    # 7. Harga (price / close) <= 0 bila disuplai -> DATA_ERROR
    for px_field in ("price", "close"):
        if px_field in clean and clean.get(px_field) is not None:
            px_val = _finite_float(clean.get(px_field))
            if px_val is not None and px_val <= 0:
                _quarantine(
                    px_field,
                    f"Harga {px_field} ({px_val:g}) <= 0 tidak valid — indikasi anomali data (DATA_ERROR)",
                    px_val,
                    fatal=True,
                )

    # 8. ROE > 150% atau < -150% (pola absurd tambahan -> DATA_ERROR)
    roe_pct = normalize_roe(clean.get("roe"), unit=clean.get("roe_unit"))
    if roe_pct is not None and (roe_pct > 150.0 or roe_pct < -150.0):
        _quarantine(
            "roe",
            f"ROE {roe_pct:.1f}% ekstrem (di luar rentang -150%..+150%; indikasi ekuitas tipis / anomali) — dikarantina dari skor valuasi",
            roe_pct,
            fatal=True,
        )

    is_data_error = bool(prior_data_error or data_error_flags)
    clean["sanity_flags"] = sanity_flags
    clean["quarantined_fields"] = quarantined_fields
    clean["data_error_flags"] = data_error_flags
    clean["data_error"] = is_data_error
    clean["excluded"] = is_data_error
    clean["status"] = "DATA_ERROR" if is_data_error else "OK"
    if quarantined_raw:
        clean["quarantined_raw"] = quarantined_raw
    return clean


def crosscheck_fundamentals_eodhd(
    fund: dict | None,
    eodhd_fund: dict | None = None,
    *,
    tolerance_pct: float = 35.0,
    fetch_if_missing: bool = False,
) -> dict:
    """Bandingkan PER/PBV/ROE Yahoo vs EODHD untuk mendeteksi selisih agregator."""
    base = fund if isinstance(fund, dict) else {}
    ref = eodhd_fund
    if ref is None and fetch_if_missing and base.get("symbol"):
        eodhd_mod = _get_eodhd_module()
        if eodhd_mod is not None and callable(getattr(eodhd_mod, "fetch_fundamentals", None)):
            try:
                ref = eodhd_mod.fetch_fundamentals(str(base["symbol"]))
            except Exception:
                ref = None
        if ref is None:
            ref = datamod.fetch_eodhd_fundamentals(str(base["symbol"]))
    if not isinstance(ref, dict) or not ref:
        return {"checked": False, "discrepancies": [], "eodhd_metrics": {}}

    discrepancies: list[str] = []
    eodhd_metrics: dict[str, float] = {}
    pairs = (
        ("per", _finite_float(base.get("per")), _finite_float(ref.get("per")), "x"),
        ("pbv", _finite_float(base.get("pbv")), _finite_float(ref.get("pbv")), "x"),
        (
            "roe",
            normalize_roe(base.get("roe"), unit=base.get("roe_unit")),
            normalize_roe(ref.get("roe"), unit=ref.get("roe_unit")),
            "%",
        ),
    )
    for label, v_base, v_ref, suffix in pairs:
        if v_ref is not None:
            eodhd_metrics[label] = round(v_ref, 2)
        if v_base is None or v_ref is None or v_ref == 0:
            continue
        diff_pct = abs(v_base - v_ref) / abs(v_ref) * 100.0
        if diff_pct > tolerance_pct:
            discrepancies.append(
                f"{label.upper()} berbeda {diff_pct:.0f}% "
                f"(utama {v_base:.2f}{suffix} vs EODHD {v_ref:.2f}{suffix})"
            )
    return {
        "checked": True,
        "discrepancies": discrepancies,
        "eodhd_metrics": eodhd_metrics,
    }


def _disk_path(symbol: str) -> str | None:
    if not CACHE_DIR:
        return None
    clean = "".join(ch for ch in str(symbol or "").upper() if ch.isalnum() or ch in (".", "_", "-"))
    return os.path.join(CACHE_DIR, f"{clean}.json") if clean else None


def _disk_save(symbol: str, fields: dict) -> None:
    path = _disk_path(symbol)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        payload = {"ts": time.time(), "v": CACHE_VERSION, "fields": fields}
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _disk_load(symbol: str, max_age: float | None = None) -> tuple[dict, float] | None:
    path = _disk_path(symbol)
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict) or payload.get("v") != CACHE_VERSION:
            return None
        fields = payload.get("fields")
        if not isinstance(fields, dict):
            return None
        ts = float(payload.get("ts", 0))
        age = time.time() - ts
        if age < 0 or (max_age is not None and max_age >= 0 and age > max_age):
            return None
        return copy.deepcopy(fields), age
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _annotate_stale_cache(fields: dict, age_sec: float) -> dict:
    out = copy.deepcopy(fields)
    out["fund_stale"] = True
    out["fund_cache_age_sec"] = round(float(age_sec), 1)
    hrs = max(1, int(round(age_sec / 3600.0)))
    base_note = out.get("filing_note") or build_filing_note(out)
    out["filing_note"] = f"Cache lokal fundamental (~{hrs} jam lalu saat Yahoo gagal): {base_note}"
    return out


def _normalize_eodhd_fundamental(symbol: str, raw: dict) -> dict:
    """Konversi payload core.eodhd.fetch_fundamentals ke skema standar fundamental.py."""
    code = symbol.replace(".JK", "").upper()
    roe_val = normalize_roe(raw.get("roe"), unit=raw.get("roe_unit"))
    cr_val = raw.get("current_ratio") if raw.get("current_ratio") is not None else raw.get("cr")
    der_val = raw.get("debt_eq") if raw.get("debt_eq") is not None else raw.get("der")
    px_val = raw.get("close") if raw.get("close") is not None else raw.get("price")
    fields = {
        "_v": CACHE_VERSION,
        "source": "eodhd",
        "symbol": str(raw.get("symbol") or code).replace(".JK", "").upper(),
        "name": raw.get("name") or code,
        "sector": raw.get("sector"),
        "currency": normalize_currency(raw.get("currency")),
        "price_currency": normalize_currency(raw.get("price_currency") or "IDR"),
        "fx_usdidr": raw.get("fx_usdidr"),
        "close": px_val,
        "price": px_val,
        "market_cap": raw.get("market_cap"),
        "per": raw.get("per"),
        "pbv": raw.get("pbv"),
        "eps": raw.get("eps"),
        "div_yield": raw.get("div_yield"),
        "roe": roe_val,
        "roe_unit": "pct",
        "margin": raw.get("margin"),
        "debt_eq": der_val,
        "ocf": raw.get("ocf"),
        "fcf": raw.get("fcf"),
        "ebitda": raw.get("ebitda"),
        "net_income": raw.get("net_income"),
        "total_cash": raw.get("total_cash"),
        "total_debt": raw.get("total_debt"),
        "current_ratio": cr_val,
        "payout_ratio": raw.get("payout_ratio"),
        "ev_ebitda": raw.get("ev_ebitda"),
        "as_of": raw.get("as_of"),
        "filing_date": raw.get("filing_date"),
        "rev_trend": raw.get("rev_trend"),
        "profit_trend": raw.get("profit_trend"),
    }
    fields["filing_note"] = build_filing_note(fields)
    return fields


def fetch_fundamentals(ticker: str) -> dict | None:
    """Return dict fundamental (EODHD primary bila tersedia, fallback Yahoo + cache 6 jam)."""
    symbol = datamod.normalize_ticker(ticker)
    if _FUND_TTL > 0:
        with _fund_lock:
            hit = _fund_cache.get(symbol)
            if hit and time.time() - hit[0] < _FUND_TTL:
                return copy.deepcopy(hit[1])
        disk_fresh = _disk_load(symbol, max_age=float(_FUND_TTL))
        if disk_fresh is not None:
            cached_fields, _age = disk_fresh
            with _fund_lock:
                _fund_cache[symbol] = (time.time(), copy.deepcopy(cached_fields))
            return copy.deepcopy(cached_fields)

    fields = None
    eodhd_mod = _get_eodhd_module()
    use_eodhd = False
    if eodhd_mod is not None and callable(getattr(eodhd_mod, "has_api_key", None)):
        try:
            use_eodhd = bool(eodhd_mod.has_api_key())
        except Exception:
            use_eodhd = False

    if use_eodhd and callable(getattr(eodhd_mod, "fetch_fundamentals", None)):
        eod_raw = None
        try:
            eod_raw = eodhd_mod.fetch_fundamentals(symbol)
        except Exception:
            eod_raw = None
        if isinstance(eod_raw, dict) and eod_raw:
            eod_norm = _normalize_eodhd_fundamental(symbol, eod_raw)
            cross_warnings: list[str] = []
            if not datamod.is_yahoo_cooled_down():
                try:
                    yf_raw = _fetch_yahoo_raw(symbol)
                    if isinstance(yf_raw, dict) and yf_raw:
                        cross_warnings = compare_fundamental_sources(
                            eod_norm, yf_raw, threshold_pct=5.0,
                        )
                except Exception as exc:
                    if datamod.is_rate_limit_error(exc):
                        datamod.mark_yahoo_rate_limited(exc)
            eod_norm["cross_source_warnings"] = cross_warnings
            fields = sanity_check_fundamentals(eod_norm)

    if fields is None:
        if datamod.is_yahoo_cooled_down():
            stale_hit = _disk_load(symbol, max_age=float(_STALE_MAX_SEC))
            return _annotate_stale_cache(*stale_hit) if stale_hit is not None else None
        try:
            fields = _fetch_uncached(symbol)
        except Exception as exc:
            is_rl = datamod.is_rate_limit_error(exc)
            if is_rl:
                datamod.mark_yahoo_rate_limited(exc)
            stale_hit = _disk_load(symbol, max_age=float(_STALE_MAX_SEC))
            if stale_hit is not None:
                return _annotate_stale_cache(*stale_hit)
            if is_rl:
                return None
            raise

    if fields is not None:
        if _FUND_TTL > 0:
            with _fund_lock:
                _fund_cache[symbol] = (time.time(), copy.deepcopy(fields))
        _disk_save(symbol, fields)
        return fields

    stale_hit = _disk_load(symbol, max_age=float(_STALE_MAX_SEC))
    return _annotate_stale_cache(*stale_hit) if stale_hit is not None else None


def fetch_cached_fundamentals(ticker: str, max_age: float | None = None) -> dict | None:
    """Ambil fundamental hanya dari cache memori/disk tanpa panggilan jaringan."""
    symbol = datamod.normalize_ticker(ticker)
    with _fund_lock:
        hit = _fund_cache.get(symbol)
        if hit:
            age = time.time() - hit[0]
            if max_age is None or age <= max_age:
                return copy.deepcopy(hit[1])
    disk_hit = _disk_load(symbol, max_age=max_age)
    if disk_hit is not None:
        return copy.deepcopy(disk_hit[0])
    return None


def clear_cache():
    """Kosongkan cache fundamental (dipakai test / manual)."""
    with _fund_lock:
        _fund_cache.clear()



_FX_CACHE: dict[str, tuple[float, float]] = {}


def _get_usdidr_rate(fallback: float = 18364.0) -> float:
    """Ambil kurs USD/IDR dari Yahoo (cache 1 jam, fallback konservatif bila offline)."""
    now = time.time()
    cached = _FX_CACHE.get("USDIDR")
    if cached and (now - cached[0]) < 3600:
        return cached[1]
    rate = None
    try:
        hist = yf.Ticker("USDIDR=X").history(period="5d")
        if hist is not None and not hist.empty and "Close" in hist.columns:
            v = _finite_float(hist["Close"].dropna().iloc[-1])
            if v is not None and 10000.0 <= v <= 30000.0:
                rate = v
    except Exception:
        pass
    final = rate if rate is not None else fallback
    _FX_CACHE["USDIDR"] = (now, final)
    return final



def load_corp_action_override(symbol: str | None) -> dict | None:
    """Muat catatan aksi korporasi & rasio bank terverifikasi dari data/corp_action_overrides.json."""
    if not symbol:
        return None
    code = str(symbol).strip().upper().replace(".JK", "")
    p = Path(__file__).resolve().parent.parent / "data" / "corp_action_overrides.json"
    if not p.is_file():
        return None
    try:
        import json
        raw = json.loads(p.read_text(encoding="utf-8"))
        val = raw.get(code)
        return val if isinstance(val, dict) else None
    except Exception:
        return None


def _fetch_yahoo_raw(symbol: str) -> dict | None:
    yft = yf.Ticker(symbol)
    info = yft.info or {}

    def g(*keys):
        for k in keys:
            v = info.get(k)
            if v is not None:
                return v
        return None

    # Disambiguasi dividendYield Yahoo: versi baru mengirim 0.85 untuk 0.85%,
    # padahal trailingAnnualDividendYield tetap fraksi (0.0085).
    dy_raw = _finite_float(g("dividendYield"))
    trail_dy = _finite_float(g("trailingAnnualDividendYield"))
    if dy_raw is None:
        dy_val = trail_dy
    elif 0 < dy_raw < 1.0 and trail_dy is not None and 0 < trail_dy < dy_raw / 10.0:
        dy_val = dy_raw / 100.0
    else:
        dy_val = dy_raw

    raw_roe = _finite_float(g("returnOnEquity"))
    roe_pct = raw_roe * 100.0 if raw_roe is not None else None
    fin_currency = normalize_currency(g("financialCurrency", "currency"))
    px_currency = normalize_currency(g("currency"))
    raw_pbv = _finite_float(g("priceToBook"))
    fx_usdidr = None
    if fin_currency == "USD" and px_currency == "IDR":
        fx_usdidr = _get_usdidr_rate()
        if raw_pbv is not None and raw_pbv > 100.0:
            bvps = _finite_float(g("bookValue"))
            cur_px = _finite_float(g("currentPrice", "regularMarketPrice"))
            if bvps is not None and bvps > 0 and cur_px is not None and cur_px > 0:
                raw_pbv = round(cur_px / (bvps * fx_usdidr), 4)
            else:
                raw_pbv = round(raw_pbv / fx_usdidr, 4)

    cur_px = _finite_float(g("currentPrice", "regularMarketPrice"))
    fields = {
        "_v": CACHE_VERSION,
        "source": "yfinance",
        "symbol": symbol.replace(".JK", "").upper(),
        "name": g("longName", "shortName") or symbol.replace(".JK", ""),
        "sector": g("sector", "industry"),
        "currency": fin_currency,
        "price_currency": px_currency,
        "fx_usdidr": fx_usdidr,
        "close": cur_px,
        "price": cur_px,
        "market_cap": g("marketCap"),
        "per": _finite_float(g("trailingPE")),
        "pbv": raw_pbv,
        "eps": _finite_float(g("trailingEps")),
        "div_yield": dy_val,
        "roe": roe_pct,
        "roe_unit": "pct",
        "margin": _finite_float(g("profitMargins")),
        "debt_eq": _finite_float(g("debtToEquity")),
        "ocf": _finite_float(g("operatingCashflow")),
        "fcf": _finite_float(g("freeCashflow")),
        "ebitda": _finite_float(g("ebitda")),
        "net_income": _finite_float(g("netIncomeToCommon")),
        "total_cash": _finite_float(g("totalCash")),
        "total_debt": _finite_float(g("totalDebt")),
        "current_ratio": _finite_float(g("currentRatio")),
        "payout_ratio": _finite_float(g("payoutRatio")),
        "ev_ebitda": _finite_float(g("enterpriseToEbitda")),
    }
    if all(fields[k] is None for k in ("per", "pbv", "div_yield", "roe")):
        return None

    # [P3] tren 4 kuartal terakhir: pendapatan & laba bersih (quarterly financials)
    fields["as_of"] = None
    fields["rev_trend"] = None   # [(kuartal, revenue), ...] terbaru di akhir
    fields["profit_trend"] = None
    try:
        qs = yft.quarterly_income_stmt
        if qs is not None and len(qs.columns) >= 2:
            # urutkan kronologis — Yahoo kadang kirim kolom tidak berurutan
            cols = sorted(qs.columns, key=lambda q: str(q))
            rev_row = None
            profit_row = None
            for key in ("Total Revenue", "Operating Revenue", "Revenues"):
                if key in qs.index:
                    rev_row = qs.loc[key, cols]
                    break
            for key in ("Net Income Common Stockholders", "Net Income",
                        "Net Income Including Noncontrolling Interests"):
                if key in qs.index:
                    profit_row = qs.loc[key, cols]
                    break
            def _q_label(q) -> str:
                if hasattr(q, "quarter") and hasattr(q, "year"):
                    return f"Q{q.quarter} {q.year}"
                return str(q)[:10]

            def _series(row, n=4):
                if row is None:
                    return None
                s = row.dropna()
                if len(s) == 0:
                    return None
                s = s.iloc[-n:]
                labels = [_q_label(q) for q in s.index]
                return [(lbl, float(v)) for lbl, v in zip(labels, s.values, strict=True) if _finite_float(v) is not None]
            fields["rev_trend"] = _series(rev_row)
            fields["profit_trend"] = _series(profit_row)
            last_q = max((q for q in qs.columns if hasattr(q, "quarter")), default=None)
            fields["as_of"] = f"Q{last_q.quarter} {last_q.year}" if last_q else None
    except Exception:
        pass  # tren tak tersedia → dikatakan jujur di laporan
    raw_key_map = {
        "per": "trailingPE",
        "pbv": "priceToBook",
        "eps": "trailingEps",
        "div_yield": "dividendYield",
        "roe": "returnOnEquity",
        "margin": "profitMargins",
        "debt_eq": "debtToEquity",
        "ocf": "operatingCashflow",
        "fcf": "freeCashflow",
        "net_income": "netIncomeToCommon",
        "total_cash": "totalCash",
        "total_debt": "totalDebt",
        "current_ratio": "currentRatio",
        "payout_ratio": "payoutRatio",
        "ev_ebitda": "enterpriseToEbitda",
        "market_cap": "marketCap",
    }
    for field_name, info_key in raw_key_map.items():
        raw_val = info.get(info_key)
        if _is_non_finite_number(raw_val) and fields.get(field_name) is None:
            fields[field_name] = raw_val
    fields["filing_note"] = build_filing_note(fields)
    return fields


def _fetch_uncached(symbol: str) -> dict | None:
    fields = _fetch_yahoo_raw(symbol)
    if fields is None:
        return None
    return sanity_check_fundamentals(fields)


def analyze_cashflow_quality(f: dict | None) -> dict:
    """Audit forensik arus kas, neraca & jebakan dividen (offline).

    Mengikuti disiplin sektor BEI: bank/asuransi/keuangan tidak dinilai
    dengan aturan FCF, OCF/laba, atau current ratio manufaktur karena
    DPK & penyaluran kredit mendistorsi arus kas operasi. Bagian yang
    datanya kosong tidak diisi nol dan tidak dianggap negatif.
    """
    raw = sanity_check_fundamentals(f)
    sanity_flags = list(raw.get("sanity_flags") or [])
    fin_sector = is_financial_sector(raw.get("sector"))
    ocf = _finite_float(raw.get("ocf"))
    fcf = _finite_float(raw.get("fcf"))
    net_income = _finite_float(raw.get("net_income"))
    total_cash = _finite_float(raw.get("total_cash"))
    total_debt = _finite_float(raw.get("total_debt"))
    current_ratio = _finite_float(raw.get("current_ratio"))
    payout = normalize_payout(raw.get("payout_ratio"))
    div_yield = normalize_div_yield(raw.get("div_yield"))

    has_any = any(
        v is not None
        for v in (ocf, fcf, total_cash, total_debt, current_ratio, payout)
    )
    filing_note = build_filing_note(raw)
    if not has_any:
        return {
            "available": False,
            "fin_sector": fin_sector,
            "ocf": None,
            "fcf": None,
            "net_cash": None,
            "ocf_to_ni": None,
            "current_ratio": None,
            "payout_pct": None,
            "flags": [],
            "strengths": [],
            "forensic_flags": [],
            "forensic_penalty": 0,
            "sanity_flags": sanity_flags,
            "filing_note": filing_note,
        }

    flags: list[str] = []
    strengths: list[str] = []
    forensic_flags: list[str] = []
    raw_penalty = 0
    ocf_to_ni = None
    net_cash = (
        round(total_cash - total_debt)
        if (total_cash is not None and total_debt is not None)
        else None
    )

    if not fin_sector:
        if ocf is not None and net_income is not None and net_income > 0:
            ocf_to_ni = round(ocf / net_income, 2)
            if ocf < 0:
                flags.append(
                    "Arus kas operasi negatif (OCF < 0) meski laba positif — "
                    "waspada kualitas laba akrual"
                )
                forensic_flags.append("ocf_negatif_vs_laba")
                raw_penalty += 25
            elif ocf_to_ni < 0.7:
                flags.append(
                    f"Konversi kas lemah (OCF {ocf_to_ni:.2f}× laba bersih)"
                )
                forensic_flags.append("konversi_kas_lemah")
                raw_penalty += 15
            elif ocf_to_ni >= 1.0:
                strengths.append(
                    f"Laba didukung kas nyata (OCF {ocf_to_ni:.2f}× laba bersih)"
                )
        elif ocf is not None and ocf < 0:
            flags.append("Arus kas operasi (OCF) negatif")
            forensic_flags.append("ocf_negatif")
            raw_penalty += 15

        if fcf is not None:
            if fcf < 0:
                flags.append(
                    "Free cash flow (FCF) negatif (arus kas tersedot operasi/capex)"
                )
                forensic_flags.append("fcf_negatif")
                raw_penalty += 15
            elif fcf > 0:
                strengths.append("Free cash flow (FCF) positif")

        if net_cash is not None:
            if net_cash > 0:
                strengths.append("Posisi kas bersih positif (kas > utang)")
            elif (total_cash <= 0 and total_debt > 0) or (
                total_cash > 0 and total_debt > total_cash * 2.0
            ):
                flags.append("Utang lebih dari 2× kas yang tersedia")
                forensic_flags.append("utang_gt_2x_kas")
                raw_penalty += 15

        if current_ratio is not None:
            if current_ratio < 1.0:
                flags.append(
                    f"Current ratio {current_ratio:.2f}× (< 1,0×) — "
                    "likuiditas jangka pendek ketat"
                )
                forensic_flags.append("current_ratio_lt_1")
                raw_penalty += 12
            elif current_ratio >= 1.5:
                strengths.append(f"Current ratio sehat ({current_ratio:.2f}×)")

    if payout is not None and payout > 100.0:
        flags.append(
            f"Rasio pembagian dividen {payout:.0f}% (> 100% laba) — "
            "risiko dividen tidak berkelanjutan"
        )
        forensic_flags.append("payout_gt_100")
        raw_penalty += 20
    elif (
        not fin_sector
        and div_yield is not None and div_yield >= 5.0
        and fcf is not None and fcf < 0
    ):
        flags.append(
            f"Yield dividen {div_yield:.1f}% tapi FCF negatif — "
            "waspada dividend trap"
        )
        forensic_flags.append("dividend_trap_fcf_negatif")
        raw_penalty += 15

    forensic_penalty = min(90, raw_penalty)

    return {
        "available": True,
        "fin_sector": fin_sector,
        "ocf": ocf,
        "fcf": fcf,
        "net_cash": net_cash,
        "ocf_to_ni": ocf_to_ni,
        "current_ratio": current_ratio,
        "payout_pct": round(payout, 1) if payout is not None else None,
        "flags": flags,
        "strengths": strengths,
        "forensic_flags": forensic_flags,
        "forensic_penalty": forensic_penalty,
        "sanity_flags": sanity_flags,
        "filing_note": filing_note,
    }



# Patokan median kasar PER & PBV per sektor BEI untuk konteks valuasi relatif.
SECTOR_BENCHMARKS: dict[str, tuple[float, float]] = {
    "financial services": (12.0, 1.8),
    "energy": (9.0, 1.4),
    "basic materials": (14.0, 1.6),
    "consumer defensive": (18.0, 3.0),
    "consumer cyclical": (16.0, 2.0),
    "communication services": (16.0, 2.4),
    "industrials": (12.0, 1.5),
    "healthcare": (22.0, 3.5),
    "real estate": (12.0, 0.9),
    "utilities": (14.0, 1.5),
    "technology": (25.0, 3.0),
}


def compute_fcf_yield(f: dict | None) -> float | None:
    """FCF Yield (%) = Free Cash Flow / Market Cap × 100 (ditolak bila beda mata uang USD vs IDR)."""
    raw = f or {}
    fin_cur = normalize_currency(raw.get("currency"))
    px_cur = normalize_currency(raw.get("price_currency")) if raw.get("price_currency") else "IDR"
    fx = _finite_float(raw.get("fx_usdidr"))
    fcf = _finite_float(raw.get("fcf"))
    if fin_cur.upper() != "TIDAK TERSEDIA" and px_cur.upper() != "TIDAK TERSEDIA" and fin_cur.upper() != px_cur.upper():
        if fin_cur.upper() == "USD" and px_cur.upper() == "IDR" and fx is not None and fx > 0 and fcf is not None:
            fcf = fcf * fx
        else:
            return None
    mcap = _finite_float(raw.get("market_cap"))
    if fcf is None or mcap is None or mcap <= 0:
        return None
    return round(fcf / mcap * 100.0, 2)


def compute_altman_z(f: dict | None) -> dict:
    """Altman Z-Score untuk deteksi risiko distress emiten non-keuangan (Fase 3b).

    Tidak berlaku untuk sektor keuangan/bank/asuransi. Bagian data yang kosong
    tidak diisi nol; bila komponen utama tidak lengkap, kembalikan `available: False`.
    """
    raw = f or {}
    if is_financial_sector(raw.get("sector")):
        return {
            "available": False,
            "applicable": False,
            "score": None,
            "zone": "TIDAK BERLAKU",
            "method": None,
            "note": "Altman Z-Score tidak berlaku untuk sektor perbankan/keuangan.",
        }

    ta = _finite_float(raw.get("total_assets"))
    tl = _finite_float(raw.get("total_liabilities"))
    wc = _finite_float(raw.get("working_capital"))
    re_val = _finite_float(raw.get("retained_earnings"))
    ebit = _finite_float(raw.get("ebit"))
    mcap = _finite_float(raw.get("market_cap"))
    rev = _finite_float(raw.get("revenue"))

    if (
        ta is not None and ta > 0
        and tl is not None and tl > 0
        and wc is not None
        and re_val is not None
        and ebit is not None
        and mcap is not None and mcap >= 0
        and rev is not None and rev >= 0
    ):
        x1 = wc / ta
        x2 = re_val / ta
        x3 = ebit / ta
        x4 = mcap / tl
        x5 = rev / ta
        z = round(1.2 * x1 + 1.4 * x2 + 3.3 * x3 + 0.6 * x4 + 1.0 * x5, 2)
        if z > 2.99:
            zone = "AMAN"
        elif z >= 1.81:
            zone = "ABU-ABU"
        else:
            zone = "DISTRESS"
        return {
            "available": True,
            "applicable": True,
            "score": z,
            "zone": zone,
            "method": "altman_z_full",
            "note": f"Altman Z-Score {z:.2f} ({zone}; batas aman >2,99, distress <1,81).",
        }

    # Proxy Altman Z'' (emerging market) hanya bila 4 rasio minimal tersedia
    equity = _finite_float(raw.get("total_equity"))
    if (
        ta is not None and ta > 0
        and tl is not None and tl > 0
        and wc is not None
        and re_val is not None
        and ebit is not None
        and equity is not None
    ):
        x1 = wc / ta
        x2 = re_val / ta
        x3 = ebit / ta
        x4 = equity / tl
        z = round(3.25 + 6.56 * x1 + 3.26 * x2 + 6.72 * x3 + 1.05 * x4, 2)
        if z > 5.85:
            zone = "AMAN"
        elif z >= 4.15:
            zone = "ABU-ABU"
        else:
            zone = "DISTRESS"
        return {
            "available": True,
            "applicable": True,
            "score": z,
            "zone": zone,
            "method": "altman_z_em_proxy",
            "note": f"Altman Z'' EM {z:.2f} ({zone}; batas aman >5,85, distress <4,15).",
        }

    return {
        "available": False,
        "applicable": True,
        "score": None,
        "zone": "TIDAK TERSEDIA",
        "method": None,
        "note": "Komponen neraca Altman Z-Score (total aset/liabilitas/EBIT/modal kerja) belum lengkap.",
    }


def fair_value_range(f: dict | None, price: float | None = None) -> dict:
    """Rentang Nilai Wajar Bear / Base / Bull berbasis patokan PER & PBV sektor (Fase 3b).

    Menampilkan rentang (bukan angka tunggal kaku) dengan band ±25% di sekitar
    median sektor BEI. Mengembalikan `available: False` bila EPS/BVPS/harga tidak cukup.
    """
    raw = f or {}
    px = _finite_float(price if price is not None else raw.get("price"))
    per = _finite_float(raw.get("per"))
    pbv = _finite_float(raw.get("pbv"))
    eps = _finite_float(raw.get("eps"))
    bvps = _finite_float(raw.get("bvps"))
    if eps is None and px is not None and px > 0 and per is not None and per > 0:
        eps = px / per
    if bvps is None and px is not None and px > 0 and pbv is not None and pbv > 0:
        bvps = px / pbv

    sec = str(raw.get("sector") or "").strip().lower()
    bench_per, bench_pbv, sec_key = 12.0, 1.5, "default"
    for key, pair in SECTOR_BENCHMARKS.items():
        if key in sec:
            sec_key, bench_per, bench_pbv = key, float(pair[0]), float(pair[1])
            break

    bases: list[float] = []
    methods: list[str] = []
    if eps is not None and eps > 0:
        bases.append(eps * bench_per)
        methods.append(f"PER sektor {bench_per:.0f}x")
    if bvps is not None and bvps > 0:
        roe = normalize_roe(raw.get("roe"), unit=raw.get("roe_unit"))
        # Penyesuaian residual income ringan bila ROE jauh di atas/bawah hurdle 12%
        pbv_mult = bench_pbv
        if roe is not None and roe > 0:
            pbv_mult = max(0.5, min(bench_pbv * 1.6, bench_pbv * (roe / 12.0) ** 0.5))
        bases.append(bvps * pbv_mult)
        methods.append(f"PBV sektor ~{pbv_mult:.1f}x")

    if not bases:
        return {
            "available": False,
            "sector": sec_key,
            "bear": None,
            "base": None,
            "bull": None,
            "mos_base_pct": None,
            "methods": [],
            "note": "EPS & BVPS tidak tersedia — rentang Nilai Wajar tidak dapat dihitung.",
        }

    base_fv = sum(bases) / len(bases)
    bear_fv = round(base_fv * 0.75, 2)
    bull_fv = round(base_fv * 1.25, 2)
    base_fv = round(base_fv, 2)
    mos_pct = round(((base_fv - px) / base_fv) * 100.0, 1) if (px is not None and px > 0 and base_fv > 0) else None
    return {
        "available": True,
        "sector": sec_key,
        "bear": bear_fv,
        "base": base_fv,
        "bull": bull_fv,
        "mos_base_pct": mos_pct,
        "methods": methods,
        "note": f"Rentang wajar ({', '.join(methods)}): Rp{bear_fv:,.0f}–Rp{bull_fv:,.0f} (Base Rp{base_fv:,.0f}).",
    }


def sector_relative_valuation(f: dict | None) -> dict | None:
    """Bandingkan PER & PBV emiten terhadap patokan sektor BEI."""
    raw = f or {}
    sec = str(raw.get("sector") or "").strip().lower()
    if not sec:
        return None
    bench = None
    for key, pair in SECTOR_BENCHMARKS.items():
        if key in sec:
            bench = (key, pair[0], pair[1])
            break
    if bench is None:
        return None
    sec_key, bench_per, bench_pbv = bench
    per = _finite_float(raw.get("per"))
    pbv = _finite_float(raw.get("pbv"))
    out: dict = {"sector": sec_key, "bench_per": bench_per, "bench_pbv": bench_pbv}
    if per is not None and per > 0:
        out["per_diff_pct"] = round((per / bench_per - 1.0) * 100.0, 1)
    if pbv is not None and pbv > 0:
        out["pbv_diff_pct"] = round((pbv / bench_pbv - 1.0) * 100.0, 1)
    return out if ("per_diff_pct" in out or "pbv_diff_pct" in out) else None


def analyze_quarterly_trend(f: dict | None) -> dict:
    """Evaluasi momentum pendapatan & laba 2–4 kuartal terakhir (offline, jujur bila NA)."""
    raw = f or {}
    rev_raw = raw.get("rev_trend") or []
    prof_raw = raw.get("profit_trend") or []

    def _vals(series) -> list[float]:
        out: list[float] = []
        for item in series:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                v = _finite_float(item[1])
                if v is not None:
                    out.append(v)
        return out

    revs = _vals(rev_raw)
    profs = _vals(prof_raw)
    if len(revs) < 2 and len(profs) < 2:
        return {
            "available": False,
            "flags": [],
            "strengths": [],
            "forensic_flags": [],
            "penalty": 0,
            "rev_growth_pct": None,
            "profit_growth_pct": None,
        }

    flags: list[str] = []
    strengths: list[str] = []
    forensic_flags: list[str] = []
    penalty = 0
    rev_growth_pct = None
    profit_growth_pct = None

    if len(profs) >= 2:
        first_p, last_p = profs[0], profs[-1]
        if first_p > 0:
            profit_growth_pct = round((last_p - first_p) / abs(first_p) * 100.0, 1)
        declines = sum(1 for i in range(1, len(profs)) if profs[i] < profs[i - 1])
        if last_p < 0:
            flags.append("Kuartal terakhir mencatat rugi bersih — waspada tren laba memburuk")
            forensic_flags.append("kuartal_terakhir_rugi")
            penalty += 20
        elif declines >= 2 and last_p < first_p:
            flags.append(f"Laba kuartalan menyusut beruntun ({len(profs)}Q terakhir)")
            forensic_flags.append("laba_turun_beruntun")
            penalty += 10
        elif all(p > 0 for p in profs) and last_p > first_p * 1.05 and profs[-1] >= profs[-2]:
            pct_str = f" ({profit_growth_pct:+.0f}%)" if profit_growth_pct is not None else ""
            strengths.append(f"Laba kuartalan tumbuh konsisten{pct_str}")

    if len(revs) >= 2:
        first_r, last_r = revs[0], revs[-1]
        if first_r > 0:
            rev_growth_pct = round((last_r - first_r) / abs(first_r) * 100.0, 1)
        declines_r = sum(1 for i in range(1, len(revs)) if revs[i] < revs[i - 1])
        if declines_r >= 2 and last_r < first_r:
            flags.append(f"Pendapatan kuartalan menyusut beruntun ({len(revs)}Q terakhir)")
            forensic_flags.append("pendapatan_menyusut")
            penalty += 5
        elif all(r > 0 for r in revs) and last_r > first_r * 1.05 and revs[-1] >= revs[-2]:
            pct_str = f" ({rev_growth_pct:+.0f}%)" if rev_growth_pct is not None else ""
            strengths.append(f"Pendapatan kuartalan tumbuh konsisten{pct_str}")

    return {
        "available": True,
        "flags": flags,
        "strengths": strengths,
        "forensic_flags": forensic_flags,
        "penalty": min(30, penalty),
        "rev_growth_pct": rev_growth_pct,
        "profit_growth_pct": profit_growth_pct,
    }


def compute_quality_gate(
    f: dict | None,
    *,
    ov: dict | None = None,
    cf: dict | None = None,
    qt: dict | None = None,
) -> dict:
    """Gerbang kualitas fundamental terpisah: Skor Bank 6 Poin vs Piotroski F-Score (hingga 9 Poin).

    Jujur terhadap data: hanya menghitung kriteria yang metriknya benar-benar tersedia,
    dan melaporkan `passed / evaluated` (serta `max_score`) tanpa mengarang angka kosong.
    """
    if not isinstance(f, dict) or not f:
        return {
            "mode": "unknown",
            "title": "Gerbang Kualitas",
            "passed": 0,
            "evaluated": 0,
            "max_score": 0,
            "label": "DATA TERBATAS",
            "checks": [],
        }

    fin = is_financial_sector(f.get("sector"))
    if fin:
        br = (ov or {}).get("bank_ratios") or {}
        roe = _finite_float(br.get("roe_pct"))
        if roe is None:
            roe = normalize_roe(f.get("roe"), unit=f.get("roe_unit"))
        nim = _finite_float(br.get("nim_pct"))
        npl = _finite_float(br.get("npl_gross_pct"))
        if npl is None:
            npl = _finite_float(br.get("npf_gross_pct"))
        llc = _finite_float(br.get("llc_pct"))
        car = _finite_float(br.get("car_pct"))
        casa = _finite_float(br.get("casa_pct"))

        raw_specs = [
            ("ROE > 12%", roe, lambda x: x > 12.0, lambda x: f"{x:.1f}%"),
            ("NIM > 4%", nim, lambda x: x > 4.0, lambda x: f"{x:.2f}%"),
            ("NPL/NPF Gross < 3%", npl, lambda x: x < 3.0, lambda x: f"{x:.2f}%"),
            ("Coverage (LLC) > 150%", llc, lambda x: x > 150.0, lambda x: f"{x:.0f}%"),
            ("CAR > 15%", car, lambda x: x > 15.0, lambda x: f"{x:.1f}%"),
            ("CASA > 50%", casa, lambda x: x > 50.0, lambda x: f"{x:.1f}%"),
        ]
        checks = []
        passed = 0
        evaluated = 0
        for name, val, pred, fmt in raw_specs:
            if val is None:
                checks.append({"name": name, "status": "na", "value": "n/a"})
            else:
                ok = bool(pred(val))
                evaluated += 1
                if ok:
                    passed += 1
                checks.append({"name": name, "status": "ok" if ok else "fail", "value": fmt(val)})
        ratio = (passed / evaluated) if evaluated > 0 else 0.0
        if evaluated < 2:
            lbl = "DATA TERBATAS"
        elif ratio >= 0.80:
            lbl = "KUAT"
        elif ratio >= 0.60:
            lbl = "SEDANG"
        else:
            lbl = "LEMAH"
        return {
            "mode": "bank",
            "title": "Skor Kualitas Bank (6 Poin)",
            "passed": passed,
            "evaluated": evaluated,
            "max_score": 6,
            "label": lbl,
            "checks": checks,
        }

    # Jalur A: Non-Keuangan — Piotroski F-Score adaptif (komponen terukur)
    cf_d = cf if isinstance(cf, dict) else analyze_cashflow_quality(f)
    qt_d = qt if isinstance(qt, dict) else analyze_quarterly_trend(f)
    ni = _finite_float(f.get("net_income"))
    ocf = _finite_float(f.get("operating_cashflow"))
    fcf = _finite_float(f.get("free_cashflow"))
    roe = normalize_roe(f.get("roe"), unit=f.get("roe_unit"))
    margin = normalize_margin(f.get("margin"))
    der = normalize_der(f.get("der"))
    cr = _finite_float(f.get("current_ratio"))
    rev_g = _finite_float(qt_d.get("rev_growth_pct"))
    prof_g = _finite_float(qt_d.get("profit_growth_pct"))
    ocf_ni = _finite_float(cf_d.get("ocf_to_ni"))

    specs_nonfin = [
        ("Laba bersih positif", ni if ni is not None else roe, lambda x: x > 0, lambda x: "positif" if x > 0 else "rugi"),
        ("Arus kas operasi (OCF) > 0", ocf, lambda x: x > 0, lambda x: "positif" if x > 0 else "negatif"),
        ("Kualitas laba (OCF ≥ Laba)", ocf_ni, lambda x: x >= 1.0, lambda x: f"{x:.2f}x"),
        ("Free Cash Flow (FCF) > 0", fcf, lambda x: x > 0, lambda x: "positif" if x > 0 else "negatif"),
        ("Leverage terkendali (DER ≤ 100%)", der, lambda x: x <= 100.0, lambda x: f"{x:.0f}%"),
        ("Likuiditas (Current Ratio ≥ 1,0x)", cr, lambda x: x >= 1.0, lambda x: f"{x:.2f}x"),
        ("Margin bersih sehat (≥ 8%)", margin, lambda x: x >= 8.0, lambda x: f"{x:.1f}%"),
        ("Pertumbuhan pendapatan 4Q > 0%", rev_g, lambda x: x > 0, lambda x: f"{x:+.1f}%"),
        ("Pertumbuhan laba 4Q > 0%", prof_g, lambda x: x > 0, lambda x: f"{x:+.1f}%"),
    ]
    checks = []
    passed = 0
    evaluated = 0
    for name, val, pred, fmt in specs_nonfin:
        if val is None:
            checks.append({"name": name, "status": "na", "value": "n/a"})
        else:
            ok = bool(pred(val))
            evaluated += 1
            if ok:
                passed += 1
            checks.append({"name": name, "status": "ok" if ok else "fail", "value": fmt(val)})
    ratio = (passed / evaluated) if evaluated > 0 else 0.0
    if evaluated < 3:
        lbl = "DATA TERBATAS"
    elif ratio >= 0.75:
        lbl = "KUAT"
    elif ratio >= 0.50:
        lbl = "SEDANG"
    else:
        lbl = "LEMAH"
    return {
        "mode": "piotroski",
        "title": "Piotroski F-Score (9 Poin)",
        "passed": passed,
        "evaluated": evaluated,
        "max_score": 9,
        "label": lbl,
        "checks": checks,
    }


def score_fundamentals(f: dict | None) -> dict:
    """Skor valuasi -100..+100 lewat poin per aspek (heuristik standar)."""
    f = sanity_check_fundamentals(f or {})
    sanity_flags = list(f.get("sanity_flags") or [])
    quarantined_fields = list(f.get("quarantined_fields") or [])
    data_error_flags = list(f.get("data_error_flags") or [])
    cross_source_warnings = list(f.get("cross_source_warnings") or [])
    is_data_error = bool(f.get("data_error") or data_error_flags)

    if is_data_error:
        cf = analyze_cashflow_quality(f)
        qt = analyze_quarterly_trend(f)
        ov = f.get("corp_override") or load_corp_action_override(f.get("symbol"))
        ov_flags = list((ov or {}).get("corp_action_flags") or [])
        verdicts_err: list[str] = [
            "🚫 DATA_ERROR: Emiten dikecualikan dari skor fundamental karena anomali data."
        ]
        for sflg in sanity_flags:
            verdicts_err.append(f"⚠️ Anomali data: {sflg}")
        for w_cs in cross_source_warnings:
            verdicts_err.append(f"⚠️ {w_cs}")
        filing_note = cf.get("filing_note") or build_filing_note(f)
        return {
            "score": None,
            "pct": None,
            "base_pct": 0,
            "status": "DATA_ERROR",
            "data_error": True,
            "excluded": True,
            "label": "DATA_ERROR",
            "emoji": "🚫",
            "notes": verdicts_err,
            "forensic": cf,
            "quarterly": qt,
            "quality_gate": compute_quality_gate(f, ov=ov, cf=cf, qt=qt),
            "altman_z": compute_altman_z(f),
            "fair_value_range": fair_value_range(f),
            "forensic_penalty": 0,
            "forensic_flags": list(cf.get("forensic_flags") or []) + list(qt.get("forensic_flags") or []) + (["corp_action_override"] if ov_flags else []),
            "sanity_flags": sanity_flags,
            "data_error_flags": data_error_flags,
            "quarantined_fields": quarantined_fields,
            "cross_source_warnings": cross_source_warnings,
            "corp_override": ov,
            "currency": normalize_currency(f.get("currency")),
            "filing_note": filing_note,
            "sector_rel": sector_relative_valuation(f),
            "fcf_yield": compute_fcf_yield(f),
            "ev_ebitda": _finite_float(f.get("ev_ebitda")),
        }

    points: list[float] = []
    verdicts: list[str] = []

    per = _finite_float(f.get("per"))
    if per is not None:
        if per < 0:
            points.append(-15); verdicts.append("🔴 PER negatif (labanya rugi)")
        elif per < 10:
            points.append(15); verdicts.append(f"🟢 PER {per:.1f} — murah")
        elif per < 20:
            points.append(8); verdicts.append(f"🟡 PER {per:.1f} — wajar")
        elif per < 35:
            points.append(0); verdicts.append(f"🟡 PER {per:.1f} — agak mahal")
        else:
            points.append(-8); verdicts.append(f"🔴 PER {per:.1f} — mahal")

    pbv = _finite_float(f.get("pbv"))
    if pbv is not None:
        if pbv <= 0:
            points.append(-15); verdicts.append(f"🔴 PBV {pbv:.2f} negatif/nol (ekuitas negatif)")
        elif pbv < 1:
            points.append(10); verdicts.append(f"🟢 PBV {pbv:.2f} — di bawah nilai buku")
        elif pbv < 3:
            points.append(5); verdicts.append(f"🟡 PBV {pbv:.2f} — wajar")
        else:
            points.append(-5); verdicts.append(f"🔴 PBV {pbv:.2f} — premium tinggi")

    roe = normalize_roe(f.get("roe"), unit=f.get("roe_unit"))
    if roe is not None:
        if roe < 0:
            points.append(-10); verdicts.append(f"🔴 ROE {roe:.1f}% negatif")
        elif roe > 15:
            points.append(15); verdicts.append(f"🟢 ROE {roe:.1f}% — profitabilitas bagus")
        elif roe > 8:
            points.append(5); verdicts.append(f"🟡 ROE {roe:.1f}% — cukup")
        else:
            points.append(-5); verdicts.append(f"🔴 ROE {roe:.1f}% lemah")

    margin = normalize_margin(f.get("margin"))
    if margin is not None:
        if margin < 0:
            points.append(-5); verdicts.append(f"🔴 Margin bersih {margin:.1f}% negatif")
        elif margin >= 15:
            points.append(5); verdicts.append(f"🟢 Margin bersih {margin:.1f}% — tebal")
        elif margin >= 5:
            points.append(0); verdicts.append(f"🟡 Margin bersih {margin:.1f}% — wajar")
        else:
            points.append(-3); verdicts.append(f"🟡 Margin bersih {margin:.1f}% tipis")

    dy = normalize_div_yield(f.get("div_yield"))
    if dy is not None:
        if dy >= 5:
            points.append(10); verdicts.append(f"🟢 Dividend yield {dy:.1f}% — bagus buat pasif")
        elif dy >= 3:
            points.append(5); verdicts.append(f"🟡 Dividend yield {dy:.1f}%")
        elif dy > 0:
            points.append(0); verdicts.append(f"⚪ Dividend yield {dy:.1f}% rendah")

    de = normalize_der(f.get("debt_eq"))
    fin_sector = is_financial_sector(f.get("sector"))
    if de is not None:
        if de < 0:
            points.append(-5); verdicts.append(f"🔴 DER {de:.0f}% negatif (ekuitas bermasalah)")
        elif fin_sector:
            points.append(0)
            verdicts.append(
                f"🏦 DER {de:.0f}% (sektor keuangan/bank — DPK dihitung sebagai liabilitas)"
            )
        elif de < 50:
            points.append(5); verdicts.append(f"🟢 DER {de:.0f}% — sehat")
        elif de < 100:
            points.append(0); verdicts.append(f"🟡 DER {de:.0f}% biasa")
        else:
            points.append(-5); verdicts.append(f"🔴 DER {de:.0f}% tinggi")

    base_raw = max(-40, min(40, sum(points))) * 2.5  # skala -100..100
    cf = analyze_cashflow_quality(f)
    qt = analyze_quarterly_trend(f)
    ov = f.get("corp_override") or load_corp_action_override(f.get("symbol"))
    ov_flags = list((ov or {}).get("corp_action_flags") or [])
    ov_pen = int((ov or {}).get("extra_penalty") or 0)
    forensic_penalty = min(90, int(cf.get("forensic_penalty") or 0) + int(qt.get("penalty") or 0) + ov_pen)
    raw = max(-100.0, min(100.0, base_raw - forensic_penalty))
    if raw >= 50:
        label, emoji = "FUNDAMENTAL KUAT", "💪"
    elif raw >= 15:
        label, emoji = "CUKUP", "🙂"
    elif raw > -15:
        label, emoji = "MIX", "🤷"
    else:
        label, emoji = "LEMAH", "🫤"
    for sflg in sanity_flags:
        verdicts.append(f"⚠️ Anomali data: {sflg}")
    for w_cs in cross_source_warnings:
        verdicts.append(f"⚠️ {w_cs}")
    for flg in cf["flags"] + qt["flags"] + ov_flags:
        verdicts.append(f"⚠️ {flg}")
    if ov and ov.get("bank_ratios"):
        br = ov["bank_ratios"]
        verdicts.append(
            f"🏦 Rasio Bank ({ov.get('as_of', 'lokal')}): NIM {br.get('nim_pct', 'n/a')}% | "
            f"NPF {br.get('npf_gross_pct', 'n/a')}% | CAR {br.get('car_pct', 'n/a')}% | CASA {br.get('casa_pct', 'n/a')}%"
        )
    for ok_q in qt["strengths"]:
        verdicts.append(f"📈 {ok_q}")
    if forensic_penalty > 0:
        verdicts.append(
            f"📉 Penalti forensik kas/neraca: -{forensic_penalty} poin "
            f"(skor dasar {round(base_raw):+d}% → {round(raw):+d}%)"
        )
    sector_rel = sector_relative_valuation(f)
    if sector_rel:
        parts = []
        if "per_diff_pct" in sector_rel:
            d = sector_rel["per_diff_pct"]
            tag = "diskon" if d < -10 else ("premium" if d > 15 else "sejalan")
            parts.append(f"PER {tag} {d:+.0f}% vs patokan ~{sector_rel['bench_per']:.0f}x")
        if "pbv_diff_pct" in sector_rel:
            d = sector_rel["pbv_diff_pct"]
            tag = "diskon" if d < -10 else ("premium" if d > 15 else "sejalan")
            parts.append(f"PBV {tag} {d:+.0f}% vs patokan ~{sector_rel['bench_pbv']:.1f}x")
        if parts:
            verdicts.append(f"🏷️ Relatif sektor ({sector_rel['sector'].title()}): " + ", ".join(parts))

    fcf_yield = compute_fcf_yield(f)
    if fcf_yield is not None and not fin_sector:
        verdicts.append(f"💵 FCF Yield: {fcf_yield:+.1f}%")
    ev_ebitda = _finite_float(f.get("ev_ebitda"))
    if ev_ebitda is not None and ev_ebitda > 0 and not fin_sector:
        verdicts.append(f"📐 EV/EBITDA: {ev_ebitda:.1f}x")

    filing_note = cf.get("filing_note") or build_filing_note(f)
    qgate = compute_quality_gate(f, ov=ov, cf=cf, qt=qt)
    if qgate["evaluated"] >= 2:
        verdicts.append(
            f"🏛️ {qgate['title']}: {qgate['passed']}/{qgate['evaluated']} lolos ({qgate['label']})"
        )
    altman = compute_altman_z(f)
    if altman.get("available"):
        emj = "🔴" if altman["zone"] == "DISTRESS" else ("🟢" if altman["zone"] == "AMAN" else "🟡")
        verdicts.append(f"{emj} {altman['note']}")
    fv_range = fair_value_range(f)
    return {
        "score": round(raw),
        "pct": round(raw),
        "base_pct": round(base_raw),
        "status": "OK",
        "data_error": False,
        "excluded": False,
        "label": label,
        "emoji": emoji,
        "notes": verdicts,
        "forensic": cf,
        "quarterly": qt,
        "quality_gate": qgate,
        "altman_z": altman,
        "fair_value_range": fv_range,
        "forensic_penalty": forensic_penalty,
        "forensic_flags": list(cf.get("forensic_flags") or []) + list(qt.get("forensic_flags") or []) + (["corp_action_override"] if ov_flags else []),
        "sanity_flags": sanity_flags,
        "data_error_flags": [],
        "quarantined_fields": quarantined_fields,
        "cross_source_warnings": cross_source_warnings,
        "corp_override": ov,
        "currency": normalize_currency(f.get("currency")),
        "filing_note": filing_note,
        "sector_rel": sector_rel,
        "fcf_yield": fcf_yield,
        "ev_ebitda": ev_ebitda,
    }
