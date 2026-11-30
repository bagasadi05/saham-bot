"""Lapisan teks laporan bot: laporan /analisis, konteks pasar, harga.

Dipisah dari `bot.py` supaya handler tidak lagi mencampur orkestrasi jaringan
dengan perakitan HTML. Semua fungsi di sini **murni**: menerima data yang sudah
diambil pemanggil dan mengembalikan string — tidak menyentuh jaringan, store,
atau state global, sehingga bisa diuji tanpa mock jaringan.
"""
from __future__ import annotations

from core import syariah

import html
import math

from core import analysis, data_quality, learn, powerscore, textutil


def esc(s) -> str:
    """Escape teks dinamis untuk pesan HTML Telegram (<, >, &).

    Wajib untuk semua teks dari luar (judul berita, nama emiten, string skor
    seperti 'MA20 < MA50') — kalau tidak, Telegram menolak pesan dengan
    'Can't parse entities: unsupported start tag' dan handler crash.
    """
    return html.escape(str(s))


def fmt_rp(v: float) -> str:
    """Rupiah tanpa desimal — delegasi ke core/textutil.py."""
    return textutil.rupiah(v)


def _norm_cur(currency: str | None) -> str:
    """Normalisasi kode mata uang; hanya alfanumerik yang lolos (anti HTML injection).

    Kode mata uang valid (ISO 4217) hanya huruf alfabet. Nilai apa pun dari
    sumber eksternal (mis. yfinance `financialCurrency`) yang mengandung
    karakter non-alfanumerik (mis. `<script>`) ditolak → "TIDAK TERSEDIA",
    sehingga tidak pernah masuk ke pesan HTML Telegram tanpa escaping.
    """
    s = str(currency or "").strip().upper()
    if not s:
        return "TIDAK TERSEDIA"
    if not s.isalnum() or len(s) > 10:
        return "TIDAK TERSEDIA"
    return s


def fmt_amount(v: float, currency: str | None = "IDR") -> str:
    """Format nominal fundamental sesuai mata uang asli (tanpa mengarang kurs).

    `Rp` hanya dipakai jika `currency == 'IDR'`. Mata uang lain (mis. `USD`)
    ditampilkan dengan kode mata uang aslinya; jika tidak tersedia, tidak
    ditandai `Rp`.
    """
    cur = _norm_cur(currency)
    if cur == "IDR":
        return textutil.rupiah(v)
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(fv):
        return "—"
    if cur == "TIDAK TERSEDIA":
        num = f"{fv:,.0f}" if abs(fv) >= 100 else f"{fv:,.2f}"
        return f"{num} (mata uang tidak tersedia)"
    num = f"{fv:,.0f}" if abs(fv) >= 1000 else f"{fv:,.2f}"
    return f"{cur} {num}"


def fmt_compact_amount(v: float, currency: str | None = "IDR") -> str:
    """Format ringkas nominal laporan (triliun/miliar/juta) sesuai mata uang asli."""
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(fv):
        return "—"
    cur = _norm_cur(currency)
    sign = "-" if fv < 0 else ""
    av = abs(fv)
    if cur == "IDR":
        if av >= 1e12:
            return f"{sign}Rp{av / 1e12:.2f}T"
        if av >= 1e9:
            return f"{sign}Rp{av / 1e9:.0f}M"
        if av >= 1e6:
            return f"{sign}Rp{av / 1e6:.0f}jt"
        return f"{sign}Rp{av:,.0f}".replace(",", ".")
    prefix = "" if cur == "TIDAK TERSEDIA" else f"{cur} "
    if av >= 1e12:
        return f"{sign}{prefix}{av / 1e12:.2f}T"
    if av >= 1e9:
        return f"{sign}{prefix}{av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}{prefix}{av / 1e6:.1f}M"
    return f"{sign}{prefix}{av:,.0f}"


def _rp(v) -> str:
    """Harga ringkas: 8.750 / 1.234,5 kalau pecahan."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(x):
        return "—"
    return f"{x:,.0f}" if abs(x) >= 1 else f"{x:,.2f}"


def last_macd_cross_note(score: dict) -> str:
    return f"\n⚠️ {esc(score['macd_note'])}" if score.get("macd_note") else ""


def regime_banner(reg: dict | None) -> str:
    """Satu baris konteks rezim IHSG (^JKSE SMA50 vs SMA200), jujur jika NA."""
    if not reg or reg.get("status") == "NA":
        reason = (reg or {}).get("reason") or "tidak tersedia"
        return (
            f"📊 Rezim IHSG (^JKSE): <i>tidak tersedia</i> "
            f"({esc(reason)}; porsi normal 100%)."
        )
    status = reg.get("status")
    sma50 = reg.get("sma50")
    sma200 = reg.get("sma200")
    gap = reg.get("gap_pct")
    stale_tag = " · cache lama" if reg.get("stale") else ""
    ma_txt = (
        f"SMA50 {sma50:,.0f} vs SMA200 {sma200:,.0f}"
        + (f" ({gap:+.2f}%)" if isinstance(gap, (int, float)) else "")
        if isinstance(sma50, (int, float)) and isinstance(sma200, (int, float))
        else ""
    )
    if status == "DEFENSIVE":
        pct = int(round(float(reg.get("exposure_scale", 0.5)) * 100))
        detail = f" · {ma_txt}" if ma_txt else ""
        return (
            f"🛡️ <b>Rezim IHSG defensif</b>{detail}{stale_tag} → "
            f"risiko &amp; batas alokasi dipangkas ke <b>{pct}%</b> (sisanya cash)."
        )
    detail = f" ({ma_txt}{stale_tag})" if ma_txt else ""
    return f"📊 Rezim IHSG: <b>konstruktif</b>{detail} — eksposur normal 100%."


def market_context_line(res: dict, mkt: dict | None) -> str:
    """[P2 & P9] Konteks IHSG + pembanding se-sektor (angka, bukan opini)."""
    peers = (mkt.get("peers") if mkt else None) or res.get("sector_ctx")
    if not mkt:
        out = "📊 Konteks pasar: <i>data pembanding tidak tersedia</i>"
    else:
        stock20 = res["snap"].get("ret20d")
        stock1y = res.get("ret1y")
        parts = []
        for label, stock_v, mkt_v in [("20 hari", stock20, mkt.get("ret20d")),
                                      ("1 tahun", stock1y, mkt.get("ret1y"))]:
            if stock_v is None or mkt_v is None:
                parts.append(f"{label}: —")
            else:
                diff = stock_v - mkt_v
                arah = ("unggul" if diff > 0.5
                        else ("tertinggal" if diff < -0.5 else "sejalan"))
                parts.append(f"{label}: {stock_v:+.1f}% vs IHSG {mkt_v:+.1f}% "
                             f"({arah} {diff:+.1f} poin)")
        out = "📊 Konteks pasar (IHSG, data delayed): " + " | ".join(parts)
    if peers and peers.get("peers"):
        stock20 = res["snap"].get("ret20d")
        stock1y = res.get("ret1y")
        peer_lbl = ", ".join(esc(p) for p in peers["peers"])
        sec_txt = f" [{esc(peers['sector'])}]" if peers.get("sector") else ""
        sec_parts = []
        for lbl, sv, pv in [("20 hari", stock20, peers.get("ret20d")),
                            ("1 tahun", stock1y, peers.get("ret1y"))]:
            if sv is None or pv is None:
                sec_parts.append(f"{lbl}: —")
            else:
                diff = sv - pv
                sec_parts.append(f"{lbl}: vs rata² peer {pv:+.1f}% ({diff:+.1f} poin)")
        out += f"\n🏭 Se-sektor ({peer_lbl}){sec_txt}: " + " | ".join(sec_parts)
    return out


def data_age_line(res: dict) -> str:
    """' — data per 06 Nov 2026' supaya angka tidak disangka real-time."""
    as_of = (res.get("snap") or {}).get("as_of")
    return f" — <i>data per {esc(as_of)}</i>" if as_of else ""


_SHORT_PROV_TOKENS = {"live", "cache", "cache-legacy", "fallback"}


def provenance_line(res: dict) -> str:
    """Baris metadata sumber/perbaikan/kesegaran bila tersedia pada `res`."""
    explicit_note = res.get("provenance_note")
    if explicit_note:
        txt = str(explicit_note)
        return txt if txt.endswith("\n") else f"{txt}\n"
    prov = res.get("provenance")
    prov_str = prov.strip() if isinstance(prov, str) else ""
    if prov_str and prov_str.lower() not in _SHORT_PROV_TOKENS:
        return f"🔎 <i>{esc(prov_str)}</i>\n"
    if isinstance(prov, dict) and prov:
        bits = []
        src = prov.get("provider") or prov.get("source")
        if src:
            bits.append(f"sumber {src}")
        last_bar = prov.get("last_bar_date") or prov.get("last_bar") or prov.get("as_of")
        if last_bar:
            bits.append(f"bar terakhir {last_bar}")
        rep = prov.get("repaired_count")
        if rep is None:
            rep = prov.get("repaired")
        if rep:
            bits.append(f"{rep} bar diperbaiki")
        if prov.get("stale"):
            bits.append("cache lama")
        if bits:
            return f"🔎 <i>Provenance data: {esc(', '.join(bits))}</i>\n"
    ind = res.get("ind")
    if ind is not None and hasattr(ind, "attrs"):
        fmt_fn = getattr(data_quality, "format_provenance", None)
        if callable(fmt_fn) and (
            any(
                k in ind.attrs
                for k in (
                    "provider",
                    "last_bar_date",
                    "repaired_count",
                    "provenance",
                    "adjusted",
                )
            )
            or bool(prov_str)
        ):
            txt = fmt_fn(ind)
            if txt:
                return f"🔎 <i>{esc(txt)}</i>\n"
    if prov_str:
        as_of = res.get("as_of")
        if as_of:
            return f"🔎 <i>Sumber: {esc(prov_str)} · bar terakhir {esc(str(as_of))} WIB</i>\n"
        return f"🔎 <i>{esc(prov_str)}</i>\n"
    return ""


def build_report(res: dict, fund: dict | None, news_sent: dict | None,
                 mkt: dict | None = None, *, compact: bool = False) -> str:
    snap, sc, sr = res["snap"], res["score"], res["sr"]
    # [P1] tiap sinyal diberi penjelasan 1 baris di mode pemula; di mode expert
    # (compact=True) tetap ringkas agar muat dalam 1 bubble Telegram.
    def _sig_line(s: str, mark: str) -> str:
        note = None if compact else learn.signal_note(s)
        return (f"  {mark} {esc(s)}" +
                (f" — <i>{esc(note)}</i>" if note else ""))

    bull_txt = "\n".join(_sig_line(s, "✅") for s in sc["bull"]) or "  —"
    bear_txt = "\n".join(_sig_line(s, "❌") for s in sc["bear"]) or "  —"
    ma_row = " | ".join(
        f"MA{n}:{snap['sma' + n]}" if snap.get('sma' + n) else f"MA{n}:—"
        for n in ("20", "50", "200"))
    power = powerscore.judge(sc["pct"], fund, news_sent, snap)
    conf = analysis.extra_confirmations(res["ind"])
    conf_txt = ""
    for c in conf:
        note = None if compact else learn.pro_note(c)
        conf_txt += f"  • {esc(c)}" + (f" — <i>{esc(note)}</i>" if note else "") + "\n"
    conf_txt = conf_txt.rstrip()

    # [P1] penjelasan rating & PowerScore biar tidak terasa seperti tebakan
    rating_note = esc(learn.RATING_NOTES.get(
        sc["rating"], "(penjelasan rating tidak tersedia)"))

    rsi_v = snap.get("rsi")
    if rsi_v is None:
        rsi_txt = "—"
    else:
        zone = " (oversold)" if rsi_v < 30 else (" (overbought)" if rsi_v > 70 else "")
        rsi_txt = f"{rsi_v}{zone}"

    wt = res.get("weekly")
    if wt:
        arrow_w = ("📈" if wt["direction"] == "naik"
                   else ("📉" if wt["direction"] == "turun" else "➖"))
        weekly_txt = (
            f"\n📅 Tren mingguan (1wk vs MA20): {arrow_w} "
            f"<b>{esc(wt['direction'])}</b> ({wt['pct_vs_ma']:+.1f}% vs MA20)"
        )
        if wt.get("warning"):
            weekly_txt += f"\n  ⚠️ <i>{esc(wt['warning'])}</i>"
    else:
        weekly_txt = "\n📅 Tren mingguan: <i>data mingguan tidak tersedia</i>"

    headline_txt = ""
    if news_sent and news_sent.get("details"):
        top = sorted(news_sent["details"], key=lambda d: -abs(d["sent"]))[:2]

        def _headline(d: dict) -> str:
            # URL wajib di-escape juga: '&' mentah di href = can't parse entities
            url = html.escape(str(d.get("link") or "https://finance.yahoo.com"),
                              quote=True)
            return (f"  📰 <a href=\"{url}\">{esc(d['title'][:80])}</a>" +
                    (f" <i>({d['sent']:+.1f})</i>" if d["sent"] else ""))

        heads = "\n".join(_headline(d) for d in top)
        headline_txt = (f"\n📰 <b>Berita Terkini</b> (sentimen {news_sent['emoji']} "
                        f"{news_sent['pct']:+.0f}%):\n{heads}")

    trend_lbl = sc.get("trend_label") or analysis.describe_rating(sc.get("rating"))
    disclaimer = sc.get("disclaimer") or analysis.SCORE_DISCLAIMER
    filing_line = ""
    if isinstance(fund, dict) and fund.get("filing_note"):
        filing_line = f"\n📄 <i>{esc(fund['filing_note'])}</i>"

    vol_ratio = snap["volume"] / snap["vol_avg20"] if snap.get("vol_avg20") else 0.0
    pivot_row = ""
    if sr.get("swing_support") is not None and sr.get("dist_support_pct") is not None:
        pivot_row = (
            f"\nPivot 60d : S {fmt_rp(sr['swing_support'])} (-{sr['dist_support_pct']:.1f}%) | "
            f"R {fmt_rp(sr['swing_resistance'])} (+{sr['dist_resistance_pct']:.1f}%)"
        )
    poc_info = analysis.volume_profile_poc(res["ind"])
    poc_row = (
        f"\nPOC 60d   : {fmt_rp(poc_info['poc'])} ({poc_info['dist_pct']:+.1f}% · {poc_info['position']})"
        if poc_info
        else ""
    )
    rp_info = analysis.risk_profile(res["ind"])
    risk_row = (
        f"\nRisiko 1y : MDD {rp_info['mdd_1y_pct']:.1f}% | Dari puncak 52w {rp_info['from_peak_pct']:+.1f}%"
        + (f" | Vol {rp_info['vol_annual_pct']:.0f}%/thn" if rp_info.get("vol_annual_pct") is not None else "")
        if rp_info
        else ""
    )
    metrics_box = (
        f"RSI 14    : {rsi_txt}\n"
        f"MACD Hist : {snap['macd_hist']}\n"
        f"Volume    : {snap['volume']:,.0f} ({vol_ratio:.1f}x avg 20d)\n"
        f"MA        : {ma_row}\n"
        f"Range 20d : {fmt_rp(sr['low_recent'])} — {fmt_rp(sr['high_recent'])}"
        f"{pivot_row}"
        f"{poc_row}"
        f"{risk_row}"
    )

    scenario_lines: list[str] = []
    em = analysis.expected_move_range(res["ind"])
    if em:
        b5 = em["bands"].get(5)
        b20 = em["bands"].get(20)
        if b5:
            scenario_lines.append(
                f"Gerak 5h  (±1σ) : {fmt_rp(b5['low'])} — {fmt_rp(b5['high'])} (±{b5['pct']:.1f}%)"
            )
        if b20:
            scenario_lines.append(
                f"Gerak 20h (±1σ) : {fmt_rp(b20['low'])} — {fmt_rp(b20['high'])} (±{b20['pct']:.1f}%)"
            )
    odds = analysis.historical_tp_sl_odds(res["ind"])
    if odds:
        scenario_lines.append(
            f"Odds TP2x/SL1x  : TP {odds['tp_rate_pct']:.0f}% · SL {odds['sl_rate_pct']:.0f}% "
            f"(n={odds['n']}, {odds['max_days']}h)"
        )
    scenario_block = (
        "\n\n🎲 <b>Rentang Gerak Wajar &amp; Odds Historis</b>\n"
        f"<pre>{esc(chr(10).join(scenario_lines))}</pre>"
        if scenario_lines
        else ""
    )

    conf_block = (
        f"\n\n🔬 <b>Konfirmasi Indikator Pro</b>\n"
        f"<blockquote expandable>{conf_txt}</blockquote>"
        if conf_txt
        else ""
    )
    ret1d_v = snap.get("ret1d")
    ret20d_v = snap.get("ret20d")
    ret1d_txt = f"{ret1d_v:+.2f}%" if ret1d_v is not None else "—"
    ret20d_txt = f"{ret20d_v:+.2f}%" if ret20d_v is not None else "—"

    return (
        f"{res.get('stale_note', '')}"
        f"{res.get('quality_note', '')}"
        f"{provenance_line(res)}"
        f"{res.get('fallback_note', '')}"
        f"{res.get('history_note', '')}"
        f"📊 <b>{esc(res['ticker'])}</b>"
        f"{('  ·  ' + syariah.syariah_badge(res['ticker'])) if syariah.is_syariah(res['ticker']) else ''}"
        f"  ·  <code>{fmt_rp(snap['close'])}</code>\n"
        f"<code>1d {ret1d_txt}  ·  20d {ret20d_txt}</code>"
        f"{data_age_line(res)}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{power}{filing_line}\n\n"
        f"📈 <b>Skor Teknikal</b>  ·  <b>{sc['pct']:+.0f}%</b> {sc['emoji']} <b>{esc(trend_lbl)}</b>\n"
        f"<i>{rating_note}</i>\n"
        f"ℹ️ <i>{esc(disclaimer)}</i>\n"
        f"<blockquote expandable>"
        f"✅ <b>Sinyal Positif</b>\n{bull_txt}\n\n"
        f"❌ <b>Sinyal Negatif</b>\n{bear_txt}"
        f"</blockquote>\n"
        f"{last_macd_cross_note(sc)}\n\n"
        f"📐 <b>Indikator Utama &amp; Level Kunci</b>\n"
        f"<pre>{esc(metrics_box)}</pre>"
        f"{scenario_block}"
        f"{conf_block}"
        f"{headline_txt}{weekly_txt}\n\n"
        f"{market_context_line(res, mkt)}\n\n"
        f"<blockquote>ℹ️ Skor teknikal = bacaan tren, bukan sinyal beli "
        f"(uji 2017–2026: IC +0,01 ≈ nol). Peringkat antar-emiten ada di /saran.\n"
        f"🔒 Bukan saran investasi. DYOR!</blockquote>"
    )


def _trend_line(trend: list[tuple[str, float]] | None,
                currency: str | None = "IDR") -> str | None:
    """[P3] Satu baris tren 4 kuartal + perubahan % kuartal terakhir."""
    if not trend or len(trend) < 2:
        return None

    cur = _norm_cur(currency)
    labels = [lbl for lbl, _ in trend]
    vals = [v for _, v in trend]
    base = "→".join(fmt_compact_amount(v, currency=currency) for v in vals)
    if cur == "TIDAK TERSEDIA":
        base += " (mata uang tidak tersedia)"
    chg = (vals[-1] - vals[-2]) / abs(vals[-2]) * 100 if vals[-2] != 0 else None
    arrow = " 📈" if (chg or 0) > 0 else (" 📉" if (chg or 0) < 0 else "")
    out = f"{base}{arrow}"
    if chg is not None:
        out += f" ({chg:+.1f}% kuartal terakhir)"
    out += f"\n      kuartal: {esc(' → '.join(labels))}"
    return out
