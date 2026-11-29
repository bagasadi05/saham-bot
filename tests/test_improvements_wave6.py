"""Tes offline komprehensif untuk peningkatan Wave 6:
- Aturan 6–9: validitas order Stockbit (DAY/GTC/GTD/BRACKET_180D/UNVERIFIED),
  penutupan sementara vs final (marketcal.close_status), konflik zona beli vs
  vonis fundamental HINDARI/TUNGGU (alerts.build_zone_message), pending orders store.
- Fase 6: Live IC drift monitoring (scorecard.detect_ic_drift) & data health
  banner + close_status + ARB window warning (core/health.py).
- Fase 3b & 5: dedup judul sindikasi & bobot kredibilitas sumber (core/news.py),
  Altman Z-Score & rentang Fair Value Bear/Base/Bull (core/fundamental.py).
- Fase 4: ARB lock guard, ADTV slippage, partial-fill cap, bootstrap CI &
  subperiod breakdown (backtest_real.py).
- PWA & API endpoints: /manifest.json, /sw.js, /icon-512.png, /api/orders.
"""
from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

import backtest_real
from core import alerts, fundamental, health, jurnal, marketcal, news, scorecard, store


def _synth_ohlcv(n: int = 80, start_price: float = 1000.0) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2026-06-01", periods=n)
    rets = rng.normal(0.001, 0.015, size=n)
    close = start_price * np.cumprod(1.0 + rets)
    open_ = close * (1.0 + rng.normal(0.0, 0.004, size=n))
    high = np.maximum(open_, close) * 1.01
    low = np.minimum(open_, close) * 0.99
    vol = np.full(n, 2_000_000.0)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol},
        index=dates,
    )


# ------------------------------------------- Aturan 6–9: Close, Alerts, Orders

def test_close_status_provisional_vs_final():
    # Hari bursa: Kamis 2026-11-26
    t_intra = dt.datetime(2026, 11, 26, 11, 15, tzinfo=marketcal.WIB)
    t_prov = dt.datetime(2026, 11, 26, 16, 6, tzinfo=marketcal.WIB)
    t_final = dt.datetime(2026, 11, 26, 16, 30, tzinfo=marketcal.WIB)
    t_wknd = dt.datetime(2026, 11, 28, 10, 0, tzinfo=marketcal.WIB)

    assert marketcal.close_status(t_intra)["phase"] == "intraday"
    st_prov = marketcal.close_status(t_prov)
    assert st_prov["is_provisional"] is True
    assert st_prov["phase"] == "provisional_close"
    assert "penutupan sementara" in st_prov["label"]

    st_fin = marketcal.close_status(t_final)
    assert st_fin["is_provisional"] is False
    assert st_fin["phase"] == "final_close"

    assert marketcal.close_status(t_wknd)["is_provisional"] is False


def test_build_zone_message_conflict_and_provisional():
    snap = {"close": 2500.0, "ret1d": 1.2}
    # Aturan 8: konflik fundamental HINDARI
    msg_conflict = alerts.build_zone_message(
        "TLKM",
        ["support"],
        snap,
        sl=2400.0,
        tp=2700.0,
        fund_verdict="HINDARI",
        fund_reason="OCF negatif",
    )
    assert "ZONA PANTAU" in msg_conflict
    assert "Konflik Aturan 8" in msg_conflict
    assert "Level rencana:" not in msg_conflict

    # Aturan 7: selisih tipis < 1% saat penutupan sementara
    msg_prov = alerts.build_zone_message(
        "BBCA",
        ["breakout"],
        snap,
        sl=2400.0,
        tp=2700.0,
        provisional_label="penutupan sementara (16:06 WIB)",
        zone_margin_pct=0.45,
    )
    assert "Menunggu Konfirmasi Close Final" in msg_prov
    assert "0.45%" in msg_prov


def test_evaluate_order_validity_aturan_6_dan_9():
    today = dt.date(2026, 11, 29)
    # Belum terverifikasi -> status wajib OPEN (validitas belum terverifikasi)
    u = jurnal.evaluate_order_validity(None, "2026-11-28", today=today)
    assert u["status"] == "OPEN (validitas belum terverifikasi)"

    # DAY kemarin -> otomatis GUGUR
    d_exp = jurnal.evaluate_order_validity("DAY", "2026-11-28", today=today)
    assert d_exp["is_expired"] is True
    assert "GUGUR" in d_exp["status"]

    # DAY hari ini sebelum close -> OPEN; sesudah close -> GUGUR
    assert jurnal.evaluate_order_validity("DAY", "2026-11-29", today=today, after_close=False)["is_expired"] is False
    assert jurnal.evaluate_order_validity("DAY", "2026-11-29", today=today, after_close=True)["is_expired"] is True

    # Bracket Order -> SL/TP GTC maks 180 hari
    br = jurnal.evaluate_order_validity("BRACKET_180D", "2026-11-29", today=today)
    assert br["days_left"] == 180
    assert br["expiry_date"] == "2027-05-28"
    assert br["is_expired"] is False

    br_old = jurnal.evaluate_order_validity("BRACKET_180D", "2026-05-01", today=today)
    assert br_old["is_expired"] is True

    # GTC limit biasa -> tidak mengklaim kedaluwarsa 30 hari
    gtc = jurnal.evaluate_order_validity("GTC", "2026-10-01", today=today)
    assert gtc["is_expired"] is False
    assert gtc["expiry_date"] is None


def test_pending_orders_store_roundtrip(tmp_store):
    del tmp_store
    rec = store.save_pending_order(
        "test-chat",
        ticker="bris",
        side="BELI",
        lots=5,
        price=2600,
        validity="BRACKET_180D",
        placed_date="2026-11-28",
        note="Antre pullback",
    )
    assert rec["ticker"] == "BRIS"
    items = store.list_pending_orders("test-chat")
    assert len(items) == 1
    assert items[0]["validity"] == "BRACKET_180D"
    assert store.delete_pending_order("test-chat", rec["id"]) is True
    assert store.list_pending_orders("test-chat") == []


# ------------------------------------------- Fase 6: Drift & Health Banner

def test_detect_ic_drift_and_health_banner():
    # Data kosong -> INSUFFICIENT_DATA
    empty = scorecard.detect_ic_drift([])
    assert empty["status"] == "INSUFFICIENT_DATA"
    assert empty["is_drifting"] is False

    # 20 tanggal × 10 emiten dengan rel_pct terbalik terhadap fwd_ret -> DRIFT_WARNING
    rows = []
    base = dt.date(2026, 9, 1)
    for d_i in range(20):
        td = (base + dt.timedelta(days=d_i)).isoformat()
        for idx in range(10):
            rows.append({
                "trade_date": td,
                "ticker": f"T{idx}",
                "rel_pct": float(idx * 10),
                "fwd_ret": float(-idx * 2.0),
                "signal": "BELI",
                "outcome": "SL",
            })
    drift = scorecard.detect_ic_drift(rows, min_dates=15)
    assert drift["status"] == "DRIFT_WARNING"
    assert drift["is_drifting"] is True

    # Health check dengan tanggal mendekati akhir 2026 memunculkan peringatan ARB 2027
    dh = health.check_data_health(
        meta={"trade_date": "2026-11-27", "scanned_at": "2026-11-27T16:30:00+07:00", "ok": 900, "failed": 2},
        today=dt.date(2026, 12, 15),
        now=dt.datetime(2026, 12, 15, 16, 6, tzinfo=marketcal.WIB),
        closed_history=rows,
    )
    assert dh["arb_window_warning"] is not None
    assert dh["close_status"]["phase"] == "provisional_close"
    assert dh["ic_drift"]["is_drifting"] is True
    assert dh["banner_text"] is not None


# ------------------------------------------- Fase 3b & 5: News & Fundamental

def test_news_dedup_and_source_credibility(monkeypatch):
    from core import news_ml

    monkeypatch.setattr(news_ml, "classify_batch", lambda titles: [None] * len(titles))
    assert news.source_credibility_weight("Kontan.co.id") == 1.25
    assert news.source_credibility_weight("DetikFinance") == 1.0
    assert news.source_credibility_weight("BlogSahamRandom") == 0.75
    assert news.source_credibility_weight(None) == 1.0

    now = dt.datetime.now(dt.timezone.utc)
    items = [
        {"title": "Laba Bersih BBCA Melonjak 15 Persen di Kuartal III 2026", "source": "BlogRandom", "date": now},
        {"title": "Laba Bersih BBCA Melonjak 15 Persen Kuartal III 2026", "source": "Kontan.co.id", "date": now},
        {"title": "IHSG Melemah Tertekan Pelemahan Rupiah Hari Ini", "source": "Bisnis.com", "date": now},
    ]
    deduped, removed = news.deduplicate_news(items)
    assert removed == 1
    assert len(deduped) == 2
    # Sumber lebih kredibel (Kontan) harus menang atas BlogRandom
    assert deduped[0]["source"] == "Kontan.co.id"

    sent = news.news_sentiment(items)
    assert sent["duplicates_removed"] == 1
    assert sent["n"] == 2


def test_fundamental_altman_z_and_fair_value_range():
    # Bank tidak berlaku Altman Z
    bank_z = fundamental.compute_altman_z({"sector": "Financial Services", "total_assets": 100})
    assert bank_z["applicable"] is False
    assert bank_z["available"] is False

    # Non-keuangan sehat -> AMAN
    healthy_z = fundamental.compute_altman_z({
        "sector": "Consumer Defensive",
        "total_assets": 1000.0,
        "total_liabilities": 250.0,
        "working_capital": 300.0,
        "retained_earnings": 450.0,
        "ebit": 180.0,
        "market_cap": 1800.0,
        "revenue": 1200.0,
    })
    assert healthy_z["available"] is True
    assert healthy_z["zone"] == "AMAN"
    assert healthy_z["score"] > 2.99

    # Non-keuangan distress -> DISTRESS
    distress_z = fundamental.compute_altman_z({
        "sector": "Basic Materials",
        "total_assets": 1000.0,
        "total_liabilities": 900.0,
        "working_capital": -100.0,
        "retained_earnings": -200.0,
        "ebit": -50.0,
        "market_cap": 150.0,
        "revenue": 250.0,
    })
    assert distress_z["available"] is True
    assert distress_z["zone"] == "DISTRESS"

    # Fair value range Bear < Base < Bull
    fvr = fundamental.fair_value_range({
        "sector": "Consumer Defensive",
        "price": 1000.0,
        "per": 10.0,
        "pbv": 1.5,
        "roe": 18.0,
        "roe_unit": "pct",
    })
    assert fvr["available"] is True
    assert fvr["bear"] < fvr["base"] < fvr["bull"]
    assert fvr["mos_base_pct"] is not None


# ------------------------------------------- Fase 4: Backtest Realism

def test_backtest_realism_helpers():
    # ADTV slippage naik seiring proporsi order / ADTV
    s_small = backtest_real.estimate_adtv_slippage(10_000_000, 10_000_000_000)
    s_big = backtest_real.estimate_adtv_slippage(2_000_000_000, 10_000_000_000)
    assert s_big > s_small >= 0.001

    # Partial fill cap <= 5% volume rata-rata harian (kelipatan 1 lot)
    capped = backtest_real.cap_shares_by_volume(50_000, 100_000, max_participation=0.05)
    assert capped == 5_000
    assert backtest_real.cap_shares_by_volume(50_000, 1_000, max_participation=0.05) == 0

    # ARB locked & suspended detection
    df = _synth_ohlcv(30, 1000.0)
    df.iloc[-1, df.columns.get_loc("volume")] = 0.0
    assert bool(backtest_real.suspended_series(df)[-1]) is True

    # Bootstrap CI & subperiod breakdown pada trades sintetis
    fake_trades = pd.DataFrame({
        "EntryTime": pd.to_datetime([
            "2019-03-01", "2020-05-01", "2021-02-01",
            "2023-04-01", "2024-06-01", "2025-07-01",
        ]),
        "ReturnPct": [0.04, -0.02, 0.06, 0.03, -0.01, 0.05],
    })
    bci = backtest_real.bootstrap_trade_stats({"_trades": fake_trades}, iters=200)
    assert bci["available"] is True
    assert bci["expectancy_ci95"][0] <= bci["expectancy_ci95"][1]
    subs = backtest_real.subperiod_breakdown({"_trades": fake_trades})
    assert len(subs) == 3


# ------------------------------------------- PWA & Orders API

def test_pwa_and_orders_api_endpoints(tmp_store):
    del tmp_store
    fastapi = pytest.importorskip("fastapi")
    del fastapi
    from fastapi.testclient import TestClient
    from desktop_web import api as web_api

    client = TestClient(web_api.app)

    mf = client.get("/manifest.json")
    assert mf.status_code == 200
    assert mf.json()["display"] == "standalone"
    assert len(mf.json()["icons"]) >= 2

    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert "CACHE_NAME" in sw.text

    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["pwa_ready"] is True
    assert "close_status" in h.json()["data_health"]

    r_post = client.post("/api/orders", json={
        "chat_id": "pwa-test",
        "ticker": "BBCA",
        "side": "BELI",
        "lots": 2,
        "price": 9500,
        "validity": "DAY",
        "placed_date": "2026-11-28",
    })
    assert r_post.status_code == 200
    oid = r_post.json()["order"]["id"]

    r_get = client.get("/api/orders?chat_id=pwa-test")
    assert r_get.status_code == 200
    assert r_get.json()["total"] == 1
    assert r_get.json()["items"][0]["audit"]["validity"] == "DAY"

    r_del = client.delete(f"/api/orders/{oid}?chat_id=pwa-test")
    assert r_del.status_code == 200


def test_cloud_mode_forces_pin_even_from_localhost(tmp_store, monkeypatch):
    del tmp_store
    fastapi = pytest.importorskip("fastapi")
    del fastapi
    from fastapi.testclient import TestClient
    from desktop_web import api as web_api

    monkeypatch.setenv("SAHAMBOT_CLOUD", "1")
    monkeypatch.setenv("SAHAMBOT_LAN", "1")
    monkeypatch.delenv("SAHAMBOT_WEB_PIN", raising=False)
    monkeypatch.setattr(web_api, "_PIN_FILE", store.STORE_DB and web_api._PIN_FILE.parent / "nonexistent_pin_test.json")

    client = TestClient(web_api.app)
    # Tanpa PIN di mode cloud+LAN -> ditolak 503 (fail-closed)
    r_no_pin = client.get("/api/orders")
    assert r_no_pin.status_code == 503

    # Dengan SAHAMBOT_WEB_PIN -> wajib unlock dulu (401), /api/health tetap 200
    monkeypatch.setenv("SAHAMBOT_WEB_PIN", "123456")
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/orders").status_code == 401
