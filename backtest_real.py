"""Backtest transaksi nyata pakai backtesting.py — biaya broker, fill bar
berikutnya, stop-loss & take-profit berbasis ATR, dan filter jebakan momentum
(dari temuan backtest statistik v1).

Entry   : rating BUY / STRONG BUY pada penutupan  ATAU price di rentang BB (optional)
Entry R : rating >= +20 , skip bila ret20d > TRAP_RET_PCT
Exit    : TP = entry + 2×ATR | SL = entry − 1×ATR | maksimal HOLD_MAX hari bursa
Sizing  : risiko 1% ekuitas per trade — sama dengan skema /saran
Biaya   : beli 0,15% / jual 0,25% (0,40% round-trip) + spread/slippage 0,10%
Lot     : pembulatan 100 lembar (1 lot papan reguler BEI)
Cash    : Rp100.000.000

Pakai:
    python backtest_real.py BBCA [TICKER...]
"""
from __future__ import annotations

import sys
from collections.abc import Callable

import numpy as np
import pandas as pd
from backtesting import Backtest, Strategy

from core import analysis, data, pricing
from core.saran import BUY_FEE, SELL_FEE

WARMUP = 210          # tunggu MA200 terbentuk sebelum sinyal aktif
TRAP_RET_PCT = 15.0   # skip entry bila harga sudah naik >15% (20 hari)
HOLD_MAX = 20         # hari bursa maksimal tahan
COMMISSION = (BUY_FEE + SELL_FEE) / 2  # hanya untuk ringkasan
ROUND_TRIP_COMMISSION_PCT = BUY_FEE + SELL_FEE  # 0,40% round-trip (0,15% beli + 0,25% jual)
MIN_RATING_PCT = 20.0  # ambil rating BUY ke atas
RISK_PCT = 0.01       # 1% ekuitas per trade (sama dengan /saran)
BEI_LOT_SIZE = 100    # 1 lot BEI = 100 lembar saham
DEFAULT_SPREAD_PCT = 0.001  # asumsi konservatif spread/slippage 0,10% per round-trip (F-15)


def round_to_bei_lot(shares: int | float, lot_size: int = BEI_LOT_SIZE) -> int:
    """Bulatkan jumlah lembar ke kelipatan lot BEI (100 lembar), floor >= 0."""
    if lot_size <= 0:
        raise ValueError(f"lot_size harus > 0, dapat {lot_size}")
    if shares is None or not np.isfinite(shares) or shares < lot_size:
        return 0
    return (int(shares) // lot_size) * lot_size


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
            shares = round_to_bei_lot(min(raw_shares, max_shares), BEI_LOT_SIZE)
            vavg = float(self.vol_avg20[-1]) if not pd.isna(self.vol_avg20[-1]) else 0.0
            if vavg > 0:
                shares = cap_shares_by_volume(
                    shares, vavg, max_participation=self.max_vol_participation
                )
            if shares < BEI_LOT_SIZE:
                return
            self.buy(size=shares, sl=sl, tp=tp)
            self._entry_bar = i


def generate_purged_walk_forward_splits(
    n_bars: int,
    *,
    train_bars: int = 252,
    test_bars: int = 63,
    horizon: int = HOLD_MAX,
    embargo: int | None = None,
    step_bars: int | None = None,
    expanding: bool = False,
    min_test_bars: int | None = None,
) -> list[dict[str, int]]:
    """Hasilkan indeks split walk-forward ter-purge dengan jeda `embargo >= horizon`.

    Setiap fold memisahkan jendela latih `[train_start, train_end)` dan jendela
    uji `[test_start, test_end)` dengan celah embargo `[train_end, test_start)`
    sepanjang `embargo` bar bursa sehingga tidak ada label/posisi latih berhorizon
    `horizon` yang overlap ke periode uji.
    """
    if train_bars <= 0 or test_bars <= 0:
        raise ValueError("train_bars dan test_bars harus > 0")
    if horizon < 0:
        raise ValueError("horizon tidak boleh negatif")
    eff_embargo = int(horizon) if embargo is None else int(embargo)
    if eff_embargo < horizon:
        raise ValueError(
            f"embargo ({eff_embargo}) harus >= horizon ({horizon}) untuk mencegah kebocoran label"
        )
    step = int(test_bars) if step_bars is None else int(step_bars)
    if step <= 0:
        raise ValueError("step_bars harus > 0")
    min_test = max(2, min(test_bars, 10)) if min_test_bars is None else max(2, int(min_test_bars))

    splits: list[dict[str, int]] = []
    offset = 0
    while True:
        train_start = 0 if expanding else offset
        train_end = offset + train_bars
        embargo_start = train_end
        embargo_end = train_end + eff_embargo
        test_start = embargo_end
        test_end = min(test_start + test_bars, n_bars)
        if test_start >= n_bars or (test_end - test_start) < min_test:
            break
        splits.append({
            "fold": len(splits) + 1,
            "train_start": train_start,
            "train_end": train_end,
            "embargo_start": embargo_start,
            "embargo_end": embargo_end,
            "test_start": test_start,
            "test_end": test_end,
        })
        offset += step
    return splits


def _normalize_ohlcv_df(df: pd.DataFrame) -> pd.DataFrame:
    """Standarkan nama kolom OHLCV (TitleCase) dan siapkan ATR14 bila belum ada."""
    if df is None or df.empty:
        raise ValueError("DataFrame OHLCV kosong")
    rename_map = {}
    lower_to_title = {
        "open": "Open",
        "high": "High",
        "low": "Low",
        "close": "Close",
        "volume": "Volume",
    }
    for col in df.columns:
        low = str(col).lower()
        if low in lower_to_title and lower_to_title[low] not in df.columns:
            rename_map[col] = lower_to_title[low]
    out = df.rename(columns=rename_map).copy()
    for req in ("Open", "High", "Low", "Close"):
        if req not in out.columns:
            raise ValueError(f"Kolom wajib '{req}' tidak ditemukan pada DataFrame")
    if "Volume" not in out.columns:
        out["Volume"] = 0.0
    if "atr" not in out.columns:
        prev_close = out["Close"].shift(1)
        tr = pd.concat(
            [
                out["High"] - out["Low"],
                (out["High"] - prev_close).abs(),
                (out["Low"] - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        out["atr"] = tr.rolling(14, min_periods=1).mean()
    return out


def _default_causal_signal(train_df: pd.DataFrame, test_df: pd.DataFrame) -> pd.Series:
    """Sinyal default kausal bila kolom `signal` dan `signal_fn` tidak disediakan."""
    if "signal" in test_df.columns:
        return test_df["signal"].fillna(False).astype(bool)
    # Kalibrasi ambang momentum 20-bar sederhana dari train_df tanpa lookahead
    tr_ret = train_df["Close"].pct_change(20).dropna()
    threshold = float(tr_ret.median()) if len(tr_ret) else 0.0
    combined = pd.concat([train_df["Close"].iloc[-20:], test_df["Close"]])
    te_ret = combined.pct_change(20).iloc[-len(test_df):]
    return (te_ret > max(0.0, threshold)).fillna(False).astype(bool)


def _max_drawdown_pct(equity_curve: list[float]) -> float:
    if not equity_curve:
        return 0.0
    arr = np.asarray(equity_curve, dtype=float)
    peaks = np.maximum.accumulate(arr)
    dd = np.where(peaks > 0, (arr - peaks) / peaks * 100.0, 0.0)
    return round(float(dd.min()), 4)


def _simulate_oos_fold(
    test_df: pd.DataFrame,
    signals: pd.Series,
    *,
    fold_id: int,
    initial_cash: float,
    buy_fee: float,
    sell_fee: float,
    spread: float,
    risk_pct: float,
    lot_size: int,
    hold_max: int,
) -> tuple[dict, list[dict], list[float]]:
    """Simulasi deterministik transaksi OOS satu fold dengan fee BEI, spread, dan lot 100."""
    opens = test_df["Open"].to_numpy(dtype=float)
    highs = test_df["High"].to_numpy(dtype=float)
    lows = test_df["Low"].to_numpy(dtype=float)
    closes = test_df["Close"].to_numpy(dtype=float)
    atrs = test_df["atr"].to_numpy(dtype=float)
    sig_arr = np.asarray(signals.reindex(test_df.index).fillna(False), dtype=bool)
    idx = test_df.index

    half_spread = max(0.0, float(spread)) / 2.0
    cash = float(initial_cash)
    gross_equity = float(initial_cash)
    equity_curve: list[float] = []
    trades: list[dict] = []

    in_pos = False
    shares = 0
    entry_bar = -1
    raw_entry = 0.0
    entry_fill = 0.0
    entry_comm = 0.0
    entry_spread_cost = 0.0
    sl = 0.0
    tp = 0.0
    pending_entry = False
    pending_atr = 0.0

    n = len(test_df)
    for j in range(n):
        # 1. Eksekusi entry tertunda di Open bar berikutnya (tanpa lookahead close)
        if pending_entry and not in_pos:
            pending_entry = False
            o_px = opens[j]
            if np.isfinite(o_px) and o_px > 0 and np.isfinite(pending_atr) and pending_atr > 0:
                fill_px = o_px * (1.0 + half_spread)
                cand_sl, cand_tp = atr_levels(fill_px, pending_atr)
                if cand_sl > 0 and cand_tp > fill_px:
                    risk_per_share = max(fill_px - cand_sl, pricing.tick_size(fill_px))
                    raw_shares = int((cash * risk_pct) / risk_per_share)
                    max_shares = int((cash * 0.99) / (fill_px * (1.0 + buy_fee)))
                    sized = round_to_bei_lot(min(raw_shares, max_shares), lot_size)
                    if sized >= lot_size:
                        notional = sized * fill_px
                        comm_buy = notional * buy_fee
                        if notional + comm_buy <= cash:
                            cash -= (notional + comm_buy)
                            in_pos = True
                            shares = sized
                            entry_bar = j
                            raw_entry = o_px
                            entry_fill = fill_px
                            entry_comm = comm_buy
                            entry_spread_cost = sized * (fill_px - o_px)
                            sl = cand_sl
                            tp = cand_tp

        # 2. Evaluasi exit bila sedang memegang posisi
        if in_pos:
            exit_reason: str | None = None
            raw_exit = 0.0
            if lows[j] <= sl:
                raw_exit = min(opens[j], sl) if j > entry_bar else sl
                exit_reason = "sl"
            elif highs[j] >= tp:
                raw_exit = max(opens[j], tp) if j > entry_bar else tp
                exit_reason = "tp"
            elif (j - entry_bar) >= hold_max:
                raw_exit = closes[j]
                exit_reason = "hold_max"
            elif j == n - 1:
                raw_exit = closes[j]
                exit_reason = "fold_end"

            if exit_reason is not None:
                exit_fill = raw_exit * (1.0 - half_spread)
                exit_notional = shares * exit_fill
                exit_comm = exit_notional * sell_fee
                exit_spread_cost = shares * (raw_exit - exit_fill)
                cash += (exit_notional - exit_comm)

                entry_total_cost = shares * entry_fill + entry_comm
                gross_pnl = shares * (raw_exit - raw_entry)
                total_comm = entry_comm + exit_comm
                total_spread = entry_spread_cost + exit_spread_cost
                net_pnl = (exit_notional - exit_comm) - entry_total_cost
                gross_equity += gross_pnl
                ret_pct = (net_pnl / entry_total_cost) * 100.0 if entry_total_cost > 0 else 0.0

                trades.append({
                    "fold": fold_id,
                    "entry_date": str(idx[entry_bar]),
                    "exit_date": str(idx[j]),
                    "shares": int(shares),
                    "lots": int(shares // lot_size),
                    "entry_price": round(float(entry_fill), 4),
                    "exit_price": round(float(exit_fill), 4),
                    "sl": round(float(sl), 4),
                    "tp": round(float(tp), 4),
                    "gross_pnl": round(float(gross_pnl), 2),
                    "commission": round(float(total_comm), 2),
                    "spread_cost": round(float(total_spread), 2),
                    "net_pnl": round(float(net_pnl), 2),
                    "return_pct": round(float(ret_pct), 4),
                    "holding_bars": int(j - entry_bar),
                    "exit_reason": exit_reason,
                })
                in_pos = False
                shares = 0

        # 3. Catat ekuitas mark-to-market di penutupan bar j
        mtm = cash + (shares * closes[j] if in_pos else 0.0)
        equity_curve.append(float(mtm))

        # 4. Bila flat dan sinyal aktif di penutupan bar j, jadwalkan fill di Open bar j+1
        if not in_pos and j < n - 1 and sig_arr[j]:
            pending_entry = True
            pending_atr = float(atrs[j])

    final_cash = equity_curve[-1] if equity_curve else float(initial_cash)
    ret_pct = ((final_cash / initial_cash) - 1.0) * 100.0
    gross_ret_pct = ((gross_equity / initial_cash) - 1.0) * 100.0
    wins = sum(1 for t in trades if t["net_pnl"] > 0)
    win_rate = round(wins / len(trades) * 100.0, 2) if trades else None
    fold_summary = {
        "fold": fold_id,
        "trades": len(trades),
        "win_rate_pct": win_rate,
        "return_pct": round(float(ret_pct), 4),
        "gross_return_pct": round(float(gross_ret_pct), 4),
        "total_commission": round(float(sum(t["commission"] for t in trades)), 2),
        "total_spread_cost": round(float(sum(t["spread_cost"] for t in trades)), 2),
        "max_dd_pct": _max_drawdown_pct(equity_curve),
    }
    return fold_summary, trades, equity_curve


def walk_forward_backtest(
    df: pd.DataFrame,
    *,
    train_bars: int = 252,
    test_bars: int = 63,
    horizon: int = HOLD_MAX,
    embargo: int | None = None,
    step_bars: int | None = None,
    expanding: bool = False,
    initial_cash: float = 100_000_000.0,
    buy_fee: float = BUY_FEE,
    sell_fee: float = SELL_FEE,
    spread: float = DEFAULT_SPREAD_PCT,
    risk_pct: float = RISK_PCT,
    lot_size: int = BEI_LOT_SIZE,
    hold_max: int | None = None,
    signal_fn: Callable[[pd.DataFrame, pd.DataFrame], pd.Series] | None = None,
) -> dict:
    """Backtest walk-forward ter-purge dengan embargo >= horizon, biaya BEI, dan lot 100 lembar.

    Parameter biaya default mengikuti aturan BEI / `/saran`:
    - Komisi round-trip 0,40% (`buy_fee=0.0015` + `sell_fee=0.0025`)
    - Spread/slippage 0,10% (`spread=0.001`)
    - Ukuran posisi dibulatkan ke kelipatan 100 lembar (`lot_size=100`)
    """
    eff_embargo = int(horizon) if embargo is None else int(embargo)
    if eff_embargo < horizon:
        raise ValueError(
            f"embargo ({eff_embargo}) harus >= horizon ({horizon}) untuk mencegah kebocoran label"
        )
    if initial_cash <= 0:
        raise ValueError("initial_cash harus > 0")
    if lot_size <= 0:
        raise ValueError("lot_size harus > 0")

    clean_df = _normalize_ohlcv_df(df)
    eff_hold = int(horizon) if hold_max is None else int(hold_max)
    splits = generate_purged_walk_forward_splits(
        len(clean_df),
        train_bars=train_bars,
        test_bars=test_bars,
        horizon=horizon,
        embargo=eff_embargo,
        step_bars=step_bars,
        expanding=expanding,
    )

    fold_reports: list[dict] = []
    all_trades: list[dict] = []
    stitched_equity: list[float] = [float(initial_cash)]
    comp_net = 1.0
    comp_gross = 1.0

    for sp in splits:
        train_df = clean_df.iloc[sp["train_start"]:sp["train_end"]]
        test_df = clean_df.iloc[sp["test_start"]:sp["test_end"]]
        if signal_fn is not None:
            sig = signal_fn(train_df, test_df)
        else:
            sig = _default_causal_signal(train_df, test_df)

        f_sum, f_trades, f_eq = _simulate_oos_fold(
            test_df,
            sig,
            fold_id=sp["fold"],
            initial_cash=initial_cash,
            buy_fee=buy_fee,
            sell_fee=sell_fee,
            spread=spread,
            risk_pct=risk_pct,
            lot_size=lot_size,
            hold_max=eff_hold,
        )
        fold_reports.append({
            **sp,
            "train_start_date": str(clean_df.index[sp["train_start"]]),
            "train_end_date": str(clean_df.index[sp["train_end"] - 1]),
            "test_start_date": str(clean_df.index[sp["test_start"]]),
            "test_end_date": str(clean_df.index[sp["test_end"] - 1]),
            "train_bars": int(sp["train_end"] - sp["train_start"]),
            "embargo_bars": int(sp["embargo_end"] - sp["embargo_start"]),
            "test_bars": int(sp["test_end"] - sp["test_start"]),
            **f_sum,
        })
        all_trades.extend(f_trades)

        base_eq = stitched_equity[-1]
        for eq_val in f_eq:
            stitched_equity.append(base_eq * (eq_val / initial_cash))
        comp_net *= (1.0 + f_sum["return_pct"] / 100.0)
        comp_gross *= (1.0 + f_sum["gross_return_pct"] / 100.0)

    wins_pnl = sum(t["net_pnl"] for t in all_trades if t["net_pnl"] > 0)
    loss_pnl = abs(sum(t["net_pnl"] for t in all_trades if t["net_pnl"] < 0))
    if all_trades:
        win_rate = round(sum(1 for t in all_trades if t["net_pnl"] > 0) / len(all_trades) * 100.0, 2)
        profit_factor = round(wins_pnl / loss_pnl, 4) if loss_pnl > 0 else (None if wins_pnl == 0 else float("inf"))
    else:
        win_rate = None
        profit_factor = None

    mean_fold_ret = (
        round(float(np.mean([f["return_pct"] for f in fold_reports])), 4)
        if fold_reports
        else None
    )
    all_lots_valid = all(
        t["shares"] >= lot_size and (t["shares"] % lot_size == 0)
        for t in all_trades
    )

    return {
        "config": {
            "train_bars": int(train_bars),
            "test_bars": int(test_bars),
            "horizon": int(horizon),
            "embargo": eff_embargo,
            "step_bars": int(test_bars if step_bars is None else step_bars),
            "expanding": bool(expanding),
            "initial_cash": float(initial_cash),
            "buy_fee": float(buy_fee),
            "sell_fee": float(sell_fee),
            "round_trip_commission_pct": round((buy_fee + sell_fee) * 100.0, 4),
            "spread_pct": round(float(spread) * 100.0, 4),
            "lot_size": int(lot_size),
            "hold_max": eff_hold,
        },
        "folds": fold_reports,
        "trades": all_trades,
        "summary": {
            "n_folds": len(fold_reports),
            "total_trades": len(all_trades),
            "oos_return_pct": round((comp_net - 1.0) * 100.0, 4) if fold_reports else 0.0,
            "oos_gross_return_pct": round((comp_gross - 1.0) * 100.0, 4) if fold_reports else 0.0,
            "mean_fold_return_pct": mean_fold_ret,
            "win_rate_pct": win_rate,
            "profit_factor": profit_factor if (profit_factor is not None and np.isfinite(profit_factor)) else None,
            "max_dd_pct": _max_drawdown_pct(stitched_equity),
            "total_commission": round(float(sum(t["commission"] for t in all_trades)), 2),
            "total_spread_cost": round(float(sum(t["spread_cost"] for t in all_trades)), 2),
            "all_lots_valid": all_lots_valid,
        },
    }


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
