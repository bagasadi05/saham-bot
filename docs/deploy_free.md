# Panduan Deploy Gratis SahamBot Web/PWA (Bisa Diinstall di HP Android)

SahamBot menyediakan [Dockerfile.web](../Dockerfile.web) dan [render.yaml](../render.yaml) agar antarmuka **Terminal Web / PWA** bisa diakses lewat HTTPS dari HP Android tanpa perlu menyalakan laptop dan **tanpa biaya bulanan**.

> **Wajib pasang PIN:** [Dockerfile.web](../Dockerfile.web) mengaktifkan `SAHAMBOT_CLOUD=1` dan `SAHAMBOT_LAN=1`. Tanpa mengisi env **`SAHAMBOT_WEB_PIN`**, seluruh endpoint `/api/*` otomatis dikunci (HTTP 503) agar tidak bisa diakses orang lain di internet.

---

## Opsi A — Deploy 1-Klik di Render.com Free (Gratis Tanpa Kartu Kredit)

1. Buka https://dashboard.render.com → login dengan **GitHub**.
2. Klik **New +** → **Blueprint** → pilih repo `bagasadi05/saham-bot`.
3. Render otomatis membaca [render.yaml](../render.yaml) (`plan: free`, region **Singapore**, memakai [Dockerfile.web](../Dockerfile.web) mode hemat RAM `SKIP_MODEL=1`).
4. Isi Environment Variable saat diminta:
   - **`SAHAMBOT_WEB_PIN`** *(wajib)*: isi PIN pribadi Anda (mis. 6 digit).
   - **`EODHD_API_KEY`** *(opsional)*: isi bila ingin fallback harga EODHD selain Yahoo Finance.
5. Klik **Apply** → tunggu build Docker selesai (~3–5 menit) hingga status **`Live`**.
6. Buka URL `https://sahambot-web.onrender.com` di **Chrome Android** → masukkan PIN → klik **Install App** (atau menu Chrome → *Add to Home screen*).

### Tips Pemakaian di Render Free (512 MB RAM)
- **Scan Cepat (Papan Utama):** Untuk hemat RAM 512 MB, prioritaskan tombol **Scan Cepat** saat scan dari HP.
- **Spin-down 15 menit:** Bila baru dibuka setelah lama idle, tunggu ~30–50 detik sampai container bangun. *(Opsional: pasang uptime monitor gratis ke `/api/health` khusus jam bursa BEI `08:45–16:30 WIB` agar selalu responsif saat pasar buka dan tetap jauh di bawah batas 750 jam/bulan.)*
- **Disk sementara (*ephemeral*):** Data `store.db` akan reset saat container restart/redeploy — gunakan tombol **Export/Import CSV** di tab Portofolio untuk cadangan transaksi.

---

## Opsi B — Alternatif Gratis Lainnya
- **PC Lokal + Tailscale (Gratis, disk permanen + Stockbit MCP):** Bila PC/laptop di rumah menyala, cukup aktifkan Tailscale di PC & HP Android lalu klik tombol **HP** (QR Code) di kanan atas Terminal SahamBot.
- **Oracle Cloud Always Free (24/7 + disk permanen 200 GB):** Bila butuh server cloud permanen 24/7 (termasuk Telegram `bot.py` + `store.db` tidak pernah reset), jalankan [Dockerfile.web](../Dockerfile.web) / [Dockerfile](../Dockerfile) di VM ARM Always Free.
