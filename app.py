"""Entrypoint SahamBot Web/PWA untuk Hugging Face Spaces (SDK Gradio Free) & cloud.

Menjalankan FastAPI `desktop_web.api:app` di port 7860 (atau `$PORT`) dengan
pengaman fail-closed `SAHAMBOT_CLOUD=1` + `SAHAMBOT_LAN=1` sehingga seluruh
endpoint `/api/*` wajib melewati PIN `SAHAMBOT_WEB_PIN`.
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "temp" / "cloud_data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("TZ", "Asia/Jakarta")
os.environ.setdefault("SAHAMBOT_CLOUD", "1")
os.environ.setdefault("SAHAMBOT_LAN", "1")
os.environ.setdefault("SAHAMBOT_LOCAL_ONLY", "1")
os.environ.setdefault("STORE_DB", str(DATA_DIR / "store.db"))
os.environ.setdefault("STORE_FILE", str(DATA_DIR / "store.json"))
os.environ.setdefault("SAHAMBOT_CACHE", str(DATA_DIR / "cache"))

from desktop_web.api import app  # noqa: E402


def main() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", "7860") or 7860)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
