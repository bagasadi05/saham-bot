"""Kualitas data OHLCV: menandai masalah, bukan membuang bar diam-diam.

Dipakai `core/data.py` setelah validasi dasar. Hasilnya disimpan di
`df.attrs["quality"]` dan bisa diringkas satu baris untuk laporan /analisis.

Prinsip: data yang mencurigakan tetap dipakai (atau dilaporkan), tetapi
pembaca diberi tahu — bukan dihilangkan tanpa jejak.
"""
from __future__ import annotations

import datetime as dt
import html
import re

import pandas as pd

from core import marketcal

MIN_BARS = 30               # di bawah ini indikator tren belum layak
STALE_TRADING_DAYS = 5      # data dianggap basi setelah 5 hari bursa
MAX_CALENDAR_GAP = 10       # celah >10 hari kalender = ada sesi hilang
JUMP_PCT = 25.0             # lompatan harga yang perlu dijelaskan aksi korporasi
CONSECUTIVE_ZERO_VOL_LIMIT = 3  # >= 3 bar beruntun volume 0 -> DATA_ERROR

_LABELS = {
    "no_data": "tanpa data",
    "short_history": "riwayat pendek",
    "volume_nol": "bar volume 0",
    "consecutive_zero_volume": "bar volume 0 beruntun",
    "non_positive_price": "harga <= 0",
    "unexplained_jump": "lompatan >25%",
    "bad_ohlc": "OHLC mustahil",
    "session_gap": "celah sesi",
    "stale_days": "data basi",
}


def check(df: pd.DataFrame | None, today: dt.date | None = None,
          min_bars: int = MIN_BARS) -> dict:
    """Periksa satu DataFrame OHLCV; return {ok, flags, notes, rows, last_bar}."""
    if df is None or len(df) == 0:
        return {
            "ok": False,
            "status": "DATA_ERROR",
            "data_error": True,
            "flags": {"no_data": 1},
            "notes": ["DATA_ERROR: Tidak ada bar OHLCV"],
            "rows": 0,
            "last_bar": "",
        }

    flags: dict[str, float | int] = {}
    notes: list[str] = []
    n = len(df)

    if n < min_bars:
        flags["short_history"] = n
        notes.append(f"riwayat hanya {n} bar")

    close = pd.to_numeric(df["close"], errors="coerce") if "close" in df else None
    if close is not None:
        non_pos = int((close <= 0).fillna(False).sum())
        if non_pos:
            flags["non_positive_price"] = non_pos
            notes.append(f"DATA_ERROR: {non_pos} bar harga close <= 0")

    if "volume" in df:
        vol = pd.to_numeric(df["volume"], errors="coerce")
        zero_mask = (vol <= 0).fillna(False)
        zeros = int(zero_mask.sum())
        if zeros:
            flags["volume_nol"] = zeros
        max_streak = 0
        cur_streak = 0
        for is_zero in zero_mask.tolist():
            if is_zero:
                cur_streak += 1
                if cur_streak > max_streak:
                    max_streak = cur_streak
            else:
                cur_streak = 0
        if max_streak >= CONSECUTIVE_ZERO_VOL_LIMIT:
            flags["consecutive_zero_volume"] = max_streak
            notes.append(
                f"DATA_ERROR: {max_streak} bar beruntun volume 0 "
                "(indikasi suspensi/data rusak)"
            )

    if close is not None and close.notna().sum() > 1:
        jumps = close.pct_change(fill_method=None).abs() > (JUMP_PCT / 100.0)
        nj = int(jumps.sum())
        if nj:
            flags["unexplained_jump"] = nj

    if {"high", "low"}.issubset(df.columns):
        bad_mask = pd.to_numeric(df["high"], errors="coerce") < pd.to_numeric(df["low"], errors="coerce")
        if close is not None:
            bad_mask = bad_mask | (close <= 0)
        bad = int(bad_mask.sum())
        if bad:
            flags["bad_ohlc"] = bad

    if isinstance(df.index, pd.DatetimeIndex) and n > 1:
        gaps = pd.Series(df.index).diff().dt.days
        ng = int((gaps > MAX_CALENDAR_GAP).sum())
        if ng:
            flags["session_gap"] = ng

    try:
        last = df.index[-1]
        last_date = last.date() if hasattr(last, "date") else last
        today = today or marketcal.now_wib().date()
        stale = marketcal.trading_days_between(last_date, today)
        if stale > STALE_TRADING_DAYS:
            flags["stale_days"] = stale
    except Exception:
        pass

    data_error = bool(
        flags.get("consecutive_zero_volume")
        or flags.get("non_positive_price")
        or flags.get("no_data")
    )
    return {
        "ok": not flags,
        "status": "DATA_ERROR" if data_error else "OK",
        "data_error": data_error,
        "flags": flags,
        "notes": notes,
        "rows": n,
        "last_bar": str(df.index[-1])[:10],
    }


def summary_line(quality: dict | None) -> str:
    """Satu baris HTML untuk laporan; kosong bila data bersih."""
    if not quality or quality.get("ok"):
        return ""
    parts: list[str] = []
    for key, value in (quality.get("flags") or {}).items():
        label = _LABELS.get(key, key)
        if key == "stale_days":
            parts.append(f"data {value} hari bursa lalu")
        elif key == "short_history":
            parts.append(f"riwayat pendek ({value} bar)")
        elif key == "no_data":
            parts.append("tanpa data")
        elif key == "consecutive_zero_volume":
            parts.append(f"DATA_ERROR: {value} {label}")
        elif key == "non_positive_price":
            parts.append(f"DATA_ERROR: {value} {label}")
        else:
            parts.append(f"{value} {label}")
    return "🧪 <i>Kualitas data: " + ", ".join(parts) + ".</i>\n"


def plain_note(note: object) -> str:
    """Hilangkan tag HTML & ikon pembuka pada catatan kualitas data."""
    if not note:
        return ""
    s = html.unescape(re.sub(r"<[^>]+>", " ", str(note)))
    s = re.sub(r"\s+", " ", s).strip()
    while s and s[0] in ("🧪", "⚠", "️"):
        s = s[1:].lstrip()
    return s


def _fmt_wib_timestamp(raw: str) -> str:
    """Konversi ISO timestamp ke teks WIB yang ringkas; '' bila tidak valid."""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        wib = parsed.astimezone(marketcal.WIB)
        return f"{wib:%d %b %Y %H:%M} WIB"
    except ValueError:
        return ""


def _last_bar_wib(df: pd.DataFrame) -> str:
    """Tanggal bar terakhir dalam zona WIB (ISO YYYY-MM-DD)."""
    raw = str(df.attrs.get("last_bar_date") or df.attrs.get("as_of") or "").strip()
    if raw:
        return raw[:10]
    try:
        idx = df.index[-1]
        if isinstance(idx, pd.Timestamp) and idx.tzinfo is not None:
            idx = idx.tz_convert(marketcal.WIB)
        elif isinstance(idx, dt.datetime) and idx.tzinfo is not None:
            idx = idx.astimezone(marketcal.WIB)
        return (idx.date() if hasattr(idx, "date") else idx).isoformat()[:10]
    except Exception:
        return ""


def format_provenance(df: pd.DataFrame | None) -> str:
    """Ringkasan jujur sumber data, tanggal bar terakhir (WIB), dan status."""
    if df is None or len(df) == 0:
        return "Sumber data: tidak tersedia"

    attrs = getattr(df, "attrs", {}) or {}
    provider = str(attrs.get("provider") or "tidak diketahui").strip()
    provenance = str(attrs.get("provenance") or "").strip()
    stale = bool(attrs.get("stale"))

    tags: list[str] = []
    if provenance == "cache-legacy":
        tags.append("cache lama/basi")
    elif stale or provenance == "cache":
        tags.append("cache/basi")
    elif provenance:
        tags.append(provenance)

    adjusted = attrs.get("adjusted")
    if adjusted is True:
        tags.append("adjusted")
    elif adjusted is False:
        tags.append("unadjusted")
    else:
        tags.append("penyesuaian tidak diketahui")

    repaired = attrs.get("repaired_count")
    if repaired is not None:
        try:
            n_rep = int(repaired)
            tags.append(f"repaired {n_rep} bar" if n_rep > 0 else "repaired 0 bar")
        except (TypeError, ValueError):
            pass

    qual = attrs.get("quality") if isinstance(attrs.get("quality"), dict) else None
    stale_days = (qual or {}).get("flags", {}).get("stale_days")
    if stale_days:
        tags.append(f"tertinggal {stale_days} hari bursa")

    parts = [f"Sumber: {provider} ({' · '.join(tags)})"]
    last_bar = _last_bar_wib(df)
    if last_bar:
        parts.append(f"bar terakhir {last_bar} WIB")
    else:
        parts.append("tanggal bar tidak tersedia")

    fetched_wib = _fmt_wib_timestamp(str(attrs.get("fetched_at") or ""))
    if fetched_wib:
        parts.append(f"diambil {fetched_wib}")
    return " · ".join(parts)

