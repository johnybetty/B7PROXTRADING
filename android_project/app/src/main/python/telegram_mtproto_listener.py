"""telegram_mtproto_listener.py — Opsional Listener MTProto (Bot-to-Bot / Channel Telegram).

Kenapa modul ini diperlukan?
  Telegram Bot API (`getUpdates`) secara resmi menyaring pesan yang dikirim oleh bot lain.
  Jika indikator MT4 Anda mengirim sinyal ke sebuah Channel/Grup menggunakan Bot A,
  modul opsional ini membaca pesan tersebut lewat sesi MTProto user (`telethon`),
  mem-parsing sinyalnya dengan `telegram_notifier.parse_signal_text()`, lalu meneruskannya
  ke pipeline eksekusi yang sama di `B7PROXTRADING` (ideal untuk expiry >= 60 detik).

Catatan:
  - `telethon` bersifat OPSIONAL (lazy import). Tanpa `telethon`, modul tetap aman diimpor
    di Android Chaquopy maupun PyInstaller `.exe` tanpa error.
  - Untuk memakai di PC:
      1. `pip install telethon`
      2. Ambil `api_id` & `api_hash` di https://my.telegram.org
      3. Isi `mtproto_api_id`, `mtproto_api_hash`, `mtproto_source_chats` lalu jalankan:
         `python telegram_mtproto_listener.py`
         (login OTP 1x untuk menyimpan file sesi lokal `b7pro_mtproto.session`).
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.request

from telegram_notifier import parse_signal_text


def is_telethon_available() -> bool:
    try:
        import telethon  # noqa: F401
        return True
    except ImportError:
        return False


def _parse_chat_targets(raw: str) -> List[Any]:
    out: List[Any] = []
    for part in str(raw or "").replace(";", ",").split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok.lstrip("-").isdigit():
            out.append(int(tok))
        else:
            out.append(tok)
    return out


class MTProtoSignalListener:
    """Listener opsional berbasis Telethon untuk menangkap pesan sinyal bot lain di channel/grup."""

    def __init__(
        self,
        on_signal: Callable[..., Dict[str, Any]],
        session_path: str = "b7pro_mtproto",
    ) -> None:
        self._on_signal = on_signal
        self._session_path = session_path
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._seen: Dict[str, float] = {}
        self.last_status: str = "IDLE"
        self.last_error: str = ""
        self.received_count: int = 0

    def status(self) -> Dict[str, Any]:
        return {
            "telethon_installed": is_telethon_available(),
            "running": self._running,
            "status": self.last_status,
            "error": self.last_error,
            "received_count": self.received_count,
        }

    def start(
        self,
        api_id: int,
        api_hash: str,
        source_chats: str,
        default_pair: str = "Z-CRY/IDX",
        min_expiry_sec: int = 60,
        max_age_sec: int = 15,
    ) -> Dict[str, Any]:
        if not is_telethon_available():
            self.last_status = "TELETHON_NOT_INSTALLED"
            self.last_error = "Jalankan: pip install telethon"
            return {"ok": False, "error": self.last_error}
        targets = _parse_chat_targets(source_chats)
        if not api_id or not api_hash or not targets:
            return {"ok": False, "error": "api_id, api_hash, dan source_chats wajib diisi"}
        if not os.path.exists(f"{self._session_path}.session"):
            self.last_status = "SESSION_MISSING"
            self.last_error = "Jalankan login OTP 1x via: python telegram_mtproto_listener.py"
            return {"ok": False, "error": self.last_error}
        if self._running:
            return {"ok": True, "status": "ALREADY_RUNNING"}

        self._running = True
        self.last_status = "CONNECTING"
        self.last_error = ""

        def _runner() -> None:
            import asyncio
            from telethon import TelegramClient, events

            async def _main() -> None:
                client = TelegramClient(self._session_path, int(api_id), str(api_hash))
                await client.connect()
                if not await client.is_user_authorized():
                    self.last_status = "UNAUTHORIZED"
                    self.last_error = "Sesi belum login; jalankan python telegram_mtproto_listener.py"
                    self._running = False
                    return
                self.last_status = "LISTENING"

                @client.on(events.NewMessage(chats=targets))
                async def _handler(event: Any) -> None:
                    text = str(getattr(event.message, "message", "") or "").strip()
                    if not text:
                        return
                    msg_dt = getattr(event.message, "date", None)
                    msg_ts = msg_dt.timestamp() if msg_dt else time.time()
                    if max_age_sec > 0 and (time.time() - msg_ts) > max_age_sec:
                        return
                    parsed = parse_signal_text(
                        text=text,
                        default_pair=default_pair,
                        default_expiry_sec=max(60, min_expiry_sec),
                        min_expiry_sec=min_expiry_sec,
                        require_pair_for_free_text=True,
                    )
                    if not parsed or not parsed.get("ok"):
                        return
                    bucket = int(msg_ts // 60)
                    key = f"{parsed['pair']}:{parsed['direction']}:{bucket}"
                    now = time.time()
                    for k in [k for k, ts in self._seen.items() if now - ts > 90.0]:
                        self._seen.pop(k, None)
                    if key in self._seen:
                        return
                    self._seen[key] = now
                    self.received_count += 1
                    self._on_signal(
                        direction=parsed["direction"],
                        pair=parsed["pair"],
                        duration_seconds=parsed["duration_seconds"],
                        pattern="TG_MTPROTO",
                        reason=parsed["reason"],
                        source="MTPROTO",
                    )

                while self._running:
                    await asyncio.sleep(0.5)
                await client.disconnect()

            try:
                asyncio.run(_main())
            except Exception as exc:
                self.last_error = str(exc)[:220]
                self.last_status = "ERROR"
            finally:
                self._running = False

        self._thread = threading.Thread(target=_runner, daemon=True, name="MTProtoListener")
        self._thread.start()
        return {"ok": True, "status": "STARTING"}

    def stop(self) -> None:
        self._running = False
        self.last_status = "STOPPED"


def _cli_main() -> None:
    """Mode interaktif untuk login OTP 1x & meneruskan sinyal channel ke /api/signal_relay."""
    if not is_telethon_available():
        print("[!] Telethon belum terpasang. Jalankan: pip install telethon")
        raise SystemExit(1)

    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "session_config.json")
    cfg = {}
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

    api_id = int(cfg.get("mtproto_api_id") or input("Telegram api_id: ").strip())
    api_hash = str(cfg.get("mtproto_api_hash") or input("Telegram api_hash: ").strip())
    source_chats = str(cfg.get("mtproto_source_chats") or input("Source chat/channel (@username atau -100...): ").strip())
    relay_secret = str(cfg.get("tg_relay_secret") or "")
    target_url = "http://127.0.0.1:8080/api/signal_relay"
    min_exp = int(cfg.get("tg_signal_min_expiry") or 60)

    from telethon import TelegramClient, events

    targets = _parse_chat_targets(source_chats)
    client = TelegramClient("b7pro_mtproto", api_id, api_hash)

    @client.on(events.NewMessage(chats=targets))
    async def _on_msg(event: Any) -> None:
        text = str(getattr(event.message, "message", "") or "").strip()
        parsed = parse_signal_text(
            text=text,
            default_pair="Z-CRY/IDX",
            default_expiry_sec=max(60, min_exp),
            min_expiry_sec=min_exp,
            require_pair_for_free_text=True,
        )
        if not parsed or not parsed.get("ok"):
            return
        body = json.dumps({
            "direction": parsed["direction"],
            "pair": parsed["pair"],
            "duration_seconds": parsed["duration_seconds"],
            "pattern": "TG_MTPROTO",
            "reason": parsed["reason"],
            "source": "MTPROTO",
            "secret": relay_secret,
        }).encode("utf-8")
        req = urllib.request.Request(target_url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                print(f"[MTPROTO -> APP] {parsed['pair']} {parsed['direction']} {parsed['duration_seconds']}s | {resp.read().decode('utf-8', 'replace')}")
        except Exception as exc:
            print(f"[!] Gagal kirim ke {target_url}: {exc}")

    print(f"[*] MTProto Listener aktif memantau: {targets} -> {target_url}")
    client.start()
    client.run_until_disconnected()


if __name__ == "__main__":
    _cli_main()
