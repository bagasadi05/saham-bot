# 🚀 Panduan Deploy SahamBuddy ke VPS (5 menit)

Bot jalan 24/7 di Docker: otomatis restart bila crash/reboot, data posisi
latihan & watchlist bertahan di volume.

## Yang diperlukan

- VPS Ubuntu/Debian/Alma, **2 GB RAM** (kencang untuk fitur ML) atau 1 GB
  (pakai build `SKIP_MODEL=1`, sentimen jatuh ke lexicon)
- Docker + docker compose plugin:
  ```bash
  curl -fsSL https://get.docker.com | sh        # atau dari package manager distromu
  sudo usermod -aG docker $USER && newgrp docker
  ```
- Token bot dari [@BotFather](https://t.me/BotFather): `/newbot` → salin token
- (Disarankan) ID Telegram-mu — kirim `/id` langsung ke bot-mu saat start awal
  (atau tanyakan ke [@userinfobot](https://t.me/userinfobot)), lalu isi
  `ALLOWED_USER_IDS` (dan opsional `REQUIRE_ALLOWLIST=1`) supaya bot privat

## Langkah (Docker — cara utama)

```bash
git clone https://github.com/bagasadi05/saham-bot.git
cd saham-bot
cp .env.example .env
nano .env                # isi BOT_TOKEN=..., ALLOWED_USER_IDS=idmu, simpan
docker compose up -d --build
```

Build pertama memakan 5–15 menit (unduh python image + torch + model ML 500 MB).
Cek log:

```bash
docker compose logs -f
# muncul: "Bot jalan. Tekan Ctrl+C untuk berhenti." → tekan Ctrl+C (log saja, bot tetap jalan)
```

Test ke Telegram: kirim `/start` ke bot-mu → jawaban menu. Selesai — bot hidup 24/7.

## Uji live setelah deploy

Jalankan di chat bot (bukan di mesin dev), urut dari yang paling murah:

| # | Perintah | Yang harus terlihat | Kalau gagal |
|---|---|---|---|
| 1 | `/status` | uptime, jumlah perintah, cache, status bursa | cek `docker compose logs -f` |
| 2 | `/sektor` | daftar sektor BEI + terkuat/terlemah, **atau** pesan "diblokir Cloudflare" | idx.co.id memblokir IP VPS — bukan bug bot |
| 3 | `/cek BBCA` | 6 bagian + kesimpulan LAYAK/TUNGGU/HINDARI; bagian tanpa data ditulis "tidak tersedia" | kalau semua bagian kosong: cek koneksi Yahoo |
| 4 | `/sinyal beli bagus` | penanda ✅/⚠️/❔ + jumlah kandidat dinilai | butuh snapshot `/scan` dulu |
| 5 | `/portofolio` | "Belum ada posisi" atau daftar posisi + PnL | — |
| 6 | `/rencana BBCA 5000000` | lot, biaya, % modal, rugi maks, RR | — |

Catat tempel output `/cek` dan `/sektor` ke chat; kalau ada yang aneh, kirim
barisnya — log JSON (`LOG_JSON=1`) memudahkan mencari perintah yang gagal:

```bash
docker compose logs -f | jq 'select(.level=="ERROR")'
```

### Hasil uji data (2026-11-12, mesin dev)

Checklist dijalankan dengan data Yahoo/BEI sungguhan, tanpa polling Telegram
(mesin ini tidak punya `BOT_TOKEN`; `getMe` → `InvalidToken`). Hasil:

| Perintah | Hasil |
|---|---|
| `/status` | OK — uptime, cache, store, histori sinyal, status bursa tampil |
| `/sektor` | Jujur gagal: payload BEI tidak memuat kode sektor yang dikenal (idx.co.id memblokir IP ini) |
| `/cek BBCA` | OK — 6 bagian; ROE tidak tersedia ditulis terbuka; verdict TUNGGU |
| `/sinyal beli bagus` | OK — "tidak ada kandidat BELI" (12 emiten sampel semuanya TAHAN oleh gate tren pasar) |

Uji tingkat chat (pesan benar-benar terkirim ke Telegram) tetap harus
dijalankan di host yang punya token; langkahnya ada di tabel di atas.

### Templat hasil uji chat (tempel di chat/PR)

> Status: **menunggu eksekusi pemilik di host** — sesi dev tidak punya
> `BOT_TOKEN`, jadi empat balasan di bawah belum ada.

```
# /status
<tempel balasan /status>

# /sektor
<tempel balasan /sektor>

# /cek BBCA
<tempel balasan /cek BBCA>

# /sinyal beli bagus
<tempel balasan /sinyal beli bagus>
```

Yang dianggap lulus: `/status` menampilkan uptime & store; `/sektor` menampilkan
daftar sektor **atau** pesan "diblokir Cloudflare" (bukan traceback); `/cek`
menampilkan 6 bagian + kesimpulan; `/sinyal beli bagus` menampilkan penanda
✅/⚠️/❔ atau pesan "tidak ada kandidat BELI". Kalau ada traceback, kirim juga
`docker compose logs --tail=50`.

## Perintah sehari-hari

| Tujuan | Perintah |
|---|---|
| Lihat log | `docker compose logs -f --tail=100` |
| Update tanpa hilang data | `git pull && docker compose up -d --build` |
| Matikan/aktifkan | `docker compose down` / `docker compose up -d` |
| Cek status | `docker compose ps` (lihat kolom STATUS: `healthy`/`unhealthy`) |
| Cek isi bot | kirim `/status` di Telegram (uptime, error, isi store, cache) |

Data `store.db` (`SCHEMA_VERSION = 6`: watchlist, alert, paper trading,
`scan_history`, `real_positions`/`real_trades`, `zone_state`, `signal_context`,
`real_executions`, `chat_settings`) disimpan di folder `data/` di dalam VPS —
kebal terhadap rebuild container.

> **Catatan penting `Dockerfile` (diperbaiki 2026-11-14):** `Dockerfile` kini
> menyalin lengkap `COPY handlers/ ./handlers/` dan `COPY vendor/ ./vendor/`
> di samping `core/`, `tools/`, dan `bot.py`, serta menyetel
> `BACKUP_DIR=/app/data/backups` (selaras dengan `docker-compose.yml`).
> Pastikan membangun ulang image (`docker compose up -d --build`) jika VPS masih
> menjalankan image lama sebelum perbaikan ini.

### Cadangan & Uji Restore SQLite (`tools/backup_db.py` & `tools/check_sync.py`)

Bot otomatis menjalankan backup SQLite harian (WAL-safe via `sqlite3.Connection.backup`
+ `PRAGMA integrity_check`, rotasi 7 berkas terakhir) tiap **23:30 WIB** ke
`BACKUP_DIR` (`backups/` di lokal atau `/app/data/backups` di Docker).

1. **Buat cadangan manual kapan saja (tanpa mematikan bot):**
   ```bash
   # Di host / virtualenv:
   python tools/backup_db.py
   # Atau di dalam container Docker:
   docker compose exec saham-bot python tools/backup_db.py /app/data/backups
   ```
2. **Uji otomatis round-trip backup -> restore (tanpa menyentuh DB produksi):**
   ```bash
   python tools/check_sync.py
   # Memverifikasi [OK] backup_restore_roundtrip (membuat DB sampel v6,
   # menjalankan backup_db.py, merestore ke berkas baru, dan mengecek PRAGMA integrity_check)
   ```
3. **Langkah restore manual ke `data/store.db` (jika perlu pemulihan):**
   ```bash
   # 1. Hentikan container agar tidak ada koneksi menulis ke WAL
   docker compose stop

   # 2. Verifikasi integritas berkas cadangan yang akan direstore
   sqlite3 data/backups/store-YYYYMMDD-HHMMSS.db "PRAGMA integrity_check;"
   # Harus mencetak: ok

   # 3. Cadangkan berkas lama lalu salin berkas backup menjadi store.db
   cp data/store.db data/store.db.pre-restore
   rm -f data/store.db-wal data/store.db-shm
   cp data/backups/store-YYYYMMDD-HHMMSS.db data/store.db

   # 4. Nyalakan kembali bot & cek /status
   docker compose start
   ```

Arsip seluruh folder `data/` juga bisa dibuat dengan `tar`:

```bash
tar czf saham-data-$(date +%F).tgz data/     # saat container berhenti:
docker compose stop && tar czf ... && docker compose start
```

`store.json` versi lama (kalau ada) dimigrasikan otomatis sekali saat start,
lalu berganti nama jadi `store.json.migrated` — jangan dihapus sebelum yakin.

**Healthcheck.** Container menulis `data/heartbeat.txt` tiap 5 menit; Docker
menandai container `unhealthy` kalau file itu basi >30 menit. Lihat dengan
`docker inspect --format '{{.State.Health.Status}}' saham-bot`.

## Varian slim (RAM kecil / HDD kecil)

```bash
SKIP_MODEL=1 docker compose up -d --build
```

Build ini tidak memasang `torch`/`transformers` dan tidak mengunduh model —
semua fitur tetap jalan kecuali sentimen ML, yang otomatis jatuh ke lexicon.

## Alternatif tanpa Docker (systemd)

```bash
sudo apt install -y python3-pip python3-venv
sudo mkdir -p /opt/saham-bot && sudo chown $USER /opt/saham-bot
git clone https://github.com/bagasadi05/saham-bot.git /opt/saham-bot
cd /opt/saham-bot
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # inti; tambah requirements-ml.txt untuk model ML
cp .env.example .env && nano .env

# servis systemd:
sudo tee /etc/systemd/system/saham-bot.service > /dev/null <<'EOF'
[Unit]
Description=SahamBuddy Telegram bot
After=network-online.target

[Service]
User=KAMU
WorkingDirectory=/opt/saham-bot
EnvironmentFile=/opt/saham-bot/.env
Environment=NO_PROXY=localhost,127.0.0.1,::1
Environment=HEARTBEAT_FILE=/opt/saham-bot/heartbeat.txt
ExecStart=/opt/saham-bot/run.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now saham-bot
journalctl -u saham-bot -f        # lihat log
```

## Anti-jebakan

- 🔒 **BOT_TOKEN tidak pernah masuk git** (`.gitignore` mengunci `.env`).
  Kalau takut bocor: @BotFather → `/revoke` → buat token baru → update `.env`
- 📵 Jaringan VPS kadang punyai limit unduhan — jika build freeze di layer
  model, jalankan ulang `docker compose build` (unduhan resume otomatis,
  `.dockerignore` & chunk 4 MB anti-putus)
- 📊 Data BEI (`/bandar`) kadang diblokir Cloudflare saat bot ditempatkan di
  IP datacenter — itu normal, bot kasih pesan jujur + alternatif `/analisis`
- 🔄 **Restart cepat setelah VM reboot (mode supervisor):** bila menjalankan tanpa
  Docker/systemd, hidupkan ulang dengan satu perintah:
  `nohup ./run-supervised.sh >> bot.log 2>&1 &`
- 🗓️ Kalender bursa memakai paket `exchange_calendars` (XIDX). Kalau SKB cuti
  bersama tahun berjalan belum masuk paket, isi `MARKET_HOLIDAYS` di `.env`
  supaya job alert & autoscan tidak jalan di hari libur
- ⚠️ Bukan saran investasi — DYOR senantiasa


## Alternatif Native VPS tanpa Docker (`systemd` 24/7)

Jika ingin menjalankan `bot.py` langsung di VPS Ubuntu/Debian tanpa Docker (paling ringan dan stabil, auto-restart saat *crash*/*reboot*, user non-root `botuser`, serta alert Telegram saat gagal):

```bash
git clone https://github.com/bagasadi05/saham-bot.git /opt/saham-bot
cd /opt/saham-bot
sudo bash deploy/systemd/install-systemd.sh
sudo nano /opt/saham-bot/.env   # isi BOT_TOKEN, ALLOWED_USER_IDS, ADMIN_CHAT_ID
sudo systemctl enable --now saham-bot
```

Perintah pengelolaan harian:

- Status & RAM: `sudo systemctl status saham-bot`
- Log real-time: `sudo journalctl -u saham-bot -f`
- Restart setelah update: `sudo -u botuser git -C /opt/saham-bot pull origin main && sudo systemctl restart saham-bot`

File konfigurasi lengkap tersedia di `deploy/systemd/saham-bot.service` dan `deploy/systemd/saham-bot-alert.service`. Pastikan tidak menjalankan `tools/keepalive.py` bersamaan dengan `systemd` agar tidak terjadi konflik *double polling* Telegram.
