"""Unit tests for Foundation #2: PIT survivorship bias & purged walk-forward backtest."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import backtest_real
from research import bias


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_synthetic_ohlcv(
    n_bars: int = 420,
    *,
    start: str = "2022-01-03",
    base_price: float = 5000.0,
    drift: float = 0.0008,
    amplitude: float = 0.015,
    signal_every: int = 25,
) -> pd.DataFrame:
    """Deterministic OHLCV + ATR + signal frame for unit tests."""
    idx = pd.bdate_range(start, periods=n_bars)
    t = np.arange(n_bars, dtype=float)
    close = base_price * np.exp(drift * t + amplitude * np.sin(t / 7.0))
    open_ = np.roll(close, 1)
    open_[0] = base_price
    high = np.maximum(open_, close) * 1.01
    low = np.minimum(open_, close) * 0.99
    atr = close * 0.02
    signal = np.zeros(n_bars, dtype=bool)
    signal[5::signal_every] = True
    return pd.DataFrame(
        {
            "Open": open_,
            "High": high,
            "Low": low,
            "Close": close,
            "Volume": np.full(n_bars, 1_000_000.0),
            "atr": atr,
            "signal": signal,
        },
        index=idx,
    )


def _make_survivorship_datasets() -> tuple[pd.DataFrame, pd.DataFrame, list[dict]]:
    """Build deterministic Static vs PIT datasets showing positive survivorship bias.

    - Survivors S01..S06 stay in Static LQ45 for all dates.
      S05 & S06 only entered LQ45 in 2024 (future-member leakage in Static!).
    - Removed tickers R01..R04 were in LQ45 in 2022-2023 and crashed while
      carrying high scores (included in PIT, missing from Static).
    - Delisted tickers DEL1, DEL2 are in membership but have NO price data in df_all.
    """
    dates = pd.bdate_range("2022-06-01", "2024-06-28", freq="W-FRI")
    membership = [
        {"ticker": "S01", "start": "2020-01-01", "end": None},
        {"ticker": "S02", "start": "2020-01-01", "end": None},
        {"ticker": "S03", "start": "2020-01-01", "end": None},
        {"ticker": "S04", "start": "2020-01-01", "end": None},
        # Future members: only joined LQ45 in 2024
        {"ticker": "S05", "start": "2024-01-01", "end": None},
        {"ticker": "S06", "start": "2024-01-01", "end": None},
        # Removed members: active in 2022-2023, dropped end of 2023
        {"ticker": "R01", "start": "2020-01-01", "end": "2023-12-31"},
        {"ticker": "R02", "start": "2020-01-01", "end": "2023-12-31"},
        {"ticker": "R03", "start": "2020-01-01", "end": "2023-12-31"},
        {"ticker": "R04", "start": "2020-01-01", "end": "2023-12-31"},
        # Delisted tickers: no historical rows in df_all
        {"ticker": "DEL1", "start": "2020-01-01", "end": "2022-12-31", "delisted": True},
        {"ticker": "DEL2", "start": "2021-01-01", "end": "2023-06-30", "delisted": True},
    ]

    static_rows = []
    all_rows = []
    for d in dates:
        d_str = d.strftime("%Y-%m-%d")
        # Survivors: clean positive score -> positive fwd correlation
        for k, t in enumerate(["S01", "S02", "S03", "S04", "S05", "S06"], start=1):
            score = float(k * 10.0)
            fwd = 0.01 + 0.012 * k  # +2.2% to +8.2%
            row = {"date": d_str, "ticker": t, "score": score, "fwd": fwd}
            static_rows.append(row)
            all_rows.append(row)

        # Removed tickers: high scores but negative returns (crashed before removal)
        for k, t in enumerate(["R01", "R02", "R03", "R04"], start=1):
            score = float(65.0 + k * 5.0)
            fwd = -0.06 - 0.01 * k  # -7% to -10%
            all_rows.append({"date": d_str, "ticker": t, "score": score, "fwd": fwd})

    return pd.DataFrame(static_rows), pd.DataFrame(all_rows), membership


# ---------------------------------------------------------------------------
# 1. PIT Membership Filtering (No Future-Member Leakage)
# ---------------------------------------------------------------------------

def test_pit_membership_blocks_future_members_and_reentry_gaps():
    df = pd.DataFrame({
        "date": [
            "2023-12-29", "2024-05-01", "2024-05-02", "2025-01-10",  # AMMN
            "2021-06-01", "2022-02-02", "2022-08-01", "2023-02-01", "2026-02-02",  # ACES
        ],
        "ticker": [
            "AMMN.JK", "ammn", "AMMN", "AMMN",
            "ACES", "ACES", "ACES", "ACES.JK", "ACES",
        ],
        "score": [50.0] * 9,
        "fwd": [0.02] * 9,
    })
    membership = [
        {"ticker": "AMMN", "start": "2024-05-02", "end": None},
        {"ticker": "ACES", "start": "2020-02-03", "end": "2022-02-01"},
        {"ticker": "ACES", "start": "2023-02-01", "end": "2026-02-01"},
    ]

    pit = bias.filter_by_membership(df, membership)
    kept = set(zip(pit["ticker"].str.upper().str.replace(".JK", "", regex=False), pit["date"], strict=True))
    assert kept == {
        ("AMMN", "2024-05-02"),
        ("AMMN", "2025-01-10"),
        ("ACES", "2021-06-01"),
        ("ACES", "2023-02-01"),
    }
    # Explicitly confirm no future-member leakage prior to 2024-05-02
    assert not ((pit["ticker"].str.upper().str.replace(".JK", "", regex=False) == "AMMN") & (pit["date"] < "2024-05-02")).any()


def test_real_lq45_membership_file_loads_cleanly():
    path = Path(__file__).resolve().parents[1] / "research" / "lq45_membership_2016-2026.json"
    rows = bias.load_membership(str(path))
    assert len(rows) >= 100
    active = {r["ticker"] for r in rows if r["end"] is None}
    removed = {r["ticker"] for r in rows if r["end"] is not None} - active
    assert len(active) == 45
    assert len(removed) > 30


def test_load_membership_rejects_inverted_date_range(tmp_path):
    bad = tmp_path / "inverted.json"
    bad.write_text(json.dumps([{"ticker": "BBCA", "start": "2025-01-01", "end": "2024-01-01"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="start"):
        bias.load_membership(str(bad))


# ---------------------------------------------------------------------------
# 2. Survivorship Bias Delta Calculation & JSON Report
# ---------------------------------------------------------------------------

def test_compare_static_vs_pit_measures_exact_ic_and_excess_return_delta(tmp_path):
    df_static, df_all, membership = _make_survivorship_datasets()
    report = bias.compare_static_vs_pit(
        df_static,
        df_all,
        membership,
        horizon=20,
        embargo=20,
        min_tickers_per_date=4,
    )

    st = report["static"]
    pit = report["point_in_time"]
    b = report["bias"]

    # Static universe overstates OOS IC, excess return, and mean forward return
    assert st["oos_ic"] is not None and pit["oos_ic"] is not None
    assert st["oos_ic"] > pit["oos_ic"]
    assert b["oos_ic_delta"] == round(st["oos_ic"] - pit["oos_ic"], 4)
    assert b["oos_ic_delta"] > 0

    assert st["mean_fwd_return_pct"] > pit["mean_fwd_return_pct"]
    assert b["mean_return_delta_pct"] == round(st["mean_fwd_return_pct"] - pit["mean_fwd_return_pct"], 4)
    assert b["mean_return_delta_pct"] > 0

    assert st["top_quintile_excess_pct"] is not None and pit["top_quintile_excess_pct"] is not None
    assert b["excess_return_delta_pct"] == round(
        st["top_quintile_excess_pct"] - pit["top_quintile_excess_pct"], 4
    )
    assert b["excess_return_delta_pct"] > 0

    assert st["q5_q1_spread"] is not None and pit["q5_q1_spread"] is not None
    assert b["q5_q1_spread_diff_pct"] == round(st["q5_q1_spread"] - pit["q5_q1_spread"], 4)
    assert b["q5_q1_spread_diff_pct"] > 0

    # Save structured JSON report and verify round-trip
    out_file = tmp_path / "pit_bias_report.json"
    saved_path = bias.save_bias_report(report, str(out_file))
    assert Path(saved_path).exists()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["bias"]["oos_ic_delta"] == b["oos_ic_delta"]
    assert loaded["missing_delisted"] == ["DEL1", "DEL2"]
    assert loaded["meta"]["horizon"] == 20
    assert loaded["meta"]["embargo"] == 20


# ---------------------------------------------------------------------------
# 3. Delisted Ticker Accounting (Transparent, Never Faked)
# ---------------------------------------------------------------------------

def test_delisted_ticker_accounting_is_transparent_and_never_fakes_rows():
    df_static, df_all, membership = _make_survivorship_datasets()
    acct = bias.account_delisted_tickers(df_all, membership, df_static=df_static)

    assert acct["membership_total_tickers"] == 12
    assert acct["active_tickers_count"] == 6
    assert acct["removed_tickers_count"] == 6  # R01..R04 + DEL1, DEL2
    assert acct["present_tickers_count"] == 10
    assert acct["present_removed_tickers"] == ["R01", "R02", "R03", "R04"]
    assert acct["missing_delisted"] == ["DEL1", "DEL2"]
    assert acct["missing_delisted_count"] == 2
    assert acct["missing_removed_tickers"] == ["DEL1", "DEL2"]
    assert acct["missing_active_tickers"] == []
    assert acct["explicit_delisted_tickers"] == ["DEL1", "DEL2"]
    assert acct["coverage_pct"] == round(10 / 12 * 100.0, 2)
    # S05 & S06 appear in df_static during 2022-2023 before their 2024-01-01 start date
    assert acct["future_member_leaked_rows"] > 0

    # PIT filtered DataFrame must NEVER fabricate rows for missing delisted tickers
    df_pit = bias.filter_by_membership(df_all, membership)
    assert "DEL1" not in set(df_pit["ticker"])
    assert "DEL2" not in set(df_pit["ticker"])


# ---------------------------------------------------------------------------
# 4. Purged Walk-Forward Backtest (Embargo, BEI Fees, Spread, 100-Share Lots)
# ---------------------------------------------------------------------------

def test_walk_forward_rejects_embargo_smaller_than_horizon():
    df = _make_synthetic_ohlcv(360)
    with pytest.raises(ValueError, match="embargo"):
        backtest_real.generate_purged_walk_forward_splits(
            len(df), train_bars=120, test_bars=40, horizon=20, embargo=19
        )
    with pytest.raises(ValueError, match="embargo"):
        backtest_real.walk_forward_backtest(
            df, train_bars=120, test_bars=40, horizon=20, embargo=10
        )


def test_purged_walk_forward_splits_enforce_embargo_gap_and_rolling_vs_expanding():
    rolling = backtest_real.generate_purged_walk_forward_splits(
        400, train_bars=150, test_bars=50, horizon=20, embargo=25, expanding=False
    )
    assert len(rolling) >= 3
    for sp in rolling:
        assert sp["train_end"] - sp["train_start"] == 150
        assert sp["embargo_start"] == sp["train_end"]
        assert sp["embargo_end"] == sp["train_end"] + 25
        assert sp["test_start"] == sp["embargo_end"]
        assert sp["test_start"] - sp["train_end"] >= 20  # >= horizon
        assert sp["test_end"] > sp["test_start"]

    expanding = backtest_real.generate_purged_walk_forward_splits(
        400, train_bars=150, test_bars=50, horizon=20, embargo=25, expanding=True
    )
    assert len(expanding) == len(rolling)
    assert all(sp["train_start"] == 0 for sp in expanding)
    assert expanding[1]["train_end"] > expanding[0]["train_end"]


def test_walk_forward_bei_commission_and_spread_exact_accounting_on_flat_price():
    # Flat price Rp 1.000 -> gross PnL = 0, so net PnL must equal -(commission + spread_cost)
    n_bars = 200
    idx = pd.bdate_range("2023-01-02", periods=n_bars)
    sig = np.zeros(n_bars, dtype=bool)
    # Put a single entry signal inside fold 1 test window [120, 180)
    sig[125] = True
    df = pd.DataFrame(
        {
            "Open": np.full(n_bars, 1000.0),
            "High": np.full(n_bars, 1000.0),
            "Low": np.full(n_bars, 1000.0),
            "Close": np.full(n_bars, 1000.0),
            "Volume": np.full(n_bars, 500_000.0),
            "atr": np.full(n_bars, 50.0),
            "signal": sig,
        },
        index=idx,
    )

    res = backtest_real.walk_forward_backtest(
        df,
        train_bars=100,
        test_bars=60,
        horizon=20,
        embargo=20,
        initial_cash=100_000_000.0,
    )
    assert res["config"]["round_trip_commission_pct"] == pytest.approx(0.4, abs=1e-6)
    assert res["config"]["spread_pct"] == pytest.approx(0.1, abs=1e-6)
    assert res["config"]["lot_size"] == 100
    assert res["summary"]["total_trades"] == 1

    tr = res["trades"][0]
    shares = tr["shares"]
    assert shares >= 100 and shares % 100 == 0
    assert tr["gross_pnl"] == pytest.approx(0.0, abs=1e-6)

    expected_entry_fill = 1000.0 * (1.0 + 0.0005)
    expected_exit_fill = 1000.0 * (1.0 - 0.0005)
    expected_comm = shares * expected_entry_fill * 0.0015 + shares * expected_exit_fill * 0.0025
    expected_spread = shares * 1000.0 * 0.001
    assert tr["commission"] == pytest.approx(expected_comm, rel=1e-4)
    assert tr["spread_cost"] == pytest.approx(expected_spread, rel=1e-4)
    assert tr["net_pnl"] == pytest.approx(-(expected_comm + expected_spread), abs=0.05)
    assert res["summary"]["oos_return_pct"] < 0.0
    assert res["summary"]["oos_gross_return_pct"] == pytest.approx(0.0, abs=1e-6)


def test_bei_lot_rounding_and_minimum_lot_gate():
    assert backtest_real.round_to_bei_lot(0) == 0
    assert backtest_real.round_to_bei_lot(99) == 0
    assert backtest_real.round_to_bei_lot(100) == 100
    assert backtest_real.round_to_bei_lot(257) == 200
    assert backtest_real.round_to_bei_lot(999.9) == 900
    assert backtest_real.round_to_bei_lot(float("nan")) == 0

    df = _make_synthetic_ohlcv(360, base_price=5000.0)
    res = backtest_real.walk_forward_backtest(
        df, train_bars=150, test_bars=60, horizon=20, embargo=20, initial_cash=100_000_000.0
    )
    assert res["summary"]["total_trades"] > 0
    assert res["summary"]["all_lots_valid"] is True
    for tr in res["trades"]:
        assert tr["shares"] >= 100
        assert tr["shares"] % 100 == 0
        assert tr["lots"] == tr["shares"] // 100

    # Cash too small to buy even 1 BEI lot (100 shares * ~5000 = Rp 500.000) -> 0 trades
    tiny = backtest_real.walk_forward_backtest(
        df, train_bars=150, test_bars=60, horizon=20, embargo=20, initial_cash=200_000.0
    )
    assert tiny["summary"]["total_trades"] == 0
    assert tiny["summary"]["all_lots_valid"] is True


def test_walk_forward_backtest_is_deterministic_and_respects_causal_signal_fn():
    df = _make_synthetic_ohlcv(380, drift=0.0012)
    seen_gaps: list[int] = []

    def causal_fn(train_df: pd.DataFrame, test_df: pd.DataFrame) -> pd.Series:
        # Confirm strictly no overlap and embargo separation in dates
        assert train_df.index.max() < test_df.index.min()
        gap = df.index.get_loc(test_df.index[0]) - df.index.get_loc(train_df.index[-1]) - 1
        seen_gaps.append(gap)
        return test_df["signal"]

    res1 = backtest_real.walk_forward_backtest(
        df, train_bars=150, test_bars=60, horizon=20, embargo=22, signal_fn=causal_fn
    )
    res2 = backtest_real.walk_forward_backtest(
        df, train_bars=150, test_bars=60, horizon=20, embargo=22, signal_fn=causal_fn
    )

    assert res1 == res2
    assert len(seen_gaps) == 2 * res1["summary"]["n_folds"]
    assert all(g == 22 for g in seen_gaps)
    # Net return must be strictly lower than gross return when trades occurred
    assert res1["summary"]["total_trades"] > 0
    assert res1["summary"]["oos_return_pct"] < res1["summary"]["oos_gross_return_pct"]
