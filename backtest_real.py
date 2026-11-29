"""Backtest transaksi nyata pakai backtesting.py — biaya broker, fill bar
berikutnya, stop-loss & take-profit berbasis ATR, dan filter jebakan momentum
(dari temuan backtest statistik v1).

Entry   : rating BUY / STRONG BUY pada penutupan  ATAU price di rentang BB (optional)
Entry R : rating >= +20 , skip bila ret20d > TRAP_RET_PCT
Exit    : TP = entry + 2×ATR | SL = entry − 1×ATR | maksimal HOLD_MAX hari bursa
Sizing  : risiko 1% ekuitas per trade — sama dengan skema /saran
Biaya   : beli 0,15% / jual 0,25% — sama persis dengan skema /saran
Cash    : Rp100.000.000

Pakai:
    python backtest_real.py BBCA [TICKER...]
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd
from backtesting import Backtest, Strategy

from core import analysis, data, pricing
from core.saran import BUY_FEE, SELL_FEE

WARMUP = 210          # tunggu MA200 terbentuk sebelum sinyal aktif
TRAP_RET_PCT = 15.0   # skip entry bila harga sudah naik >15% (20 hari)
HOLD_MAX = 20         # hari bursa maksimal tahan
COMMISSION = (BUY_FEE + SELL_FEE) / 2  # hanya untuk ringkasan
MIN_RATING_PCT = 20.0  # ambil rating BUY ke atas
RISK_PCT = 0.01       # 1% ekuitas per trade (sama dengan /saran)


def atr_levels(price: float, atr: float) -> tuple[float, float]:
    """SL 1xATR dan TP 2xATR yang dibulatkan ke fraksi harga BEI sesuai pita masing-masing."""
    raw_sl = max(1.0, price - atr)
    raw_tp = price + 2.0 * atr
    sl = pricing.round_tick(raw_sl)
    tp = pricing.round_tick(raw_tp)
    t_sl = pricing.tick_size(max(1.0, sl))
    t_tp = pricing.tick_size(max(1.0, tp))
    if sl >= price:
        sl = pricing.round_tick(max(1.0, price - pricing.tick_size(price)))
    if tp <= price:
        tp = pricing.round_tick(price + 2 * t_tp)
    return max(sl, t_sl), tp


def ara_locked_series(ind) -> np.ndarray:
    """Tandai bar yang ditutup di ARA (hanya di jendela aturan yang diketahui)."""
    close = ind["close"].to_numpy(dtype=float)
    prev = ind["close"].shift(1).to_numpy(dtype=float)
    dates = pd.to_datetime(ind.index)
    out = np.zeros(len(ind), dtype=bool)
    for i in range(1, len(ind)):
        day = dates[i].date() if hasattr(dates[i], "date") else dates[i]
        out[i] = pricing.is_ara_locked(close[i], prev[i], day)
    return out


def arb_locked_series(ind) -> np.ndarray:
    """Tandai bar yang ditutup terkunci ARB (tidak likuid untuk keluar/masuk)."""
    close = ind["close"].to_numpy(dtype=float)
    prev = ind["close"].shift(1).to_numpy(dtype=float)
    dates = pd.to_datetime(ind.index)
    out = np.zeros(len(ind), dtype=bool)
    for i in range(1, len(ind)):
        day = dates[i].date() if hasattr(dates[i], "date") else dates[i]
        out[i] = pricing.is_arb_locked(close[i], prev[i], day)
    return out


def suspended_series(ind) -> np.ndarray:
    """Tandai bar suspensi / tanpa transaksi (volume <= 0)."""
    vol = ind["volume"].fillna(0).to_numpy(dtype=float)
    return vol <= 0.0


MAX_VOL_PARTICIPATION = 0.05  # batas partial fill maks 5% volume rata-rata 20 hari (Fase 4)


def estimate_adtv_slippage(
    order_rp: float,
    adtv_rp: float | None,
    *,
    base_spread: float = 0.001,
) -> float:
    """Estimasi slippage realistis sebagai fungsi ukuran order ÷ ADTV (Fase 4)."""
    base = max(0.0, float(base_spread))
    if not adtv_rp or adtv_rp <= 0 or order_rp <= 0:
        return base
    ratio = float(order_rp) / float(adtv_rp)
    # Dampak pasar square-root ringan + penalti bila melewati 5% ADTV
    impact = 0.015 * (ratio ** 0.5) * 0.1
    if ratio > MAX_VOL_PARTICIPATION:
        impact += (ratio - MAX_VOL_PARTICIPATION) * 0.05
    return round(min(0.03, base + impact), 5)


def cap_shares_by_volume(
    shares: int,
    avg_vol_shares: float | None,
    *,
    max_participation: float = MAX_VOL_PARTICIPATION,
) -> int:
    """Batasi jumlah lembar maksimal <= X% rata-rata volume harian (kelipatan 1 lot)."""
    if shares < 100 or not avg_vol_shares or avg_vol_shares <= 0:
        return shares
    cap = int((float(avg_vol_shares) * max(0.01, float(max_participation))) // 100) * 100
    if cap < 100:
        return 0
    return min(shares, cap)


def commission(order_size: int, price: float) -> float:
    """Biaya transaksi nominal (Rp) identik dengan /saran (beli 0,15%, jual 0,25%).

    backtesting.py mengharapkan callable `commission(order_size, price)`
    mengembalikan nominal biaya (bukan fraksi); order_size < 0 berarti jual.
    """
    rate = BUY_FEE if order_size > 0 else SELL_FEE
    return abs(order_size) * float(price) * rate


def build_statistics(ticker: str, period: str = "5y"):
    """Siapkan dataset + arrays sinyal untuk backtesting.py."""
    df = data.fetch_history(ticker, period=period)
    if df is None or len(df) < 280:
        raise ValueError(f"Data '{ticker}' terlalu pendek untuk backtest nyata.")
    ind = analysis.compute_indicators(df)

    score_pct = np.full(len(ind), np.nan)
    for i in range(WARMUP, len(ind)):
        try:
            score_pct[i] = analysis.score_from_rows(ind.iloc[i], ind.iloc[i - 1])["pct"]
        except Exception:
            score_pct[i] = np.nan

    trap_ok = ind["ret20d"].fillna(0).to_numpy() <= TRAP_RET_PCT
    atr = ind["atr14"].to_numpy()
    ara_lock = ara_locked_series(ind)
    arb_lock = arb_locked_series(ind)
    susp = suspended_series(ind)
    vol_avg20 = ind["volume"].rolling(20, min_periods=5).mean().fillna(0).to_numpy(dtype=float)
    entries = (
        (score_pct >= MIN_RATING_PCT)
        & trap_ok
        & ~np.isnan(atr)
        & ~np.isnan(score_pct)
        & ~ara_lock
        & ~arb_lock
        & ~susp
    )
    out = pd.DataFrame({
        "Open": ind["open"], "High": ind["high"], "Low": ind["low"],
        "Close": ind["close"], "Volume": ind["volume"],
        "signal": entries, "atr": atr, "vol_avg20": vol_avg20,
        "arb_locked": arb_lock,
    }, index=ind.index)
    return out.dropna(subset=["Close"])


class PowerStrategy(Strategy):
    """Entry saat sinyal BUY (bukan di jebakan momentum), exit via ATR SL/TP.

    Eksekusi mengikuti default backtesting.py (fill di Open bar t+1),
    menghormati partial fill <= 5% volume harian, dan menunda close paksa
    saat bar terkunci ARB.
    """

    atr_mult_sl = 1.0
    atr_mult_tp = 2.0
    hold_max = HOLD_MAX
    max_vol_participation = MAX_VOL_PARTICIPATION

    def init(self):
        self.signal = self.I(lambda: self.data.df["signal"], name="sinyal BUY")
        self.atr = self.I(lambda: self.data.df["atr"], name="ATR 14")
        has_vavg = "vol_avg20" in self.data.df.columns
        self.vol_avg20 = self.I(
            lambda: self.data.df["vol_avg20"] if has_vavg else np.zeros(len(self.data.df)),
            name="Vol Avg 20",
        )
        has_arb = "arb_locked" in self.data.df.columns
        self.arb_locked = self.I(
            lambda: self.data.df["arb_locked"] if has_arb else np.zeros(len(self.data.df), dtype=bool),
            name="ARB Locked",
        )
        self._entry_bar = -1

    def next(self):
        i = len(self.data) - 1
        if self.position:
            if i - self._entry_bar >= self.hold_max and not bool(self.arb_locked[-1]):
                self.position.close()  # keluar paksa (tidak saat terkunci ARB)
            return
        if self.signal[-1]:
            price = self.data.Close[-1]
            atr = self.atr[-1]
            if pd.isna(atr) or atr <= 0:
                return
            sl, tp = atr_levels(price, atr)
            if sl <= 0:
                return
            # sizing identik dengan /saran: risiko RISK_PCT ekuitas per trade,
            # dibulatkan ke kelipatan 1 lot (100 lembar) + partial fill cap <=5% vol.
            risk_per_share = price - sl
            raw_shares = int((self.equity * RISK_PCT) / risk_per_share)
            max_shares = int((self.equity * 0.99) / (price * (1.0 + BUY_FEE)))
            shares = (min(raw_shares, max_shares) // 100) * 100
            vavg = float(self.vol_avg20[-1]) if not pd.isna(self.vol_avg20[-1]) else 0.0
            if vavg > 0:
                shares = cap_shares_by_volume(
                    shares, vavg, max_participation=self.max_vol_participation
                )
            if shares < 100:
                return
            self.buy(size=shares, sl=sl, tp=tp)
            self._entry_bar = i


DEFAULT_SPREAD_PCT = 0.001  # asumsi konservatif spread/slippage 0,10% per transaksi (F-15)


def run_backtest(ticker: str, *, spread: float = DEFAULT_SPREAD_PCT) -> dict:
    df = build_statistics(ticker)
    bt = Backtest(df, PowerStrategy, cash=100_000_000,
                  spread=max(0.0, float(spread)),
                  commission=commission, exclusive_orders=True,
                  finalize_trades=True)
    stats = bt.run()
    return stats


def slippage_sensitivity(
    df: pd.DataFrame,
    spreads: tuple[float, ...] = (0.0, 0.001, 0.003),
) -> list[dict]:
    """Tabel sensitivitas backtest pada berbagai skenario spread/slippage (0% / 0,1% / 0,3%)."""
    rows: list[dict] = []
    for sp in spreads:
        bt = Backtest(df, PowerStrategy, cash=100_000_000,
                      spread=max(0.0, float(sp)),
                      commission=commission, exclusive_orders=True,
                      finalize_trades=True)
        st = bt.run()
        rows.append({
            "spread_pct": round(float(sp) * 100.0, 2),
            "return_pct": _clean_stat(st.get("Return [%]")),
            "max_dd_pct": _clean_stat(st.get("Max. Drawdown [%]")),
            "trades": int(st.get("# Trades") or 0),
            "win_rate_pct": _clean_stat(st.get("Win Rate [%]")),
        })
    return rows


def _clean_stat(val) -> float | None:
    if val is None or pd.isna(val):
        return None
    f = float(val)
    return f if np.isfinite(f) else None


def _annualize_return(total_pct: float | None, stats) -> float | None:
    """Konversi return kumulatif (%) -> return per tahun (CAGR %)."""
    if total_pct is None:
        return None
    dur = stats.get("Duration") if hasattr(stats, "get") else None
    days = getattr(dur, "days", None)
    if days is None and hasattr(stats, "get"):
        start, end = stats.get("Start"), stats.get("End")
        if start is not None and end is not None:
            try:
                days = (pd.Timestamp(end) - pd.Timestamp(start)).days
            except Exception:
                days = None
    if not days or days <= 0:
        return None
    years = days / 365.25
    growth = 1.0 + total_pct / 100.0
    if growth <= 0:
        return -100.0
    return (growth ** (1.0 / years) - 1.0) * 100.0


def bootstrap_trade_stats(
    stats,
    *,
    iters: int = 500,
    seed: int = 42,
) -> dict:
    """Interval kepercayaan bootstrap 95% untuk expectancy, win-rate, & max DD (Fase 4)."""
    trades = stats.get("_trades") if hasattr(stats, "get") else None
    if trades is None or len(trades) < 5 or "ReturnPct" not in trades.columns:
        return {
            "available": False,
            "n_trades": int(len(trades)) if trades is not None else 0,
            "expectancy_ci95": None,
            "win_rate_ci95": None,
            "cum_return_ci95": None,
        }
    rets = trades["ReturnPct"].dropna().to_numpy(dtype=float) * 100.0
    n = len(rets)
    if n < 5:
        return {
            "available": False,
            "n_trades": n,
            "expectancy_ci95": None,
            "win_rate_ci95": None,
            "cum_return_ci95": None,
        }
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(iters, n))
    samp = rets[idx]
    exp_means = np.mean(samp, axis=1)
    win_rates = np.mean(samp > 0.0, axis=1) * 100.0
    cum_rets = (np.prod(1.0 + samp / 100.0, axis=1) - 1.0) * 100.0
    return {
        "available": True,
        "n_trades": n,
        "expectancy_ci95": [round(float(np.percentile(exp_means, 2.5)), 2), round(float(np.percentile(exp_means, 97.5)), 2)],
        "win_rate_ci95": [round(float(np.percentile(win_rates, 2.5)), 1), round(float(np.percentile(win_rates, 97.5)), 1)],
        "cum_return_ci95": [round(float(np.percentile(cum_rets, 2.5)), 1), round(float(np.percentile(cum_rets, 97.5)), 1)],
    }


def subperiod_breakdown(stats) -> list[dict]:
    """Pecah performa trade per era pasar (pra-COVID, COVID, pasca-COVID) — Fase 4."""
    trades = stats.get("_trades") if hasattr(stats, "get") else None
    if trades is None or len(trades) == 0 or "EntryTime" not in trades.columns:
        return []
    df_t = trades.copy()
    df_t["_year"] = pd.to_datetime(df_t["EntryTime"]).dt.year
    eras = [
        ("Pra-COVID (<=2019)", df_t[df_t["_year"] <= 2019]),
        ("COVID (2020–2021)", df_t[(df_t["_year"] >= 2020) & (df_t["_year"] <= 2021)]),
        ("Pasca-COVID (>=2022)", df_t[df_t["_year"] >= 2022]),
    ]
    out: list[dict] = []
    for label, sub in eras:
        if sub.empty:
            continue
        rets = sub["ReturnPct"].dropna().to_numpy(dtype=float) * 100.0
        if len(rets) == 0:
            continue
        out.append({
            "era": label,
            "trades": int(len(rets)),
            "win_rate_pct": round(float(np.mean(rets > 0.0) * 100.0), 1),
            "avg_ret_pct": round(float(np.mean(rets)), 2),
        })
    return out


def summarize_stats(ticker: str, stats) -> dict:
    """Ekstrak metrik ringkas backtest dengan Buy & Hold disetahunkan & NaN aman."""
    bh_total = _clean_stat(stats.get("Buy & Hold Return [%]"))
    end_dt = stats.get("End") if hasattr(stats, "get") else None
    as_of = str(pd.Timestamp(end_dt).date()) if end_dt is not None else ""
    trades_raw = _clean_stat(stats.get("# Trades"))
    return {
        "ticker": ticker.upper().replace(".JK", ""),
        "as_of": as_of,
        "ret_ann": _clean_stat(stats.get("Return (Ann.) [%]")),
        "bh_ann": _annualize_return(bh_total, stats),
        "bh_total": bh_total,
        "trades": int(trades_raw) if trades_raw is not None else 0,
        "win_rate": _clean_stat(stats.get("Win Rate [%]")),
        "profit_factor": _clean_stat(stats.get("Profit Factor")),
        "expectancy": _clean_stat(stats.get("Expectancy [%]")),
        "max_dd": _clean_stat(stats.get("Max. Drawdown [%]")),
        "exposure": _clean_stat(stats.get("Exposure Time [%]")),
        "bootstrap_ci": bootstrap_trade_stats(stats),
        "subperiods": subperiod_breakdown(stats),
    }


def _fmt_num(val: float | None, tpl: str, suffix: str = "") -> str:
    return "—" if val is None else (tpl.format(val) + suffix)


def fmt_report(ticker: str, stats) -> str:
    """Laporan perbandingan statistik vs simulasi transaksi nyata."""
    s = summarize_stats(ticker, stats)
    bh_extra = (f" (total {s['bh_total']:+.1f}%)"
                if s["bh_total"] is not None else "")
    return (
        f"\n=== {ticker} — simulasi transaksi nyata ===\n"
        f"  Return strategi : {_fmt_num(s['ret_ann'], '{:+.1f}', '% per tahun')}\n"
        f"  Buy & hold      : {_fmt_num(s['bh_ann'], '{:+.1f}', '% per tahun')}{bh_extra}\n"
        f"  Jumlah transaksi: {s['trades']}\n"
        f"  Win-rate        : {_fmt_num(s['win_rate'], '{:.1f}', '%')}\n"
        f"  Profit factor   : {_fmt_num(s['profit_factor'], '{:.2f}')}\n"
        f"  Expectancy/trade: {_fmt_num(s['expectancy'], '{:+.2f}', '%')}\n"
        f"  Max drawdown    : {_fmt_num(s['max_dd'], '{:.1f}', '%')}\n"
        f"  Waktu terinvestasi: {_fmt_num(s['exposure'], '{:.0f}', '%')}\n"
        f"  (biaya beli {BUY_FEE*100:.2f}% / jual {SELL_FEE*100:.2f}% seperti /saran,\n"
        "   fill bar berikutnya,\n"
        f"   SL 1×ATR, TP 2×ATR, maksimal tahan {HOLD_MAX} hari, skip trap momentum,\n"
        f"   sizing risiko {RISK_PCT*100:.0f}% ekuitas per trade seperti /saran)"
    )


def run_cli(argv: list[str]):
    tickers = argv or ["BBCA"]
    for t in tickers:
        t = t.upper()
        try:
            stats = run_backtest(t)
            print(fmt_report(t, stats))
        except ValueError as e:
            print(f"  {e}")


if __name__ == "__main__":
    run_cli(sys.argv[1:])
