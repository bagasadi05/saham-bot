"""Fixture bersama untuk test suite SahamBuddy.

Semua test WAJIB offline: tidak ada panggilan Yahoo/Google News/HuggingFace.
Data harga sintetis dibuat di sini; fungsi jaringan di-monkeypatch per test.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def make_prices(closes, start: str = "2024-01-01", volume=1_000_000):
    """DataFrame OHLCV sintetis dari deret harga penutupan."""
    close = np.asarray(closes, dtype=float)
    idx = pd.bdate_range(start, periods=len(close))
    return pd.DataFrame(
        {
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": np.full(len(close), float(volume)),
        },
        index=idx,
    )


@pytest.fixture
def uptrend_df():
    return make_prices(np.linspace(1000, 3000, 320))


@pytest.fixture
def downtrend_df():
    return make_prices(np.linspace(3000, 1000, 320))


@pytest.fixture(autouse=True)
def _offline_socket_guard(monkeypatch):
    """Tes WAJIB offline: blokir panggilan jaringan keluar agar pelanggaran langsung gagal dengan jelas.

    Loopback (127.0.0.1/::1/localhost/None) tetap diizinkan karena event loop asyncio
    di Windows memakai socket loopback internal saat TestClient berjalan.
    """
    import socket

    _LOOPBACK = {"127.0.0.1", "::1", "localhost", "", None}

    def _is_loopback(host):
        return isinstance(host, str) and host.split("%")[0].lower() in _LOOPBACK or host is None

    _orig_getaddrinfo = socket.getaddrinfo
    _orig_create_connection = socket.create_connection
    _orig_connect = socket.socket.connect

    def _getaddrinfo_guard(host, *args, **kwargs):
        if _is_loopback(host):
            return _orig_getaddrinfo(host, *args, **kwargs)
        raise AssertionError(f"Tes wajib offline — getaddrinfo({host!r}) diblokir conftest")

    def _create_connection_guard(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if _is_loopback(host):
            return _orig_create_connection(address, *args, **kwargs)
        raise AssertionError(f"Tes wajib offline — create_connection({address!r}) diblokir conftest")

    def _connect_guard(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if _is_loopback(host):
            return _orig_connect(self, address)
        raise AssertionError(f"Tes wajib offline — koneksi ke {address!r} diblokir conftest")

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo_guard)
    monkeypatch.setattr(socket, "create_connection", _create_connection_guard)
    monkeypatch.setattr(socket.socket, "connect", _connect_guard)


@pytest.fixture(autouse=True)
def _isolated_caches(monkeypatch):
    from core import bandar, banding, data, fundamental, guards, news, news_ml, regime

    # Jaga suite test tetap 100% offline meski `.env` lokal menyimpan API key live.
    monkeypatch.delenv("EODHD_API_KEY", raising=False)
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    monkeypatch.setenv("SAHAMBOT_LOCAL_ONLY", "1")
    import config as _cfg
    monkeypatch.setattr(_cfg, "BOT_DISPLAY_NAME", "SahamBuddy")
    monkeypatch.delenv("ADMIN_IDS", raising=False)
    monkeypatch.delenv("ALLOWED_USER_IDS", raising=False)
    if "bot" in sys.modules:
        monkeypatch.setattr(sys.modules["bot"], "ADMIN_IDS", set(), raising=False)
    data.clear_cache()
    monkeypatch.setattr(fundamental, "CACHE_DIR", "")
    fundamental.clear_cache()
    news.clear_cache()
    news_ml.clear_usage()
    guards.clear_state()
    monkeypatch.setattr(bandar, "CACHE_DIR", "")
    bandar.clear_cache()
    banding._mkt_cache.update({"ts": 0.0, "val": None})
    regime.clear_cache()
    yield
    data.clear_cache()
    guards.clear_state()


@pytest.fixture
def tmp_store(tmp_path, monkeypatch):
    """store.db & legacy store.json di folder sementara — isolasi penuh."""
    from core import store

    db_path = tmp_path / "store.db"
    json_path = tmp_path / "store.json"
    monkeypatch.setattr(store, "STORE_DB", str(db_path))
    monkeypatch.setattr(store, "STORE_FILE", str(json_path))
    return db_path
