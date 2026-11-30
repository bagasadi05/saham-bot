"""Pengukuran survivorship bias — membandingkan universe statis vs point-in-time.

Angka bias dihitung dengan menyaring dataset riset sesuai keanggotaan LQ45
pada masing-masing tanggal (`start <= date <= end`), lalu menjalankan evaluasi
walk-forward pada kedua dataset (statis vs point-in-time). Emiten yang sudah
delisting atau keluar dari indeks dan tidak tersedia datanya dicatat secara
eksplisit di `missing_delisted` tanpa pernah mengarang data.

Format `--membership` (JSON):
    [{"ticker": "BBCA", "start": "2020-01-01", "end": "2024-12-31"}, ...]
atau {"membership": [ ... ]}

Pakai:
    python research/bias.py --membership research/lq45_membership_2016-2026.json --dry-run
    python research/bias.py --membership research/lq45_membership_2016-2026.json --run
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REQUIRED = ("ticker", "start")
DEFAULT_REPORT_PATH = os.path.join("temp", "research", "pit_bias_report.json")


def _norm_ticker(ticker: str) -> str:
    return str(ticker).upper().strip().replace(".JK", "")


def load_membership(path: str) -> list[dict]:
    """Baca dan validasi daftar keanggotaan universe."""
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"{path} tidak ada — butuh keanggotaan universe point-in-time "
            "dan daftar delisting sebelum menghitung bias")
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    rows = raw.get("membership") if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or not rows:
        raise ValueError("membership harus berisi daftar objek")
    clean: list[dict] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"baris {i}: harus objek")
        missing = [k for k in REQUIRED if not row.get(k)]
        if missing:
            raise ValueError(f"baris {i}: field wajib hilang: {', '.join(missing)}")
        start = str(row["start"])[:10]
        end_raw = row.get("end")
        end = str(end_raw)[:10] if end_raw else None
        if end is not None and start > end:
            raise ValueError(f"baris {i}: tanggal start ({start}) > end ({end})")
        entry: dict = {
            "ticker": _norm_ticker(row["ticker"]),
            "start": start,
            "end": end,
        }
        if "delisted" in row:
            entry["delisted"] = bool(row["delisted"])
        clean.append(entry)
    return clean


def filter_by_membership(df: pd.DataFrame, membership: list[dict]) -> pd.DataFrame:
    """Saring dataset riset agar tiap baris hanya masuk jika ticker menjadi anggota pada tanggal itu."""
    if df is None or df.empty or not membership:
        return df.iloc[0:0].copy() if df is not None else pd.DataFrame()
    dates = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    tickers = df["ticker"].astype(str).str.upper().str.strip().str.replace(".JK", "", regex=False)

    intervals_by_ticker: dict[str, list[tuple[str, str | None]]] = {}
    for row in membership:
        t = _norm_ticker(row["ticker"])
        intervals_by_ticker.setdefault(t, []).append((str(row["start"])[:10],
                                                      str(row["end"])[:10] if row.get("end") else None))

    mask = pd.Series(False, index=df.index)
    for t, spans in intervals_by_ticker.items():
        t_mask = tickers == t
        if not t_mask.any():
            continue
        date_ok = pd.Series(False, index=df.index)
        for start, end in spans:
            cond = dates >= start
            if end:
                cond = cond & (dates <= end)
            date_ok = date_ok | cond
        mask = mask | (t_mask & date_ok)
    return df.loc[mask].copy().reset_index(drop=True)


def account_delisted_tickers(
    df_all: pd.DataFrame,
    membership: list[dict],
    *,
    df_static: pd.DataFrame | None = None,
) -> dict:
    """Catat secara transparan emiten aktif, keluar/delisted, dan yang datanya tidak tersedia.

    Data yang hilang tidak pernah diisi atau dipalsukan — seluruh ticker yang
    tercatat di `membership` namun tidak ada di `df_all` dilaporkan dalam
    `missing_delisted`.
    """
    all_members: set[str] = set()
    active_set: set[str] = set()
    explicit_delisted: set[str] = set()
    for row in membership:
        t = _norm_ticker(row["ticker"])
        all_members.add(t)
        if row.get("end") is None:
            active_set.add(t)
        if row.get("delisted"):
            explicit_delisted.add(t)

    removed_set = all_members - active_set
    if df_all is not None and not df_all.empty and "ticker" in df_all.columns:
        present_raw = {_norm_ticker(t) for t in df_all["ticker"].dropna().unique()}
    else:
        present_raw = set()

    present_members = sorted(all_members & present_raw)
    present_removed = sorted(removed_set & present_raw)
    missing_delisted = sorted(all_members - present_raw)
    missing_removed = sorted(removed_set - present_raw)
    missing_active = sorted(active_set - present_raw)
    coverage_pct = (
        round(len(present_members) / len(all_members) * 100.0, 2)
        if all_members
        else 0.0
    )

    future_member_leaked_rows = 0
    if df_static is not None and not df_static.empty:
        pit_static = filter_by_membership(df_static, membership)
        future_member_leaked_rows = int(len(df_static) - len(pit_static))

    return {
        "membership_total_tickers": len(all_members),
        "active_tickers_count": len(active_set),
        "removed_tickers_count": len(removed_set),
        "present_tickers_count": len(present_members),
        "present_removed_tickers": present_removed,
        "explicit_delisted_tickers": sorted(explicit_delisted),
        "missing_delisted": missing_delisted,
        "missing_delisted_count": len(missing_delisted),
        "missing_removed_tickers": missing_removed,
        "missing_active_tickers": missing_active,
        "coverage_pct": coverage_pct,
        "future_member_leaked_rows": future_member_leaked_rows,
    }


def _extract_quintile_metrics(oos_q: list[dict], sub: pd.DataFrame) -> tuple[float | None, float | None]:
    """Ambil top-quintile excess return (%) dan spread Q5-Q1 (%) dari OOS quintiles atau fallback score."""
    from research import evaluate

    rows = oos_q
    if (not rows or len(rows) < 2) and sub is not None and not sub.empty and "score" in sub.columns:
        score_df = sub[["date", "score", "fwd"]].dropna().rename(columns={"score": "pred"})
        rows = evaluate.summarize_quintile_bands(score_df)

    if rows and len(rows) >= 2:
        q1_row = rows[0]
        q5_row = rows[-1]
        q1 = next((q1_row[k] for k in ("excess_pct", "excess_ret_pct", "mean_pct") if q1_row.get(k) is not None), None)
        q5 = next((q5_row[k] for k in ("excess_pct", "excess_ret_pct", "mean_pct") if q5_row.get(k) is not None), None)
        top_exc = round(float(q5), 4) if q5 is not None else None
        spread = round(float(q5) - float(q1), 4) if (q1 is not None and q5 is not None) else None
        return top_exc, spread

    # Fallback untuk universe sangat kecil (<5 emiten/tanggal): bandingkan paruh atas vs bawah
    if sub is not None and not sub.empty and {"date", "score", "fwd"}.issubset(sub.columns):
        d = sub[["date", "score", "fwd"]].dropna().copy()
        if not d.empty:
            d["excess"] = d["fwd"] - d.groupby("date")["fwd"].transform("mean")
            d["rank_pct"] = d.groupby("date")["score"].rank(pct=True)
            top = d[d["rank_pct"] > 0.5]["excess"]
            bot = d[d["rank_pct"] <= 0.5]["excess"]
            if len(top) > 0 and len(bot) > 0:
                top_exc = round(float(top.mean()) * 100.0, 4)
                spread = round((float(top.mean()) - float(bot.mean())) * 100.0, 4)
                return top_exc, spread

    return None, None


def _diff(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    if not (np.isfinite(a) and np.isfinite(b)):
        return None
    return round(float(a) - float(b), 4)


def compare_static_vs_pit(
    df_static: pd.DataFrame,
    df_all: pd.DataFrame,
    membership: list[dict],
    *,
    horizon: int = 20,
    years: list[int] | None = None,
    embargo: int | None = None,
    min_tickers_per_date: int | None = None,
) -> dict:
    """Bandingkan metrik OOS universe statis vs point-in-time beserta akuntansi delisting."""
    from research import evaluate

    embargo_days = int(horizon) if embargo is None else int(embargo)
    if embargo_days < 0:
        raise ValueError("embargo tidak boleh negatif")

    years = list(years) if years is not None else [2022, 2023, 2024, 2025, 2026]
    min_n = evaluate.MIN_TICKERS_PER_DATE if min_tickers_per_date is None else max(2, int(min_tickers_per_date))

    df_pit = filter_by_membership(df_all, membership)
    acct = account_delisted_tickers(df_all, membership, df_static=df_static)
    feats = [c for c in df_static.columns if c.startswith("f_")]

    def _eval_slice(sub: pd.DataFrame) -> dict:
        if sub is None or sub.empty:
            return {
                "n_rows": 0,
                "n_tickers": 0,
                "ic_mean": None,
                "ic_t_hac": None,
                "ic_n_dates": 0,
                "wf_mean_ic": None,
                "oos_ic": None,
                "mean_fwd_return_pct": None,
                "top_quintile_excess_pct": None,
                "q5_q1_spread": None,
            }
        ic_series = evaluate.xs_ic(sub, "score", min_n=min_n) if "score" in sub.columns else pd.Series(dtype=float)
        ic_s = evaluate.ic_summary(ic_series, horizon)

        wf_sum: dict = {}
        oos_q: list[dict] = []
        if feats:
            wf, oos_q, _ = evaluate.walk_forward(sub, feats, horizon, years, embargo_days)
            wf_sum = evaluate._wf_summary(wf)

        wf_mean_ic = wf_sum.get("ic_model_mean")
        oos_ic = wf_mean_ic if wf_mean_ic is not None else ic_s.get("mean_ic")
        top_exc, spread = _extract_quintile_metrics(oos_q, sub)
        fwd_clean = sub["fwd"].dropna() if "fwd" in sub.columns else pd.Series(dtype=float)
        mean_fwd_pct = round(float(fwd_clean.mean()) * 100.0, 4) if len(fwd_clean) else None

        return {
            "n_rows": int(len(sub)),
            "n_tickers": int(sub["ticker"].nunique()),
            "ic_mean": ic_s.get("mean_ic"),
            "ic_t_hac": ic_s.get("t_hac"),
            "ic_n_dates": int(ic_s.get("n_dates") or 0),
            "wf_mean_ic": wf_mean_ic,
            "oos_ic": oos_ic,
            "mean_fwd_return_pct": mean_fwd_pct,
            "top_quintile_excess_pct": top_exc,
            "q5_q1_spread": spread,
        }

    st_res = _eval_slice(df_static)
    pit_res = _eval_slice(df_pit)

    return {
        "meta": {
            "horizon": int(horizon),
            "embargo": embargo_days,
            "years": years,
        },
        "static": st_res,
        "point_in_time": pit_res,
        "bias": {
            "oos_ic_delta": _diff(st_res["oos_ic"], pit_res["oos_ic"]),
            "ic_mean_delta": _diff(st_res["ic_mean"], pit_res["ic_mean"]),
            "wf_ic_diff_static_minus_pit": _diff(st_res["wf_mean_ic"], pit_res["wf_mean_ic"]),
            "excess_return_delta_pct": _diff(st_res["top_quintile_excess_pct"], pit_res["top_quintile_excess_pct"]),
            "q5_q1_spread_diff_pct": _diff(st_res["q5_q1_spread"], pit_res["q5_q1_spread"]),
            "mean_return_delta_pct": _diff(st_res["mean_fwd_return_pct"], pit_res["mean_fwd_return_pct"]),
        },
        "missing_delisted": acct["missing_delisted"],
        "missing_or_delisted_tickers": acct["missing_delisted"],
        "delisted_accounting": acct,
        "membership_total_tickers": acct["membership_total_tickers"],
    }


def save_bias_report(report: dict, out_path: str = DEFAULT_REPORT_PATH) -> str:
    """Simpan laporan survivorship bias PIT terstruktur ke file JSON."""
    parent = os.path.dirname(os.path.abspath(out_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--membership", help="JSON keanggotaan universe + delisting")
    ap.add_argument("--dry-run", action="store_true",
                    help="validasi input saja, tanpa unduh data")
    ap.add_argument("--run", action="store_true",
                    help="jalankan perbandingan statis vs point-in-time pada data historis")
    ap.add_argument("--period", default="10y")
    ap.add_argument("--horizon", type=int, default=20)
    ap.add_argument("--embargo", type=int, default=None,
                    help="jeda embargo (hari); default = horizon")
    ap.add_argument("--out", default=DEFAULT_REPORT_PATH)
    args = ap.parse_args(argv)

    if not args.membership:
        print("Butuh --membership (JSON keanggotaan universe point-in-time). "
              "Tanpa itu bias tidak bisa diukur tanpa mengarang.",
              file=sys.stderr)
        return 2
    try:
        rows = load_membership(args.membership)
    except (OSError, ValueError) as exc:
        print(f"Gagal membaca membership: {exc}", file=sys.stderr)
        return 2

    tickers = sorted({r["ticker"] for r in rows})
    print(f"Membership terbaca: {len(rows)} baris, {len(tickers)} emiten.")
    if args.dry_run or not args.run:
        print("Dry-run: pakai --run untuk menjalankan pengukuran bias statis vs point-in-time.")
        return 0

    from core import saran
    from research import evaluate

    static_tickers = list(dict.fromkeys(saran.LQ45))
    cache_dir = os.path.dirname(args.out) or os.path.join("temp", "research")
    os.makedirs(cache_dir, exist_ok=True)
    st_cache = os.path.join(cache_dir, f"dataset_{args.period}_h{args.horizon}_{len(static_tickers)}.pkl")
    all_cache = os.path.join(cache_dir, f"dataset_{args.period}_h{args.horizon}_{len(tickers)}_pit.pkl")
    if os.path.exists(st_cache):
        df_static = pd.read_pickle(st_cache)
    else:
        print(f"Membangun dataset statis ({len(static_tickers)} emiten)...")
        df_static = evaluate.build_dataset(static_tickers, args.period, args.horizon)
        df_static.to_pickle(st_cache)
    if os.path.exists(all_cache):
        df_all = pd.read_pickle(all_cache)
    else:
        print(f"Membangun dataset historis ({len(tickers)} emiten)...")
        df_all = evaluate.build_dataset(tickers, args.period, args.horizon)
        df_all.to_pickle(all_cache)

    report = compare_static_vs_pit(
        df_static,
        df_all,
        rows,
        horizon=args.horizon,
        embargo=args.embargo,
    )
    save_bias_report(report, args.out)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
