#!/usr/bin/env python3
"""
SamBoyBot Keep-Alive Manager
Menjaga proses `bot.py` tetap berjalan dengan auto-restart, exponential backoff,
batas restart per jam, dan forwarding signal shutdown yang rapi.
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_RESTART_DELAY = 15       # detik awal sebelum restart
MAX_RESTART_DELAY = 300          # maksimal delay (5 menit)
HEALTHY_UPTIME_SEC = 120         # reset backoff jika bot hidup >= 2 menit
MAX_RESTARTS_PER_HOUR = 15
LOG_FILE = str(ROOT / "bot_keepalive.log")
PID_FILE = str(ROOT / "bot_keepalive.pid")
STATUS_FILE = str(ROOT / "bot_status.txt")


class KeepAliveManager:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.should_stop = False
        self.restart_count = 0
        self.restart_timestamps: list[float] = []
        self.current_delay = args.restart_delay
        self.child: subprocess.Popen | None = None
        self.setup_logging()
        self.setup_signals()

    def setup_logging(self) -> None:
        logger = logging.getLogger("sahambot.keepalive")
        logger.setLevel(logging.INFO)
        logger.handlers.clear()
        logger.propagate = False

        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(formatter)
        logger.addHandler(console)

        file_handler = RotatingFileHandler(
            self.args.log_file,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

        self.logger = logger

    def setup_signals(self) -> None:
        signal.signal(signal.SIGINT, self.handle_signal)
        signal.signal(signal.SIGTERM, self.handle_signal)

    def handle_signal(self, signum, _frame) -> None:
        self.logger.warning("Menerima signal %s. Menghentikan bot dengan rapi...", signum)
        self.should_stop = True
        self._stop_child()

    def _stop_child(self) -> None:
        proc = self.child
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.logger.warning("Child PID %s tidak berhenti dalam 10d — paksa kill.", proc.pid)
            proc.kill()
        except OSError:
            pass

    def write_pid(self) -> None:
        try:
            Path(self.args.pid_file).write_text(str(os.getpid()), encoding="utf-8")
        except OSError as exc:
            self.logger.warning("Gagal menulis PID file: %s", exc)

    def remove_pid(self) -> None:
        try:
            Path(self.args.pid_file).unlink(missing_ok=True)
        except OSError:
            pass

    def update_status(self, status: str, extra: str = "") -> None:
        try:
            lines = [
                f"Status    : {status}",
                f"Updated   : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"ManagerPID: {os.getpid()}",
                f"ChildPID  : {self.child.pid if self.child and self.child.poll() is None else '-'}",
                f"Restarts  : {self.restart_count}",
            ]
            if extra:
                lines.append(f"Info      : {extra}")
            Path(self.args.status_file).write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass

    def can_restart(self) -> bool:
        now = time.time()
        self.restart_timestamps = [t for t in self.restart_timestamps if now - t < 3600]
        if len(self.restart_timestamps) >= self.args.max_restarts:
            self.logger.error(
                "Terlalu banyak restart (%dx dalam 1 jam). Bot dihentikan untuk mencegah loop.",
                self.args.max_restarts,
            )
            return False
        return True

    def _child_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = ""
        env.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")
        ca = "/etc/ssl/certs/ca-certificates.crt"
        if os.path.exists(ca):
            env.setdefault("SSL_CERT_FILE", ca)
            env.setdefault("REQUESTS_CA_BUNDLE", ca)
            env.setdefault("CURL_CA_BUNDLE", ca)
        return env

    def run_bot_once(self) -> int:
        """Jalankan `bot.py` sebagai subprocess terkelola dan kembalikan exit code."""
        cmd = [sys.executable, str(Path(self.args.target).resolve())]
        bot_log_path = Path(self.args.bot_log)
        self.logger.info("Menjalankan: %s (log -> %s)", " ".join(cmd), bot_log_path)

        with bot_log_path.open("a", encoding="utf-8") as log_fp:
            self.child = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                env=self._child_env(),
                stdout=log_fp,
                stderr=subprocess.STDOUT,
            )
            self.update_status("RUNNING", f"target={Path(self.args.target).name}")
            while True:
                rc = self.child.poll()
                if rc is not None:
                    return rc
                if self.should_stop:
                    self._stop_child()
                    return 0
                time.sleep(1)

    def run(self) -> None:
        self.write_pid()
        self.logger.info("=" * 60)
        self.logger.info("Keep-Alive Manager dimulai (PID=%s, max=%d/jam)", os.getpid(), self.args.max_restarts)
        self.logger.info("=" * 60)
        self.update_status("STARTING")

        try:
            while not self.should_stop:
                started = time.time()
                rc = self.run_bot_once()
                uptime = time.time() - started

                if self.should_stop or rc == 0:
                    self.logger.info("Bot berhenti normal (rc=%s, uptime=%.0fd).", rc, uptime)
                    break

                # Reset exponential backoff jika bot sempat hidup sehat cukup lama
                if uptime >= self.args.healthy_uptime:
                    self.current_delay = self.args.restart_delay

                self.restart_count += 1
                self.logger.error("Bot crash (rc=%s, uptime=%.0fd).", rc, uptime)
                self.update_status("CRASHED", f"rc={rc}, uptime={uptime:.0f}s")

                if not self.can_restart():
                    self.update_status("STOPPED", "Too many restarts")
                    break

                self.restart_timestamps.append(time.time())
                self.logger.warning(
                    "Restart ke-%d dalam %d detik...", self.restart_count, self.current_delay
                )
                for _ in range(self.current_delay):
                    if self.should_stop:
                        break
                    time.sleep(1)

                self.current_delay = min(self.current_delay * 2, self.args.max_delay)
        finally:
            self._stop_child()
            self.logger.info("Keep-Alive Manager berhenti.")
            self.update_status("STOPPED")
            self.remove_pid()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SamBoyBot Keep-Alive Manager")
    parser.add_argument("--target", default=str(ROOT / "bot.py"), help="Script bot target")
    parser.add_argument("--bot-log", default=str(ROOT / "bot.log"), help="Log output bot")
    parser.add_argument("--log-file", default=LOG_FILE, help="File log manager")
    parser.add_argument("--pid-file", default=PID_FILE, help="File PID manager")
    parser.add_argument("--status-file", default=STATUS_FILE, help="File status")
    parser.add_argument("--restart-delay", type=int, default=DEFAULT_RESTART_DELAY)
    parser.add_argument("--max-delay", type=int, default=MAX_RESTART_DELAY)
    parser.add_argument("--healthy-uptime", type=int, default=HEALTHY_UPTIME_SEC)
    parser.add_argument("--max-restarts", type=int, default=MAX_RESTARTS_PER_HOUR)
    return parser.parse_args(argv)


if __name__ == "__main__":
    KeepAliveManager(parse_args()).run()
