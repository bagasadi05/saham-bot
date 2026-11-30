"""Bandarmology — data resmi BEI (idx.co.id): ringkasan perdagangan, aliran
asing, IHSG & sektor. Tahan hujan: Cloudflare kadang melempar tantangan 403,
tiap permintaan di-retry berselang; kalau tetap gagal, caller diberi tahu
dengan jujur agar pesan bot tidak berbohong."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time

BASE = "https://www.idx.co.id/primary"

# Ringkasan bursa BEI hanya berubah sekali sehari, tetapi satu /bandar memicu
# 2 permintaan ke idx.co.id (di balik Cloudflare). Beberapa pengguna beruntun
# dulu bisa memicu blokir; cache memori 10 menit menghemat kuota.
# Set BANDAR_TTL=0 untuk mematikan.
_TTL_SECONDS = float(os.getenv("BANDAR_TTL", "600") or 0)
_DEFAULT_CACHE_BASE = os.getenv("SAHAMBOT_CACHE", "temp/cache")
CACHE_DIR = os.getenv(
    "BANDAR_CACHE_DIR",
    os.path.join(_DEFAULT_CACHE_BASE, "bandar") if _DEFAULT_CACHE_BASE else "",
)
_STALE_MAX_AGE = float(os.getenv("BANDAR_STALE_MAX_AGE", str(48 * 3600)) or 0)
_CACHE_MAX = 128
_cache: dict[tuple, tuple[float, object]] = {}
_cache_lock = threading.Lock()
_stale_local = threading.local()


def clear_cache():
    with _cache_lock:
        _cache.clear()
    _stale_local.age = None


def cache_stats() -> dict:
    with _cache_lock:
        return {
            "entries": len(_cache),
            "ttl_seconds": _TTL_SECONDS,
            "cache_dir": CACHE_DIR,
        }


def last_stale_age() -> float | None:
    """Umur cache disk (detik) bila panggilan terakhir memakai fallback basi, else None."""
    return getattr(_stale_local, "age", None)


def call_with_stale(fn, *args, **kwargs):
    """Jalankan `fn` lalu kembalikan `(hasil, last_stale_age())` di thread yang sama."""
    res = fn(*args, **kwargs)
    return res, last_stale_age()


def _disk_path(key: tuple) -> str | None:
    if not CACHE_DIR:
        return None
    digest = hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return os.path.join(CACHE_DIR, f"{digest}.json")


def _disk_save(key: tuple, value) -> None:
    path = _disk_path(key)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "value": value}, f)
        os.replace(tmp, path)
    except OSError:
        pass


def _disk_load(key: tuple, max_age: float | None = None):
    path = _disk_path(key)
    if not path or not os.path.exists(path):
        return None
    limit = _STALE_MAX_AGE if max_age is None else max_age
    if limit <= 0:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
        ts = float(payload.get("ts", 0))
        age = time.time() - ts
        if age < 0 or age > limit:
            return None
        return payload.get("value"), age
    except (OSError, ValueError, TypeError):
        return None


def _cached(key: tuple, producer, ttl: float | None = None):
    """Nilai dari cache memori bila masih segar, kalau tidak panggil producer().

    Bila producer gagal dengan `IDXTidakTersedia` (mis. Cloudflare 403) dan cache
    disk masih dalam batas `_STALE_MAX_AGE`, kembalikan data terakhir yang valid
    dan catat umurnya di `last_stale_age()`.
    """
    _stale_local.age = None
    ttl = _TTL_SECONDS if ttl is None else ttl
    if ttl > 0:
        with _cache_lock:
            hit = _cache.get(key)
            if hit is not None and time.time() - hit[0] <= ttl:
                return copy.deepcopy(hit[1])
    try:
        value = producer()
    except IDXTidakTersedia:
        disk_hit = _disk_load(key)
        if disk_hit is not None:
            val, age = disk_hit
            _stale_local.age = age
            return copy.deepcopy(val)
        raise
    if ttl > 0:
        with _cache_lock:
            if len(_cache) >= _CACHE_MAX and key not in _cache:
                _cache.pop(next(iter(_cache)))
            _cache[key] = (time.time(), copy.deepcopy(value))
    _disk_save(key, value)
    return value
HDR = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.idx.co.id/en/market-data/trading-summary/stocks-summary",
}


class IDXTidakTersedia(Exception):
    """Semua cara melewati Cloudflare gagal — jangan bohong ke user, laporkan."""


def _direct_fetch_enabled() -> bool:
    """Kontrol env IDX_DIRECT_FETCH (0/off/false/no mematikan scraping idx.co.id)."""
    raw = os.getenv("IDX_DIRECT_FETCH", "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


def _get(url: str, scraper, params: dict | None = None, tries: int = 3, pause: float = 4.0):
    if not _direct_fetch_enabled():
        raise IDXTidakTersedia("Fetch langsung idx.co.id dimatikan (IDX_DIRECT_FETCH=0)")
    last_exc: Exception | None = None
    for attempt in range(tries):
        try:
            r = scraper.get(url, params=params, headers=HDR, timeout=45)
            if r.status_code == 200 and (r.text or "").strip().startswith("{"):
                return r.json()
            last_exc = ValueError(f"HTTP {r.status_code}")
        except Exception as e:
            last_exc = e
        if attempt < tries - 1:
            time.sleep(pause)
    raise IDXTidakTersedia(f"BEI terblokir Cloudflare ({type(last_exc).__name__}: {last_exc})") from last_exc


def _scraper():
    import cloudscraper
    return cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "linux"})


def get_stock_summary(trade_date: str | None = None, max_stocks: int = 1000,
                      page_len: int = 100, cooldown: float = 2.0,
                      ttl: float | None = None,
                      until: str | None = None) -> list[dict]:
    """Ringkasan perdagangan harian seluruh emiten (OHLC, volume, nilai, asing).

    `until` menghentikan pengambilan halaman lebih awal begitu kode emiten
    ditemukan — dipakai `/bandar <KODE>` agar tidak perlu mengunduh 1.000 baris
    hanya untuk satu emiten.

    Hasil di-cache per (tanggal bursa, jumlah emiten, until) — lihat `_TTL_SECONDS`.
    """
    return _cached(("stock", trade_date, max_stocks, page_len, until),
                   lambda: _fetch_stock_summary(trade_date, max_stocks, page_len,
                                                cooldown, until),
                   ttl)


def _fetch_stock_summary(trade_date: str | None, max_stocks: int,
                         page_len: int, cooldown: float,
                         until: str | None = None) -> list[dict]:
    if not _direct_fetch_enabled():
        raise IDXTidakTersedia("Fetch langsung idx.co.id dimatikan (IDX_DIRECT_FETCH=0)")
    s = _scraper()
    params = {"start": 0, "length": page_len, "language": "en-us"}
    if trade_date:
        params["date"] = trade_date
    rows, start = [], 0
    while start < max_stocks:
        # `start` harus menang atas default di `params`, kalau tidak setiap
        # halaman mengulang halaman pertama (baris duplikat, data terpotong).
        data = _get(f"{BASE}/TradingSummary/GetStockSummary", s,
                    params={**params, "start": start})
        d = (data.get("data") or []) if isinstance(data, dict) else []
        rows.extend(d)
        if until and find_row(rows, until):
            break          # emiten yang dicari sudah ketemu, jangan lanjut
        if len(d) < page_len:
            break
        start += page_len
        time.sleep(cooldown)
    return rows


def get_index_summary(ttl: float | None = None) -> list[dict]:
    """IHSG + indeks sektor (COMPOSITE, LQ45, dst) langsung dari BEI."""
    return _cached(("index",), _fetch_index_summary, ttl)


def _fetch_index_summary() -> list[dict]:
    if not _direct_fetch_enabled():
        raise IDXTidakTersedia("Fetch langsung idx.co.id dimatikan (IDX_DIRECT_FETCH=0)")
    data = _get(f"{BASE}/TradingSummary/GetIndexSummary", _scraper())
    return (data.get("data") or []) if isinstance(data, dict) else []


def foreign_fields(row: dict) -> dict:
    return {k: v for k, v in row.items() if "fgn" in k.lower() or "foreign" in k.lower()}


def find_row(rows: list[dict], code: str) -> dict | None:
    c = code.upper().replace(".JK", "")
    return next((r for r in rows if str(r.get("StockCode") or "").upper() == c), None)


def to_pct(row: dict) -> float:
    try:
        prev = float(row.get("PreviousPrice") or 0)
        close = float(row.get("ClosingPrice") or 0)
        return (close / prev - 1) * 100 if prev else 0.0
    except (TypeError, ValueError):
        return 0.0


def top_movers(rows: list[dict], n: int = 5, asc: bool = False) -> list[dict]:
    return sorted(rows, key=to_pct, reverse=not asc)[:n]


def last_trading_date() -> str:
    """Tanggal bursa terakhir (BEI membalas kosong untuk hari libur)."""
    from core import marketcal
    return marketcal.last_trading_day().isoformat()
