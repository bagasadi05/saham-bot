"""Data Health Monitor — Fase 6 (deteksi data basi & kesehatan sumber data).

Memeriksa umur snapshot `/scan`, ketersediaan cache OHLCV, status fallback
EODHD, dan kesiapan model ONNX ML lokal sehingga ketiga antarmuka (Telegram,
Desktop Tkinter, dan Desktop Web/PWA) dapat menampilkan peringatan jujur saat
data sudah basi.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
from pathlib import Path
from typing import Any

from core import marketcal, pricing, scorecard, store

log = logging.getLogger(__name__)

MAX_STALE_TRADING_DAYS = max(1, int(os.getenv("SAHAMBOT_HEALTH_STALE_DAYS", "3") or 3))


def check_data_health(
    *,
    meta: dict[str, Any] | None = None,
    today: dt.date | None = None,
    now: dt.datetime | None = None,
    closed_history: list[dict] | None = None,
) -> dict[str, Any]:
    """Audit kesehatan & kesegaran data aplikasi secara offline dan cepat."""
    scan_meta = meta if isinstance(meta, dict) else (store.market_scan_meta() or {})
    cur_now = now or marketcal.now_wib()
    now_date = today or cur_now.date()

    trade_date_str = str(scan_meta.get("trade_date") or "").strip()[:10]
    scanned_at = str(scan_meta.get("scanned_at") or "").strip()
    n_ok = int(scan_meta.get("ok") or 0)
    n_failed = int(scan_meta.get("failed") or 0)

    stale_days: int | None = None
    is_stale = False
    warnings: list[str] = []

    if not trade_date_str or n_ok <= 0:
        is_stale = True
        warnings.append("Snapshot /scan belum tersedia — jalankan Scan Cepat atau Scan Penuh BEI.")
    else:
        try:
            td = dt.date.fromisoformat(trade_date_str)
            stale_days = max(0, marketcal.trading_days_between(td, now_date))
            if stale_days > MAX_STALE_TRADING_DAYS:
                is_stale = True
                warnings.append(
                    f"Data /scan tertinggal {stale_days} hari bursa (terakhir {trade_date_str}) — perbarui scan."
                )
        except Exception:
            is_stale = True
            warnings.append("Format tanggal snapshot /scan tidak valid.")

    cs = marketcal.close_status(cur_now)
    arb_warn = pricing.window_expiry_warning(days_warn=35, day=now_date)
    if arb_warn:
        warnings.append(arb_warn)

    try:
        hist_rows = closed_history if closed_history is not None else store.closed_scan_history("0000-01-01")
    except Exception:
        log.warning("Gagal memuat histori scan tertutup untuk deteksi drift IC", exc_info=True)
        hist_rows = []
    drift = scorecard.detect_ic_drift(hist_rows or [])
    if drift.get("is_drifting") and drift.get("reason"):
        warnings.append(str(drift["reason"]))

    root = Path(__file__).resolve().parent.parent
    onnx_ready = (root / "models" / "indo-fin-roberta" / "model_quantized.onnx").is_file()
    eodhd_ready = bool(os.environ.get("EODHD_API_KEY", "").strip())

    if is_stale:
        status = "STALE"
    elif drift.get("is_drifting"):
        status = "DRIFT_WARNING"
    else:
        status = "HEALTHY"

    banner_text = warnings[0] if warnings else None
    return {
        "status": status,
        "is_stale": is_stale,
        "trade_date": trade_date_str or None,
        "scanned_at": scanned_at or None,
        "stale_trading_days": stale_days,
        "max_stale_trading_days": MAX_STALE_TRADING_DAYS,
        "scan_ok": n_ok,
        "scan_failed": n_failed,
        "close_status": cs,
        "arb_window_warning": arb_warn,
        "ic_drift": drift,
        "eodhd_fallback": eodhd_ready,
        "onnx_ml_ready": onnx_ready,
        "warnings": warnings,
        "banner_text": banner_text,
    }
