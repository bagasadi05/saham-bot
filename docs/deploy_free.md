# Panduan Deploy Gratis SahamBot Web/PWA (Bisa Diinstall di HP Android)

SahamBot menyediakan 2 jalur deploy **gratis tanpa kartu kredit** agar antarmuka **Terminal Web / PWA** bisa diakses lewat HTTPS dari HP Android tanpa menyalakan laptop:

| Platform | Spesifikasi Gratis | Auto HTTPS & PWA | Tidur saat Idle | Catatan Disk Gratis |
|---|---|---|---|---|
| **Hugging Face Spaces (SDK Gradio Free)** *(RAM paling lega)* | **16 GB RAM, 2 vCPU** | ✅ `*.hf.space` | Tidur setelah **48 jam** idle | Disk sementara (reset saat rebuild) |
| **Render.com Free (`render.yaml`)** *(Docker resmi, 1 klik)* | 512 MB RAM, 0,1 CPU | ✅ `*.onrender.com` | Tidur setelah 15 menit idle | Disk sementara (reset saat rebuild/tidur) |

> **Wajib pasang PIN:** Baik [app.py](../app.py) maupun [Dockerfile.web](../Dockerfile.web) mengaktifkan `SAHAMBOT_CLOUD=1` dan `SAHAMBOT_LAN=1`. Tanpa mengisi secret/env **`SAHAMBOT_WEB_PIN`**, seluruh endpoint `/api/*` otomatis dikunci (HTTP 503) agar tidak bisa diakses orang lain.

---

## Opsi A — Deploy Gratis di Hugging Face Spaces (SDK Gradio Free, 16 GB RAM)

*(Catatan: SDK `Docker` di HF Spaces kini berbayar, jadi kita memakai SDK **`Gradio` → `Blank`** gratis yang menjalankan [app.py](../app.py) FastAPI di port `7860`.)*

### 1. Buat Space di Hugging Face
1. Buka `https://huggingface.co/new-space`.
2. Isi **Space name** (mis. `sahambot-bei`), pilih **SDK: `Gradio`**, template **`Blank`**, Hardware **`Free tier`**, dan **Visibility: `Private`** (disarankan).
3. Klik **Create Space**.

### 2. Pasang Secret PIN di Space
1. Masuk ke tab **Settings** di Space baru Anda → bagian **Variables and secrets**.
2. Klik **New secret**:
   - Name: `SAHAMBOT_WEB_PIN` · Value: PIN pribadi Anda (mis. 6 digit).
   - *(Opsional)* Name: `EODHD_API_KEY` · Value: API key EODHD Anda untuk fallback data BEI.

### 3. Sinkronkan Otomatis dari GitHub (Sekali Setup)
1. Di Hugging Face, buka **Settings → Access Tokens** → buat token baru dengan izin **`Write`** (salin token `hf_...`).
2. Di repo GitHub Anda (`bagasadi05/saham-bot`), buka **Settings → Secrets and variables → Actions → New repository secret**, lalu tambahkan 2 secret:
   - `HF_TOKEN` = token `hf_...` tadi
   - `HF_SPACE_ID` = `<username-hf>/<nama-space>` (contoh: `juicevoile12342/sahambot-bei`)
3. Buka tab **Actions** di GitHub → pilih workflow **Deploy to Hugging Face Space** → klik **Run workflow** (selanjutnya setiap push ke `main` akan auto-deploy).
4. Setelah Space berstatus **Running**, buka **Direct URL** `https://<username>-<nama-space>.hf.space` di **Chrome Android** → masukkan PIN → klik **Install App**.

---

## Opsi B — Deploy 1-Klik di Render.com Free (Docker)

1. Buka [https://dashboard.render.com](https://dashboard.render.com) → login dengan GitHub.
2. Klik **New +** → **Blueprint** → pilih repo `saham-bot` (otomatis membaca [render.yaml](../render.yaml) dengan `plan: free`, region **Singapore**).
3. Isi **`SAHAMBOT_WEB_PIN`** (wajib) dan `EODHD_API_KEY` (opsional) → klik **Apply**.
4. Buka URL `https://sahambot-web.onrender.com` di Chrome Android → masukkan PIN → klik **Install App**.

---

## Catatan Jujur Keterbatasan Free Tier
- **Disk sementara (*ephemeral*):** Di HF Spaces Free dan Render Free, file `store.db` akan reset saat container rebuild/restart. Gunakan tombol **Export/Import CSV** di tab Portofolio untuk cadangan transaksi.
- **Stockbit MCP lokal:** Hanya berjalan di PC lokal; di cloud, SahamBot memakai Yahoo Finance + EODHD (opsional) + idx.co.id + Google News RSS.
