"""telegram_notifier.py — Integrasi Lengkap Telegram Bot API untuk B7PROXTRADING.

Pure Python stdlib (zero external deps), aman untuk PC (.exe), PyInstaller, dan Android (Chaquopy).

Fitur lengkap:
  1. Notifikasi 1 arah non-blocking (Queue + 1 daemon worker thread + rate-limit guard):
       - Sinyal masuk (single & multi-pair)
       - Order dikirim (single & split)
       - Order ditolak (REJECTED)
       - Hasil deal selesai (WIN / LOSE / DRAW + ringkasan sesi & MM)
       - Target Take Profit (TP) / Stop Loss (SL) tercapai
       - Event sistem (START/STOP, ganti strategi/wallet/pair, koneksi feed)
  2. Remote Control 2 arah (long-polling `getUpdates`, strict `chat_id` whitelist):
       - Tombol Inline Keyboard interaktif (`/start`, `/menu`, `/strategy`, `/expiry`, `/wallet`)
       - Perintah lengkap: /status, /balance, /signals, /orders, /pairs, /report,
         /run, /stop, /auto, /strategy, /pair, /expiry, /wallet, /bet, /mm, /tpsl, /reset, /help
       - Pindah ke wallet REAL lewat Telegram wajib konfirmasi tombol inline.
  3. Keamanan:
       - Token tidak pernah dicetak utuh di log (`mask_token()`).
       - Semua teks dinamis di-escape dengan `html.escape()`.
       - Perintah dari chat_id yang tidak terdaftar diabaikan.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import html
import json
import queue
import re
import ssl
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import urllib.error
import urllib.request


def _get_ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def mask_token(token: str) -> str:
    t = str(token or "").strip()
    if not t:
        return ""
    if len(t) <= 10:
        return "*" * len(t)
    return f"{t[:6]}...{t[-4:]}"


def parse_chat_ids(raw: str) -> Set[str]:
    out: Set[str] = set()
    for part in str(raw or "").replace(";", ",").split(","):
        cid = part.strip()
        if cid:
            out.add(cid)
    return out


def _fmt_rp(val: float, currency: str = "IDR") -> str:
    prefix = "Rp " if str(currency or "IDR").upper() == "IDR" else f"{currency} "
    sign = "-" if val < 0 else ""
    return f"{sign}{prefix}{abs(float(val)):,.0f}"


def _fmt_signed_rp(val: float, currency: str = "IDR") -> str:
    prefix = "Rp " if str(currency or "IDR").upper() == "IDR" else f"{currency} "
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    return f"{sign}{prefix}{abs(float(val)):,.0f}"


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


@dataclass
class TelegramConfig:
    enabled: bool = False
    bot_token: str = ""
    chat_id: str = ""
    polling_enabled: bool = True
    on_signal: bool = True
    on_order: bool = True
    on_reject: bool = True
    on_result: bool = True
    on_tpsl: bool = True
    on_status: bool = True
    signal_listener_enabled: bool = False
    signal_chat_ids: str = ""
    signal_min_expiry_sec: int = 60
    signal_max_age_sec: int = 15
    relay_secret: str = ""
    min_interval_sec: float = 0.75

    def primary_chat_ids(self) -> List[str]:
        return sorted(parse_chat_ids(self.chat_id))

    def allowed_signal_chat_ids(self) -> Set[str]:
        return parse_chat_ids(self.chat_id) | parse_chat_ids(self.signal_chat_ids)

    def is_ready(self) -> bool:
        return bool(self.enabled and self.bot_token.strip() and parse_chat_ids(self.chat_id))

    def safe_dict(self) -> Dict[str, Any]:
        return {
            "telegram_enabled": self.enabled,
            "telegram_configured": bool(self.bot_token.strip() and parse_chat_ids(self.chat_id)),
            "telegram_token_masked": mask_token(self.bot_token),
            "telegram_chat_id": self.chat_id,
            "telegram_polling": self.polling_enabled,
            "tg_on_signal": self.on_signal,
            "tg_on_order": self.on_order,
            "tg_on_reject": self.on_reject,
            "tg_on_result": self.on_result,
            "tg_on_tpsl": self.on_tpsl,
            "tg_on_status": self.on_status,
            "tg_signal_listener": self.signal_listener_enabled,
            "tg_signal_chat_ids": self.signal_chat_ids,
            "tg_signal_min_expiry": int(self.signal_min_expiry_sec),
            "tg_signal_max_age": int(self.signal_max_age_sec),
            "tg_relay_secret_set": bool(self.relay_secret.strip()),
            "tg_relay_secret_masked": mask_token(self.relay_secret),
        }


_DIR_RE = re.compile(r"\b(BUY|SELL|CALL|PUT|UP|DOWN)\b", re.IGNORECASE)
_PAIR_RE = re.compile(
    r"\b([A-Z0-9]{1,8}(?:[-/][A-Z0-9]{2,8}){1,2}|[A-Z]{6}(?:-OTC\d?|-AFX)?)\b",
    re.IGNORECASE,
)
_EXP_RE = re.compile(
    r"\b(?:EXP(?:IRY)?\s*[:=]?\s*)?(?:(M|H)(\d{1,2})|(\d{1,4})\s*(S|SEC|SECS|DETIK|M|MIN|MINS|MENIT|H|HR|JAM))\b",
    re.IGNORECASE,
)
_NUM_EXP_RE = re.compile(r"(?:^|\s)(\d{1,4})(?:\s|$)")
_STOP_WORDS = {
    "SIGNAL", "SINYAL", "CALL", "PUT", "BUY", "SELL", "UP", "DOWN", "EXP",
    "EXPIRY", "TIME", "TF", "PAIR", "ASSET", "OPEN", "ORDER", "AUTO", "ENTRY",
    "PRICE", "AT", "IN", "ON", "FOR", "NOW", "LIVE", "DEMO", "REAL", "BOT",
    "MT4", "MT5", "BINOMO", "STOCKITY", "HIGH", "LOW",
}
_VALID_EXP_SET = (5, 15, 30, 60, 120, 180, 240, 300, 900, 1800, 3600)


def _normalize_expiry(raw_sec: int) -> int:
    """Bulatkan detik ke opsi expiry terdekat yang didukung broker/aplikasi."""
    if raw_sec in _VALID_EXP_SET:
        return raw_sec
    return min(_VALID_EXP_SET, key=lambda x: abs(x - raw_sec))


def parse_signal_text(
    text: str,
    default_pair: str = "Z-CRY/IDX",
    default_expiry_sec: int = 60,
    min_expiry_sec: int = 60,
    require_pair_for_free_text: bool = False,
) -> Optional[Dict[str, Any]]:
    """Parse pesan sinyal dari `/signal ...` maupun pesan bebas/forward MT4/Telegram.

    Contoh yang didukung:
      - `/signal BUY Z-CRY/IDX 60`
      - `/signal PUT EURUSD-OTC 2m`
      - `BUY EURUSD-OTC M1`
      - `SIGNAL: SELL Z-CRY/IDX EXP: 120s`
      - `CALL GBPUSD-OTC 5m`
      - `BUY` (khusus mode perintah `/signal`, memakai pair & expiry default)
    """
    raw = str(text or "").strip()
    if not raw:
        return None

    is_cmd = raw.lower().startswith("/signal")
    body = re.sub(r"^/signal(?:@[A-Za-z0-9_]+)?\s*", "", raw, flags=re.IGNORECASE).strip() if is_cmd else raw
    if not body:
        return None

    m_dir = _DIR_RE.search(body)
    if not m_dir:
        return None
    raw_dir = m_dir.group(1).upper()
    direction = "BUY" if raw_dir in ("BUY", "CALL", "UP") else "SELL"

    # Deteksi pair (abaikan kata umum seperti SIGNAL/EXP/TIME)
    pair = ""
    for m_pair in _PAIR_RE.finditer(body):
        cand = m_pair.group(1).upper()
        if cand in _STOP_WORDS or cand.isdigit():
            continue
        if re.match(r"^(?:M|H)\d{1,2}$", cand):
            continue
        if re.match(r"^\d+(?:S|M|H)$", cand):
            continue
        if "/" not in cand and "-" not in cand and len(cand) < 6:
            continue
        pair = cand
        break

    if not pair:
        if not is_cmd and require_pair_for_free_text:
            return None
        pair = str(default_pair or "Z-CRY/IDX").upper()

    # Deteksi expiry (format M1/M5/H1/60s/2m/120 detik atau angka polos saat /signal)
    dur_sec: Optional[int] = None
    m_exp = _EXP_RE.search(body)
    if m_exp:
        if m_exp.group(1) and m_exp.group(2):
            unit = m_exp.group(1).upper()
            n = int(m_exp.group(2))
            dur_sec = n * (3600 if unit == "H" else 60)
        elif m_exp.group(3) and m_exp.group(4):
            n = int(m_exp.group(3))
            u = m_exp.group(4).upper()
            if u.startswith(("H", "J")):
                dur_sec = n * 3600
            elif u.startswith("M"):
                dur_sec = n * 60
            else:
                dur_sec = n
    elif is_cmd:
        cleaned = body.replace(pair, " ").replace(raw_dir, " ")
        m_num = _NUM_EXP_RE.search(cleaned)
        if m_num:
            n = int(m_num.group(1))
            if 5 <= n <= 3600:
                dur_sec = n

    if dur_sec is None:
        dur_sec = int(default_expiry_sec or 60)
    dur_sec = _normalize_expiry(max(5, int(dur_sec)))

    if min_expiry_sec > 0 and dur_sec < int(min_expiry_sec):
        return {
            "ok": False,
            "error": f"Expiry {dur_sec}s di bawah batas minimum {int(min_expiry_sec)}s",
            "direction": direction,
            "pair": pair,
            "duration_seconds": dur_sec,
        }

    return {
        "ok": True,
        "direction": direction,
        "pair": pair,
        "duration_seconds": dur_sec,
        "reason": body[:160],
    }


DEFAULT_STRATEGIES = (
    "ADAPTIVE_PRO",
    "B7PRO_SCANNER",
    "B7PROX15M",
    "B7PRO_C5",
    "B7PRO_FRACTAL",
    "B7PRO_DSECONDS",
    "OPEN_PRICE_PATTERN",
    "RANGE_REACTION",
    "MT4_EXTERNAL",
)

DEFAULT_EXPIRIES = (
    (0, "AUTO"),
    (5, "5s"),
    (15, "15s"),
    (30, "30s"),
    (60, "M1"),
    (120, "M2"),
    (180, "M3"),
    (240, "M4"),
    (300, "M5"),
    (900, "M15"),
    (1800, "M30"),
    (3600, "H1"),
)


def main_menu_keyboard(bot_running: bool = False, auto_order: bool = False) -> Dict[str, Any]:
    run_btn = (
        {"text": "⏹ STOP Bot", "callback_data": "cmd:stop"}
        if bot_running
        else {"text": "▶️ START Bot", "callback_data": "cmd:run"}
    )
    auto_btn = (
        {"text": "⚡ Auto: ON (Matikan)", "callback_data": "cmd:auto_off"}
        if auto_order
        else {"text": "⚡ Auto: OFF (Aktifkan)", "callback_data": "cmd:auto_on"}
    )
    return {
        "inline_keyboard": [
            [run_btn, auto_btn],
            [
                {"text": "📊 Status", "callback_data": "cmd:status"},
                {"text": "💰 Saldo", "callback_data": "cmd:balance"},
                {"text": "📈 Report", "callback_data": "cmd:report"},
            ],
            [
                {"text": "🎯 Strategi", "callback_data": "menu:strategy"},
                {"text": "⏱ Expiry", "callback_data": "menu:expiry"},
                {"text": "👛 Wallet", "callback_data": "menu:wallet"},
            ],
            [
                {"text": "🔔 Sinyal", "callback_data": "cmd:signals"},
                {"text": "🧾 Order", "callback_data": "cmd:orders"},
                {"text": "↺ Reset Sesi", "callback_data": "cmd:reset"},
            ],
        ]
    }


def strategy_keyboard(current: str = "") -> Dict[str, Any]:
    rows: List[List[Dict[str, str]]] = []
    cur = str(current or "").upper()
    row: List[Dict[str, str]] = []
    for st in DEFAULT_STRATEGIES:
        label = f"✅ {st}" if st == cur else st
        row.append({"text": label, "callback_data": f"strat:{st}"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "⬅️ Kembali Menu", "callback_data": "menu:main"}])
    return {"inline_keyboard": rows}


def expiry_keyboard(current_sec: int = 0) -> Dict[str, Any]:
    rows: List[List[Dict[str, str]]] = []
    row: List[Dict[str, str]] = []
    for sec, label in DEFAULT_EXPIRIES:
        txt = f"✅ {label}" if int(current_sec) == sec else label
        row.append({"text": txt, "callback_data": f"exp:{sec}"})
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "⬅️ Kembali Menu", "callback_data": "menu:main"}])
    return {"inline_keyboard": rows}


def wallet_keyboard(current_wallet: str = "DEMO") -> Dict[str, Any]:
    cur = str(current_wallet or "DEMO").upper()
    return {
        "inline_keyboard": [
            [
                {"text": "✅ DEMO" if cur == "DEMO" else "DEMO", "callback_data": "wallet:DEMO"},
                {"text": "✅ REAL" if cur == "REAL" else "⚠️ REAL", "callback_data": "wallet:ASK_REAL"},
            ],
            [{"text": "⬅️ Kembali Menu", "callback_data": "menu:main"}],
        ]
    }


def confirm_real_keyboard() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "⚠️ YA, PINDAH KE REAL", "callback_data": "wallet:CONFIRM_REAL"},
                {"text": "❌ Batal", "callback_data": "menu:main"},
            ]
        ]
    }


def _default_api_call(token: str, method: str, payload: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, context=_get_ssl_context(), timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


class TelegramService:
    """Service notifikasi + remote command Telegram thread-safe."""

    def __init__(
        self,
        config: Optional[TelegramConfig] = None,
        api_call: Optional[Callable[[str, str, Dict[str, Any], float], Dict[str, Any]]] = None,
        controller: Optional[Dict[str, Callable[..., Any]]] = None,
        max_queue: int = 200,
    ) -> None:
        self._cfg = config or TelegramConfig()
        self._api_call = api_call or _default_api_call
        self._controller: Dict[str, Callable[..., Any]] = dict(controller or {})
        self._lock = threading.RLock()

        self._queue: "queue.Queue[Optional[Tuple[str, str, Optional[Dict[str, Any]]]]]" = queue.Queue(maxsize=max_queue)
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._update_offset: int = 0
        self._last_sent_ts: float = 0.0
        self._seen_signal_keys: Dict[str, float] = {}

        self.sent_count: int = 0
        self.failed_count: int = 0
        self.dropped_count: int = 0
        self.signals_received_count: int = 0
        self.last_error: str = ""
        self.last_sent_at: str = ""
        self.bot_username: str = ""
        self.polling_active: bool = False

    def set_controller(self, controller: Dict[str, Callable[..., Any]]) -> None:
        with self._lock:
            self._controller = dict(controller)

    def get_config(self) -> TelegramConfig:
        with self._lock:
            return TelegramConfig(**self._cfg.__dict__)

    def configure(self, new_cfg: TelegramConfig, start_threads: bool = True) -> None:
        with self._lock:
            self._cfg = TelegramConfig(**new_cfg.__dict__)
            ready = self._cfg.is_ready()
            want_poll = ready and self._cfg.polling_enabled
        if start_threads:
            if ready:
                self._ensure_worker()
            if want_poll:
                self.start_polling()
            else:
                self.stop_polling()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            out = self._cfg.safe_dict()
            out.update({
                "connected": bool(self._cfg.is_ready() and (self.sent_count > 0 or self.polling_active)),
                "polling_active": self.polling_active,
                "bot_username": self.bot_username,
                "queue_size": self._queue.qsize(),
                "sent_count": self.sent_count,
                "failed_count": self.failed_count,
                "dropped_count": self.dropped_count,
                "signals_received_count": self.signals_received_count,
                "last_error": self.last_error,
                "last_sent_at": self.last_sent_at,
            })
            return out

    # ── Worker & Sending ────────────────────────────────────────────────────
    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                return
            self._stop_event.clear()
            self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="TelegramWorker")
            self._worker_thread.start()

    def enqueue(self, text: str, reply_markup: Optional[Dict[str, Any]] = None, chat_id: Optional[str] = None) -> bool:
        cfg = self.get_config()
        if not cfg.is_ready():
            return False
        self._ensure_worker()
        targets = [chat_id] if chat_id else cfg.primary_chat_ids()
        queued = False
        for cid in targets:
            try:
                self._queue.put_nowait((str(cid), str(text), reply_markup))
                queued = True
            except queue.Full:
                with self._lock:
                    self.dropped_count += 1
        return queued

    def send_immediate(
        self,
        bot_token: str,
        chat_id: str,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        timeout: float = 8.0,
    ) -> Tuple[bool, str]:
        token = str(bot_token or "").strip()
        cids = sorted(parse_chat_ids(chat_id))
        if not token:
            return False, "Bot Token kosong"
        if not cids:
            return False, "Chat ID kosong"

        errors: List[str] = []
        sent_any = False
        for cid in cids:
            payload: Dict[str, Any] = {
                "chat_id": cid,
                "text": str(text)[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if reply_markup:
                payload["reply_markup"] = reply_markup
            try:
                resp = self._api_call(token, "sendMessage", payload, timeout)
                if resp.get("ok"):
                    sent_any = True
                    with self._lock:
                        self.sent_count += 1
                        self.last_sent_at = time.strftime("%H:%M:%S")
                        self.last_error = ""
                else:
                    desc = str(resp.get("description") or resp)
                    errors.append(f"{cid}: {desc}")
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace")
                    parsed = json.loads(err_body)
                    err_body = parsed.get("description", err_body)
                    if e.code == 429:
                        retry = int(parsed.get("parameters", {}).get("retry_after", 2))
                        time.sleep(min(retry, 5))
                except Exception:
                    pass
                errors.append(f"{cid}: HTTP {e.code} {err_body or e.reason}")
            except Exception as e:
                errors.append(f"{cid}: {e}")

        if not sent_any:
            err_txt = " | ".join(errors) if errors else "Gagal mengirim pesan Telegram"
            with self._lock:
                self.failed_count += 1
                self.last_error = err_txt[:220]
            return False, err_txt
        return True, ("" if not errors else "Sebagian terkirim: " + " | ".join(errors))

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            cid, text, markup = item
            cfg = self.get_config()
            if not cfg.is_ready():
                continue
            wait = cfg.min_interval_sec - (time.monotonic() - self._last_sent_ts)
            if wait > 0:
                time.sleep(min(wait, 2.0))
            self.send_immediate(cfg.bot_token, cid, text, reply_markup=markup, timeout=8.0)
            self._last_sent_ts = time.monotonic()

    def test_connection(self, bot_token: str, chat_id: str) -> Dict[str, Any]:
        token = str(bot_token or "").strip()
        if not token:
            return {"ok": False, "error": "Bot Token belum diisi"}
        if not parse_chat_ids(chat_id):
            return {"ok": False, "error": "Chat ID belum diisi"}
        username = ""
        try:
            me = self._api_call(token, "getMe", {}, 6.0)
            if me.get("ok"):
                username = str((me.get("result") or {}).get("username") or "")
                with self._lock:
                    self.bot_username = username
        except Exception as e:
            return {"ok": False, "error": f"Token tidak valid / koneksi gagal: {e}"}

        state_fn = self._controller.get("get_state")
        st = state_fn() if callable(state_fn) else {}
        text = (
            "<b>✅ B7PROXTRADING — Koneksi Telegram Berhasil!</b>\n"
            f"🤖 Bot: @{_esc(username or 'unknown')}\n"
            f"🏦 Broker: <b>{_esc(st.get('broker', 'Binomo'))}</b> | Wallet: <b>{_esc(st.get('wallet', 'DEMO'))}</b>\n"
            f"🎯 Strategi: <code>{_esc(st.get('strategy', '-'))}</code>\n"
            f"⏱ Waktu: <code>{_esc(time.strftime('%Y-%m-%d %H:%M:%S'))}</code>\n\n"
            "Tekan tombol di bawah untuk kontrol cepat:"
        )
        ok, err = self.send_immediate(
            token,
            chat_id,
            text,
            reply_markup=main_menu_keyboard(
                bot_running=bool(st.get("bot_running", False)),
                auto_order=bool(st.get("auto_order_enabled", False)),
            ),
        )
        return {"ok": ok, "bot_username": username, "error": err}

    # ── Notification Helpers ────────────────────────────────────────────────
    def notify_signal(self, sig_entry: Dict[str, Any]) -> bool:
        cfg = self.get_config()
        if not (cfg.is_ready() and cfg.on_signal):
            return False
        direction = str(sig_entry.get("direction", "BUY")).upper()
        icon = "🟢" if direction == "BUY" else "🔴"
        tf = sig_entry.get("timeframe", "M1")
        dur = sig_entry.get("duration_seconds", 60)
        msg = (
            f"{icon} <b>SINYAL { _esc(direction) }</b> — <b>{_esc(sig_entry.get('pair', '-'))}</b>\n"
            f"🎯 Pattern: <code>{_esc(sig_entry.get('pattern', '-'))}</code> ({_esc(tf)} / {int(dur)}s)\n"
            f"💲 Harga: <code>{_esc(sig_entry.get('price', '-'))}</code> | Mode: {_esc(sig_entry.get('mode', '-'))}\n"
            f"📝 Alasan: <i>{_esc(str(sig_entry.get('reason', ''))[:240])}</i>\n"
            f"🕒 {_esc(sig_entry.get('timestamp', time.strftime('%H:%M:%S')))}"
        )
        return self.enqueue(msg)

    def notify_order_placed(
        self,
        order_entry: Dict[str, Any],
        wallet: str,
        duration_sec: int,
        currency: str = "IDR",
        split_note: str = "",
    ) -> bool:
        cfg = self.get_config()
        if not (cfg.is_ready() and cfg.on_order):
            return False
        direction = str(order_entry.get("direction", "BUY")).upper()
        icon = "🚀" if direction == "BUY" else "📉"
        extra = f"\n✂️ {_esc(split_note)}" if split_note else ""
        deal_id = str(order_entry.get("deal_id") or "-")
        msg = (
            f"{icon} <b>ORDER MASUK ({_esc(wallet)})</b>\n"
            f"📌 Pair: <b>{_esc(order_entry.get('pair', '-'))}</b> | Arah: <b>{_esc(direction)}</b>\n"
            f"💵 Nominal: <b>{_esc(_fmt_rp(float(order_entry.get('amount', 0)), currency))}</b> | Durasi: <b>{int(duration_sec)}s</b>\n"
            f"🎯 Pattern: <code>{_esc(order_entry.get('pattern', '-'))}</code>\n"
            f"🆔 Deal: <code>{_esc(deal_id[:28])}</code>{extra}"
        )
        return self.enqueue(msg)

    def notify_order_rejected(
        self,
        pair: str,
        direction: str,
        amount: float,
        wallet: str,
        duration_sec: int,
        error_msg: str,
        pattern: str = "",
        currency: str = "IDR",
    ) -> bool:
        cfg = self.get_config()
        if not (cfg.is_ready() and cfg.on_reject):
            return False
        msg = (
            f"⚠️ <b>ORDER DITOLAK ({_esc(wallet)})</b>\n"
            f"📌 Pair: <b>{_esc(pair)}</b> | {_esc(direction)} | {int(duration_sec)}s\n"
            f"💵 Nominal: <b>{_esc(_fmt_rp(amount, currency))}</b>\n"
            f"🎯 Pattern: <code>{_esc(pattern or '-')}</code>\n"
            f"❌ Alasan: <code>{_esc(str(error_msg)[:280])}</code>"
        )
        return self.enqueue(msg)

    def notify_deal_result(
        self,
        result: str,
        profit: float,
        bet: float,
        pair: str,
        direction: str,
        pattern: str = "",
        stats: Optional[Dict[str, Any]] = None,
        split_count: int = 1,
    ) -> bool:
        cfg = self.get_config()
        if not (cfg.is_ready() and cfg.on_result):
            return False
        res = str(result or "").upper()
        st = stats or {}
        currency = str(st.get("currency", "IDR"))
        icon = "✅" if res == "WIN" else ("❌" if res == "LOSE" else "⚖️")
        split_lbl = f" [Split {split_count}x]" if split_count > 1 else ""
        wins = int(st.get("session_wins", 0))
        losses = int(st.get("session_losses", 0))
        draws = int(st.get("session_draws", 0))
        decided = wins + losses
        wr = (wins / decided * 100.0) if decided > 0 else 0.0
        net = float(st.get("session_profit", 0.0)) - float(st.get("session_loss", 0.0))
        next_bet = float(st.get("next_bet_amount", st.get("base_bet", 0.0)))
        msg = (
            f"{icon} <b>HASIL: {_esc(res)}{_esc(split_lbl)}</b> — <b>{_esc(pair)}</b> ({_esc(direction)})\n"
            f"💰 PnL Deal: <b>{_esc(_fmt_signed_rp(profit, currency))}</b> (Bet: {_esc(_fmt_rp(bet, currency))})\n"
            f"🎯 Pattern: <code>{_esc(pattern or '-')}</code>\n"
            f"📊 Sesi: <b>{_esc(_fmt_signed_rp(net, currency))}</b> | WR: <b>{wr:.1f}%</b> ({wins}W/{losses}L/{draws}D)\n"
            f"➡️ Next Bet: <code>{_esc(_fmt_rp(next_bet, currency))}</code> ({_esc(st.get('mm_mode', '-'))})"
        )
        return self.enqueue(msg)

    def notify_tp_sl(self, kind: str, net_pnl: float, target: float, stats: Optional[Dict[str, Any]] = None) -> bool:
        cfg = self.get_config()
        if not (cfg.is_ready() and cfg.on_tpsl):
            return False
        st = stats or {}
        currency = str(st.get("currency", "IDR"))
        wins = int(st.get("session_wins", 0))
        losses = int(st.get("session_losses", 0))
        draws = int(st.get("session_draws", 0))
        is_tp = str(kind).upper() == "TP"
        header = "🎯 <b>TAKE PROFIT TERCAPAI — BOT DIHENTIKAN</b>" if is_tp else "🛑 <b>STOP LOSS TERCAPAI — BOT DIHENTIKAN</b>"
        msg = (
            f"{header}\n"
            f"💰 Net PnL: <b>{_esc(_fmt_signed_rp(net_pnl, currency))}</b>\n"
            f"🏁 Target {'TP' if is_tp else 'SL'}: {_esc(_fmt_rp(target, currency))}\n"
            f"📊 Rekord: {wins}W / {losses}L / {draws}D\n"
            "Kirim /reset lalu /run jika ingin memulai sesi baru."
        )
        return self.enqueue(msg)

    def notify_system(self, title: str, detail: str = "") -> bool:
        cfg = self.get_config()
        if not (cfg.is_ready() and cfg.on_status):
            return False
        msg = f"ℹ️ <b>{_esc(title)}</b>"
        if detail:
            msg += f"\n{_esc(detail)}"
        return self.enqueue(msg)

    # ── Two-Way Polling & Commands ──────────────────────────────────────────
    def start_polling(self) -> None:
        with self._lock:
            if not (self._cfg.is_ready() and self._cfg.polling_enabled):
                return
            if self._poll_thread and self._poll_thread.is_alive():
                return
            self._stop_event.clear()
            self.polling_active = True
            self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True, name="TelegramPoller")
            self._poll_thread.start()

    def stop_polling(self) -> None:
        with self._lock:
            self.polling_active = False

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            self.polling_active = False
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = self.get_config()
            if not (cfg.is_ready() and cfg.polling_enabled):
                with self._lock:
                    self.polling_active = False
                break
            try:
                payload = {
                    "offset": self._update_offset,
                    "timeout": 20,
                    "allowed_updates": ["message", "channel_post", "callback_query"],
                }
                resp = self._api_call(cfg.bot_token, "getUpdates", payload, 28.0)
                if resp.get("ok"):
                    for upd in resp.get("result") or []:
                        uid = int(upd.get("update_id", 0))
                        if uid >= self._update_offset:
                            self._update_offset = uid + 1
                        self.handle_update(upd)
                else:
                    time.sleep(3.0)
            except Exception as e:
                with self._lock:
                    self.last_error = f"Polling: {e}"[:220]
                time.sleep(4.0)
        with self._lock:
            self.polling_active = False

    def _is_authorized(self, chat_id: str) -> bool:
        allowed = parse_chat_ids(self.get_config().chat_id)
        return bool(allowed and str(chat_id) in allowed)

    def _is_signal_authorized(self, chat_id: str) -> bool:
        allowed = self.get_config().allowed_signal_chat_ids()
        return bool(allowed and str(chat_id) in allowed)

    def _check_and_mark_signal(self, key: str, ttl_sec: float = 90.0) -> bool:
        """Return True jika sinyal baru (belum pernah diproses dalam jendela TTL)."""
        now = time.time()
        with self._lock:
            expired = [k for k, ts in self._seen_signal_keys.items() if now - ts > ttl_sec]
            for k in expired:
                self._seen_signal_keys.pop(k, None)
            if key in self._seen_signal_keys:
                return False
            self._seen_signal_keys[key] = now
            return True

    def _dispatch_incoming_signal(
        self,
        chat_id: str,
        text: str,
        source: str,
        msg_ts: Optional[float] = None,
        msg_id: Optional[Any] = None,
        reply_chat_id: Optional[str] = None,
        require_pair: bool = False,
        explicit_cmd: bool = False,
    ) -> Optional[str]:
        cfg = self.get_config()
        st = self._call_ctrl("get_state") or {}
        now_ts = time.time()

        # Max-age guard agar pesan lama/basi pasca reconnect tidak dieksekusi terlambat
        if msg_ts is not None and cfg.signal_max_age_sec > 0:
            age = now_ts - float(msg_ts)
            if age > float(cfg.signal_max_age_sec):
                reply = f"⏳ Sinyal dari {source} diabaikan (basi: {age:.0f}s > maks {cfg.signal_max_age_sec}s)."
                if explicit_cmd and reply_chat_id:
                    self.enqueue(reply, chat_id=reply_chat_id)
                return reply if explicit_cmd else None

        parsed = parse_signal_text(
            text=text,
            default_pair=str(st.get("pair", "Z-CRY/IDX")),
            default_expiry_sec=max(60, int(cfg.signal_min_expiry_sec or 60)),
            min_expiry_sec=int(cfg.signal_min_expiry_sec or 0),
            require_pair_for_free_text=require_pair,
        )
        if parsed is None:
            if explicit_cmd and reply_chat_id:
                reply = (
                    "Format salah. Contoh:\n"
                    "<code>/signal BUY Z-CRY/IDX 60</code>\n"
                    "<code>/signal SELL EURUSD-OTC 2m</code>"
                )
                self.enqueue(reply, chat_id=reply_chat_id)
                return reply
            return None

        if not parsed.get("ok"):
            reply = f"⚠️ Sinyal ditolak: {_esc(parsed.get('error', 'invalid'))}"
            if reply_chat_id:
                self.enqueue(reply, chat_id=reply_chat_id)
            return reply

        minute_bucket = int((msg_ts or now_ts) // 60)
        dedup_key = f"{chat_id}:{msg_id or ''}:{parsed['pair']}:{parsed['direction']}:{minute_bucket}"
        pair_dir_key = f"{parsed['pair']}:{parsed['direction']}:{minute_bucket}"
        if not (self._check_and_mark_signal(dedup_key) and self._check_and_mark_signal(pair_dir_key)):
            reply = f"🔁 Sinyal duplikat diabaikan: {parsed['pair']} {parsed['direction']}"
            if explicit_cmd and reply_chat_id:
                self.enqueue(reply, chat_id=reply_chat_id)
            return reply if explicit_cmd else None

        res = self._call_ctrl(
            "submit_external_signal",
            direction=parsed["direction"],
            pair=parsed["pair"],
            duration_seconds=parsed["duration_seconds"],
            pattern=f"TG_{source}",
            reason=parsed["reason"],
            source=source,
        ) or {}
        if res.get("ok"):
            with self._lock:
                self.signals_received_count += 1
            ordered = bool(res.get("ordered", False))
            reply = (
                f"✅ <b>Sinyal {_esc(source)} diterima:</b> <b>{_esc(parsed['pair'])}</b> "
                f"<b>{_esc(parsed['direction'])}</b> ({int(parsed['duration_seconds'])}s) | "
                f"Auto-Order: <b>{'TERKIRIM' if ordered else 'TIDAK (Auto-Order OFF)'}</b>"
            )
        else:
            reply = f"⚠️ Sinyal {_esc(source)} gagal dieksekusi: <code>{_esc(res.get('error', 'error'))}</code>"

        if reply_chat_id and (explicit_cmd or cfg.on_status):
            self.enqueue(reply, chat_id=reply_chat_id)
        return reply

    def handle_update(self, update: Dict[str, Any]) -> Optional[str]:
        """Proses 1 update Telegram (pesan teks, channel_post, atau klik inline button)."""
        if "callback_query" in update:
            cq = update["callback_query"] or {}
            msg = cq.get("message") or {}
            cid = str((msg.get("chat") or {}).get("id") or "")
            data = str(cq.get("data") or "")
            cq_id = cq.get("id")
            if not self._is_authorized(cid):
                return None
            # Answer callback immediately so Telegram removes loading spinner
            cfg = self.get_config()
            if cq_id and cfg.bot_token:
                try:
                    self._api_call(cfg.bot_token, "answerCallbackQuery", {"callback_query_id": cq_id}, 4.0)
                except Exception:
                    pass
            return self._handle_callback(cid, data)

        # Pesan channel (mis. channel sinyal yang diposting admin manusia)
        if "channel_post" in update:
            cp = update["channel_post"] or {}
            text = str(cp.get("text") or cp.get("caption") or "").strip()
            cid = str((cp.get("chat") or {}).get("id") or "")
            cfg = self.get_config()
            if not (text and cid and cfg.signal_listener_enabled and self._is_signal_authorized(cid)):
                return None
            notify_to = cfg.primary_chat_ids()[0] if cfg.primary_chat_ids() else None
            return self._dispatch_incoming_signal(
                chat_id=cid,
                text=text,
                source="TG_CHANNEL",
                msg_ts=cp.get("date"),
                msg_id=cp.get("message_id"),
                reply_chat_id=notify_to,
                require_pair=True,
                explicit_cmd=False,
            )

        msg = update.get("message") or {}
        text = str(msg.get("text") or msg.get("caption") or "").strip()
        cid = str((msg.get("chat") or {}).get("id") or "")
        if not text or not cid:
            return None

        cfg = self.get_config()
        if text.startswith("/"):
            if not self._is_authorized(cid):
                return None
            return self._handle_command(cid, text, msg_ts=msg.get("date"), msg_id=msg.get("message_id"))

        # Pesan bebas / forward dari MT4 atau admin saat Signal Listener aktif
        if cfg.signal_listener_enabled and self._is_signal_authorized(cid):
            return self._dispatch_incoming_signal(
                chat_id=cid,
                text=text,
                source="TG_MSG",
                msg_ts=msg.get("date"),
                msg_id=msg.get("message_id"),
                reply_chat_id=cid if self._is_authorized(cid) else (cfg.primary_chat_ids()[0] if cfg.primary_chat_ids() else None),
                require_pair=True,
                explicit_cmd=False,
            )
        return None

    def _handle_callback(self, chat_id: str, data: str) -> Optional[str]:
        if data == "menu:main":
            st = self._call_ctrl("get_state") or {}
            txt = self._format_status_text(st)
            self.enqueue(txt, reply_markup=main_menu_keyboard(bool(st.get("bot_running")), bool(st.get("auto_order_enabled"))), chat_id=chat_id)
            return txt
        if data == "menu:strategy":
            st = self._call_ctrl("get_state") or {}
            txt = f"🎯 <b>Pilih Strategi Aktif</b>\nSaat ini: <code>{_esc(st.get('strategy', '-'))}</code>"
            self.enqueue(txt, reply_markup=strategy_keyboard(str(st.get("strategy", ""))), chat_id=chat_id)
            return txt
        if data == "menu:expiry":
            st = self._call_ctrl("get_state") or {}
            cur_exp = int(st.get("order_expiry_seconds", 0) or 0)
            lbl = "AUTO (ikuti strategi)" if cur_exp == 0 else f"{cur_exp}s"
            txt = f"⏱ <b>Pilih Override Expiry</b>\nSaat ini: <b>{_esc(lbl)}</b>"
            self.enqueue(txt, reply_markup=expiry_keyboard(cur_exp), chat_id=chat_id)
            return txt
        if data == "menu:wallet":
            st = self._call_ctrl("get_state") or {}
            txt = f"👛 <b>Pilih Wallet Aktif</b>\nSaat ini: <b>{_esc(st.get('wallet', 'DEMO'))}</b>"
            self.enqueue(txt, reply_markup=wallet_keyboard(str(st.get("wallet", "DEMO"))), chat_id=chat_id)
            return txt
        if data == "wallet:ASK_REAL":
            txt = "⚠️ <b>Konfirmasi Wallet REAL</b>\nAnda yakin ingin memindahkan eksekusi bot ke akun <b>REAL</b>?"
            self.enqueue(txt, reply_markup=confirm_real_keyboard(), chat_id=chat_id)
            return txt
        if data == "wallet:CONFIRM_REAL":
            return self._handle_command(chat_id, "/wallet real confirmed")
        if data.startswith("wallet:"):
            w = data.split(":", 1)[1]
            return self._handle_command(chat_id, f"/wallet {w}")
        if data.startswith("strat:"):
            s = data.split(":", 1)[1]
            return self._handle_command(chat_id, f"/strategy {s}")
        if data.startswith("exp:"):
            e = data.split(":", 1)[1]
            return self._handle_command(chat_id, f"/expiry {e}")
        if data.startswith("cmd:"):
            mapping = {
                "cmd:run": "/run",
                "cmd:stop": "/stop",
                "cmd:auto_on": "/auto on",
                "cmd:auto_off": "/auto off",
                "cmd:status": "/status",
                "cmd:balance": "/balance",
                "cmd:report": "/report",
                "cmd:signals": "/signals",
                "cmd:orders": "/orders",
                "cmd:reset": "/reset",
            }
            if data in mapping:
                return self._handle_command(chat_id, mapping[data])
        return None

    def _call_ctrl(self, name: str, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            fn = self._controller.get(name)
        if not callable(fn):
            return None
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _format_status_text(self, st: Dict[str, Any]) -> str:
        cur = str(st.get("currency", "IDR"))
        wallet = str(st.get("wallet", "DEMO")).upper()
        bal = float(st.get("balance_real", 0) if wallet == "REAL" else st.get("balance_demo", 0))
        running = bool(st.get("bot_running", False))
        auto = bool(st.get("auto_order_enabled", False))
        exp = int(st.get("order_expiry_seconds", 0) or 0)
        exp_txt = "AUTO" if exp == 0 else f"{exp}s"
        wins = int(st.get("session_wins", 0))
        losses = int(st.get("session_losses", 0))
        draws = int(st.get("session_draws", 0))
        dec = wins + losses
        wr = (wins / dec * 100.0) if dec > 0 else 0.0
        net = float(st.get("session_profit", 0)) - float(st.get("session_loss", 0))
        mp = bool(st.get("multi_pair_mode", False))
        mp_count = len(st.get("pairs_watching") or [])
        return (
            f"<b>📊 STATUS B7PROXTRADING</b>\n"
            f"Bot: <b>{'🟢 RUNNING' if running else '🔴 STOPPED'}</b> | Auto-Order: <b>{'ON' if auto else 'OFF'}</b>\n"
            f"Feed: <code>{_esc(st.get('feed_mode', '-'))} ({_esc(st.get('feed_status', '-'))})</code>\n"
            f"Broker: <b>{_esc(st.get('broker', 'Binomo'))}</b> | Wallet: <b>{_esc(wallet)}</b>\n"
            f"Saldo: <b>{_esc(_fmt_rp(bal, cur))}</b>\n"
            f"Pair: <b>{_esc(st.get('pair', '-'))}</b> | Multi: {'ON (' + str(mp_count) + ')' if mp else 'OFF'}\n"
            f"Strategi: <code>{_esc(st.get('strategy', '-'))}</code> | Expiry: <b>{_esc(exp_txt)}</b>\n"
            f"MM: <b>{_esc(st.get('mm_mode', '-'))}</b> | Next Bet: <code>{_esc(_fmt_rp(float(st.get('next_bet_amount', st.get('base_bet', 0))), cur))}</code>\n"
            f"Sesi: <b>{_esc(_fmt_signed_rp(net, cur))}</b> | WR: <b>{wr:.1f}%</b> ({wins}W/{losses}L/{draws}D)\n"
            f"TP/SL: {_esc(_fmt_rp(float(st.get('tp_target', 0)), cur))} / {_esc(_fmt_rp(float(st.get('sl_amount_ao', 0)), cur))}\n"
            f"Alasan: <i>{_esc(str(st.get('reason', '-'))[:140])}</i>"
        )

    def _handle_command(
        self,
        chat_id: str,
        raw_text: str,
        msg_ts: Optional[float] = None,
        msg_id: Optional[Any] = None,
    ) -> str:
        parts = raw_text.strip().split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        st = self._call_ctrl("get_state") or {}
        cur = str(st.get("currency", "IDR"))
        markup: Optional[Dict[str, Any]] = None

        if cmd in ("/start", "/menu", "/help"):
            text = (
                "<b>🤖 B7PROXTRADING Telegram Controller</b>\n\n"
                "<b>Info & Monitoring:</b>\n"
                "• /status — status lengkap bot\n"
                "• /balance — refresh saldo live\n"
                "• /signals — 5 sinyal terakhir\n"
                "• /orders — 5 order terakhir\n"
                "• /pairs — daftar pair aktif\n"
                "• /report — ringkasan performa sesi\n\n"
                "<b>Kontrol & Sinyal Eksternal:</b>\n"
                "• /signal BUY|SELL [PAIR] [DUR] — kirim sinyal order\n"
                "• /run — START bot\n"
                "• /stop — STOP bot\n"
                "• /auto on|off — toggle Auto-Order\n"
                "• /strategy [NAMA] — ganti strategi\n"
                "• /pair &lt;PAIR&gt; — ganti pair aktif\n"
                "• /expiry [DETIK] — 0=Auto, 5..3600\n"
                "• /wallet demo|real — ganti wallet\n"
                "• /bet &lt;NOMINAL&gt; — atur base bet\n"
                "• /mm FLAT|MARTINGALE|PARLAY|HYBRID\n"
                "• /tpsl &lt;TP&gt; &lt;SL&gt; — atur TP/SL\n"
                "• /reset — reset sesi & MM"
            )
            markup = main_menu_keyboard(bool(st.get("bot_running")), bool(st.get("auto_order_enabled")))

        elif cmd == "/signal":
            res_txt = self._dispatch_incoming_signal(
                chat_id=chat_id,
                text=raw_text,
                source="TG_CMD",
                msg_ts=msg_ts,
                msg_id=msg_id,
                reply_chat_id=chat_id,
                require_pair=False,
                explicit_cmd=True,
            )
            return res_txt or ""

        elif cmd == "/status":
            text = self._format_status_text(st)
            markup = main_menu_keyboard(bool(st.get("bot_running")), bool(st.get("auto_order_enabled")))

        elif cmd == "/balance":
            res = self._call_ctrl("refresh_balance") or {}
            b_demo = float(res.get("balance_demo", st.get("balance_demo", 0)))
            b_real = float(res.get("balance_real", st.get("balance_real", 0)))
            text = (
                f"<b>💰 SALDO {_esc(st.get('broker', 'Binomo'))}</b>\n"
                f"🧪 DEMO: <b>{_esc(_fmt_rp(b_demo, cur))}</b>\n"
                f"💵 REAL: <b>{_esc(_fmt_rp(b_real, cur))}</b>\n"
                f"Wallet Aktif: <b>{_esc(st.get('wallet', 'DEMO'))}</b>"
            )

        elif cmd == "/signals":
            sigs = (st.get("signals_history") or [])[:5]
            if not sigs:
                text = "🔔 Belum ada sinyal pada sesi ini."
            else:
                lines = ["<b>🔔 5 Sinyal Terakhir:</b>"]
                for s in sigs:
                    icon = "🟢" if str(s.get("direction", "")).upper() == "BUY" else "🔴"
                    lines.append(
                        f"{icon} <b>{_esc(s.get('pair', '-'))}</b> {_esc(s.get('direction', '-'))} "
                        f"<code>{_esc(s.get('pattern', '-'))}</code> ({_esc(s.get('timeframe', '-'))}) "
                        f"@ {_esc(s.get('timestamp', '-'))}"
                    )
                text = "\n".join(lines)

        elif cmd == "/orders":
            ords = (st.get("orders_history") or [])[:5]
            if not ords:
                text = "🧾 Belum ada order pada sesi ini."
            else:
                lines = ["<b>🧾 5 Order Terakhir:</b>"]
                for o in ords:
                    stat = str(o.get("status", "-")).upper()
                    ic = "✅" if stat == "WIN" else ("❌" if stat == "LOSE" else ("⏳" if stat == "RUNNING" else "⚠️"))
                    lines.append(
                        f"{ic} <b>{_esc(o.get('pair', '-'))}</b> {_esc(o.get('direction', '-'))} "
                        f"{_esc(_fmt_rp(float(o.get('amount', 0)), cur))} — <b>{_esc(stat)}</b> "
                        f"({_esc(_fmt_signed_rp(float(o.get('profit', 0)), cur))})"
                    )
                text = "\n".join(lines)

        elif cmd == "/pairs":
            pdata = st.get("pairs_data") or {}
            watching = st.get("pairs_watching") or [st.get("pair", "Z-CRY/IDX")]
            lines = [f"<b>📡 Pair Dipantau ({len(watching)}):</b>"]
            for p in watching[:20]:
                info = pdata.get(p) or {}
                px = info.get("price", st.get("price", "-") if p == st.get("pair") else "-")
                rsn = str(info.get("reason", ""))[:40]
                lines.append(f"• <b>{_esc(p)}</b>: <code>{_esc(px)}</code> {('— ' + _esc(rsn)) if rsn else ''}")
            text = "\n".join(lines)

        elif cmd == "/report":
            res = self._call_ctrl("get_report")
            if isinstance(res, str) and res:
                text = res
            else:
                wins = int(st.get("session_wins", 0))
                losses = int(st.get("session_losses", 0))
                draws = int(st.get("session_draws", 0))
                dec = wins + losses
                wr = (wins / dec * 100.0) if dec > 0 else 0.0
                net = float(st.get("session_profit", 0)) - float(st.get("session_loss", 0))
                text = (
                    f"<b>📈 LAPORAN SESI</b>\n"
                    f"Total Order: <b>{wins + losses + draws}</b> ({wins}W / {losses}L / {draws}D)\n"
                    f"Winrate: <b>{wr:.1f}%</b>\n"
                    f"Gross Profit: {_esc(_fmt_rp(float(st.get('session_profit', 0)), cur))}\n"
                    f"Gross Loss: {_esc(_fmt_rp(float(st.get('session_loss', 0)), cur))}\n"
                    f"Net PnL: <b>{_esc(_fmt_signed_rp(net, cur))}</b>"
                )

        elif cmd == "/run":
            res = self._call_ctrl("set_bot_running", True) or {}
            text = "🟢 <b>Bot dijalankan (RUNNING).</b>" if res.get("ok", True) else f"❌ Gagal START: {_esc(res.get('error', ''))}"
            st = self._call_ctrl("get_state") or st
            markup = main_menu_keyboard(bool(st.get("bot_running")), bool(st.get("auto_order_enabled")))

        elif cmd == "/stop":
            res = self._call_ctrl("set_bot_running", False) or {}
            text = "🔴 <b>Bot dihentikan (STOPPED).</b>" if res.get("ok", True) else f"❌ Gagal STOP: {_esc(res.get('error', ''))}"
            st = self._call_ctrl("get_state") or st
            markup = main_menu_keyboard(bool(st.get("bot_running")), bool(st.get("auto_order_enabled")))

        elif cmd == "/auto":
            if not args or args[0].lower() not in ("on", "off", "true", "false", "1", "0"):
                cur_a = "ON" if st.get("auto_order_enabled") else "OFF"
                text = f"⚡ Auto-Order saat ini: <b>{cur_a}</b>\nGunakan: <code>/auto on</code> atau <code>/auto off</code>"
            else:
                enabled = args[0].lower() in ("on", "true", "1")
                self._call_ctrl("set_auto_order", enabled)
                text = f"⚡ Auto-Order diubah menjadi <b>{'ON' if enabled else 'OFF'}</b>."
                st = self._call_ctrl("get_state") or st
                markup = main_menu_keyboard(bool(st.get("bot_running")), bool(st.get("auto_order_enabled")))

        elif cmd == "/strategy":
            if not args:
                text = f"🎯 Strategi saat ini: <code>{_esc(st.get('strategy', '-'))}</code>\nPilih strategi:"
                markup = strategy_keyboard(str(st.get("strategy", "")))
            else:
                target = args[0].upper()
                res = self._call_ctrl("set_strategy", target) or {}
                if res.get("ok"):
                    text = f"🎯 Strategi diubah ke <code>{_esc(res.get('strategy', target))}</code>."
                else:
                    text = f"❌ Strategi tidak valid. Pilihan: <code>{_esc(', '.join(DEFAULT_STRATEGIES))}</code>"

        elif cmd == "/pair":
            if not args:
                text = f"📌 Pair aktif: <b>{_esc(st.get('pair', '-'))}</b>\nGunakan: <code>/pair Z-CRY/IDX</code>"
            else:
                target = args[0].upper()
                res = self._call_ctrl("set_pair", target) or {}
                if res.get("ok"):
                    text = f"📌 Pair aktif diubah ke <b>{_esc(res.get('pair', target))}</b>."
                else:
                    text = f"❌ Gagal ubah pair: {_esc(res.get('error', 'error'))}"

        elif cmd == "/expiry":
            if not args:
                cur_e = int(st.get("order_expiry_seconds", 0) or 0)
                text = f"⏱ Expiry saat ini: <b>{'AUTO' if cur_e == 0 else str(cur_e) + 's'}</b>\nPilih durasi:"
                markup = expiry_keyboard(cur_e)
            else:
                try:
                    sec = int(args[0])
                except ValueError:
                    sec = -1
                res = self._call_ctrl("set_expiry", sec) or {}
                if res.get("ok"):
                    e = int(res.get("order_expiry_seconds", sec))
                    text = f"⏱ Override Expiry diubah ke <b>{'AUTO' if e == 0 else str(e) + 's'}</b>."
                else:
                    text = f"❌ Nilai expiry tidak valid: {_esc(res.get('error', '0/5/15/30/60/120/180/300'))}"

        elif cmd == "/wallet":
            if not args:
                text = f"👛 Wallet aktif: <b>{_esc(st.get('wallet', 'DEMO'))}</b>"
                markup = wallet_keyboard(str(st.get("wallet", "DEMO")))
            else:
                w = args[0].upper()
                confirmed = len(args) >= 2 and args[1].lower() == "confirmed"
                if w == "REAL" and not confirmed:
                    text = "⚠️ <b>Konfirmasi Wallet REAL</b>\nTekan tombol di bawah untuk benar-benar beralih ke akun REAL:"
                    markup = confirm_real_keyboard()
                elif w in ("DEMO", "REAL"):
                    res = self._call_ctrl("set_wallet", w) or {}
                    text = f"👛 Wallet aktif diubah ke <b>{_esc(res.get('wallet', w))}</b>."
                else:
                    text = "Gunakan: <code>/wallet demo</code> atau <code>/wallet real</code>"

        elif cmd == "/bet":
            if not args:
                text = f"💵 Base Bet saat ini: <b>{_esc(_fmt_rp(float(st.get('base_bet', 14000)), cur))}</b>\nGunakan: <code>/bet 14000</code>"
            else:
                try:
                    amt = int(float(args[0].replace(".", "").replace(",", "")))
                except ValueError:
                    amt = 0
                res = self._call_ctrl("set_base_bet", amt) or {}
                if res.get("ok"):
                    text = f"💵 Base Bet diubah ke <b>{_esc(_fmt_rp(float(res.get('base_bet', amt)), cur))}</b>."
                else:
                    text = f"❌ Gagal ubah bet: {_esc(res.get('error', 'minimal 14000'))}"

        elif cmd == "/mm":
            if not args:
                text = f"⚙️ Mode MM saat ini: <b>{_esc(st.get('mm_mode', '-'))}</b>\nGunakan: <code>/mm FLAT|MARTINGALE|PARLAY|HYBRID</code>"
            else:
                mode = args[0].upper()
                res = self._call_ctrl("set_mm_mode", mode) or {}
                if res.get("ok"):
                    text = f"⚙️ Mode MM diubah ke <b>{_esc(res.get('mm_mode', mode))}</b>."
                else:
                    text = f"❌ Mode MM tidak valid. Pilih: FLAT, MARTINGALE, PARLAY, HYBRID."

        elif cmd == "/tpsl":
            if len(args) < 2:
                text = "Gunakan: <code>/tpsl &lt;TP&gt; &lt;SL&gt;</code> (contoh: <code>/tpsl 500000 250000</code>)"
            else:
                try:
                    tp = float(args[0].replace(".", "").replace(",", ""))
                    sl = float(args[1].replace(".", "").replace(",", ""))
                    res = self._call_ctrl("set_tpsl", tp, sl) or {}
                    if res.get("ok"):
                        text = f"🎯 TP/SL diubah → TP: <b>{_esc(_fmt_rp(tp, cur))}</b> | SL: <b>{_esc(_fmt_rp(sl, cur))}</b>"
                    else:
                        text = f"❌ Gagal ubah TP/SL: {_esc(res.get('error', ''))}"
                except ValueError:
                    text = "❌ Format angka tidak valid."

        elif cmd == "/reset":
            self._call_ctrl("reset_session")
            text = "↺ <b>Sesi direset!</b> Profit/Loss, W/L/D, level MM, dan cooldown engine kembali ke awal."

        else:
            text = f"❓ Perintah <code>{_esc(cmd)}</code> tidak dikenal. Kirim /help untuk daftar perintah."

        self.enqueue(text, reply_markup=markup, chat_id=chat_id)
        return text
