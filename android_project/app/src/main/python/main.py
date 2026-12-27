"""BOT X - Dashboard v3 (B7PROXTRADING Edition)
Upgrade dari dashboard_v2.py dengan fitur:
  1. TP/SL Auto-Order (place_order via Binomo API)
  2. Export Sinyal ke CSV (live append + snapshot export)
  3. Alert Suara & Toast Popup
  4. Multi-Pair Monitoring (hingga 4 pair sekaligus)
Port: http://localhost:8080
"""
import os
import sys

# Windows Console UTF-8 compatibility (mencegah UnicodeEncodeError di EXE)
if sys.stdout is not None and hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if sys.stderr is not None and hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

import csv
import json
import time
import random
import datetime
import threading
import webbrowser
import ssl
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# ── Application Base Directory (EXE, Android & Standalone-friendly) ───────────
if os.environ.get('ANDROID_FILES_DIR') and os.path.exists(os.environ['ANDROID_FILES_DIR']):
    BASE_DIR = os.environ['ANDROID_FILES_DIR']
elif getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# ── Engine & Broker Connectors (Standalone Single Folder) ────────────────────
import android_bridge
import pc_host_bridge
from broker_session_gate import GATE
from live_feed import LiveFeed
from auto_login import broker_login, fetch_balances
from phoenix_order import get_order_client
from adaptive_signal_engine import AdaptiveEngineManager
from b7pro_scanner import B7PROScannerManager
from b7prox15m import B7PROX15MManager
from b7pro_c5 import B7PROC5Manager
from b7pro_fractal import B7PROFractalManager
from b7pro_dseconds import B7PRODSecondsManager
from telegram_notifier import TelegramConfig, TelegramService, mask_token

_adaptive_engine = AdaptiveEngineManager(min_confidence=70, cooldown_seconds=45.0)
_b7pro_scanner = B7PROScannerManager(cooldown_seconds=45.0, min_score=55, entry_min_sec=55.0)
_b7prox15m = B7PROX15MManager(cooldown_seconds=300.0)
_b7pro_c5 = B7PROC5Manager(cooldown_seconds=45.0)
_b7pro_fractal = B7PROFractalManager(donchian_period=11, ema_period=11, cooldown_seconds=45.0)
_b7pro_dseconds = B7PRODSecondsManager(
    cooldown_sec=15.0,
    min_ticks_per_bar=2,
    min_atr_ratio=1e-9,
    rsi_buy_max=74.0,
    rsi_sell_min=26.0,
)

PORT = 8080

# ─── File Paths (Tersimpan di sebelah file EXE) ───────────────────────────────
SIGNALS_CSV_LIVE = os.path.join(BASE_DIR, 'signals_live.csv')
CSV_HEADERS = [
    'timestamp', 'candle_id', 'second', 'price', 'direction',
    'pattern', 'reason', 'mode', 'order_placed', 'order_amount',
    'order_result', 'profit'
]

def ensure_csv_header():
    if not os.path.exists(SIGNALS_CSV_LIVE):
        with open(SIGNALS_CSV_LIVE, 'w', newline='', encoding='utf-8') as f:
            csv.writer(f).writerow(CSV_HEADERS)

def append_signal_csv(sig: dict, order: dict = None):
    ensure_csv_header()
    with open(SIGNALS_CSV_LIVE, 'a', newline='', encoding='utf-8') as f:
        res_text = ''
        if order:
            if order.get('ok'):
                res_text = order.get('status', 'OK')
            else:
                res_text = f"ERROR: {order.get('error', '')}"
        mode_str = sig.get('mode', '')
        if sig.get('pair'):
            mode_str = f"{mode_str} [{sig.get('pair')}]"
        csv.writer(f).writerow([
            sig.get('timestamp', ''), sig.get('candle_id', ''), sig.get('second', ''),
            sig.get('price', ''), sig.get('direction', ''), sig.get('pattern', ''),
            sig.get('reason', ''), mode_str,
            'YES' if order else 'NO',
            order.get('amount', '') if order else '',
            res_text,
            order.get('profit', 0) if order else '',
        ])

def export_signals_csv():
    ts = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    fname = os.path.join(os.path.dirname(__file__), f'signals_log_{ts}.csv')
    with lock:
        sigs = list(app_state.get('signals_history', []))
    with open(fname, 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADERS)
        for s in sigs:
            w.writerow([
                s.get('timestamp', ''), s.get('candle_id', ''), s.get('second', ''),
                s.get('price', ''), s.get('direction', ''), s.get('pattern', ''),
                s.get('reason', ''), s.get('mode', ''), '', '', '', ''
            ])
    return fname, len(sigs)

# ─── Persistent Session Manager ──────────────────────────────────────────────
SESSION_FILE = os.path.join(BASE_DIR, 'session_config.json')

def save_session_config(data: dict):
    session_file = os.path.join(BASE_DIR, 'session_config.json')
    try:
        current = {}
        if os.path.exists(session_file):
            try:
                with open(session_file, 'r', encoding='utf-8') as f:
                    current = json.load(f)
            except Exception:
                pass
        current.update(data)
        with open(session_file, 'w', encoding='utf-8') as f:
            json.dump(current, f, indent=2)
        print(f"[+] Sesi akun tersimpan ke {session_file}")
    except Exception as e:
        print(f"[!] Gagal menyimpan sesi akun: {e}")

def load_session_config() -> dict:
    session_file = os.path.join(BASE_DIR, 'session_config.json')
    if os.path.exists(session_file):
        try:
            with open(session_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"[!] Gagal memuat sesi akun: {e}")
    return {}

_initial_cfg = load_session_config()
_has_saved_token = bool(_initial_cfg.get('authtoken') and _initial_cfg.get('device_id'))

# ─── Global App State (Disesuaikan untuk Akun Baru / Existing) ──────────────
app_state = {
    # Navigasi & Akun
    'current_tab':   'dashboard',
    'language':      _initial_cfg.get('language', 'id'),
    'broker':        _initial_cfg.get('broker', 'Binomo'),
    'wallet':        _initial_cfg.get('wallet', 'DEMO'),
    'balance_demo':  float(_initial_cfg.get('balance_demo', 140000000.0)),
    'balance_real':  float(_initial_cfg.get('balance_real', 0.0)),
    'currency':      _initial_cfg.get('currency', 'IDR'),
    'user_id':       _initial_cfg.get('user_id', ''),
    'email':         _initial_cfg.get('email', ''),
    'logged_in':     _has_saved_token,
    'vip_active':    True,
    'vip_expires_at': '2099-12-31',

    # Credentials (kosong untuk akun baru, terisi jika sudah pernah login)
    'authtoken':     _initial_cfg.get('authtoken', ''),
    'device_id':     _initial_cfg.get('device_id', ''),

    # Koneksi Live Feed
    'feed_mode':     'LIVE' if _has_saved_token else 'SIMULATOR',
    'feed_status':   'CONNECTING...' if _has_saved_token else 'IDLE (Mode Simulator)',
    'feed_error':    '',
    'tick_count':    0,

    # Strategi & Kontrol
    'pair':          'Z-CRY/IDX',
    'strategy':      'ADAPTIVE_PRO',
    'bot_running':   False,
    'speed':         1.0,

    # Live Tick & Market Data
    'candle_id':     int(time.time() // 60 * 60),
    'second':        0.0,
    'price':         1000.0,
    'open_price':    1000.0,
    'high_price':    1000.0,
    'low_price':     1000.0,
    'step':          0.0,
    'crossings':     0,
    'side':          'NEUTRAL',
    'one_way':       False,
    'reason':        'OBSERVING',

    # Sinyal
    'last_signal':       None,
    'signals_history':   [],
    'ticks_history':     [],

    # ── Risk & Money Management (Martingale & Compound/Parlay) ───────────────
    'mm_mode':                'HYBRID',    # 'HYBRID' | 'PARLAY' | 'MARTINGALE' | 'FLAT'
    'base_bet':               14000,       # OP Awal (Rp 14.000)
    'bet_amount':             14000,
    'next_bet_amount':        14000,
    'compensation_enabled':   True,

    # Martingale Settings
    'martingale_multiplier':  2.5,         # Perkalian (default 2.5x)
    'martingale_max_level':   5,           # Level kompensasi maksimal (1 - 7)
    'martingale_ladder':      [14000, 35000, 87500, 218750, 546875],
    'current_martingale_lvl': 0,           # Level aktif saat ini (0 = base)

    # Compound / Parlay Settings
    'parlay_target_steps':    2,           # Jumlah langkah per siklus (default 2)
    'parlay_payout_pct':      82.0,        # Asumsi Payout Market (default 82%)
    'auto_payout_sync':       True,        # Otomatis sinkronisasi payout dari broker
    'broker_payout_pct':      82.0,        # Nilai payment_rate riil dari broker
    'current_parlay_step':    0,           # Langkah aktif (0 = Langkah 1, 1 = Langkah 2, dst)
    'parlay_cycle_wins':      0,           # Total siklus parlay yang berhasil

    # Auto-Split Order Settings (jika bet > batas max per transaksi broker)
    'auto_split_enabled':     bool(_initial_cfg.get('auto_split_enabled', True)),
    'max_bet_per_order':      int(_initial_cfg.get('max_bet_per_order', 72000000)),
    'split_mode':             _initial_cfg.get('split_mode', 'MAX_FIRST'),  # 'MAX_FIRST' | 'EQUAL'

    # ── Auto-Order / TP-SL ──────────────────────────────────────────────────
    'auto_order_enabled':     False,
    'order_expiry_seconds':   int(_initial_cfg.get('order_expiry_seconds', 0)),  # 0 = Auto (Ikuti Strategi)
    'tp_enabled':             True,
    'sl_enabled':             True,
    'tp_target':              500000,      # Rp 500k profit target
    'sl_amount_ao':           250000,      # Rp 250k max loss
    'session_profit':         0.0,
    'session_loss':           0.0,
    'session_wins':           0,
    'session_losses':         0,
    'session_draws':          0,
    'orders_history':         [],
    'current_ladder_idx':     0,
    'ladder':                 [14000, 35000, 87500, 218750, 546875],

    # ── Multi-pair ──────────────────────────────────────────────────────────
    'multi_pair_mode':    False,
    'pairs_watching':     ['Z-CRY/IDX'],
    'pairs_data':         {},

    # ── Alert state (untuk frontend) ────────────────────────────────────────
    'last_alert':         None,     # {type, message, ts}
    'tp_hit':             False,
    'sl_hit':             False,

    # ── Telegram Integration (tersimpan lokal di session_config.json) ───────
    'telegram_enabled':    bool(_initial_cfg.get('telegram_enabled', False)),
    'telegram_bot_token':  str(_initial_cfg.get('telegram_bot_token', '')),
    'telegram_chat_id':    str(_initial_cfg.get('telegram_chat_id', '')),
    'telegram_polling':    bool(_initial_cfg.get('telegram_polling', True)),
    'tg_on_signal':        bool(_initial_cfg.get('tg_on_signal', True)),
    'tg_on_order':         bool(_initial_cfg.get('tg_on_order', True)),
    'tg_on_reject':        bool(_initial_cfg.get('tg_on_reject', True)),
    'tg_on_result':        bool(_initial_cfg.get('tg_on_result', True)),
    'tg_on_tpsl':          bool(_initial_cfg.get('tg_on_tpsl', True)),
    'tg_on_status':        bool(_initial_cfg.get('tg_on_status', True)),
    'tg_signal_listener':  bool(_initial_cfg.get('tg_signal_listener', False)),
    'tg_signal_chat_ids':  str(_initial_cfg.get('tg_signal_chat_ids', '')),
    'tg_signal_min_expiry': int(_initial_cfg.get('tg_signal_min_expiry', 60) or 60),
    'tg_signal_max_age':   int(_initial_cfg.get('tg_signal_max_age', 15) or 15),
    'tg_relay_secret':     str(_initial_cfg.get('tg_relay_secret', '')),
}

lock = threading.RLock()

_telegram = TelegramService()


def _build_tg_config_from_state() -> TelegramConfig:
    with lock:
        return TelegramConfig(
            enabled=bool(app_state.get('telegram_enabled', False)),
            bot_token=str(app_state.get('telegram_bot_token', '')).strip(),
            chat_id=str(app_state.get('telegram_chat_id', '')).strip(),
            polling_enabled=bool(app_state.get('telegram_polling', True)),
            on_signal=bool(app_state.get('tg_on_signal', True)),
            on_order=bool(app_state.get('tg_on_order', True)),
            on_reject=bool(app_state.get('tg_on_reject', True)),
            on_result=bool(app_state.get('tg_on_result', True)),
            on_tpsl=bool(app_state.get('tg_on_tpsl', True)),
            on_status=bool(app_state.get('tg_on_status', True)),
            signal_listener_enabled=bool(app_state.get('tg_signal_listener', False)),
            signal_chat_ids=str(app_state.get('tg_signal_chat_ids', '')).strip(),
            signal_min_expiry_sec=int(app_state.get('tg_signal_min_expiry', 60) or 60),
            signal_max_age_sec=int(app_state.get('tg_signal_max_age', 15) or 15),
            relay_secret=str(app_state.get('tg_relay_secret', '')).strip(),
        )


def _tg_stats_snapshot() -> dict:
    with lock:
        return {
            'currency': app_state.get('currency', 'IDR'),
            'mm_mode': app_state.get('mm_mode', 'HYBRID'),
            'base_bet': app_state.get('base_bet', 14000),
            'next_bet_amount': app_state.get('next_bet_amount', 14000),
            'session_profit': app_state.get('session_profit', 0.0),
            'session_loss': app_state.get('session_loss', 0.0),
            'session_wins': app_state.get('session_wins', 0),
            'session_losses': app_state.get('session_losses', 0),
            'session_draws': app_state.get('session_draws', 0),
        }

# ─── Singleton Feed Instance ─────────────────────────────────────────────────
_live_feed: LiveFeed | None = None
_sim_thread = None

# ─── Global multi-pair feeds ──────────────────────────────────────────────────
_multi_feeds: dict = {}   # pair → LiveFeed


def _tr(id_text: str, en_text: str) -> str:
    return en_text if app_state.get('language', 'id') == 'en' else id_text


# ─── place_order() ───────────────────────────────────────────────────────────
def place_order(direction: str, amount: float, pair: str, duration_seconds: int = 60) -> dict:
    # ── PENGAMAN MUTLAK: Bot harus aktif (tombol START ditekan) ──────────────
    if not app_state.get('bot_running', False):
        return {'ok': False, 'error': 'Bot belum dijalankan (Tekan tombol START)'}

    # ── PENGAMAN MUTLAK: Fitur Auto-Order harus aktif ────────────────────────
    if not app_state.get('auto_order_enabled', False):
        return {'ok': False, 'error': 'Auto-Order dinonaktifkan di pengaturan'}

    wallet = app_state.get('wallet', 'DEMO')
    authtoken = app_state.get('authtoken', '')
    device_id = app_state.get('device_id', '')
    broker = app_state.get('broker', 'Binomo')

    if not authtoken or not device_id:
        return {'ok': False, 'error': 'Token atau Device ID kosong'}

    try:
        client = get_order_client(broker=broker, authtoken=authtoken, device_id=device_id, pair=pair)
        res = client.place_order(direction=direction, amount=amount, pair=pair, wallet=wallet, duration_seconds=duration_seconds)
        if res.get('ok'):
            # Segera refresh saldo di background
            threading.Thread(target=refresh_balance, daemon=True).start()
        return res
    except Exception as e:
        return {'ok': False, 'error': str(e)}


# ─── Money Management Helpers ────────────────────────────────────────────────
def generate_martingale_ladder(base: int, mult: float, levels: int) -> list:
    res = []
    val = float(base)
    for _ in range(max(1, levels)):
        res.append(int(round(val)))
        val *= mult
    return res


def calculate_current_bet() -> int:
    mm_mode = app_state.get('mm_mode', 'PARLAY')
    base = int(app_state.get('base_bet', 14000))

    if mm_mode == 'FLAT':
        return base

    elif mm_mode == 'MARTINGALE':
        ladder = app_state.get('martingale_ladder', [])
        if not ladder:
            mult = float(app_state.get('martingale_multiplier', 2.5))
            levels = int(app_state.get('martingale_max_level', 5))
            ladder = generate_martingale_ladder(base, mult, levels)
            app_state['martingale_ladder'] = ladder
        lvl = min(app_state.get('current_martingale_lvl', 0), len(ladder) - 1)
        return int(ladder[lvl])

    elif mm_mode == 'PARLAY':
        step = app_state.get('current_parlay_step', 0)
        payout = float(app_state.get('parlay_payout_pct', 82.0)) / 100.0
        bet = float(base)
        for _ in range(step):
            profit = bet * payout
            bet = bet + profit
        return int(round(bet))

    elif mm_mode == 'HYBRID':
        if app_state.get('current_martingale_lvl', 0) > 0:
            ladder = app_state.get('martingale_ladder', [])
            if not ladder:
                mult = float(app_state.get('martingale_multiplier', 2.5))
                levels = int(app_state.get('martingale_max_level', 5))
                ladder = generate_martingale_ladder(base, mult, levels)
                app_state['martingale_ladder'] = ladder
            lvl = min(app_state.get('current_martingale_lvl', 0), len(ladder) - 1)
            return int(ladder[lvl])
        else:
            step = app_state.get('current_parlay_step', 0)
            payout = float(app_state.get('parlay_payout_pct', 82.0)) / 100.0
            bet = float(base)
            for _ in range(step):
                profit = bet * payout
                bet = bet + profit
            return int(round(bet))

    return base


def resolve_deal_outcome(result: str, profit: float, bet: float):
    """Update state berdasarkan hasil WIN/LOSE/DRAW sesuai strategi MM yang aktif."""
    with lock:
        mm_mode = app_state.get('mm_mode', 'PARLAY')
        base_bet = int(app_state.get('base_bet', 14000))

        if result == 'WIN':
            app_state['session_profit'] += profit
            app_state['session_wins'] = app_state.get('session_wins', 0) + 1

            if mm_mode == 'MARTINGALE':
                app_state['current_martingale_lvl'] = 0
                next_b = calculate_current_bet()
                app_state['next_bet_amount'] = next_b
                app_state['last_alert'] = {
                    'type': 'win',
                    'message': f'🎉 WIN +Rp {profit:,.0f}! Martingale RESET ke Level 0 (Rp {next_b:,.0f})',
                    'ts': time.time()
                }

            elif mm_mode == 'PARLAY':
                curr_step = app_state.get('current_parlay_step', 0)
                target_steps = app_state.get('parlay_target_steps', 2)

                if curr_step + 1 >= target_steps:
                    # Siklus Berhasil Selesai!
                    app_state['current_parlay_step'] = 0
                    app_state['parlay_cycle_wins'] = app_state.get('parlay_cycle_wins', 0) + 1
                    next_b = calculate_current_bet()
                    app_state['next_bet_amount'] = next_b
                    app_state['last_alert'] = {
                        'type': 'win',
                        'message': f'🎯 SIKLUS PARLAY SELESAI! Untung Siklus +Rp {profit:,.0f} -> RESET ke Langkah 1 (Rp {next_b:,.0f})',
                        'ts': time.time()
                    }
                else:
                    # Lanjut ke langkah compound berikutnya
                    app_state['current_parlay_step'] = curr_step + 1
                    next_b = calculate_current_bet()
                    app_state['next_bet_amount'] = next_b
                    app_state['last_alert'] = {
                        'type': 'win',
                        'message': f'✅ PARLAY Langkah {curr_step+1} WIN! Lanjut ke Langkah {curr_step+2} -> Bet Rp {next_b:,.0f}',
                        'ts': time.time()
                    }

            elif mm_mode == 'HYBRID':
                # Cek apakah sedang memulihkan loss via Martingale:
                if app_state.get('current_martingale_lvl', 0) > 0:
                    rec_lvl = app_state['current_martingale_lvl']
                    app_state['current_martingale_lvl'] = 0
                    app_state['current_parlay_step'] = 0
                    next_b = calculate_current_bet()
                    app_state['next_bet_amount'] = next_b
                    app_state['last_alert'] = {
                        'type': 'win',
                        'message': f'🎉 WIN KOMPENSASI LV {rec_lvl} (+Rp {profit:,.0f})! Kerugian pulih -> Kembali ke Parlay Langkah 1 (Rp {next_b:,.0f})',
                        'ts': time.time()
                    }
                else:
                    curr_step = app_state.get('current_parlay_step', 0)
                    target_steps = app_state.get('parlay_target_steps', 2)

                    if curr_step + 1 >= target_steps:
                        app_state['current_parlay_step'] = 0
                        app_state['parlay_cycle_wins'] = app_state.get('parlay_cycle_wins', 0) + 1
                        next_b = calculate_current_bet()
                        app_state['next_bet_amount'] = next_b
                        app_state['last_alert'] = {
                            'type': 'win',
                            'message': f'🎯 SIKLUS PARLAY SELESAI (+Rp {profit:,.0f})! -> RESET ke Langkah 1 (Rp {next_b:,.0f})',
                            'ts': time.time()
                        }
                    else:
                        app_state['current_parlay_step'] = curr_step + 1
                        next_b = calculate_current_bet()
                        app_state['next_bet_amount'] = next_b
                        app_state['last_alert'] = {
                            'type': 'win',
                            'message': f'✅ PARLAY Langkah {curr_step+1} WIN! Lanjut ke Langkah {curr_step+2} -> Bet Rp {next_b:,.0f}',
                            'ts': time.time()
                        }

            elif mm_mode == 'FLAT':
                app_state['last_alert'] = {
                    'type': 'win',
                    'message': f'WIN +Rp {profit:,.0f}',
                    'ts': time.time()
                }

        elif result == 'LOSE':
            app_state['session_loss'] += bet
            app_state['session_losses'] = app_state.get('session_losses', 0) + 1

            if mm_mode == 'MARTINGALE':
                ladder = app_state.get('martingale_ladder', [])
                max_lvl = len(ladder)
                curr_lvl = app_state.get('current_martingale_lvl', 0)
                if curr_lvl + 1 < max_lvl:
                    app_state['current_martingale_lvl'] = curr_lvl + 1
                    next_b = calculate_current_bet()
                    app_state['next_bet_amount'] = next_b
                    app_state['last_alert'] = {
                        'type': 'loss',
                        'message': f'❌ LOSS -Rp {bet:,.0f}! Kompensasi Level {curr_lvl+1} -> Bet Rp {next_b:,.0f}',
                        'ts': time.time()
                    }
                else:
                    app_state['current_martingale_lvl'] = 0
                    next_b = calculate_current_bet()
                    app_state['next_bet_amount'] = next_b
                    app_state['last_alert'] = {
                        'type': 'loss',
                        'message': f'🛑 MAX KOMPENSASI HABIS! Reset ke Level 0 (Rp {next_b:,.0f})',
                        'ts': time.time()
                    }

            elif mm_mode == 'PARLAY':
                curr_step = app_state.get('current_parlay_step', 0)
                app_state['current_parlay_step'] = 0
                next_b = calculate_current_bet()
                app_state['next_bet_amount'] = next_b
                app_state['last_alert'] = {
                    'type': 'loss',
                    'message': f'❌ PARLAY GAGAL di Langkah {curr_step+1}! Reset ke Langkah 1 (Rp {next_b:,.0f})',
                    'ts': time.time()
                }

            elif mm_mode == 'HYBRID':
                prev_parlay_step = app_state.get('current_parlay_step', 0)
                curr_lvl = app_state.get('current_martingale_lvl', 0)

                if curr_lvl == 0 and prev_parlay_step > 0:
                    # Jika LOSS di tahap Compound/Parlay (Langkah >= 2), kembali dulu ke OP Awal / Langkah 1
                    # dan TIDAK langsung melompat ke Kompensasi Martingale Level 1.
                    app_state['current_parlay_step'] = 0
                    app_state['current_martingale_lvl'] = 0
                    next_b = calculate_current_bet()
                    app_state['next_bet_amount'] = next_b
                    app_state['last_alert'] = {
                        'type': 'loss',
                        'message': f'❌ PARLAY GAGAL di Langkah {prev_parlay_step+1} (-Rp {bet:,.0f})! Kembali ke OP Awal Langkah 1 (Rp {next_b:,.0f})',
                        'ts': time.time()
                    }
                else:
                    app_state['current_parlay_step'] = 0
                    ladder = app_state.get('martingale_ladder', [])
                    if not ladder:
                        mult = float(app_state.get('martingale_multiplier', 2.5))
                        levels = int(app_state.get('martingale_max_level', 5))
                        ladder = generate_martingale_ladder(base_bet, mult, levels)
                        app_state['martingale_ladder'] = ladder
                    max_lvl = len(ladder)
                    if curr_lvl + 1 < max_lvl:
                        app_state['current_martingale_lvl'] = curr_lvl + 1
                        next_b = calculate_current_bet()
                        app_state['next_bet_amount'] = next_b
                        app_state['last_alert'] = {
                            'type': 'loss',
                            'message': f'❌ LOSS -Rp {bet:,.0f}! Masuk Kompensasi Martingale Lv {curr_lvl+1} -> Bet Rp {next_b:,.0f}',
                            'ts': time.time()
                        }
                    else:
                        app_state['current_martingale_lvl'] = 0
                        next_b = calculate_current_bet()
                        app_state['next_bet_amount'] = next_b
                        app_state['last_alert'] = {
                            'type': 'loss',
                            'message': f'🛑 MAX KOMPENSASI HABIS! Reset ke Parlay Langkah 1 (Rp {next_b:,.0f})',
                            'ts': time.time()
                        }

            elif mm_mode == 'FLAT':
                app_state['last_alert'] = {
                    'type': 'loss',
                    'message': f'LOSS -Rp {bet:,.0f}',
                    'ts': time.time()
                }

        elif result == 'DRAW':
            app_state['session_draws'] = app_state.get('session_draws', 0) + 1
            app_state['last_alert'] = {
                'type': 'info',
                'message': f'⚖️ DRAW / IMPAS (Bet Rp {bet:,.0f} kembali)',
                'ts': time.time()
            }

        # Check TP / SL Target (Berdasarkan Net PnL Bersih Modal)
        net_pnl = float(app_state.get('session_profit', 0.0) - app_state.get('session_loss', 0.0))

        if app_state['tp_enabled'] and net_pnl >= float(app_state['tp_target']):
            app_state['bot_running'] = False
            app_state['tp_hit'] = True
            app_state['last_alert'] = {
                'type': 'tp',
                'message': _tr(
                    f'🎯 TARGET PROFIT BERSIH TERCAPAI (+Rp {net_pnl:,.0f})! Bot Dihentikan.',
                    f'🎯 NET TAKE PROFIT REACHED (+{net_pnl:,.0f})! Bot Stopped.'
                ),
                'ts': time.time()
            }
            _telegram.notify_tp_sl('TP', net_pnl, float(app_state['tp_target']), _tg_stats_snapshot())

        if app_state['sl_enabled'] and net_pnl <= -float(app_state['sl_amount_ao']):
            app_state['bot_running'] = False
            app_state['sl_hit'] = True
            app_state['last_alert'] = {
                'type': 'sl',
                'message': _tr(
                    f'🛑 STOP LOSS BERSIH TERCAPAI (-Rp {abs(net_pnl):,.0f})! Bot Dihentikan.',
                    f'🛑 NET STOP LOSS REACHED (-{abs(net_pnl):,.0f})! Bot Stopped.'
                ),
                'ts': time.time()
            }
            _telegram.notify_tp_sl('SL', net_pnl, float(app_state['sl_amount_ao']), _tg_stats_snapshot())


VALID_EXPIRY_SECONDS = (0, 5, 15, 30, 60, 120, 180, 240, 300, 900, 1800, 3600)


def _format_tf_label(duration_sec: int) -> str:
    sec_i = int(duration_sec or 60)
    if sec_i < 60:
        return f"{sec_i}s"
    if sec_i == 3600:
        return "H1"
    return f"M{max(1, sec_i // 60)}"


def _calc_wait_time(expire_at, duration_sec, sec_val) -> float:
    if expire_at and float(expire_at) > 0:
        return max(2.0, float(expire_at) - time.time() + 2.0)
    dur_val = max(5.0, float(duration_sec or 60))
    if dur_val < 60.0:
        return dur_val + 2.0
    if dur_val <= 60.0:
        return max(5.0, 60.0 - float(sec_val) + 2.0)
    return max(5.0, dur_val - float(sec_val % 60.0) + 2.0)


def watch_and_resolve_deal(order_entry, direction, bet, entry_price, pair, candle_id, sec_val, deal_id, expire_at=None, duration_sec=60):
    """Background watcher yang menunggu deal selesai dan menjalankan kalkulasi MM."""
    wait_time = _calc_wait_time(expire_at, duration_sec, sec_val)
    time.sleep(wait_time)

    payout_pct = float(app_state.get('parlay_payout_pct', 82.0))
    for a in app_state.get('available_assets', []):
        if a.get('ric') == pair:
            payout_pct = float(a.get('payout') or payout_pct)
            break
    result = None
    profit = 0.0

    try:
        # Cek histori transaksi live dari broker bila ada session token
        if app_state.get('feed_mode') == 'LIVE' and app_state.get('authtoken') and app_state.get('device_id'):
            try:
                acc_type = app_state.get('wallet', 'DEMO').lower()
                api_dom = 'stockity.com' if app_state.get('broker') == 'Stockity' else 'binomo5.com'
                url = f"https://api.{api_dom}/bo-deals-history/v3/deals/trade?type={acc_type}&locale=en"
                ssl_ctx = ssl.create_default_context()
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE
                req = urllib.request.Request(
                    url,
                    headers={
                        'authorization-token': app_state['authtoken'],
                        'device-id':           app_state['device_id'],
                        'device-type':         'web',
                        'User-Agent':          'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                        'Accept':              'application/json',
                    }
                )
                deadline = time.time() + 15.0
                while time.time() < deadline:
                    try:
                        with urllib.request.urlopen(req, context=ssl_ctx, timeout=5) as resp:
                            raw_data = resp.read().decode('utf-8', errors='replace')
                            data = json.loads(raw_data).get('data', {}).get('standard_trade_deals', [])
                            matched = None
                            if deal_id:
                                matched = next((d for d in data if str(d.get('uuid')) == str(deal_id) or str(d.get('id')) == str(deal_id)), None)
                            if not matched and data and not deal_id:
                                matched = data[0]

                            if matched:
                                st = str(matched.get('status', '')).lower()
                                if st in ('won', 'lost', 'draw', 'tie', 'refund'):
                                    if st == 'won':
                                        result = 'WIN'
                                        win_val = float(matched.get('win') or 0) / 100.0
                                        amt_val = float(matched.get('amount') or matched.get('bet') or 0) / 100.0
                                        profit = win_val - amt_val if win_val > 0 else (bet * (payout_pct / 100.0))
                                    elif st == 'lost':
                                        result = 'LOSE'
                                        profit = -bet
                                    elif st in ('draw', 'tie', 'refund'):
                                        result = 'DRAW'
                                        profit = 0.0
                                    print(f"[+] Deal {matched.get('uuid')} ({pair}) resolved: {result} (profit: Rp {profit:,.0f})")
                                    break
                    except Exception:
                        pass
                    time.sleep(1.2)
            except Exception as e:
                print(f"[!] Gagal query deals history: {e}")

        # Fallback perbandingan harga candle bila data broker belum update atau mode simulator
        if not result:
            if pair in app_state.get('pairs_data', {}):
                close_price = app_state['pairs_data'][pair].get('price', entry_price)
            else:
                close_price = app_state.get('price', entry_price)
            diff = close_price - entry_price
            if abs(diff) < 1e-6:
                result = 'DRAW'
                profit = 0.0
            elif (direction.upper() in ('BUY', 'CALL', 'UP') and diff > 0) or (direction.upper() in ('SELL', 'PUT', 'DOWN') and diff < 0):
                result = 'WIN'
                profit = bet * (payout_pct / 100.0)
            else:
                result = 'LOSE'
                profit = -bet
            print(f"[+] Deal resolved via fallback price ({pair}): {result} (profit: Rp {profit:,.0f})")

        order_entry['status'] = result
        order_entry['profit'] = profit

        # Terapkan hasil ke Money Management
        resolve_deal_outcome(result, profit, bet)
        _telegram.notify_deal_result(
            result=result,
            profit=profit,
            bet=bet,
            pair=pair,
            direction=direction,
            pattern=order_entry.get('pattern', ''),
            stats=_tg_stats_snapshot(),
            split_count=1,
        )

        # Segera refresh saldo broker langsung ke UI
        threading.Thread(target=refresh_balance, daemon=True).start()

        # Catat ke CSV
        threading.Thread(
            target=lambda: append_signal_csv(
                {'timestamp': order_entry['timestamp'], 'candle_id': candle_id, 'second': sec_val,
                 'price': entry_price, 'direction': direction, 'pattern': order_entry.get('pattern', ''),
                 'reason': result, 'mode': app_state.get('feed_mode')},
                order_entry
            ),
            daemon=True
        ).start()

    finally:
        # Lepas flag order in-flight agar order berikutnya PASTI bisa masuk
        with lock:
            app_state['active_order_running'] = False


def compute_split_orders(total_bet: int, max_per_order: int = 72000000, split_mode: str = 'MAX_FIRST', enabled: bool = True) -> list:
    """Memecah nominal bet menjadi beberapa bagian jika melebihi batas maksimal per order broker."""
    total = int(round(float(total_bet)))
    cap = int(round(float(max_per_order)))
    min_bet = 14000
    if not enabled or cap <= 0 or total <= cap:
        return [total]

    if str(split_mode).upper() == 'EQUAL':
        n = max(2, (total + cap - 1) // cap)
        base_chunk = total // n
        rem = total % n
        chunks = [base_chunk + (1 if i < rem else 0) for i in range(n)]
        return chunks

    # Default: MAX_FIRST (isi maksimal per klik terlebih dahulu, sisanya di order terakhir)
    chunks = []
    remaining = total
    while remaining > cap:
        chunks.append(cap)
        remaining -= cap
    if remaining > 0:
        if chunks and remaining < min_bet and cap >= (min_bet * 2):
            diff = min_bet - remaining
            chunks[-1] -= diff
            remaining += diff
        chunks.append(remaining)
    return chunks


def watch_and_resolve_split_deals(accepted_deals, direction, total_bet, entry_price, pair, candle_id, sec_val, duration_sec=60):
    """Background watcher untuk Auto-Split Order: menunggu semua pecahan deal selesai lalu menjumlahkan hasil MM per siklus."""
    max_exp = 0.0
    for _, _, _, exp_at in accepted_deals:
        if exp_at and float(exp_at) > max_exp:
            max_exp = float(exp_at)

    wait_time = _calc_wait_time(max_exp if max_exp > 0 else None, duration_sec, sec_val)
    time.sleep(wait_time)

    payout_pct = float(app_state.get('parlay_payout_pct', 82.0))
    for a in app_state.get('available_assets', []):
        if a.get('ric') == pair:
            payout_pct = float(a.get('payout') or payout_pct)
            break

    chunk_results = {}  # index -> (result_str, profit_float)
    try:
        if app_state.get('feed_mode') == 'LIVE' and app_state.get('authtoken') and app_state.get('device_id'):
            try:
                acc_type = app_state.get('wallet', 'DEMO').lower()
                api_dom = 'stockity.com' if app_state.get('broker') == 'Stockity' else 'binomo5.com'
                url = f"https://api.{api_dom}/bo-deals-history/v3/deals/trade?type={acc_type}&locale=en"
                ssl_ctx = ssl.create_default_context()
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE
                req = urllib.request.Request(
                    url,
                    headers={
                        'authorization-token': app_state['authtoken'],
                        'device-id':           app_state['device_id'],
                        'device-type':         'web',
                        'User-Agent':          'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                        'Accept':              'application/json',
                    }
                )
                deadline = time.time() + 18.0
                while time.time() < deadline and len(chunk_results) < len(accepted_deals):
                    try:
                        with urllib.request.urlopen(req, context=ssl_ctx, timeout=5) as resp:
                            raw_data = resp.read().decode('utf-8', errors='replace')
                            data = json.loads(raw_data).get('data', {}).get('standard_trade_deals', [])
                            for idx, (order_entry, chunk_bet, deal_id, _) in enumerate(accepted_deals):
                                if idx in chunk_results or not deal_id:
                                    continue
                                matched = next((d for d in data if str(d.get('uuid')) == str(deal_id) or str(d.get('id')) == str(deal_id)), None)
                                if matched:
                                    st = str(matched.get('status', '')).lower()
                                    if st in ('won', 'lost', 'draw', 'tie', 'refund'):
                                        if st == 'won':
                                            win_val = float(matched.get('win') or 0) / 100.0
                                            amt_val = float(matched.get('amount') or matched.get('bet') or 0) / 100.0
                                            p_val = win_val - amt_val if win_val > 0 else (chunk_bet * (payout_pct / 100.0))
                                            chunk_results[idx] = ('WIN', p_val)
                                        elif st == 'lost':
                                            chunk_results[idx] = ('LOSE', -chunk_bet)
                                        else:
                                            chunk_results[idx] = ('DRAW', 0.0)
                    except Exception:
                        pass
                    if len(chunk_results) < len(accepted_deals):
                        time.sleep(1.2)
            except Exception as e:
                print(f"[!] Gagal query deals history split: {e}")

        # Fallback harga untuk pecahan yang belum ter-resolve dari API broker
        if pair in app_state.get('pairs_data', {}):
            close_price = app_state['pairs_data'][pair].get('price', entry_price)
        else:
            close_price = app_state.get('price', entry_price)
        diff = close_price - entry_price

        total_profit = 0.0
        executed_bet = 0.0
        for idx, (order_entry, chunk_bet, deal_id, _) in enumerate(accepted_deals):
            if idx in chunk_results:
                res_str, c_profit = chunk_results[idx]
            else:
                if abs(diff) < 1e-6:
                    res_str, c_profit = 'DRAW', 0.0
                elif (direction.upper() in ('BUY', 'CALL', 'UP') and diff > 0) or (direction.upper() in ('SELL', 'PUT', 'DOWN') and diff < 0):
                    res_str, c_profit = 'WIN', chunk_bet * (payout_pct / 100.0)
                else:
                    res_str, c_profit = 'LOSE', -chunk_bet
            order_entry['status'] = res_str
            order_entry['profit'] = c_profit
            total_profit += c_profit
            executed_bet += chunk_bet

        if total_profit > 1e-6:
            cycle_result = 'WIN'
        elif total_profit < -1e-6:
            cycle_result = 'LOSE'
        else:
            cycle_result = 'DRAW'

        print(f"[+] Split Cycle ({len(accepted_deals)}x, {pair}) resolved: {cycle_result} (Total Net: Rp {total_profit:,.0f} / Bet: Rp {executed_bet:,.0f})")
        resolve_deal_outcome(cycle_result, total_profit, executed_bet)
        _telegram.notify_deal_result(
            result=cycle_result,
            profit=total_profit,
            bet=executed_bet,
            pair=pair,
            direction=direction,
            pattern=accepted_deals[0][0].get('pattern', '') if accepted_deals else '',
            stats=_tg_stats_snapshot(),
            split_count=len(accepted_deals),
        )
        threading.Thread(target=refresh_balance, daemon=True).start()

        for order_entry, _, _, _ in accepted_deals:
            threading.Thread(
                target=lambda oe=order_entry: append_signal_csv(
                    {'timestamp': oe['timestamp'], 'candle_id': candle_id, 'second': sec_val,
                     'price': entry_price, 'direction': direction, 'pattern': oe.get('pattern', ''),
                     'reason': oe.get('status', cycle_result), 'mode': app_state.get('feed_mode')},
                    oe
                ),
                daemon=True
            ).start()
    finally:
        with lock:
            app_state['active_order_running'] = False


# ─── Auto-Order Execution Helper (Single & Multi-Pair) ────────────────────────
_last_ordered_deals = {}  # (pair, candle_id) -> timestamp

def execute_auto_order(pair: str, candle_id: int, sec: float, price: float, sig_found: dict, mode: str) -> bool:
    """Mengeksekusi order otomatis (First Come First Served) dengan perlindungan Money Management."""
    with lock:
        # ── 1. KONTROL UTAMA: Bot harus berstatus RUNNING (tombol START aktif) ────
        if not app_state.get('bot_running', False):
            return False

        # ── 2. FITUR AUTO-ORDER: Harus diaktifkan oleh pengguna ────────────────
        if not app_state.get('auto_order_enabled', False):
            return False

        # ── 3. RISK MANAGEMENT: Target TP / SL tercapai ────────────────────────
        if app_state.get('tp_hit') or app_state.get('sl_hit'):
            return False

        # ── 4. ORDER IN-FLIGHT: Mencegah overlap deal demi keamanan MM ─────────
        if app_state.get('active_order_running', False):
            # Order lain sedang berjalan di market, tunggu sampai selesai demi keamanan MM
            return False

        deal_key = sig_found.get('deal_key') or candle_id
        # Hindari double-order di candle/bucket yang sama untuk pair yang sama
        if (pair, deal_key) in _last_ordered_deals:
            return False

        # ── 5. CEK SALDO AKTIF (Opsi A): Reset MM ke awal jika saldo < bet ────
        bet = calculate_current_bet()
        wallet = app_state.get('wallet', 'DEMO')
        avail_bal = float(app_state.get('balance_real', 0.0) if wallet == 'REAL' else app_state.get('balance_demo', 0.0))
        if avail_bal > 0 and avail_bal < bet:
            if app_state.get('current_martingale_lvl', 0) > 0 or app_state.get('current_parlay_step', 0) > 0:
                app_state['current_martingale_lvl'] = 0
                app_state['current_parlay_step'] = 0
                bet = calculate_current_bet()
                app_state['next_bet_amount'] = bet
                app_state['last_alert'] = {
                    'type': 'info',
                    'message': _tr(
                        f'⚠️ Saldo {wallet} (Rp {avail_bal:,.0f}) < Bet MM! Reset MM ke awal (Rp {bet:,.0f})',
                        f'⚠️ {wallet} Balance ({avail_bal:,.0f}) < MM Bet! Reset MM to base ({bet:,.0f})'
                    ),
                    'ts': time.time()
                }
            if avail_bal < bet:
                app_state['last_alert'] = {
                    'type': 'info',
                    'message': _tr(
                        f'🛑 Saldo {wallet} (Rp {avail_bal:,.0f}) tidak cukup untuk Base Bet (Rp {bet:,.0f})',
                        f'🛑 {wallet} Balance ({avail_bal:,.0f}) insufficient for Base Bet ({bet:,.0f})'
                    ),
                    'ts': time.time()
                }
                return False
        elif avail_bal <= 0 and app_state.get('logged_in', False):
            app_state['last_alert'] = {
                'type': 'info',
                'message': _tr(
                    f'🛑 Saldo {wallet} kosong ({avail_bal:,.0f}) -> Order dibatalkan',
                    f'🛑 {wallet} Balance empty ({avail_bal:,.0f}) -> Order cancelled'
                ),
                'ts': time.time()
            }
            return False

        _last_ordered_deals[(pair, deal_key)] = time.time()
        if len(_last_ordered_deals) > 200:
            for k in list(_last_ordered_deals.keys())[:-100]:
                _last_ordered_deals.pop(k, None)

        app_state['last_ordered_candle'] = candle_id
        app_state['active_order_running'] = True
        direction = sig_found.get('direction', 'BUY')
        override_exp = int(app_state.get('order_expiry_seconds', 0) or 0)
        duration_sec = override_exp if override_exp > 0 else int(sig_found.get('duration_seconds', 60))
        global _order_flag_set_at, _order_flag_timeout
        _order_flag_set_at = time.time()
        _order_flag_timeout = max(120.0, float(duration_sec) + 60.0)

        tf_label = _format_tf_label(duration_sec) if override_exp > 0 else sig_found.get('timeframe_label', _format_tf_label(duration_sec))
        app_state['next_bet_amount'] = bet
        entry_p = price
        c_id = candle_id
        sec_at_order = sec
        sig_copy = {
            'timestamp': time.strftime('%H:%M:%S'),
            'candle_id': candle_id,
            'second':    sec,
            'price':     price,
            'direction': direction,
            'pattern':   sig_found.get('pattern', 'P1'),
            'reason':    sig_found.get('reason', ''),
            'timeframe': tf_label,
            'duration_seconds': duration_sec,
            'mode':      mode,
            'pair':      pair
        }

    split_chunks = compute_split_orders(
        bet,
        max_per_order=app_state.get('max_bet_per_order', 72000000),
        split_mode=app_state.get('split_mode', 'MAX_FIRST'),
        enabled=app_state.get('auto_split_enabled', True)
    )

    def _format_order_error(err_msg: str, pair_name: str, dur_sec: int) -> str:
        raw = str(err_msg or '')
        if 'deal_expire_at' in raw or 'deal_asset' in raw:
            return f"PASAR TUTUP: {pair_name} tutup di broker (gunakan OTC saat sesi tutup)"
        if 'expire_at' in raw and dur_sec < 60:
            return (
                f"EXPIRY BLITZ DITOLAK ({dur_sec}s): {pair_name} tidak menerima expire_at {dur_sec}s "
                f"(coba 60s / pair Blitz aktif seperti Z-CRY/IDX) | {raw}"
            )
        return raw

    def _do_order(direction=direction, bet=bet, chunks=split_chunks, pair=pair, entry_price=entry_p, sig=sig_copy, cid=c_id, sec_val=sec_at_order, dur=duration_sec):
        order_res = None
        watcher_started = False
        try:
            if len(chunks) <= 1:
                order_res = place_order(direction, bet, pair, duration_seconds=dur)
                deal_id = order_res.get('deal_id')
                deal_exp = order_res.get('expire_at')
                if not deal_id and order_res.get('ok') and isinstance(order_res.get('data'), dict):
                    deal_data = order_res.get('data', {}).get('data', {})
                    if isinstance(deal_data, dict):
                        deal_id = deal_data.get('id') or deal_data.get('uuid')

                err_msg = order_res.get('error', '')
                if not order_res.get('ok'):
                    err_msg = _format_order_error(err_msg, pair, dur)
                    print(f"[ORDER REJECTED] {pair} {dur}s: {err_msg}")

                order_entry = {
                    'timestamp': time.strftime('%H:%M:%S'),
                    'direction': direction,
                    'amount':    bet,
                    'pair':      pair,
                    'pattern':   sig.get('pattern'),
                    'ok':        order_res.get('ok'),
                    'deal_id':   deal_id,
                    'status':    'RUNNING' if order_res.get('ok') else 'REJECTED',
                    'profit':    0,
                    'error':     err_msg,
                }

                with lock:
                    app_state['orders_history'].insert(0, order_entry)
                    if len(app_state['orders_history']) > 100:
                        app_state['orders_history'].pop()

                if order_res.get('ok'):
                    _telegram.notify_order_placed(
                        order_entry=order_entry,
                        wallet=app_state.get('wallet', 'DEMO'),
                        duration_sec=dur,
                        currency=app_state.get('currency', 'IDR'),
                    )
                    watcher_started = True
                    threading.Thread(
                        target=watch_and_resolve_deal,
                        args=(order_entry, direction, bet, entry_price, pair, cid, sec_val, deal_id, deal_exp, dur),
                        daemon=True
                    ).start()
                    return
                else:
                    _telegram.notify_order_rejected(
                        pair=pair,
                        direction=direction,
                        amount=bet,
                        wallet=app_state.get('wallet', 'DEMO'),
                        duration_sec=dur,
                        error_msg=err_msg,
                        pattern=sig.get('pattern', ''),
                        currency=app_state.get('currency', 'IDR'),
                    )
                    with lock:
                        app_state['last_alert'] = {
                            'type': 'info',
                            'message': f"⚠️ Order {pair} ({app_state.get('wallet','DEMO')}) gagal: {err_msg[:120]}",
                            'ts': time.time()
                        }
                    threading.Thread(
                        target=lambda: append_signal_csv(sig, order_entry),
                        daemon=True
                    ).start()
            else:
                accepted_deals = []
                total_chunks = len(chunks)
                for idx, chunk_bet in enumerate(chunks, 1):
                    c_res = place_order(direction, chunk_bet, pair, duration_seconds=dur)
                    deal_id = c_res.get('deal_id')
                    deal_exp = c_res.get('expire_at')
                    if not deal_id and c_res.get('ok') and isinstance(c_res.get('data'), dict):
                        deal_data = c_res.get('data', {}).get('data', {})
                        if isinstance(deal_data, dict):
                            deal_id = deal_data.get('id') or deal_data.get('uuid')

                    err_msg = c_res.get('error', '')
                    if not c_res.get('ok'):
                        err_msg = _format_order_error(err_msg, pair, dur)
                        print(f"[ORDER SPLIT REJECTED] {pair} {dur}s [{idx}/{total_chunks}]: {err_msg}")

                    order_entry = {
                        'timestamp': time.strftime('%H:%M:%S'),
                        'direction': direction,
                        'amount':    chunk_bet,
                        'pair':      pair,
                        'pattern':   f"{sig.get('pattern')} [Split {idx}/{total_chunks}]",
                        'ok':        c_res.get('ok'),
                        'deal_id':   deal_id,
                        'status':    'RUNNING' if c_res.get('ok') else 'REJECTED',
                        'profit':    0,
                        'error':     err_msg,
                    }

                    with lock:
                        app_state['orders_history'].insert(0, order_entry)
                        if len(app_state['orders_history']) > 100:
                            app_state['orders_history'].pop()

                    if c_res.get('ok'):
                        accepted_deals.append((order_entry, chunk_bet, deal_id, deal_exp))
                        _telegram.notify_order_placed(
                            order_entry=order_entry,
                            wallet=app_state.get('wallet', 'DEMO'),
                            duration_sec=dur,
                            currency=app_state.get('currency', 'IDR'),
                            split_note=f"Split {idx}/{total_chunks}",
                        )
                    else:
                        _telegram.notify_order_rejected(
                            pair=pair,
                            direction=direction,
                            amount=chunk_bet,
                            wallet=app_state.get('wallet', 'DEMO'),
                            duration_sec=dur,
                            error_msg=err_msg,
                            pattern=order_entry.get('pattern', ''),
                            currency=app_state.get('currency', 'IDR'),
                        )
                        threading.Thread(
                            target=lambda oe=order_entry: append_signal_csv(sig, oe),
                            daemon=True
                        ).start()

                    if idx < total_chunks:
                        time.sleep(0.15)

                if accepted_deals:
                    watcher_started = True
                    with lock:
                        app_state['last_alert'] = {
                            'type': 'info',
                            'message': _tr(
                                f"✂️ Auto-Split {len(accepted_deals)}/{total_chunks} order ({pair}) masuk: Total Rp {sum(x[1] for x in accepted_deals):,.0f}",
                                f"✂️ Auto-Split {len(accepted_deals)}/{total_chunks} orders ({pair}) placed: Total {sum(x[1] for x in accepted_deals):,.0f}"
                            ),
                            'ts': time.time()
                        }
                    threading.Thread(
                        target=watch_and_resolve_split_deals,
                        args=(accepted_deals, direction, bet, entry_price, pair, cid, sec_val, dur),
                        daemon=True
                    ).start()
                    return
                else:
                    with lock:
                        app_state['last_alert'] = {
                            'type': 'info',
                            'message': f"⚠️ Auto-Split Order {pair} ({app_state.get('wallet','DEMO')}) gagal semua ({total_chunks}x)",
                            'ts': time.time()
                        }
        except Exception as ex:
            print(f"[!] _do_order exception ({pair}): {ex}")
        finally:
            if not watcher_started:
                with lock:
                    app_state['active_order_running'] = False

    threading.Thread(target=_do_order, daemon=True).start()
    return True


# ─── Tick Processing (Main Pair) ─────────────────────────────────────────────
_seed_attempted = {}


def _maybe_seed_candles(pair: str, period_seconds: int, manager, label: str):
    """Fetch historical closed candles in background when LIVE to skip warm-up."""
    if manager.is_seeded(pair):
        return
    key = (label, pair)
    now = time.time()
    if now - _seed_attempted.get(key, 0.0) < 120.0:
        return
    if app_state.get('feed_mode') != 'LIVE' or not app_state.get('authtoken'):
        return
    _seed_attempted[key] = now

    def _worker():
        try:
            api_dom = 'stockity.com' if app_state.get('broker') == 'Stockity' else 'binomo5.com'
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
            ric_q = urllib.parse.quote(pair, safe='')
            collected = []
            for offset_days in (1, 0):
                dt_str = time.strftime('%Y-%m-%dT00:00:00', time.gmtime(time.time() - offset_days * 86400))
                url = f"https://api.{api_dom}/candles/v1/{ric_q}/{dt_str}/{int(period_seconds)}?locale=en"
                req = urllib.request.Request(
                    url,
                    headers={
                        'authorization-token': app_state.get('authtoken', ''),
                        'device-id': app_state.get('device_id', ''),
                        'device-type': 'web',
                        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                        'Accept': 'application/json',
                    }
                )
                try:
                    with urllib.request.urlopen(req, context=ssl_ctx, timeout=6) as resp:
                        raw = json.loads(resp.read().decode('utf-8', errors='replace'))
                        rows = raw.get('data') or []
                        if isinstance(rows, list):
                            collected.extend(rows)
                except Exception:
                    pass
            if collected:
                cnt = manager.seed_candles(pair, collected)
                print(f"[+] {label} seeded {cnt} closed candles for {pair}")
        except Exception as e:
            print(f"[!] {label} seed error ({pair}): {e}")

    threading.Thread(target=_worker, daemon=True).start()


def _maybe_seed_b7prox15m(pair: str):
    """Fetch historical M15 candles in background when LIVE so B7PROX15M skips 5.5h warm-up."""
    _maybe_seed_candles(pair, 900, _b7prox15m, 'B7PROX15M')


def _maybe_seed_b7pro_scanner(pair: str):
    """Fetch historical M1 candles in background when LIVE so B7PROScanner skips 30m warm-up."""
    _maybe_seed_candles(pair, 60, _b7pro_scanner, 'B7PROScanner')


def _maybe_seed_b7pro_fractal(pair: str):
    """Fetch historical M1 candles in background when LIVE so B7PRO_FRACTAL skips 12m warm-up."""
    _maybe_seed_candles(pair, 60, _b7pro_fractal, 'B7PRO_FRACTAL')


def _maybe_seed_b7pro_dseconds(pair: str):
    """Fetch historical 5s bars in background when LIVE so B7PRO_DSECONDS skips 65s warm-up."""
    _maybe_seed_candles(pair, 5, _b7pro_dseconds, 'B7PRO_DSECONDS')


def _evaluate_strategy_tick(pair: str, candle_id: int, sec: float, price: float, strategy: str, bot_run: bool):
    """Update adaptive multi-TF candles and evaluate signal for active strategy."""
    # Selalu update candle engine untuk warm-up, kecuali MT4_EXTERNAL (tidak perlu internal engine)
    b7_sig, b7_diag = None, {}
    b15_sig, b15_diag = None, {}
    c5_sig, c5_diag = None, {}
    fr_sig, fr_diag = None, {}
    ds_sig, ds_diag = None, {}
    now_ts = time.time()
    if strategy != 'MT4_EXTERNAL':
        adap_sig, adap_diag = _adaptive_engine.tick(pair, price, epoch_ts=now_ts, candle_id=candle_id)
        if strategy == 'B7PRO_SCANNER':
            _maybe_seed_b7pro_scanner(pair)
            b7_sig, b7_diag = _b7pro_scanner.tick(pair, price, sec, candle_id, epoch_ts=now_ts)
        else:
            _b7pro_scanner.warmup_tick(pair, price, sec, candle_id)
        if strategy == 'B7PROX15M':
            _maybe_seed_b7prox15m(pair)
            b15_sig, b15_diag = _b7prox15m.tick(pair, price, candle_id, epoch_ts=now_ts)
        else:
            _b7prox15m.warmup_tick(pair, price, epoch_ts=now_ts)
        if strategy == 'B7PRO_C5':
            c5_sig, c5_diag = _b7pro_c5.tick(pair, price, sec, candle_id, epoch_ts=now_ts)
        else:
            _b7pro_c5.warmup_tick(pair, price, candle_id)
        if strategy == 'B7PRO_FRACTAL':
            _maybe_seed_b7pro_fractal(pair)
            fr_sig, fr_diag = _b7pro_fractal.tick(pair, price, candle_id, epoch_ts=now_ts)
        else:
            _b7pro_fractal.warmup_tick(pair, price, candle_id)
        if strategy == 'B7PRO_DSECONDS':
            _maybe_seed_b7pro_dseconds(pair)
            ds_sig, ds_diag = _b7pro_dseconds.tick(pair, price, epoch_ts=now_ts, candle_id=candle_id)
        else:
            _b7pro_dseconds.warmup_tick(pair, price, epoch_ts=now_ts, candle_id=candle_id)
    else:
        adap_sig, adap_diag = None, {}

    if not bot_run:
        return None, {}

    # MT4_EXTERNAL: semua sinyal masuk via POST /api/external_signal, bukan dari tick internal
    if strategy == 'MT4_EXTERNAL':
        return None, {'reason': 'MENUNGGU SINYAL MT4 EXTERNAL via /api/external_signal', 'side': 'NEUTRAL'}

    if strategy == 'B7PRO_SCANNER':
        reason_txt = b7_diag.get('reason', 'B7PROScanner OBSERVING')
        side_txt = b7_diag.get('side', 'NEUTRAL')
        if b7_sig is not None:
            sig_found = {
                'direction': b7_sig.direction,
                'pattern': b7_sig.pattern,
                'reason': b7_sig.reason,
                'duration_seconds': b7_sig.duration_seconds,
                'timeframe_label': b7_sig.timeframe_label,
                'confidence': b7_sig.confidence,
            }
            return sig_found, {'reason': reason_txt, 'side': side_txt}
        return None, {'reason': reason_txt, 'side': side_txt}

    if strategy == 'B7PROX15M':
        reason_txt = b15_diag.get('reason', 'B7PROX15M OBSERVING')
        side_txt = b15_diag.get('side', 'NEUTRAL')
        if b15_sig is not None:
            sig_found = {
                'direction': b15_sig.direction,
                'pattern': b15_sig.pattern,
                'reason': b15_sig.reason,
                'duration_seconds': b15_sig.duration_seconds,
                'timeframe_label': b15_sig.timeframe_label,
                'confidence': b15_sig.confidence,
            }
            return sig_found, {'reason': reason_txt, 'side': side_txt}
        return None, {'reason': reason_txt, 'side': side_txt}

    if strategy == 'B7PRO_C5':
        reason_txt = c5_diag.get('reason', 'B7PRO_C5 OBSERVING')
        side_txt = c5_diag.get('side', 'NEUTRAL')
        if c5_sig is not None:
            sig_found = {
                'direction': c5_sig.direction,
                'pattern': c5_sig.pattern,
                'reason': c5_sig.reason,
                'duration_seconds': c5_sig.duration_seconds,
                'timeframe_label': c5_sig.timeframe_label,
                'confidence': c5_sig.confidence,
            }
            return sig_found, {'reason': reason_txt, 'side': side_txt}
        return None, {'reason': reason_txt, 'side': side_txt}

    if strategy == 'B7PRO_FRACTAL':
        reason_txt = fr_diag.get('reason', 'B7PRO_FRACTAL OBSERVING')
        side_txt = fr_diag.get('side', 'NEUTRAL')
        if fr_sig is not None:
            sig_found = {
                'direction': fr_sig.direction,
                'pattern': fr_sig.pattern,
                'reason': fr_sig.reason,
                'duration_seconds': fr_sig.duration_seconds,
                'timeframe_label': fr_sig.timeframe_label,
                'confidence': fr_sig.confidence,
            }
            return sig_found, {'reason': reason_txt, 'side': side_txt}
        return None, {'reason': reason_txt, 'side': side_txt}

    if strategy == 'B7PRO_DSECONDS':
        reason_txt = ds_diag.get('reason', 'B7PRO_DSECONDS OBSERVING')
        side_txt = ds_diag.get('side', 'NEUTRAL')
        if ds_sig is not None:
            sig_found = {
                'direction': ds_sig.direction,
                'pattern': ds_sig.pattern,
                'reason': ds_sig.reason,
                'duration_seconds': ds_sig.duration_seconds,
                'timeframe_label': ds_sig.timeframe_label,
                'confidence': ds_sig.confidence,
                'deal_key': ds_sig.bucket_start,
            }
            return sig_found, {'reason': reason_txt, 'side': side_txt}
        return None, {'reason': reason_txt, 'side': side_txt}

    if strategy == 'ADAPTIVE_PRO':
        best = adap_diag.get('best')
        if best:
            reason_txt = f"TF:{best['timeframe_label']} {best['direction']} ({best['confidence']}%) | {best['reason']}"
        else:
            m1_cnt = adap_diag.get('candles_m1', 0)
            reason_txt = f"WARMING UP M1/M2/M3/M5 ({m1_cnt}/22)"
        sig_found = None
        if adap_sig is not None:
            sig_found = {
                'direction': adap_sig.direction,
                'pattern': adap_sig.pattern,
                'reason': adap_sig.reason,
                'duration_seconds': adap_sig.duration_seconds,
                'timeframe_label': adap_sig.timeframe_label,
                'confidence': adap_sig.confidence,
            }
            return sig_found, {'reason': reason_txt, 'side': best['direction'] if best else 'NEUTRAL'}

        # Fallback ke P1/P2/P3 selama ADAPTIVE_PRO masih warm-up (< 22 candle)
        if adap_diag.get('status') == 'WARMING_UP':
            try:
                res = json.loads(android_bridge.tick_pair(pair, candle_id, sec, price))
            except Exception:
                res = {}
            try:
                pc = json.loads(android_bridge.pc_tick(pair, candle_id, sec, price))
            except Exception:
                pc = {}
            fb_sig = pc.get('signal') or res.get('signal')
            if fb_sig:
                fb_sig = dict(fb_sig)
                fb_sig.setdefault('duration_seconds', 60)
                fb_sig.setdefault('timeframe_label', 'M1')
                fb_sig['reason'] = f"WARMUP_FALLBACK | {fb_sig.get('reason', '')}"
                return fb_sig, {'reason': f"{reason_txt} | {pc.get('reason', '')}", 'side': pc.get('side', 'NEUTRAL')}
            return None, {'reason': f"{reason_txt} | {pc.get('reason', '')}", 'side': pc.get('side', 'NEUTRAL')}

        return None, {'reason': reason_txt, 'side': best['direction'] if best else 'NEUTRAL'}

    try:
        res_raw = android_bridge.tick_pair(pair, candle_id, sec, price)
        res = json.loads(res_raw)
    except Exception:
        res = {}

    try:
        pc_raw = android_bridge.pc_tick(pair, candle_id, sec, price)
        pc = json.loads(pc_raw)
    except Exception:
        pc = {}

    sig_found = None
    if 'signal' in pc and pc['signal']:
        sig_found = pc['signal']
    elif 'signal' in res and res['signal']:
        sig_found = res['signal']
    return sig_found, pc


def feed_tick(price, sec=None, candle_id=None):
    with lock:
        if sec is None:
            sec = round(time.time() % 60, 1)
        if candle_id is None:
            candle_id = int(time.time() // 60 * 60)

        # Reset kalau menit baru
        if candle_id != app_state['candle_id'] or sec < app_state['second']:
            app_state['candle_id']  = candle_id
            app_state['open_price'] = price
            app_state['high_price'] = price
            app_state['low_price']  = price
            app_state['ticks_history'].clear()

        app_state['second']     = sec
        app_state['price']      = price
        app_state['high_price'] = max(app_state['high_price'], price)
        app_state['low_price']  = min(app_state['low_price'],  price)
        app_state['tick_count'] += 1

        bot_run = app_state.get('bot_running', False)
        multi_active = bool(app_state.get('multi_pair_mode', False))
        effective_bot_run = bool(bot_run and not multi_active)
        pair_val = app_state.get('pair', 'Z-CRY/IDX')
        curr_candle_id = app_state.get('candle_id', candle_id)
        feed_m = app_state.get('feed_mode', 'SIMULATOR')
        strat = app_state.get('strategy', 'ADAPTIVE_PRO')

    # Proses engine di luar lock agar tidak menyebabkan deadlock
    # Saat multi_pair_mode aktif, feed utama hanya warm-up dan tidak memicu sinyal/order
    sig_found, pc = _evaluate_strategy_tick(pair_val, curr_candle_id, sec, price, strat, effective_bot_run)
    if effective_bot_run:
        sig_entry = None
        with lock:
            app_state['step']      = pc.get('step',      app_state['step'])
            app_state['crossings'] = pc.get('crossings', app_state['crossings'])
            app_state['side']      = pc.get('side',      app_state['side'])
            app_state['one_way']   = pc.get('one_way',   app_state['one_way'])
            app_state['reason']    = pc.get('reason',    app_state['reason'])

            if sig_found:
                sig_entry = {
                    'timestamp': time.strftime('%H:%M:%S'),
                    'candle_id': curr_candle_id,
                    'second':    sec,
                    'price':     price,
                    'direction': sig_found.get('direction', 'BUY'),
                    'pattern':   sig_found.get('pattern',   'P1'),
                    'reason':    sig_found.get('reason',    ''),
                    'timeframe': sig_found.get('timeframe_label', 'M1'),
                    'duration_seconds': sig_found.get('duration_seconds', 60),
                    'mode':      feed_m,
                    'pair':      pair_val,
                }
                app_state['last_signal'] = sig_entry
                app_state['signals_history'].insert(0, sig_entry)
                if len(app_state['signals_history']) > 200:
                    app_state['signals_history'].pop()

        if sig_found and sig_entry:
            _telegram.notify_signal(sig_entry)
            # Eksekusi auto-order DI LUAR LOCK hanya bila bot_running dan auto_order_enabled aktif
            if app_state.get('bot_running', False) and app_state.get('auto_order_enabled', False):
                ordered = execute_auto_order(pair_val, curr_candle_id, sec, price, sig_found, feed_m)
            else:
                ordered = False
            if not ordered:
                threading.Thread(
                    target=lambda s=sig_entry: append_signal_csv(s),
                    daemon=True
                ).start()

    with lock:
        app_state['ticks_history'].append({
            'sec': sec, 'price': price, 'side': app_state['side']
        })
        if len(app_state['ticks_history']) > 120:
            app_state['ticks_history'].pop(0)


# ─── Live Feed Callbacks ─────────────────────────────────────────────────────
def _on_live_tick(tick: dict):
    feed_tick(
        price     = tick['price'],
        sec       = tick['second'],
        candle_id = tick['candle_id'],
    )

def _on_feed_status(status: str):
    notify_err = None
    with lock:
        prev = app_state.get('feed_status', '')
        app_state['feed_status'] = status
        if status.startswith('ERROR') or status.startswith('CONNECTION'):
            app_state['feed_error'] = status
            if status != prev:
                notify_err = status
        elif status == 'CONNECTED':
            app_state['feed_error'] = ''
    if notify_err:
        _telegram.notify_system('⚠️ Masalah Koneksi Feed', notify_err)


# ─── Simulator (fallback kalau mode SIMULATOR) ───────────────────────────────
def market_simulator():
    p     = 1000.0
    sec   = 0.0
    trend = 0.15
    while app_state['feed_mode'] == 'SIMULATOR':
        sec += 0.5
        if sec >= 60.0:
            sec = 0.0
            p   = round(p, 2)
            trend = random.choice([0.18, -0.18, 0.08, -0.08])
        noise = (random.random() - 0.5) * 0.4
        if 20 <= sec <= 28:
            p += (trend * 1.6 if random.random() < 0.45 else -trend * 0.7) + noise
        else:
            p += trend * 0.3 + noise
        p = round(max(10.0, p), 2)
        feed_tick(p, round(sec, 1))
        time.sleep(max(0.05, 0.5 / app_state['speed']))


def start_simulator():
    global _sim_thread
    if _sim_thread and _sim_thread.is_alive():
        return
    _sim_thread = threading.Thread(target=market_simulator, daemon=True, name='Simulator')
    _sim_thread.start()


# ─── Feed Manager ─────────────────────────────────────────────────────────────
def start_live_feed(broker, authtoken, device_id, pair):
    global _live_feed
    if _live_feed:
        _live_feed.stop()
        _live_feed = None

    app_state['feed_mode']   = 'LIVE'
    app_state['feed_status'] = 'CONNECTING...'
    app_state['tick_count']  = 0

    _live_feed = LiveFeed(
        broker    = broker,
        authtoken = authtoken,
        device_id = device_id,
        pair      = pair,
        on_tick   = _on_live_tick,
        on_status = _on_feed_status,
        reconnect = True,
    )
    _live_feed.start()

    # Warm up Phoenix order client untuk eksekusi auto-order instan
    try:
        get_order_client(broker=broker, authtoken=authtoken, device_id=device_id, pair=pair)
    except Exception:
        pass


def stop_live_feed():
    global _live_feed
    if _live_feed:
        _live_feed.stop()
        _live_feed = None
    app_state['feed_mode']   = 'SIMULATOR'
    app_state['feed_status'] = 'IDLE'
    start_simulator()


def refresh_balance():
    token  = app_state.get('authtoken')
    dev_id = app_state.get('device_id')
    broker = app_state.get('broker', 'Binomo')
    if token and dev_id:
        try:
            res = fetch_balances(broker, token, dev_id)
            if res.get('ok'):
                with lock:
                    app_state['balance_demo'] = res['demo']
                    app_state['balance_real'] = res['real']
                    app_state['currency']     = res.get('currency', 'IDR')
                return True
        except Exception:
            pass
    return False


def balance_poller():
    while True:
        refresh_balance()
        time.sleep(12)


# ─── Watchdog: auto-reset active_order_running jika macet melebihi durasi ────
_order_flag_set_at = 0.0  # timestamp saat flag diset True
_order_flag_timeout = 120.0  # batas dinamis sesuai durasi order aktif

def _order_watchdog():
    """Thread watchdog: kalau active_order_running macet melebihi timeout order, paksa reset."""
    global _order_flag_set_at, _order_flag_timeout
    while True:
        time.sleep(10)
        try:
            with lock:
                running = app_state.get('active_order_running', False)
                if running:
                    if _order_flag_set_at == 0.0:
                        _order_flag_set_at = time.time()
                    elif time.time() - _order_flag_set_at > _order_flag_timeout:
                        print(f"[!] WATCHDOG: active_order_running macet > {int(_order_flag_timeout)}s -> paksa reset!")
                        app_state['active_order_running'] = False
                        _order_flag_set_at = 0.0
                else:
                    _order_flag_set_at = 0.0
        except Exception:
            pass


def auto_ensure_credentials() -> bool:
    """Memeriksa apakah ada kredensial akun tersimpan; verifikasi saldo jika ada."""
    cfg = load_session_config()
    token = cfg.get('authtoken') or app_state.get('authtoken')
    dev_id = cfg.get('device_id') or app_state.get('device_id')
    broker = cfg.get('broker') or app_state.get('broker', 'Binomo')
    email = cfg.get('email') or app_state.get('email', '')
    password = cfg.get('password') or ''

    # 1. Tes keaktifan token jika user sudah pernah login sebelumnya
    if token and dev_id:
        try:
            res = fetch_balances(broker, token, dev_id)
            if res.get('ok'):
                print(f"[+] Kredensial aktif terverifikasi!")
                if email: print(f"    Akun       : {email}")
                print(f"    Saldo Demo : Rp {res['demo']:,.0f}")
                print(f"    Saldo Real : Rp {res['real']:,.0f}")
                with lock:
                    app_state['authtoken'] = token
                    app_state['device_id'] = dev_id
                    app_state['broker'] = broker
                    if email: app_state['email'] = email
                    if cfg.get('user_id'): app_state['user_id'] = cfg.get('user_id')
                    app_state['balance_demo'] = res['demo']
                    app_state['balance_real'] = res['real']
                    app_state['currency'] = res.get('currency', 'IDR')
                    app_state['logged_in'] = True
                    app_state['feed_status'] = 'CONNECTED'
                try:
                    GATE.set_session({
                        'broker': broker.lower(),
                        'user_id': app_state.get('user_id', '0'),
                        'token': token,
                        'device_id': dev_id,
                    })
                except Exception:
                    pass
                threading.Thread(target=fetch_broker_assets_list, daemon=True).start()
                return True
        except Exception:
            pass

    # 2. Jika ada email & password tersimpan, coba login otomatis
    if email and password:
        print(f"[*] Melakukan login otomatis ke {broker} ({email})...")
        login_res = broker_login(broker, email, password)
        if login_res.get('ok'):
            token = login_res['authtoken']
            dev_id = login_res['device_id']
            u_id = login_res.get('user_id', '')
            with lock:
                app_state['authtoken'] = token
                app_state['device_id'] = dev_id
                app_state['user_id'] = u_id
                app_state['email'] = email
                app_state['broker'] = broker
                app_state['logged_in'] = True

            save_session_config({
                'broker': broker,
                'email': email,
                'password': password,
                'authtoken': token,
                'device_id': dev_id,
                'user_id': u_id,
                'pair': app_state.get('pair', 'Z-CRY/IDX')
            })

            try:
                GATE.set_session({
                    'broker': broker.lower(),
                    'user_id': u_id or '0',
                    'token': token,
                    'device_id': dev_id,
                })
            except Exception:
                pass

            bal = fetch_balances(broker, token, dev_id)
            if bal.get('ok'):
                with lock:
                    app_state['balance_demo'] = bal['demo']
                    app_state['balance_real'] = bal['real']
                    app_state['currency'] = bal.get('currency', 'IDR')

            print(f"[+] Login BERHASIL!")
            threading.Thread(target=fetch_broker_assets_list, daemon=True).start()
            return True

    # 3. Akun baru (belum ada data login) -> masuk Mode Simulator dengan aman
    print("[*] Belum ada kredensial akun tersimpan.")
    print("[*] Mode Simulator diaktifkan secara otomatis.")
    print("    -> Silakan login akun Binomo / Stockity di tab KONEKSI pada dashboard.")
    return False


# ─── Multi-pair Engine ────────────────────────────────────────────────────────
class MultiPairEngine:
    def tick(self, pair: str, price: float, sec: float, candle_id: int):
        with lock:
            if pair not in app_state['pairs_data']:
                app_state['pairs_data'][pair] = {
                    'price': price, 'last_signal': None,
                    'status': 'LIVE', 'tick_count': 0
                }
            app_state['pairs_data'][pair]['price'] = price
            app_state['pairs_data'][pair]['status'] = 'LIVE'
            app_state['pairs_data'][pair]['tick_count'] = \
                app_state['pairs_data'][pair].get('tick_count', 0) + 1

            if pair == app_state.get('pair') and app_state.get('feed_mode') != 'LIVE':
                app_state['tick_count'] += 1
                app_state['price'] = price
                app_state['second'] = sec

        # Jika bot sedang START, analisis pola strategi untuk pair ini secara real-time
        bot_run = bool(app_state.get('bot_running'))
        strat = app_state.get('strategy', 'ADAPTIVE_PRO')
        sig_found, diag_info = _evaluate_strategy_tick(pair, candle_id, sec, price, strat, bot_run)
        diag_reason = (diag_info or {}).get('reason', '')
        if not bot_run and not diag_reason:
            diag_reason = 'Tekan START'
        with lock:
            if pair in app_state['pairs_data']:
                app_state['pairs_data'][pair]['reason'] = diag_reason
        if bot_run and sig_found:
            sig_entry = {
                'timestamp': time.strftime('%H:%M:%S'),
                'candle_id': candle_id,
                'second':    sec,
                'price':     price,
                'direction': sig_found.get('direction', 'BUY'),
                'pattern':   sig_found.get('pattern',   'P1'),
                'reason':    sig_found.get('reason',    ''),
                'timeframe': sig_found.get('timeframe_label', 'M1'),
                'duration_seconds': sig_found.get('duration_seconds', 60),
                'mode':      'MULTI_PAIR',
                'pair':      pair
            }
            with lock:
                if pair in app_state['pairs_data']:
                    app_state['pairs_data'][pair]['last_signal'] = sig_found
                app_state['signals_history'].insert(0, sig_entry)
                if len(app_state['signals_history']) > 200:
                    app_state['signals_history'].pop()

            # Eksekusi Auto-Order otomatis hanya bila bot_running dan auto_order_enabled aktif
            _telegram.notify_signal(sig_entry)
            if bot_run and app_state.get('auto_order_enabled', False):
                ordered = execute_auto_order(pair, candle_id, sec, price, sig_found, 'MULTI_PAIR')
            else:
                ordered = False
            if not ordered:
                threading.Thread(
                    target=lambda s=sig_entry: append_signal_csv(s),
                    daemon=True
                ).start()

_multi_engine = MultiPairEngine()
_multi_feed_client = None  # Single unified LiveFeed instance for all multi pairs


def start_multi_feeds(pairs: list):
    global _multi_feed_client, _multi_feeds
    if _multi_feed_client:
        try:
            _multi_feed_client.stop()
        except Exception:
            pass
        _multi_feed_client = None

    for f in list(_multi_feeds.values()):
        try: f.stop()
        except Exception: pass
    _multi_feeds.clear()

    clean_pairs = [str(p).strip() for p in pairs if str(p).strip()]
    if not clean_pairs:
        with lock:
            app_state['multi_pair_mode'] = False
            app_state['pairs_watching']  = []
            app_state['pairs_data']      = {}
        return

    with lock:
        app_state['multi_pair_mode'] = True
        app_state['pairs_watching']  = clean_pairs
        for p in clean_pairs:
            if p not in app_state['pairs_data']:
                app_state['pairs_data'][p] = {
                    'price': 0.0, 'last_signal': None,
                    'status': 'CONNECTING...', 'tick_count': 0
                }
            else:
                app_state['pairs_data'][p]['status'] = 'CONNECTING...'

    clean_pairs_map = {p.upper(): p for p in clean_pairs}

    def _on_multi_tick(tick: dict):
        p = str(tick.get('pair') or '').strip()
        canonical = clean_pairs_map.get(p.upper())
        if canonical:
            _multi_engine.tick(canonical, tick['price'], tick['second'], tick['candle_id'])

    def _on_multi_status(status: str):
        with lock:
            for p in clean_pairs:
                if p in app_state['pairs_data']:
                    app_state['pairs_data'][p]['status'] = status

    # Buka 1 koneksi WebSocket tunggal yang melanggan semua pair secara efisien
    feed = LiveFeed(
        broker    = app_state.get('broker', 'Binomo'),
        authtoken = app_state.get('authtoken', ''),
        device_id = app_state.get('device_id', ''),
        pair      = clean_pairs,
        on_tick   = _on_multi_tick,
        on_status = _on_multi_status,
        reconnect = True,
    )
    feed.start()
    _multi_feed_client = feed
    _multi_feeds['__unified__'] = feed


# ══════════════════════════════════════════════════════════════════════════════
#  HTML Dashboard (v3)
# ══════════════════════════════════════════════════════════════════════════════
DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="id">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
  <title>B7PROXTRADING | TRADER B7PRO BOT</title>
  <style>
    :root {
      --bg: #050507; --panel: #0E0F14; --panel2: #14151B; --edge: #29232D;
      --red: #E11C40; --red2: #7E1530; --red-active: #9D1734;
      --white: #F3F0F4; --dim: #87818E; --green: #38D4A1; --gold: #BFA27A;
    }
    * { box-sizing: border-box; margin: 0; padding: 0;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        -webkit-tap-highlight-color: transparent; }
    body { background: var(--bg); color: var(--white); display: flex; justify-content: center; min-height: 100vh; }
    .app-container { width: 100%; max-width: 480px; background: var(--bg); display: flex;
                     flex-direction: column; min-height: 100vh;
                     border-left: 1px solid #1a1a24; border-right: 1px solid #1a1a24; }

    /* TOP BAR */
    .top-bar { display: flex; justify-content: space-between; align-items: center;
               padding: 14px 16px; border-bottom: 1px solid var(--edge); background: var(--panel); }
    .broker-pill { display: flex; align-items: center; gap: 8px; background: var(--panel2);
                   border: 1px solid var(--edge); padding: 5px 12px; border-radius: 9px; cursor: pointer; }
    .broker-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--gold); }
    .broker-name { font-size: 13px; font-weight: 800; letter-spacing: 0.5px; }
    .wallet-pill { display: flex; align-items: center; gap: 6px; background: #191c25;
                   border: 1px solid #2e3547; padding: 5px 12px; border-radius: 9px; cursor: pointer; }
    .wallet-pill.real { background: #280e15; border-color: var(--red); color: var(--red); }
    .wallet-label { font-size: 11px; font-weight: 800; letter-spacing: 1px; }

    /* FEED STATUS BAR */
    .feed-bar { display: flex; align-items: center; justify-content: space-between;
                padding: 7px 16px; font-size: 10px; font-weight: 700; letter-spacing: 0.5px;
                border-bottom: 1px solid var(--edge); background: #090a0f; }
    .feed-dot { width: 7px; height: 7px; border-radius: 50%; margin-right: 6px; }
    .feed-dot.live    { background: var(--green); box-shadow: 0 0 6px var(--green); animation: pulse 1.5s infinite; }
    .feed-dot.sim     { background: var(--gold); }
    .feed-dot.conn    { background: #5577ff; animation: pulse 1s infinite; }
    .feed-dot.err     { background: var(--red); }
    @keyframes pulse { 0%,100%{opacity:1} 50%{opacity:0.4} }
    .feed-label { display: flex; align-items: center; color: var(--dim); }
    .feed-label span.hl { color: var(--white); margin-left: 4px; }
    .feed-btn { font-size: 10px; font-weight: 800; padding: 3px 10px; border-radius: 6px;
                border: 1px solid var(--edge); background: var(--panel2); color: var(--dim); cursor: pointer; }
    .feed-btn:hover { color: var(--white); }

    /* BALANCE CARD */
    .balance-card { margin: 12px 16px; padding: 14px 16px; background: var(--panel);
                    border: 1px solid var(--edge); border-radius: 13px;
                    display: flex; justify-content: space-between; align-items: center; }
    .balance-title { font-size: 10px; font-weight: 700; color: var(--dim); letter-spacing: 1px; text-transform: uppercase; }
    .balance-amount { font-size: 22px; font-weight: 900; color: #fff; margin-top: 4px; font-family: monospace; }
    .vip-badge { font-size: 9px; font-weight: 800; background: #261f14; color: var(--gold);
                 border: 1px solid #4a3b22; padding: 3px 8px; border-radius: 6px; letter-spacing: 1px; }
    .tick-badge { font-size: 9px; font-weight: 700; color: var(--dim); margin-top: 4px; }

    /* SELECTORS */
    .selector-row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin: 0 16px 12px 16px; }
    .select-box { background: var(--panel2); border: 1px solid var(--edge); border-radius: 11px;
                  padding: 10px 12px; display: flex; flex-direction: column; cursor: pointer; }
    .select-label { font-size: 9px; font-weight: 700; color: var(--dim); text-transform: uppercase; margin-bottom: 4px; }
    .select-val { font-size: 13px; font-weight: 800; color: var(--white); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

    /* CHART */
    .chart-section { margin: 0 16px 14px 16px; background: var(--panel); border: 1px solid var(--edge);
                     border-radius: 13px; padding: 12px; position: relative; }
    .chart-header { display: flex; justify-content: space-between; font-size: 11px; color: var(--dim);
                    font-weight: 700; margin-bottom: 8px; }
    canvas { width: 100%; height: 190px; display: block; border-radius: 8px; background: #08090d; }
    .second-bar-wrap { width: 100%; height: 4px; background: #1c1d26; border-radius: 2px; margin-top: 10px; overflow: hidden; }
    .second-bar-fill { height: 100%; width: 0%; background: var(--green); transition: width 0.2s linear; }

    /* SIGNAL CARD */
    .signal-card { margin: 0 16px 14px 16px; padding: 14px; background: var(--panel);
                   border: 1.5px solid var(--edge); border-radius: 13px; text-align: center; transition: 0.3s; }
    .signal-card.buy  { border-color: var(--green); background: #072116; }
    .signal-card.sell { border-color: var(--red);   background: #240b15; }
    .sig-status-txt { font-size: 11px; font-weight: 800; color: var(--dim); letter-spacing: 1px; text-transform: uppercase; }
    .sig-action-txt { font-size: 32px; font-weight: 900; letter-spacing: 1.5px; margin: 4px 0; }
    .sig-action-txt.buy  { color: var(--green); }
    .sig-action-txt.sell { color: var(--red); }
    .sig-reason-txt { font-size: 11px; color: var(--dim); }

    /* METRICS */
    .metrics-strip { display: flex; justify-content: space-between; margin: 0 16px 14px 16px;
                     padding: 10px 14px; background: var(--panel2); border: 1px solid var(--edge);
                     border-radius: 11px; font-size: 11px; }
    .metric-col { display: flex; flex-direction: column; gap: 2px; }
    .metric-lbl { font-size: 9px; color: var(--dim); font-weight: 700; }
    .metric-v { font-weight: 800; }

    /* ACTION BUTTONS */
    .btn-row { display: flex; gap: 10px; margin: 0 16px 20px 16px; }
    .btn-main { flex: 1; height: 50px; border-radius: 12px; font-size: 14px; font-weight: 900;
                letter-spacing: 1px; border: 1px solid var(--edge); cursor: pointer;
                display: flex; align-items: center; justify-content: center; transition: 0.15s; }
    .btn-start { background: var(--red); color: #fff; border-color: var(--red);
                 box-shadow: 0 4px 14px rgba(225,28,64,0.35); }
    .btn-start:active { background: var(--red-active); }
    .btn-stop  { background: var(--panel2); color: var(--dim); border-color: var(--edge); }
    .btn-stop.active  { background: #262633; color: var(--white); }

    /* TOP QUICK NAV */
    .top-nav { display: flex; gap: 6px; padding: 8px 12px; background: var(--panel);
               border-bottom: 1px solid var(--edge); }
    .top-nav-btn { flex: 1; display: flex; align-items: center; justify-content: center; gap: 5px;
                   padding: 7px 6px; border-radius: 8px; cursor: pointer; font-size: 10px; font-weight: 800;
                   letter-spacing: 0.4px; color: var(--dim); background: rgba(255,255,255,0.03);
                   border: 1px solid var(--edge); transition: 0.15s; white-space: nowrap; }
    .top-nav-btn:hover { background: rgba(255,255,255,0.08); color: var(--white); }
    .top-nav-btn.active { color: #fff; background: rgba(225,28,64,0.22); border-color: var(--red); }

    /* BOTTOM NAV */
    .bottom-nav { margin-top: auto; display: flex; background: var(--panel);
                  border-top: 1px solid var(--edge); padding: 8px 10px 14px 10px; }
    .nav-item { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 4px;
                padding: 6px; border-radius: 8px; cursor: pointer; color: var(--dim); text-decoration: none; }
    .nav-item.active { color: var(--white); }
    .nav-icon { font-size: 18px; }
    .nav-txt  { font-size: 10px; font-weight: 700; letter-spacing: 0.5px; }

    /* VIEW CONTAINERS */
    .view-content { display: none; flex-direction: column; flex: 1; overflow-y: auto; padding-bottom: 10px; }
    .view-content.active { display: flex; }

    /* HISTORY VIEW */
    .hist-item { margin: 0 16px 8px 16px; padding: 12px 14px; background: var(--panel);
                 border: 1px solid var(--edge); border-radius: 11px; display: flex;
                 justify-content: space-between; align-items: center; }
    .hist-dir { font-size: 13px; font-weight: 900; }
    .hist-dir.buy  { color: var(--green); }
    .hist-dir.sell { color: var(--red); }
    .hist-info { font-size: 10px; color: var(--dim); margin-top: 2px; }
    .hist-time { font-size: 11px; color: var(--dim); font-weight: 700; }

    /* CONNECT VIEW (settings) */
    .connect-panel { margin: 12px 16px; padding: 16px; background: var(--panel);
                     border: 1px solid var(--edge); border-radius: 13px; }
    .connect-title { font-size: 12px; font-weight: 900; color: var(--gold); letter-spacing: 1px;
                     text-transform: uppercase; margin-bottom: 14px; }
    .input-group { margin-bottom: 12px; }
    .input-label { font-size: 10px; font-weight: 700; color: var(--dim); text-transform: uppercase;
                   letter-spacing: 0.5px; margin-bottom: 5px; display: block; }
    .input-field { width: 100%; background: #0a0b10; border: 1px solid var(--edge); color: var(--white);
                   padding: 10px 12px; border-radius: 9px; font-size: 12px; font-family: monospace;
                   outline: none; }
    .input-field:focus { border-color: var(--red); }
    select.input-field option { background: #0a0b10; }
    .connect-hint { font-size: 10px; color: var(--dim); line-height: 1.6; margin-top: 10px; }
    .connect-hint code { color: var(--gold); background: #1a1510; padding: 1px 5px; border-radius: 4px; }
    .btn-connect { width: 100%; height: 46px; background: var(--red); color: #fff; border: none;
                   border-radius: 11px; font-size: 13px; font-weight: 900; letter-spacing: 1px; cursor: pointer; }
    .btn-disconnect { width: 100%; height: 46px; background: var(--panel2); color: var(--dim);
                      border: 1px solid var(--edge); border-radius: 11px; font-size: 12px;
                      font-weight: 800; cursor: pointer; margin-top: 8px; }
    .status-box { margin-top: 12px; padding: 10px 12px; background: #0a0b10; border: 1px solid var(--edge);
                  border-radius: 9px; font-size: 10px; font-family: monospace; color: var(--dim); line-height: 1.6; }

    /* MODAL */
    .modal-overlay { display: none; position: fixed; top: 0; left: 0; right: 0; bottom: 0;
                     background: rgba(0,0,0,0.85); z-index: 999; align-items: center;
                     justify-content: center; padding: 20px; }
    .modal-card { width: 100%; max-width: 380px; background: var(--panel); border: 1px solid var(--edge);
                  border-radius: 16px; padding: 20px; text-align: center; }
    .modal-title { font-size: 15px; font-weight: 900; color: var(--red); letter-spacing: 1px; margin-bottom: 8px; }
    .modal-body  { font-size: 12px; color: var(--dim); line-height: 1.5; margin-bottom: 18px; }
    .modal-btns  { display: flex; gap: 10px; }
    .m-btn       { flex: 1; padding: 12px; border-radius: 10px; font-size: 12px; font-weight: 800; border: none; cursor: pointer; }
    .m-cancel  { background: var(--panel2); color: var(--white); border: 1px solid var(--edge); }
    .m-confirm { background: var(--red); color: #fff; }

    /* PAIR MODAL */
    .pair-pick-item { display: flex; justify-content: space-between; align-items: center;
                      padding: 10px 12px; background: var(--panel2); border: 1px solid var(--edge);
                      border-radius: 9px; margin-bottom: 6px; cursor: pointer; transition: 0.15s; }
    .pair-pick-item:hover { border-color: var(--gold); background: #1a1e2d; }
    .pair-badge-turbo { font-size: 9px; font-weight: 800; background: #072116; color: var(--green);
                        border: 1px solid var(--green); padding: 2px 6px; border-radius: 5px; }

    .section-title { font-size: 10px; font-weight: 800; color: var(--dim); text-transform: uppercase;
                     letter-spacing: 1px; margin: 14px 16px 8px 16px; }

    /* TOAST */
    #toast-container { position: fixed; top: 20px; right: 20px; z-index: 9999;
                       display: flex; flex-direction: column; gap: 8px; max-width: 280px; }
    .toast { padding: 10px 14px; border-radius: 10px; font-size: 12px; font-weight: 800;
             opacity: 0; transition: opacity 0.3s; letter-spacing: 0.5px; }
    .toast-info  { background: #1e2535; border: 1px solid #3a4060; color: #fff; }
    .toast-buy   { background: #072116; border: 1px solid #38D4A1; color: #38D4A1; }
    .toast-sell  { background: #240b15; border: 1px solid #E11C40; color: #E11C40; }
    .toast-win   { background: #0a2515; border: 1px solid #38D4A1; color: #38D4A1; }
    .toast-loss  { background: #200810; border: 1px solid #E11C40; color: #E11C40; }
    .toast-tp    { background: #0a2515; border: 1px solid #BFA27A; color: #BFA27A; }
    .toast-sl    { background: #200810; border: 1px solid #E11C40; color: #ff4444; }

    /* MONEY MANAGEMENT */
    .mm-status-card { margin: 0 16px 12px 16px; padding: 12px 14px; background: #0c1018;
                      border: 1px solid #1c2738; border-radius: 12px; }
    .mm-badge { font-size: 9px; font-weight: 800; padding: 3px 8px; border-radius: 6px;
                letter-spacing: 0.5px; background: #132438; color: #55aaff; border: 1px solid #204166; }
    .mm-badge.mart { background: #281117; color: #ff5577; border-color: #5c1e2b; }

    /* SPLASH HEADER */
    .splash-header {
      background: linear-gradient(135deg, #0a0b10 0%, #110508 50%, #0a0b10 100%);
      border-bottom: 2px solid #2a0d15;
      position: relative; overflow: hidden;
    }
    .splash-header::before {
      content: '';
      position: absolute; top:0; left:0; right:0; bottom:0;
      background: radial-gradient(ellipse at 50% 100%, rgba(225,28,64,0.12) 0%, transparent 70%);
      pointer-events: none;
    }
    .splash-inner {
      display: flex; align-items: center; justify-content: space-between;
      padding: 10px 16px; position: relative; z-index: 1;
    }
    .splash-logo-wrap { display: flex; align-items: center; gap: 10px; }
    .splash-logo {
      width: 70px; height: 70px; object-fit: contain;
      filter: drop-shadow(0 0 10px rgba(225,28,64,0.5));
      animation: logoPulse 3s ease-in-out infinite;
    }
    @keyframes logoPulse {
      0%,100% { filter: drop-shadow(0 0 8px rgba(225,28,64,0.4)); }
      50%      { filter: drop-shadow(0 0 18px rgba(225,28,64,0.9)); }
    }
    .splash-brand { display: flex; flex-direction: column; }
    .splash-brand-title {
      font-size: 15px; font-weight: 900; color: #fff;
      letter-spacing: 1.5px; text-shadow: 0 0 12px rgba(225,28,64,0.6);
    }
    .splash-brand-sub {
      font-size: 9px; font-weight: 700; color: var(--gold);
      letter-spacing: 2px; text-transform: uppercase; margin-top: 2px;
    }
    .splash-right { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; }
    .splash-broker-pill {
      display: flex; align-items: center; gap: 7px;
      background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
      padding: 5px 12px; border-radius: 20px; cursor: pointer;
      backdrop-filter: blur(4px); transition: 0.2s;
    }
    .splash-broker-pill:hover { background: rgba(255,255,255,0.1); }
    .splash-broker-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--gold); box-shadow: 0 0 6px var(--gold); }
    .splash-broker-name { font-size: 12px; font-weight: 900; letter-spacing: 0.5px; color: var(--white); }
    .splash-wallet-pill {
      display: flex; align-items: center; gap: 6px;
      background: rgba(56,212,161,0.1); border: 1px solid rgba(56,212,161,0.3);
      padding: 4px 12px; border-radius: 20px; cursor: pointer; transition: 0.2s;
    }
    .splash-wallet-pill.real { background: rgba(225,28,64,0.15); border-color: var(--red); }
    .splash-wallet-label { font-size: 11px; font-weight: 900; letter-spacing: 1.5px; color: var(--green); }
    .splash-wallet-pill.real .splash-wallet-label { color: var(--red); }
    .splash-ticker {
      display: flex; align-items: center; justify-content: space-between;
      padding: 6px 16px; background: rgba(0,0,0,0.5);
      border-top: 1px solid rgba(255,255,255,0.05);
    }
    .splash-ticker-left { display: flex; align-items: center; gap: 8px; font-size: 10px; font-weight: 700; color: var(--dim); }
    .splash-ticker-badge {
      font-size: 8px; font-weight: 800; padding: 2px 7px; border-radius: 10px;
      background: rgba(225,28,64,0.2); color: var(--red);
      border: 1px solid rgba(225,28,64,0.3); letter-spacing: 0.5px;
    }
  </style>
</head>
<body>
<div id="toast-container"></div>
<div class="app-container">

  <!-- SPLASH HEADER WITH LOGO -->
  <div class="splash-header">
    <div class="splash-inner">
      <div class="splash-logo-wrap">
        <img class="splash-logo" src="data:image/jpeg;base64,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" alt="B7PRO BOT" />
        <div class="splash-brand">
          <div class="splash-brand-title">B7PROXTRADING</div>
          <div class="splash-brand-sub">TRADER B7PRO BOT</div>
        </div>
      </div>
      <div class="splash-right">
        <div class="splash-broker-pill" onclick="switchBroker()">
          <div class="splash-broker-dot"></div>
          <span class="splash-broker-name" id="broker-name">BINOMO</span>
        </div>
        <div class="splash-wallet-pill" id="wallet-pill" onclick="toggleWallet()">
          <span class="splash-wallet-label" id="wallet-label">DEMO</span>
        </div>
      </div>
    </div>
    <div class="splash-ticker">
      <div class="splash-ticker-left">
        <div class="feed-dot sim" id="feed-dot"></div>
        <span id="feed-mode-label">SIMULATOR</span>
        <span class="hl" id="feed-status-label">&nbsp;&#183; IDLE</span>
        <span style="color:var(--dim);font-size:9px" id="tick-count-label">0 ticks</span>
      </div>
      <div style="display:flex;gap:6px;align-items:center">
        <div class="splash-ticker-badge" id="bot-status-badge">IDLE</div>
        <button class="feed-btn" id="lang-btn" onclick="toggleLanguage()" title="Bahasa / Language">🌐 ID</button>
        <button class="feed-btn" id="btn-connect-nav" onclick="changeTab('settings')">⚙ CONNECT</button>
      </div>
    </div>
  </div>

  <!-- TOP QUICK NAV -->
  <div class="top-nav">
    <div class="top-nav-btn active" id="top-tab-dash" onclick="changeTab('dashboard')">📊 <span data-i18n="nav_dash">DASHBOARD</span></div>
    <div class="top-nav-btn" id="top-tab-hist" onclick="changeTab('history')">📋 <span data-i18n="nav_hist">RIWAYAT</span></div>
    <div class="top-nav-btn" id="top-tab-sett" onclick="changeTab('settings')">⚙️ <span data-i18n="nav_conn">KONEKSI</span></div>
    <div class="top-nav-btn" id="top-tab-multi" onclick="changeTab('multi')">📡 <span data-i18n="nav_multi">MULTI</span></div>
  </div>

  <!-- DASHBOARD VIEW -->
  <div id="view-dashboard" class="view-content active">
    <!-- Balance -->
    <div class="balance-card">
      <div>
        <div class="balance-title" data-i18n="balance_title">Saldo Akun</div>
        <div class="balance-amount" id="balance-amt">Rp 14.000.000</div>
        <div class="tick-badge" id="candle-label">CANDLE —</div>
      </div>
      <div>
        <div class="vip-badge" id="vip-badge">VIP</div>
        <div style="font-size:10px;color:var(--dim);margin-top:6px;text-align:right" id="price-display">1000.00</div>
      </div>
    </div>

    <!-- Pair & Strategy -->
    <div class="selector-row">
      <div class="select-box" onclick="openPairModal()" title="Klik untuk memilih dari 150 aset resmi broker">
        <div class="select-label" data-i18n="pair_label">Pair (150 Aset)</div>
        <div class="select-val" id="pair-val">Z-CRY/IDX</div>
      </div>
      <div class="select-box" onclick="switchStrategy()">
        <div class="select-label" data-i18n="strategy_label">Strategi</div>
        <div class="select-val" id="strategy-val">OPEN PRICE</div>
      </div>
    </div>

    <!-- Chart -->
    <div class="chart-section">
      <div class="chart-header">
        <span id="chart-pair">Z-CRY/IDX</span>
        <span id="chart-time">--:--:--</span>
      </div>
      <canvas id="chart-canvas"></canvas>
      <div class="second-bar-wrap">
        <div class="second-bar-fill" id="second-bar"></div>
      </div>
    </div>

    <!-- Signal Card -->
    <div class="signal-card" id="signal-card">
      <div class="sig-status-txt" id="sig-status">MENUNGGU SINYAL</div>
      <div class="sig-action-txt" id="sig-action">—</div>
      <div class="sig-reason-txt" id="sig-reason">Bot dalam mode observasi</div>
    </div>

    <!-- MT4 External Info Panel (hanya tampil saat strategi MT4_EXTERNAL aktif) -->
    <div id="mt4-ext-info" style="display:none;background:#0d1f3c;border:1px solid #1e88e5;border-radius:10px;padding:12px 14px;margin:8px 0 4px 0;font-size:11px;color:#90caf9">
      <div style="font-weight:800;font-size:12px;color:#42a5f5;margin-bottom:6px">📡 MODE MT4 EXTERNAL SIGNAL</div>
      <div style="color:#ccc;line-height:1.6">
        Engine internal <b>NONAKTIF</b>. Sinyal hanya masuk dari MT4 via:<br>
        <span style="color:#fff;font-family:monospace;font-size:10px">POST http://127.0.0.1:8080/api/external_signal</span><br><br>
        <b>Cara pakai:</b><br>
        1️⃣ Buka MT4 → pasang <b>B7PROX_MT4_ExternalSignalBridge</b><br>
        2️⃣ Isi <i>ExtIndicatorName</i> = nama indicator Anda<br>
        3️⃣ Pastikan WebRequest URL diizinkan di MT4<br>
        4️⃣ Klik <b>START</b> di dashboard ini → sinyal MT4 akan masuk otomatis
      </div>
    </div>

    <!-- Metrics -->
    <div class="metrics-strip">
      <div class="metric-col">
        <div class="metric-lbl">STEP</div>
        <div class="metric-v" id="m-step">0.00</div>
      </div>
      <div class="metric-col">
        <div class="metric-lbl">CROSSINGS</div>
        <div class="metric-v" id="m-cross">0</div>
      </div>
      <div class="metric-col">
        <div class="metric-lbl">SIDE</div>
        <div class="metric-v" id="m-side">NEUTRAL</div>
      </div>
      <div class="metric-col">
        <div class="metric-lbl">REASON</div>
        <div class="metric-v" id="m-reason" style="font-size:9px">OBSERVING</div>
      </div>
      <div class="metric-col">
        <div class="metric-lbl">SEC</div>
        <div class="metric-v" id="m-sec">0.0</div>
      </div>
    </div>

    <!-- MONEY MANAGEMENT STATUS CARD -->
    <div class="mm-status-card" id="mm-status-card">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <div style="font-size:10px;font-weight:800;color:var(--gold);letter-spacing:1px">
          STRATEGI MM: <span id="mm-status-mode" style="color:#fff">COMPOUND / PARLAY</span>
        </div>
        <div id="mm-step-badge" class="mm-badge">LANGKAH 1 / 2</div>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;margin-top:6px">
        <div>
          <div style="font-size:9px;color:var(--dim)">OP Berikutnya:</div>
          <div id="mm-next-bet" style="font-size:16px;font-weight:900;color:var(--green);font-family:monospace">Rp 14.000</div>
        </div>
        <div style="text-align:right">
          <div style="font-size:9px;color:var(--dim)">Siklus Sukses:</div>
          <div id="mm-cycle-wins" style="font-size:14px;font-weight:800;color:var(--gold)">0x</div>
        </div>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;padding-top:8px;border-top:1px solid #1c2738">
        <div>
          <div style="font-size:9px;color:var(--dim)">Total Net PnL:</div>
          <div id="mm-net-pnl" style="font-size:15px;font-weight:900;color:var(--green);font-family:monospace">Rp 0</div>
        </div>
        <div style="text-align:right">
          <div style="font-size:9px;color:var(--dim)">Win Rate / Order:</div>
          <div id="mm-winrate" style="font-size:12px;font-weight:800;color:var(--white)">0.0% (0W / 0L)</div>
        </div>
      </div>
    </div>

    <!-- Action Buttons -->
    <div class="btn-row">
      <button class="btn-main btn-start" id="btn-toggle" onclick="toggleBot()">▶ START</button>
      <button class="btn-main btn-stop active" onclick="resetEngine()">↺ RESET</button>
    </div>
  </div>

  <!-- HISTORY VIEW -->
  <div id="view-hist" class="view-content">
    <div class="section-title">Riwayat Sinyal</div>
    <div style="margin:0 16px 10px 16px">
      <button class="btn-connect" style="height:40px;font-size:12px" onclick="exportCSV()">📊 Export CSV</button>
    </div>
    <div id="hist-list">
      <div style="text-align:center;color:var(--dim);font-size:12px;margin-top:40px">Belum ada sinyal</div>
    </div>
  </div>

  <!-- SETTINGS / CONNECT VIEW -->
  <div id="view-sett" class="view-content">
    <div class="connect-panel">
      <div class="connect-title">🔌 Koneksi Live WebSocket</div>

      <div class="input-group">
        <label class="input-label">Broker</label>
        <select class="input-field" id="inp-broker">
          <option value="Binomo">Binomo (wss://as.binomo5.com/)</option>
          <option value="Stockity">Stockity (wss://as.stockity.com/)</option>
        </select>
      </div>

      <!-- AUTO LOGIN SECTION -->
      <div style="background:#13151f;border:1px solid #232738;border-radius:10px;padding:12px;margin-bottom:14px">
        <div style="font-size:11px;font-weight:900;color:var(--green);letter-spacing:0.5px;margin-bottom:8px">⚡ AUTO LOGIN OTOMATIS (Email &amp; Password)</div>
        <div class="input-group" style="margin-bottom:8px">
          <label class="input-label">Email Broker</label>
          <input class="input-field" id="inp-auto-email" value="" placeholder="Masukkan email akun broker">
        </div>
        <div class="input-group" style="margin-bottom:10px">
          <label class="input-label">Password Broker</label>
          <input class="input-field" id="inp-auto-pass" type="password" value="" placeholder="Masukkan password akun broker">
        </div>
        <button class="btn-connect" style="background:#1e7e34" onclick="autoLoginConnect()">⚡ LOGIN &amp; HUBUNGKAN OTOMATIS</button>
      </div>

      <div style="font-size:10px;font-weight:800;color:var(--dim);text-transform:uppercase;margin-bottom:10px">── Atau Input Manual Cookie ──</div>

      <div class="input-group">
        <label class="input-label">authtoken <span style="color:var(--red)">*</span></label>
        <input class="input-field" id="inp-authtoken" type="password" value="" placeholder="Paste authtoken dari cookie broker">
      </div>

      <div class="input-group">
        <label class="input-label">device_id <span style="color:var(--red)">*</span></label>
        <input class="input-field" id="inp-deviceid" value="" placeholder="device_id dari cookie broker">
      </div>

      <div class="input-group">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:5px">
          <label class="input-label" style="margin:0">Pair Aset Broker (150 Aset Resmi)</label>
          <button class="feed-btn" type="button" onclick="loadBrokerAssets(true)" title="Tarik data aset resmi terbaru">🔄 Tarik Aset Broker</button>
        </div>
        <select class="input-field" id="inp-pair" onchange="onPairDropdownChange()">
          <optgroup label="🔥 Populer / Crypto">
            <option value="Z-CRY/IDX" selected>Z-CRY/IDX (Crypto IDX · 82%)</option>
            <option value="BOOO-X">BOOO-X (Booo · 83%)</option>
            <option value="GHOSTY-X">GHOSTY-X (Ghosty · 83%)</option>
            <option value="BTCUSD-OTC2">BTCUSD-OTC2 (Bitcoin OTC · 80%)</option>
            <option value="ETHUSD-OTC2">ETHUSD-OTC2 (Ethereum OTC · 80%)</option>
            <option value="SOLUSD-OTC2">SOLUSD-OTC2 (Solana OTC · 80%)</option>
          </optgroup>
          <optgroup label="Forex & Currencies">
            <option value="Z-AUD/USD3">Z-AUD/USD3 (AUD/USD OTC · 80%)</option>
            <option value="CADJPY">CADJPY (CAD/JPY · 80%)</option>
            <option value="EURHUF">EURHUF (EUR/HUF · 80%)</option>
            <option value="USDMXN">USDMXN (USD/MXN · 80%)</option>
          </optgroup>
        </select>
        <div style="font-size:10px;color:var(--dim);margin-top:3px" id="asset-count-hint">
          ⚡ <i>150 aset resmi broker akan disinkronkan otomatis via API.</i>
        </div>
      </div>

      <div class="input-group">
        <label class="input-label">User ID (opsional)</label>
        <input class="input-field" id="inp-userid" placeholder="User ID akun broker">
      </div>

      <div class="input-group">
        <label class="input-label">Email (opsional)</label>
        <input class="input-field" id="inp-email" placeholder="Email akun broker">
      </div>

      <button class="btn-connect" onclick="connectLive()">🔗 CONNECT LIVE</button>
      <button class="btn-disconnect" onclick="disconnectLive()">⬛ Kembali ke Simulator</button>

      <div class="status-box" id="conn-status-box">Status: IDLE</div>

      <div class="connect-hint">
        <strong style="color:var(--gold)">Cara ambil credentials:</strong><br>
        1. Login ke <code>binomo5.com</code> atau <code>stockity.com</code> di browser<br>
        2. Buka DevTools → Application → Cookies<br>
        3. Copy nilai <code>authtoken</code> dan <code>device_id</code><br><br>
        <strong style="color:var(--gold)">Atau dari APK (Android):</strong><br>
        1. Buka BOT X APK, login ke broker<br>
        2. Gunakan ADB: <code>adb shell am broadcast ...</code><br>
        3. Atau intercept traffic dengan <code>mitmproxy</code>
      </div>
    </div>

    <!-- STRATEGI MONEY MANAGEMENT PANEL -->
    <div class="connect-panel" style="margin-top:0px">
      <div class="connect-title">💰 STRATEGI MONEY MANAGEMENT</div>

      <div class="input-group">
        <label class="input-label">Pilih Mode MM</label>
        <select class="input-field" id="inp-mm-mode" onchange="onMMModeChange()">
          <option value="HYBRID" selected>⚡🔥 GABUNGAN (Martingale + Compound/Parlay)</option>
          <option value="PARLAY">🔥 Compound / Parlay Saja (Profit Ditumpuk)</option>
          <option value="MARTINGALE">⚡ Martingale Saja (Kompensasi Saat Loss)</option>
          <option value="FLAT">➖ Flat Bet (Nominal Tetap)</option>
        </select>
      </div>

      <!-- HYBRID INFO BANNER -->
      <div id="sec-hybrid-info" style="background:#131124;border:1px solid #3d2866;border-radius:10px;padding:10px 12px;margin-bottom:12px;font-size:11px;line-height:1.5;color:#cdbeff">
        <b style="color:#f0e8ff">⚡🔥 Mode Kombinasi Martingale + Compound/Parlay:</b><br>
        • Saat <b>WIN</b>: Menjalankan <b>Compound / Parlay</b> untuk melipatgandakan keuntungan.<br>
        • Saat <b>LOSS di Tahap Compound (Langkah ≥ 2)</b>: Kembali dulu ke <b>OP Awal / Langkah 1</b> (tidak langsung lompat ke Kompensasi).<br>
        • Saat <b>LOSS di OP Awal (Langkah 1)</b>: Baru masuk <b>Martingale Kompensasi</b> untuk menutup kerugian.<br>
        • Begitu kompensasi Martingale menang, kerugian pulih dan bot otomatis kembali ke <b>Langkah 1 Parlay</b>!
      </div>

      <div class="input-group">
        <label class="input-label">Open Posisi Awal (OP Awal) - Rp</label>
        <input class="input-field" id="inp-base-bet" type="number" value="14000" oninput="updateMMPreview()">
      </div>

      <!-- PARLAY / COMPOUND SECTION -->
      <div id="sec-parlay" style="background:#0c131d;border:1px solid #1a3048;border-radius:10px;padding:12px;margin-bottom:12px">
        <div style="font-size:11px;font-weight:900;color:#55aaff;letter-spacing:0.5px;margin-bottom:8px">📈 PENGATURAN COMPOUND / PARLAY</div>
        <div class="input-group" style="margin-bottom:8px">
          <label class="input-label">Target Langkah / Level Parlay</label>
          <select class="input-field" id="inp-parlay-steps" onchange="updateMMPreview()">
            <option value="2" selected>2 Langkah (Rekomendasi - Risiko Rendah)</option>
            <option value="3">3 Langkah (Risiko Sedang)</option>
            <option value="4">4 Langkah (Risiko Tinggi)</option>
            <option value="5">5 Langkah</option>
            <option value="6">6 Langkah</option>
            <option value="7">7 Langkah</option>
            <option value="8">8 Langkah</option>
            <option value="9">9 Langkah</option>
            <option value="10">10 Langkah</option>
            <option value="11">11 Langkah</option>
            <option value="12">12 Langkah</option>
            <option value="13">13 Langkah</option>
            <option value="14">14 Langkah</option>
            <option value="15">15 Langkah</option>
            <option value="16">16 Langkah</option>
          </select>
        </div>
        <div class="input-group" style="margin-bottom:8px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
            <label class="input-label" style="margin:0">Payout Market (%)</label>
            <label style="cursor:pointer;display:flex;align-items:center;gap:4px;font-size:10px;color:var(--cyan);font-weight:700">
              <input type="checkbox" id="chk-auto-payout" checked onchange="toggleAutoPayout(this.checked)">
              <span>⚡ Auto Broker</span>
            </label>
          </div>
          <input class="input-field" id="inp-parlay-payout" type="number" value="82" step="1" oninput="onPayoutManualInput()">
          <div style="font-size:10px;color:var(--dim);margin-top:3px" id="broker-payout-hint">
            Broker saat ini: <b style="color:var(--green)" id="broker-payout-badge">82%</b> (Terbaca otomatis dari Akun)
          </div>
        </div>
        <!-- PREVIEW PARLAY -->
        <div style="font-size:10px;font-weight:800;color:var(--dim);margin-bottom:4px">PRATINJAU SIKLUS PARLAY:</div>
        <div id="parlay-preview-box" style="background:#070b10;border:1px solid #142233;border-radius:8px;padding:10px;font-size:11px;line-height:1.6">
        </div>
      </div>

      <!-- MARTINGALE SECTION -->
      <div id="sec-martingale" style="background:#1d1115;border:1px solid #4a1e27;border-radius:10px;padding:12px;margin-bottom:12px;display:none">
        <div style="font-size:11px;font-weight:900;color:#ff5577;letter-spacing:0.5px;margin-bottom:8px">🛡️ PENGATURAN MARTINGALE (KOMPENSASI)</div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:8px">
          <div>
            <label class="input-label">Perkalian (Multiplier)</label>
            <input class="input-field" id="inp-mart-mult" type="number" step="0.1" value="2.5" oninput="onMartParamChange()">
          </div>
          <div>
            <label class="input-label">Maksimal Level</label>
            <input class="input-field" id="inp-mart-levels" type="number" value="5" min="1" max="16" oninput="onMartParamChange()">
          </div>
        </div>
        <div class="input-group" style="margin-bottom:8px">
          <label class="input-label">Daftar Ladder Kompensasi (Otomatis / Kustom)</label>
          <input class="input-field" id="inp-mart-ladder" value="14000, 35000, 87500, 218750, 546875" oninput="ladderManualOverride = true">
          <div style="font-size:10px;color:var(--dim);margin-top:3px">
            ⚡ <i>Otomatis tersinkronisasi saat Multiplier / Level diubah. Anda juga bisa mengedit nominal di atas secara bebas.</i>
          </div>
          <button class="feed-btn" style="margin-top:6px" onclick="recalcMartingaleLadder()">🔄 Sinkronkan Ulang dari Perkalian</button>
        </div>
        <!-- PREVIEW MARTINGALE -->
        <div style="font-size:10px;font-weight:800;color:var(--dim);margin-bottom:4px">PRATINJAU LEVEL KOMPENSASI:</div>
        <div id="martingale-preview-box" style="background:#0f090c;border:1px solid #2e151b;border-radius:8px;padding:10px;font-size:11px;line-height:1.6">
        </div>
      </div>

      <!-- TARGET PROFIT & STOP LOSS (BERSIH) -->
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:12px">
        <div class="input-group">
          <label class="input-label">Target Profit Bersih (Rp)</label>
          <input class="input-field" id="inp-tp" type="number" value="500000">
        </div>
        <div class="input-group">
          <label class="input-label">Stop Loss Bersih (Rp)</label>
          <input class="input-field" id="inp-sl" type="number" value="250000">
        </div>
      </div>

      <div class="input-group">
        <label class="input-label">Expiry Time Order (Semua Sumber Signal)</label>
        <select class="input-field" id="inp-order-expiry">
          <option value="0" selected>⚙️ Auto (Ikuti Bawaan Strategi)</option>
          <option value="5">⚡ 5 Detik (Blitz)</option>
          <option value="15">⚡ 15 Detik (Blitz)</option>
          <option value="30">⚡ 30 Detik (Blitz)</option>
          <option value="60">⏱️ 1 Menit (M1)</option>
          <option value="120">⏱️ 2 Menit (M2)</option>
          <option value="180">⏱️ 3 Menit (M3)</option>
          <option value="240">⏱️ 4 Menit (M4)</option>
          <option value="300">⏱️ 5 Menit (M5)</option>
          <option value="900">🕒 15 Menit (M15)</option>
          <option value="1800">🕒 30 Menit (M30)</option>
          <option value="3600">🕐 1 Jam (H1)</option>
        </select>
      </div>

      <div class="input-group">
        <label class="input-label">Status Auto-Order</label>
        <select class="input-field" id="inp-auto-order">
          <option value="false" selected>❌ Nonaktif (Signal Only - Default Aman)</option>
          <option value="true">✅ Aktif (Auto Execute Order Sesuai MM)</option>
        </select>
      </div>

      <!-- AUTO-SPLIT ORDER (PECAH ORDER > MAX BROKER) -->
      <div style="background:#101420;border:1px solid #24304a;border-radius:10px;padding:12px;margin-bottom:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
          <div style="font-size:11px;font-weight:800;color:var(--gold)">✂️ AUTO-SPLIT ORDER (PECAH ORDER)</div>
          <label style="font-size:10px;color:#fff;display:flex;align-items:center;gap:5px;cursor:pointer">
            <input type="checkbox" id="chk-auto-split" checked>
            <span>Aktifkan</span>
          </label>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
          <div>
            <label class="input-label">Max Per Order (Rp)</label>
            <input class="input-field" id="inp-max-bet-order" type="number" value="72000000" min="14000" step="1000">
          </div>
          <div>
            <label class="input-label">Mode Pecah Order</label>
            <select class="input-field" id="inp-split-mode">
              <option value="MAX_FIRST" selected>Maksimal + Sisa (72jt + Sisa)</option>
              <option value="EQUAL">Bagi Rata (Sama Besar)</option>
            </select>
          </div>
        </div>
        <div style="font-size:10px;color:var(--dim);margin-top:6px;line-height:1.4">
          💡 Jika nominal MM (Martingale / Parlay) melebihi batas max per klik broker (misal Rp 91.854.000 &gt; Rp 72.000.000), bot otomatis memecah menjadi 2+ order agar total kompensasi tetap masuk &amp; hasil dijumlahkan per siklus.
        </div>
      </div>

      <div style="display:flex;gap:8px">
        <button class="btn-connect" style="flex:2;background:#1e7e34" onclick="saveMMSettings()">💾 SIMPAN PENGATURAN MM</button>
        <button class="btn-connect" style="flex:1;background:#3a2028" onclick="resetMMSession()">↺ RESET SESI</button>
      </div>

      <!-- STATUS SESI BOX -->
      <div style="margin-top:12px;padding:12px;background:#0a0b10;border:1px solid #232738;border-radius:9px;font-size:11px;color:var(--dim)">
        <div style="display:flex;justify-content:space-between;margin-bottom:6px;padding-bottom:6px;border-bottom:1px solid #1a1e2d">
          <span style="font-weight:800;color:#fff">Total Net PnL (Bersih):</span>
          <span id="sess-net-pnl" style="font-size:13px;font-weight:900;font-family:monospace;color:var(--green)">Rp 0</span>
        </div>
        <div style="display:flex;justify-content:space-between;margin-bottom:4px">
          <span>Win Rate & Order:</span>
          <span id="sess-winrate" style="color:#fff;font-weight:800">0.0% (0W / 0L / 0D)</span>
        </div>
        <div style="display:flex;justify-content:space-between;margin-bottom:4px">
          <span>Profit Sesi (Gross):</span>
          <span id="sess-profit" style="color:var(--green);font-weight:800">Rp 0</span>
        </div>
        <div style="display:flex;justify-content:space-between;margin-bottom:4px">
          <span>Loss Sesi (Gross):</span>
          <span id="sess-loss" style="color:var(--red);font-weight:800">Rp 0</span>
        </div>
        <div style="display:flex;justify-content:space-between;margin-bottom:4px">
          <span>Mode Aktif:</span>
          <span id="sess-mode" style="color:#fff;font-weight:800">PARLAY (Langkah 1/2)</span>
        </div>
        <div style="display:flex;justify-content:space-between">
          <span>Bet Berikutnya:</span>
          <span id="sess-next-bet" style="color:var(--gold);font-weight:800">Rp 14.000</span>
        </div>
      </div>
    </div>

    <!-- MULTI-PAIR PANEL -->
    <div class="connect-panel" style="margin-top:0px">
      <div class="connect-title">📡 Multi-Pair Monitor</div>
      <!-- Filter toolbar -->
      <div style="display:flex;gap:6px;margin-bottom:6px;flex-wrap:wrap">
        <input id="mp-search" type="text" placeholder="🔍 Cari aset..." oninput="filterMultiPairList()" style="flex:1;min-width:0;background:var(--bg);border:1px solid var(--edge);border-radius:7px;color:var(--txt);font-size:11px;padding:5px 8px;outline:none">
        <select id="mp-cat-filter" onchange="filterMultiPairList()" style="background:var(--bg);border:1px solid var(--edge);border-radius:7px;color:var(--txt);font-size:11px;padding:5px 6px">
          <option value="">Semua Kategori</option>
          <option value="Crypto">Crypto</option>
          <option value="Currenc">Forex</option>
          <option value="Commodit">Komoditas</option>
          <option value="Equit">Saham</option>
        </select>
      </div>
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
        <label style="font-size:11px;color:var(--green);display:flex;align-items:center;gap:5px;cursor:pointer">
          <input type="checkbox" id="mp-only-open" checked onchange="filterMultiPairList()" style="accent-color:var(--green)"> Hanya Aset BUKA
        </label>
        <span style="font-size:10px;color:var(--dim)" id="mp-open-count"></span>
      </div>
      <!-- Quick select buttons -->
      <div style="display:flex;gap:5px;margin-bottom:8px;flex-wrap:wrap">
        <button onclick="selectTopN(4)" style="flex:1;font-size:10px;padding:5px 4px;background:#1a3a2a;border:1px solid var(--green);border-radius:6px;color:var(--green);cursor:pointer">🟢 Top 4 Buka</button>
        <button onclick="selectTopN(10)" style="flex:1;font-size:10px;padding:5px 4px;background:#1a2a3a;border:1px solid var(--cyan);border-radius:6px;color:var(--cyan);cursor:pointer">⭐ Top 10 Buka</button>
        <button onclick="clearMultiPairs()" style="flex:1;font-size:10px;padding:5px 4px;background:#2a1a1a;border:1px solid var(--red);border-radius:6px;color:var(--red);cursor:pointer">🗑️ Reset</button>
      </div>
      <!-- Checklist area -->
      <div id="multi-asset-checklist" style="max-height:220px;overflow-y:auto;border:1px solid var(--edge);border-radius:8px;padding:6px;margin-bottom:8px;background:var(--bg)">
        <div style="text-align:center;color:var(--dim);font-size:11px;padding:20px">Memuat daftar aset...</div>
      </div>
      <!-- Counter & activate -->
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px">
        <span id="mp-counter" style="font-size:11px;color:var(--dim)">0 aset dipilih</span>
        <span id="mp-warn" style="font-size:10px;color:var(--gold);display:none">⚠️ Maks 20 dianjurkan</span>
      </div>
      <button class="btn-connect" style="background:#2a1a5a" onclick="saveMultiPairs()">📡 Aktifkan Multi-Pair</button>
    </div>

    <!-- TELEGRAM INTEGRATION PANEL -->
    <div class="connect-panel" style="margin-top:0px" id="telegram-panel">
      <div class="connect-title" style="display:flex;justify-content:space-between;align-items:center">
        <span>✈️ Integrasi Telegram (Notif &amp; Remote)</span>
        <span id="tg-status-badge" style="font-size:10px;padding:2px 8px;border-radius:10px;background:#2a1a1a;color:var(--red);font-weight:800">OFF</span>
      </div>
      <div style="font-size:10px;color:var(--dim);margin-bottom:8px;line-height:1.45">
        Buat bot di <b>@BotFather</b> (<code>/newbot</code>) untuk dapat Token, lalu ambil Chat ID di <b>@userinfobot</b> (bisa multi ID pisah koma).
        Token tersimpan lokal di <code>session_config.json</code> (tidak ikut ke GitHub).
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
        <div class="input-group">
          <label class="input-label">Status Integrasi</label>
          <select class="input-field" id="inp-tg-enabled">
            <option value="false">NONAKTIF</option>
            <option value="true">AKTIF</option>
          </select>
        </div>
        <div class="input-group">
          <label class="input-label">Remote Control 2-Arah</label>
          <select class="input-field" id="inp-tg-polling">
            <option value="true">AKTIF (Terima Perintah)</option>
            <option value="false">MATI (Notif Saja)</option>
          </select>
        </div>
      </div>
      <div class="input-group" style="margin-bottom:8px">
        <label class="input-label">Bot Token <span id="tg-token-hint" style="color:var(--cyan);font-weight:700"></span></label>
        <input type="password" class="input-field" id="inp-tg-token" placeholder="Contoh: 123456789:AAH... (kosongkan jika tidak mengubah)">
      </div>
      <div class="input-group" style="margin-bottom:8px">
        <label class="input-label">Chat ID (Whitelist Admin)</label>
        <input type="text" class="input-field" id="inp-tg-chatid" placeholder="Contoh: 987654321 atau -1001234567890">
      </div>
      <div style="background:#0a0b10;border:1px solid #232738;border-radius:8px;padding:8px 10px;margin-bottom:8px;font-size:11px;display:grid;grid-template-columns:1fr 1fr;gap:6px">
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" id="chk-tg-signal" checked> 🔔 Sinyal Masuk</label>
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" id="chk-tg-order" checked> 🚀 Order Masuk</label>
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" id="chk-tg-reject" checked> ⚠️ Order Ditolak</label>
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" id="chk-tg-result" checked> ✅ Hasil WIN/LOSE</label>
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" id="chk-tg-tpsl" checked> 🎯 TP / SL Tercapai</label>
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" id="chk-tg-status" checked> ℹ️ Status &amp; Koneksi</label>
      </div>
      <div style="background:#101420;border:1px solid #24324a;border-radius:8px;padding:9px 10px;margin-bottom:8px">
        <div style="font-size:10px;font-weight:800;color:var(--cyan);margin-bottom:6px">📡 PENERIMA SINYAL EKSTERNAL (MT4 / TELEGRAM / RELAY) — Min Expiry 1 Menit+</div>
        <label style="font-size:11px;display:flex;align-items:center;gap:6px;cursor:pointer;margin-bottom:7px">
          <input type="checkbox" id="chk-tg-sig-listener"> Aktifkan Auto-Parse Sinyal Masuk dari Telegram / Channel
        </label>
        <div class="input-group" style="margin-bottom:6px">
          <label class="input-label">Chat / Channel ID Sumber Sinyal (Opsional, pisah koma)</label>
          <input type="text" class="input-field" id="inp-tg-sig-chats" placeholder="Kosong = pakai Chat ID admin di atas">
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
          <div class="input-group" style="margin-bottom:6px">
            <label class="input-label">Min Expiry Sinyal (dtk)</label>
            <input type="number" class="input-field" id="inp-tg-min-exp" value="60" min="5" max="3600">
          </div>
          <div class="input-group" style="margin-bottom:6px">
            <label class="input-label">Max Umur Sinyal (dtk)</label>
            <input type="number" class="input-field" id="inp-tg-max-age" value="15" min="3" max="120">
          </div>
        </div>
        <div class="input-group" style="margin-bottom:4px">
          <label class="input-label">Relay Secret (Opsional u/ <code>/api/signal_relay</code>) <span id="tg-relay-hint" style="color:var(--cyan);font-weight:700"></span></label>
          <input type="password" class="input-field" id="inp-tg-relay-secret" placeholder="Kosongkan jika tidak mengubah">
        </div>
        <div style="font-size:9px;color:var(--dim);line-height:1.4">
          • Direct MT4: <code>POST /api/external_signal</code> &nbsp;|&nbsp; Relay VPS: <code>POST /api/signal_relay</code><br>
          • Perintah manual: <code>/signal BUY Z-CRY/IDX 60</code> &nbsp;|&nbsp; Bot-ke-Bot channel: jalankan <code>telegram_mtproto_listener.py</code>
        </div>
      </div>
      <div style="display:flex;gap:6px;margin-bottom:8px">
        <button class="btn-connect" style="flex:2;background:#1d6fa5" onclick="saveTelegramSettings()">💾 SIMPAN TELEGRAM</button>
        <button class="btn-connect" style="flex:1;background:#1e7e34" onclick="testTelegramConnection()">📨 TEST</button>
        <button class="btn-connect" style="flex:0.7;background:#3a2028" onclick="clearTelegramToken()" title="Hapus token tersimpan">🗑️</button>
      </div>
      <div id="tg-status-box" style="font-size:10px;color:var(--dim);padding:7px 9px;background:#0a0b10;border:1px solid #232738;border-radius:7px;line-height:1.45">
        Belum dikonfigurasi. Perintah remote: <code>/start</code> <code>/status</code> <code>/balance</code> <code>/run</code> <code>/stop</code> <code>/auto on|off</code> <code>/strategy</code> <code>/pair</code> <code>/expiry</code> <code>/wallet</code> <code>/bet</code> <code>/mm</code> <code>/tpsl</code> <code>/report</code> <code>/reset</code>
      </div>
    </div>
  </div>

  <!-- MULTI-PAIR VIEW -->
  <div id="view-multi" class="view-content">
    <div style="display:flex;justify-content:space-between;align-items:center;margin:0 16px 12px 16px;padding:10px 14px;background:#14151B;border:1px solid #29232D;border-radius:10px">
      <div>
        <div style="font-size:9px;color:var(--dim);letter-spacing:0.5px">KONTROL BOT UTAMA</div>
        <div id="multi-bot-status" style="font-size:12px;font-weight:900;color:var(--red)">🔴 IDLE (Tekan START)</div>
      </div>
      <button class="btn-main btn-start" id="btn-toggle-multi" onclick="toggleBot()" style="padding:6px 18px;font-size:11px;min-width:90px;height:34px">▶ START</button>
    </div>
    <div class="section-title">📡 Monitor Multi-Pair</div>
    <div id="multi-grid" style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:0 16px 14px 16px"></div>
    <div class="section-title" style="margin-top:4px">Order History</div>
    <div id="order-hist-list" style="margin:0 16px"></div>
  </div>

  <!-- BOTTOM NAV -->
  <div class="bottom-nav">
    <div class="nav-item active" id="tab-dash" onclick="changeTab('dashboard')">
      <div class="nav-icon">📊</div>
      <div class="nav-txt" data-i18n="nav_dash">DASHBOARD</div>
    </div>
    <div class="nav-item" id="tab-hist" onclick="changeTab('history')">
      <div class="nav-icon">📋</div>
      <div class="nav-txt" data-i18n="nav_hist">RIWAYAT</div>
    </div>
    <div class="nav-item" id="tab-sett" onclick="changeTab('settings')">
      <div class="nav-icon">⚙️</div>
      <div class="nav-txt" data-i18n="nav_conn">KONEKSI</div>
    </div>
    <div class="nav-item" id="tab-multi" onclick="changeTab('multi')">
      <div class="nav-icon">📡</div>
      <div class="nav-txt" data-i18n="nav_multi">MULTI</div>
    </div>
  </div>
</div>

<!-- REAL WALLET MODAL -->
<div class="modal-overlay" id="real-modal">
  <div class="modal-card">
    <div class="modal-title" data-i18n="real_modal_title">⚠ KONFIRMASI AKUN REAL</div>
    <div class="modal-body" data-i18n="real_modal_body">Kamu akan beralih ke akun REAL. Jika Auto-Order &amp; tombol START aktif, bot akan mengeksekusi transaksi order secara OTOMATIS menggunakan saldo REAL Anda. Lanjutkan?</div>
    <div class="modal-btns">
      <button class="m-btn m-cancel" data-i18n="btn_cancel" onclick="closeRealModal()">Batal</button>
      <button class="m-btn m-confirm" data-i18n="btn_continue" onclick="confirmReal()">Lanjutkan</button>
    </div>
  </div>
</div>

<!-- PAIR SELECTION MODAL -->
<div class="modal-overlay" id="pair-modal">
  <div class="modal-card" style="max-width:440px;text-align:left;max-height:85vh;display:flex;flex-direction:column">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
      <div class="modal-title" style="margin:0;color:var(--gold);font-size:14px">⚡ PILIH ASET PAIR BROKER (150 ASET)</div>
      <button class="feed-btn" onclick="closePairModal()">✕</button>
    </div>
    <div style="margin-bottom:8px">
      <input class="input-field" id="search-pair-input" placeholder="🔍 Cari nama pair atau RIC (cth: CRY, BTC, BOOO, AUD)..." oninput="filterPairModal(this.value)" style="margin-bottom:6px">
      <div style="display:flex;gap:6px;overflow-x:auto;padding-bottom:4px">
        <button class="feed-btn" onclick="filterPairCategory('ALL')">Semua</button>
        <button class="feed-btn" onclick="filterPairCategory('Crypto')">Crypto</button>
        <button class="feed-btn" onclick="filterPairCategory('Currencies')">Forex</button>
        <button class="feed-btn" onclick="filterPairCategory('Commodities')">Komoditas</button>
        <button class="feed-btn" onclick="filterPairCategory('Equities')">Saham</button>
      </div>
    </div>
    <div id="pair-modal-list" style="flex:1;overflow-y:auto;max-height:50vh;padding-right:4px">
      <!-- Diisi otomatis oleh JavaScript -->
    </div>
    <div style="margin-top:10px;display:flex;justify-content:space-between;align-items:center">
      <button class="feed-btn" onclick="loadBrokerAssets(true)">🔄 Segarkan dari Broker</button>
      <button class="m-btn m-cancel" style="padding:8px 16px;width:auto;display:inline-block" onclick="closePairModal()">Tutup</button>
    </div>
  </div>
</div>

<script>
// ── Toast System ─────────────────────────────────────────────────────────────
function showToast(msg, type='info', duration=3000) {
  const toast = document.createElement('div');
  toast.className = `toast toast-${type}`;
  toast.textContent = msg;
  document.getElementById('toast-container').appendChild(toast);
  setTimeout(() => toast.style.opacity = '1', 10);
  setTimeout(() => { toast.style.opacity = '0'; setTimeout(() => toast.remove(), 400); }, duration);
}

// ── Audio Beep ────────────────────────────────────────────────────────────────
let audioCtx = null;
function getAudioCtx() {
  if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  return audioCtx;
}
function beep(freq=880, dur=0.3, vol=0.3) {
  try {
    const ctx = getAudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.connect(gain); gain.connect(ctx.destination);
    osc.frequency.value = freq;
    osc.type = 'sine';
    gain.gain.setValueAtTime(vol, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + dur);
    osc.start(ctx.currentTime);
    osc.stop(ctx.currentTime + dur);
  } catch(e) {}
}
function beepBuy()  { beep(880, 0.25, 0.3); setTimeout(() => beep(1100, 0.2, 0.2), 280); }
function beepSell() { beep(440, 0.25, 0.3); setTimeout(() => beep(330, 0.2, 0.2), 280); }
function beepTP()   { [0,300,600].forEach(d => setTimeout(() => beep(880+d*0.5, 0.2, 0.3), d)); }
function beepSL()   { [0,300,600].forEach(d => setTimeout(() => beep(880-d*0.5, 0.2, 0.3), d)); }

// ── State & Polling ──────────────────────────────────────────────────────────
let state = {};
let currentTab = 'dashboard';
const canvas = document.getElementById('chart-canvas');
const ctx = canvas.getContext('2d');
let lastAlertTs = 0;
let lastSigId   = '';

function fmt(n) {
  const cur = (state && state.currency === 'USD') ? '$ ' : 'Rp ';
  return cur + Number(n || 0).toLocaleString('id-ID');
}

setInterval(poll, 400);
setInterval(updateClock, 500);
poll();

// Multi-pair poller (every 1s, only when multi tab active)
setInterval(async () => {
  if (currentTab !== 'multi') return;
  try {
    const r = await fetch('/api/multi_state');
    const d = await r.json();
    renderMultiGrid(d);
  } catch(e) {}
}, 1000);

// Order history poller (every 2s, only when multi tab active)
setInterval(async () => {
  if (currentTab !== 'multi') return;
  try {
    const r = await fetch('/api/orders_history');
    const d = await r.json();
    renderOrderHistory(d);
  } catch(e) {}
}, 2000);

async function poll() {
  try {
    const r = await fetch('/api/state');
    state = await r.json();
    render(state);
  } catch(e) {}
}

function updateClock() {
  const now = new Date();
  const hms = now.toTimeString().slice(0,8);
  document.getElementById('chart-time').textContent = hms;
}

function render(d) {
  // Top bar (splash header)
  document.getElementById('broker-name').textContent = (d.broker||'BINOMO').toUpperCase();
  const wp = document.getElementById('wallet-pill');
  wp.className = 'splash-wallet-pill' + (d.wallet === 'REAL' ? ' real' : '');
  document.getElementById('wallet-label').textContent = d.wallet || 'DEMO';
  // Update bot status badge
  const badge = document.getElementById('bot-status-badge');
  if (badge) {
    badge.textContent = d.bot_running ? 'RUNNING' : 'IDLE';
    badge.style.background = d.bot_running ? 'rgba(56,212,161,0.2)' : 'rgba(225,28,64,0.2)';
    badge.style.color = d.bot_running ? 'var(--green)' : 'var(--red)';
    badge.style.borderColor = d.bot_running ? 'rgba(56,212,161,0.4)' : 'rgba(225,28,64,0.3)';
  }

  // Feed status bar
  const mode   = d.feed_mode   || 'SIMULATOR';
  const status = d.feed_status || 'IDLE';
  const dot    = document.getElementById('feed-dot');
  dot.className = 'feed-dot ' + (
    mode === 'LIVE' && status === 'CONNECTED' ? 'live' :
    mode === 'LIVE' && status.startsWith('CONN') ? 'conn' :
    mode === 'LIVE' && status.startsWith('ERROR') ? 'err' : 'sim'
  );
  document.getElementById('feed-mode-label').textContent = mode;
  document.getElementById('feed-status-label').textContent = ' · ' + status;
  document.getElementById('tick-count-label').textContent = (d.tick_count||0) + ' ticks';

  // Balance
  const bal = d.wallet === 'REAL' ? d.balance_real : d.balance_demo;
  document.getElementById('balance-amt').textContent = fmt(bal);

  // Candle
  const cd = d.candle_id ? new Date(d.candle_id * 1000).toISOString().slice(11,16) : '--:--';
  document.getElementById('candle-label').textContent = 'CANDLE ' + cd;

  // Price
  document.getElementById('price-display').textContent = (d.price||0).toFixed(4);

  // Pair & Strategy
  document.getElementById('pair-val').textContent   = d.pair    || 'Z-CRY/IDX';
  document.getElementById('chart-pair').textContent = d.pair    || 'Z-CRY/IDX';
  const stratRaw = d.strategy || 'OPEN_PRICE_PATTERN';
  const stratLabels = {
    'ADAPTIVE_PRO': 'ADAPTIVE PRO',
    'B7PRO_SCANNER': 'B7PROScanner',
    'B7PROX15M': 'B7PROX15M',
    'B7PRO_C5': 'B7PRO_C5',
    'B7PRO_FRACTAL': 'B7PRO_FRACTAL',
    'B7PRO_DSECONDS': 'B7PRO_DSECONDS',
    'OPEN_PRICE_PATTERN': 'OPEN PRICE',
    'RANGE_REACTION': 'RANGE REACT',
    'MT4_EXTERNAL': '📡 MT4 EXT'
  };
  const strat = stratLabels[stratRaw] || stratRaw.replace(/_/g,' ');
  document.getElementById('strategy-val').textContent = strat;

  // Tampilkan / sembunyikan panel info MT4 External
  const mt4InfoEl = document.getElementById('mt4-ext-info');
  if (mt4InfoEl) {
    mt4InfoEl.style.display = stratRaw === 'MT4_EXTERNAL' ? 'block' : 'none';
  }

  // Second bar
  document.getElementById('second-bar').style.width = ((d.second||0) / 60 * 100) + '%';

  // Language
  const lang = d.language || 'id';
  applyLanguage(lang);

  // Signal
  const sc = document.getElementById('signal-card');
  const sig = d.last_signal;
  if (sig && d.bot_running) {
    const dir = (sig.direction||'').toUpperCase();
    sc.className = 'signal-card ' + (dir === 'BUY' ? 'buy' : 'sell');
    document.getElementById('sig-status').textContent = lang === 'en' ? '⚡ SIGNAL DETECTED' : '⚡ SINYAL TERDETEKSI';
    document.getElementById('sig-action').className   = 'sig-action-txt ' + (dir === 'BUY' ? 'buy' : 'sell');
    document.getElementById('sig-action').textContent = dir === 'BUY'
      ? (lang === 'en' ? '▲ BUY / UP' : '▲ NAIK')
      : (lang === 'en' ? '▼ SELL / DOWN' : '▼ TURUN');
    document.getElementById('sig-reason').textContent = sig.pattern + ' · ' + sig.reason + ' · ' + sig.second + 's';
  } else {
    sc.className = 'signal-card';
    document.getElementById('sig-status').textContent = d.bot_running
      ? (lang === 'en' ? 'OBSERVING MARKET' : 'MENGAMATI PASAR')
      : (lang === 'en' ? 'BOT STOPPED' : 'BOT BERHENTI');
    document.getElementById('sig-action').className   = 'sig-action-txt';
    document.getElementById('sig-action').textContent = '—';
    document.getElementById('sig-reason').textContent = d.bot_running
      ? (d.reason||'OBSERVING')
      : (lang === 'en' ? 'Press START to begin' : 'Tekan START untuk memulai');
  }

  // Bot button
  const btn = document.getElementById('btn-toggle');
  if (d.bot_running) {
    btn.textContent = '⬛ STOP';
    btn.style.background = '#3a1020';
    btn.style.borderColor = '#7e1530';
    btn.style.boxShadow   = 'none';
  } else {
    btn.textContent = '▶ START';
    btn.style.background = 'var(--red)';
    btn.style.borderColor = 'var(--red)';
    btn.style.boxShadow   = '0 4px 14px rgba(225,28,64,0.35)';
  }

  // Multi-Pair Bot button & status sync
  const btnMulti = document.getElementById('btn-toggle-multi');
  const multiStatus = document.getElementById('multi-bot-status');
  if (btnMulti) {
    btnMulti.textContent = d.bot_running ? '⬛ STOP' : '▶ START';
    btnMulti.style.background = d.bot_running ? '#3a1020' : 'var(--red)';
    btnMulti.style.borderColor = d.bot_running ? '#7e1530' : 'var(--red)';
  }
  if (multiStatus) {
    multiStatus.textContent = d.bot_running
      ? (lang === 'en' ? '🟢 RUNNING (Auto-Order Active)' : '🟢 RUNNING (Order Aktif)')
      : (lang === 'en' ? '🔴 IDLE (Press START)' : '🔴 IDLE (Tekan START)');
    multiStatus.style.color = d.bot_running ? 'var(--green)' : 'var(--red)';
  }

  // Sync Auto-Order dropdown in Settings
  const inpAuto = document.getElementById('inp-auto-order');
  if (inpAuto && document.activeElement !== inpAuto) {
    inpAuto.value = d.auto_order_enabled ? 'true' : 'false';
  }
  const inpOrderExpiry = document.getElementById('inp-order-expiry');
  if (inpOrderExpiry && document.activeElement !== inpOrderExpiry) {
    inpOrderExpiry.value = String(d.order_expiry_seconds || 0);
  }
  const chkSplit = document.getElementById('chk-auto-split');
  if (chkSplit && document.activeElement !== chkSplit) {
    chkSplit.checked = d.auto_split_enabled !== false;
  }
  const inpMaxBet = document.getElementById('inp-max-bet-order');
  if (inpMaxBet && document.activeElement !== inpMaxBet) {
    inpMaxBet.value = d.max_bet_per_order || 72000000;
  }
  const inpSplitMode = document.getElementById('inp-split-mode');
  if (inpSplitMode && document.activeElement !== inpSplitMode) {
    inpSplitMode.value = d.split_mode || 'MAX_FIRST';
  }

  // Metrics
  document.getElementById('m-step').textContent  = (d.step||0).toFixed(2);
  document.getElementById('m-cross').textContent = d.crossings||0;
  document.getElementById('m-side').textContent  = d.side||'NEUTRAL';
  document.getElementById('m-reason').textContent = (d.reason||'OBSERVING').slice(0,10);
  document.getElementById('m-sec').textContent   = (d.second||0).toFixed(1);

  // Session stats (settings tab)
  // ── Money Management UI Update ──────────────────────────────────────────
  const mmMode = d.mm_mode || 'HYBRID';
  const modeLbl = document.getElementById('mm-status-mode');
  if (modeLbl) {
    if (mmMode === 'HYBRID') modeLbl.textContent = 'GABUNGAN (MARTI + PARLAY)';
    else if (mmMode === 'PARLAY') modeLbl.textContent = 'COMPOUND / PARLAY';
    else if (mmMode === 'MARTINGALE') modeLbl.textContent = 'MARTINGALE';
    else modeLbl.textContent = 'FLAT BET';
  }

  const stepBadge = document.getElementById('mm-step-badge');
  if (stepBadge) {
    if (mmMode === 'HYBRID') {
      if ((d.current_martingale_lvl || 0) > 0) {
        stepBadge.className = 'mm-badge mart';
        stepBadge.textContent = `🛡️ KOMPENSASI LV ${d.current_martingale_lvl}/${d.martingale_max_level||5}`;
      } else {
        stepBadge.className = 'mm-badge';
        stepBadge.textContent = `🔥 PARLAY LANGKAH ${(d.current_parlay_step||0) + 1}/${d.parlay_target_steps||2}`;
      }
    } else if (mmMode === 'PARLAY') {
      stepBadge.className = 'mm-badge';
      stepBadge.textContent = `LANGKAH ${(d.current_parlay_step||0) + 1} / ${d.parlay_target_steps||2}`;
    } else if (mmMode === 'MARTINGALE') {
      stepBadge.className = 'mm-badge mart';
      stepBadge.textContent = `LEVEL ${d.current_martingale_lvl||0} / ${d.martingale_max_level||5}`;
    } else {
      stepBadge.className = 'mm-badge';
      stepBadge.textContent = 'FLAT BET';
    }
  }

  const nextBetEl = document.getElementById('mm-next-bet');
  if (nextBetEl) nextBetEl.textContent = 'Rp ' + Number(d.next_bet_amount || d.base_bet || 14000).toLocaleString('id-ID');

  const cycleWinsEl = document.getElementById('mm-cycle-wins');
  if (cycleWinsEl) cycleWinsEl.textContent = (d.parlay_cycle_wins || 0) + 'x';

  // Calculate Net PnL & Win Rate
  const sessProfit = d.session_profit || 0;
  const sessLoss = d.session_loss || 0;
  const netPnl = sessProfit - sessLoss;
  const wins = d.session_wins || 0;
  const losses = d.session_losses || 0;
  const draws = d.session_draws || 0;
  const totalDecided = wins + losses;
  const wr = totalDecided > 0 ? ((wins / totalDecided) * 100).toFixed(1) : '0.0';

  const netFormatted = (netPnl > 0 ? '+Rp ' : (netPnl < 0 ? '-Rp ' : 'Rp ')) +
                       Math.abs(Math.round(netPnl)).toLocaleString('id-ID');
  const netColor = netPnl > 0 ? 'var(--green)' : (netPnl < 0 ? 'var(--red)' : 'var(--dim)');

  // Main Dashboard Net PnL & Win Rate
  const mmNetPnl = document.getElementById('mm-net-pnl');
  if (mmNetPnl) {
    mmNetPnl.textContent = netFormatted;
    mmNetPnl.style.color = netColor;
  }
  const mmWr = document.getElementById('mm-winrate');
  if (mmWr) mmWr.textContent = `${wr}% (${wins}W / ${losses}L)`;

  // Session stats (settings tab)
  const tgBadge = document.getElementById('tg-status-badge');
  if (tgBadge) {
    if (d.telegram_enabled && d.telegram_configured) {
      tgBadge.textContent = d.telegram_polling_active ? 'LIVE 2-WAY' : 'AKTIF';
      tgBadge.style.background = '#133822';
      tgBadge.style.color = 'var(--green)';
    } else if (d.telegram_configured) {
      tgBadge.textContent = 'NONAKTIF';
      tgBadge.style.background = '#332914';
      tgBadge.style.color = 'var(--gold)';
    } else {
      tgBadge.textContent = 'OFF';
      tgBadge.style.background = '#2a1a1a';
      tgBadge.style.color = 'var(--red)';
    }
  }
  const sp = document.getElementById('sess-profit');
  const sl = document.getElementById('sess-loss');
  const sm = document.getElementById('sess-mode');
  const sn = document.getElementById('sess-next-bet');
  const sNet = document.getElementById('sess-net-pnl');
  const sWr = document.getElementById('sess-winrate');
  if (sNet) {
    sNet.textContent = netFormatted;
    sNet.style.color = netColor;
  }
  if (sWr) sWr.textContent = `${wr}% (${wins}W / ${losses}L / ${draws}D)`;
  if (sp) sp.textContent = 'Rp ' + Number(sessProfit).toLocaleString('id-ID');
  if (sl) sl.textContent = 'Rp ' + Number(sessLoss).toLocaleString('id-ID');
  if (sm) {
    if (mmMode === 'HYBRID') {
      const sub = (d.current_martingale_lvl||0) > 0
        ? `Kompensasi Lv ${d.current_martingale_lvl}/${d.martingale_max_level||5}`
        : `Parlay Langkah ${(d.current_parlay_step||0)+1}/${d.parlay_target_steps||2}`;
      sm.textContent = `GABUNGAN (${sub})`;
    } else if (mmMode === 'PARLAY') {
      sm.textContent = `PARLAY (Langkah ${(d.current_parlay_step||0)+1}/${d.parlay_target_steps||2})`;
    } else if (mmMode === 'MARTINGALE') {
      sm.textContent = `MARTINGALE (Level ${d.current_martingale_lvl||0}/${d.martingale_max_level||5})`;
    } else {
      sm.textContent = 'FLAT BET';
    }
  }
  if (sn) sn.textContent = 'Rp ' + Number(d.next_bet_amount || d.base_bet || 14000).toLocaleString('id-ID');

  // Payout Auto Sync indicator & value
  const autoPayout = d.auto_payout_sync !== false;
  const chkAuto = document.getElementById('chk-auto-payout');
  const inpPayout = document.getElementById('inp-parlay-payout');
  const badgePayout = document.getElementById('broker-payout-badge');
  if (badgePayout) badgePayout.textContent = (d.broker_payout_pct || 82) + '%';
  if (chkAuto && document.activeElement !== chkAuto) chkAuto.checked = autoPayout;
  if (autoPayout && inpPayout && document.activeElement !== inpPayout) {
    inpPayout.value = d.parlay_payout_pct || d.broker_payout_pct || 82;
  }

  // History
  renderHistory(d.signals_history||[]);

  // Connection status box (settings tab)
  const sb = document.getElementById('conn-status-box');
  if (sb) {
    sb.textContent = 'Mode: ' + mode + '\nStatus: ' + status +
      (d.feed_error ? '\nError: ' + d.feed_error : '') +
      '\nTicks: ' + (d.tick_count||0) +
      '\nBroker: ' + (d.broker||'') +
      '\nPair: ' + (d.pair||'') +
      '\nAuto Order: ' + (d.auto_order_enabled ? 'AKTIF' : 'NON-AKTIF') +
      '\nNet PnL: ' + netFormatted +
      '\nWin Rate: ' + wr + '% (' + wins + 'W / ' + losses + 'L / ' + draws + 'D)' +
      '\nProfit Sesi: Rp ' + Number(sessProfit).toLocaleString('id-ID') +
      '\nLoss Sesi: Rp ' + Number(sessLoss).toLocaleString('id-ID');
  }

  // ── Alert Detection ──────────────────────────────────────────────────────
  if (d.last_alert && d.last_alert.ts > lastAlertTs) {
    lastAlertTs = d.last_alert.ts;
    const a = d.last_alert;
    showToast(a.message, a.type);
    if (a.type === 'tp') beepTP();
    else if (a.type === 'sl') beepSL();
  }

  // ── New signal beep/toast ─────────────────────────────────────────────────
  const sigId = d.last_signal ? (d.last_signal.candle_id + '_' + d.last_signal.second) : '';
  if (sigId && sigId !== lastSigId && d.bot_running) {
    lastSigId = sigId;
    const dir = (d.last_signal.direction||'').toUpperCase();
    if (dir === 'BUY') {
      beepBuy();
      showToast('⬆ SINYAL NAIK · ' + d.last_signal.pattern, 'buy');
    } else {
      beepSell();
      showToast('⬇ SINYAL TURUN · ' + d.last_signal.pattern, 'sell');
    }
  }

  // Chart
  renderChart(d);
}

function renderHistory(sigs) {
  const el = document.getElementById('hist-list');
  if (!sigs || !sigs.length) {
    el.innerHTML = '<div style="text-align:center;color:var(--dim);font-size:12px;margin-top:40px">Belum ada sinyal</div>';
    return;
  }
  el.innerHTML = sigs.slice(0,50).map(s => {
    const dir = (s.direction||'').toUpperCase();
    const badge = dir === 'BUY'
      ? '<span class="hist-dir buy">▲ NAIK</span>'
      : '<span class="hist-dir sell">▼ TURUN</span>';
    const modeTag = s.mode === 'LIVE'
      ? '<span style="color:var(--green);font-size:9px"> [LIVE]</span>'
      : '<span style="color:var(--dim);font-size:9px"> [SIM]</span>';
    return `<div class="hist-item">
      <div>${badge}<div class="hist-info">${s.pattern||''} · ${(s.price||0).toFixed(2)} · ${(s.second||0).toFixed(1)}s${modeTag}</div></div>
      <div class="hist-time">${s.timestamp||''}</div>
    </div>`;
  }).join('');
}

function renderChart(d) {
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  canvas.width  = rect.width  * dpr;
  canvas.height = rect.height * dpr;
  ctx.scale(dpr, dpr);

  const W = rect.width, H = rect.height;
  const ticks = d.ticks_history;
  if (!ticks || ticks.length < 2) return;

  let minP = Math.min(...ticks.map(t => t.price), d.open_price);
  let maxP = Math.max(...ticks.map(t => t.price), d.open_price);
  const pad = (maxP - minP) * 0.18 || 0.5;
  minP -= pad; maxP += pad;
  const getY = p => H - ((p - minP) / (maxP - minP)) * (H - 30) - 15;

  // Open price line
  const oy = getY(d.open_price);
  ctx.strokeStyle = '#394050'; ctx.setLineDash([3,3]); ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(0, oy); ctx.lineTo(W, oy); ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = '#697386'; ctx.font = '9px monospace';
  ctx.fillText('OPEN: ' + (d.open_price||0).toFixed(3), 6, oy - 3);

  // Side color gradient bg
  if (d.side === 'UP') {
    const grad = ctx.createLinearGradient(0, 0, 0, H);
    grad.addColorStop(0, 'rgba(56,212,161,0.07)');
    grad.addColorStop(1, 'rgba(56,212,161,0)');
    ctx.fillStyle = grad; ctx.fillRect(0, 0, W, H);
  } else if (d.side === 'DOWN') {
    const grad = ctx.createLinearGradient(0, 0, 0, H);
    grad.addColorStop(0, 'rgba(225,28,64,0.07)');
    grad.addColorStop(1, 'rgba(225,28,64,0)');
    ctx.fillStyle = grad; ctx.fillRect(0, 0, W, H);
  }

  // Tick line
  const lineColor = d.price >= d.open_price ? '#38D4A1' : '#E11C40';
  ctx.strokeStyle = lineColor; ctx.lineWidth = 2; ctx.lineJoin = 'round';
  ctx.beginPath();
  ticks.forEach((t, i) => {
    const x = (i / (ticks.length - 1)) * (W - 24) + 12;
    const y = getY(t.price);
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  });
  ctx.stroke();

  // Last price dot
  const lx = (W - 24) + 12, ly = getY(d.price);
  ctx.fillStyle = lineColor;
  ctx.beginPath(); ctx.arc(lx, ly, 4, 0, Math.PI * 2); ctx.fill();

  // Price label
  ctx.fillStyle = lineColor; ctx.font = 'bold 10px monospace';
  ctx.fillText((d.price||0).toFixed(3), lx + 7, ly + 4);
}

// ── Multi-pair rendering ───────────────────────────────────────────────────
function renderMultiGrid(pairs_data) {
  const el = document.getElementById('multi-grid');
  const entries = Object.entries(pairs_data);
  if (!entries.length) {
    el.innerHTML = '<div style="color:var(--dim);font-size:12px;grid-column:1/-1;text-align:center;margin-top:30px;padding:20px"><div style="font-size:28px;margin-bottom:8px">📡</div><div>Belum ada pair dipilih</div><div style="margin-top:6px;font-size:10px">Pilih aset di tab ⚙️ KONEKSI → Multi-Pair</div></div>';
    return;
  }
  // Responsive: 2 col for ≤4, 3 col for more
  el.style.gridTemplateColumns = entries.length <= 4 ? '1fr 1fr' : 'repeat(auto-fill,minmax(140px,1fr))';
  el.innerHTML = entries.map(([pair, info]) => {
    const sig = info.last_signal;
    const dir = sig ? (sig.direction||'').toUpperCase() : null;
    const cardBg = dir === 'BUY' ? '#072116' : dir === 'SELL' ? '#240b15' : 'var(--panel)';
    const dirColor = dir === 'BUY' ? 'var(--green)' : dir === 'SELL' ? 'var(--red)' : 'var(--dim)';
    const dirIcon = dir === 'BUY' ? '▲' : dir === 'SELL' ? '▼' : '—';
    // Find asset info from brokerAssets
    const assetInfo = brokerAssets.find(a => a.ric === pair);
    const assetName = assetInfo ? assetInfo.name : pair;
    const payout = assetInfo ? assetInfo.payout : null;
    const isClosed = assetInfo && assetInfo.is_open === false;
    const statusText = isClosed ? '🔴 PASAR TUTUP' : (info.status||'IDLE');
    const statusColor = isClosed ? 'var(--red)' : 'var(--dim)';
    const price = info.price || 0;
    const priceStr = price > 1000 ? price.toFixed(2) : price > 1 ? price.toFixed(4) : price.toFixed(5);
    const ticks = info.tick_count || 0;
    return `<div style="background:${cardBg};border:1px solid ${dir==='BUY'?'var(--green)':dir==='SELL'?'var(--red)':'var(--edge)'};border-radius:11px;padding:10px;position:relative;overflow:hidden">
      <div style="font-size:9px;font-weight:800;color:var(--dim);margin-bottom:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${pair}</div>
      <div style="font-size:10px;color:var(--txt);margin-bottom:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;opacity:0.7">${assetName}</div>
      <div style="font-size:16px;font-weight:900;font-family:monospace;letter-spacing:-0.5px">${priceStr}</div>
      <div style="display:flex;justify-content:space-between;align-items:center;margin-top:5px">
        <div style="font-size:13px;font-weight:900;color:${dirColor}">${dirIcon} ${dir||'WAIT'}</div>
        ${payout ? `<div style="font-size:9px;background:rgba(255,215,0,0.15);color:var(--gold);border-radius:4px;padding:1px 5px">${payout}%</div>` : ''}
      </div>
      <div style="font-size:8px;color:${statusColor};margin-top:3px">${statusText} · ${ticks} tick</div>
      ${info.reason ? `<div style="font-size:8px;color:var(--dim);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${info.reason}">${info.reason}</div>` : ''}
    </div>`;
  }).join('');
}

function renderOrderHistory(orders) {
  const el = document.getElementById('order-hist-list');
  if (!orders || !orders.length) {
    el.innerHTML = '<div style="text-align:center;color:var(--dim);font-size:11px;padding:20px">Belum ada order</div>';
    return;
  }
  el.innerHTML = orders.slice(0,35).map(o => {
    const dir = (o.direction||'').toUpperCase();
    const st = (o.status||'').toUpperCase();
    const amt = Number(o.amount||0).toLocaleString('id-ID');
    const pft = Number(Math.abs(o.profit||0)).toLocaleString('id-ID');
    
    let statusColor = '#888';
    let statusTxt = '⏳ RUNNING';

    if (st === 'RUNNING') {
      statusColor = 'var(--cyan)';
      statusTxt = '⏳ RUNNING';
    } else if (st === 'WIN' || o.profit > 0) {
      statusColor = 'var(--green)';
      statusTxt = `✅ WIN +Rp ${pft}`;
    } else if (st === 'LOSE' || (st !== 'DRAW' && o.profit < 0)) {
      statusColor = 'var(--red)';
      statusTxt = `❌ LOSS -Rp ${amt}`;
    } else if (st === 'DRAW') {
      statusColor = 'var(--gold)';
      statusTxt = '⚖️ DRAW (Rp 0)';
    } else if (!o.ok) {
      statusColor = 'var(--red)';
      statusTxt = o.error ? `❌ ${o.error.slice(0, 45)}` : '❌ REJECTED';
    }

    return `<div style="background:var(--panel);border:1px solid var(--edge);border-radius:9px;padding:10px 12px;margin-bottom:6px;display:flex;justify-content:space-between;align-items:center">
      <div>
        <span style="font-size:12px;font-weight:900;color:${dir==='BUY'?'var(--green)':'var(--red)'}">${dir==='BUY'?'▲':'▼'} ${dir}</span>
        <div style="font-size:9px;color:var(--dim);margin-top:2px">${o.pair||''} · Rp ${amt}</div>
      </div>
      <div style="text-align:right">
        <div style="font-size:10px;font-weight:800;color:${statusColor}">${statusTxt}</div>
        <div style="font-size:9px;color:var(--dim)">${o.timestamp||''}</div>
      </div>
    </div>`;
  }).join('');
}

// ── API Calls ─────────────────────────────────────────────────────────────
function toggleBot()      { fetch('/api/toggle_bot',      {method:'POST'}); }
function resetEngine()    { fetch('/api/reset',            {method:'POST'}); }
function switchBroker()   { fetch('/api/switch_broker',    {method:'POST'}); }
const I18N = {
  id: {
    balance_title: 'Saldo Akun',
    pair_label: 'Pair (150 Aset)',
    strategy_label: 'Strategi',
    nav_dash: 'DASHBOARD',
    nav_hist: 'RIWAYAT',
    nav_conn: 'KONEKSI',
    nav_multi: 'MULTI',
    real_modal_title: '⚠ KONFIRMASI AKUN REAL',
    real_modal_body: 'Kamu akan beralih ke akun REAL. Jika Auto-Order & tombol START aktif, bot akan mengeksekusi transaksi order secara OTOMATIS menggunakan saldo REAL Anda. Lanjutkan?',
    btn_cancel: 'Batal',
    btn_continue: 'Lanjutkan',
    btn_connect_nav: '⚙ KONEKSI'
  },
  en: {
    balance_title: 'Account Balance',
    pair_label: 'Pair (150 Assets)',
    strategy_label: 'Strategy',
    nav_dash: 'DASHBOARD',
    nav_hist: 'HISTORY',
    nav_conn: 'CONNECT',
    nav_multi: 'MULTI',
    real_modal_title: '⚠ REAL ACCOUNT CONFIRMATION',
    real_modal_body: 'You are switching to a REAL account. When Auto-Order & START are active, the bot will AUTOMATICALLY execute live orders using your REAL balance. Continue?',
    btn_cancel: 'Cancel',
    btn_continue: 'Continue',
    btn_connect_nav: '⚙ CONNECT'
  }
};
let _currLang = null;
function applyLanguage(lang) {
  const l = (lang === 'en') ? 'en' : 'id';
  if (_currLang === l) return;
  _currLang = l;
  const dict = I18N[l];
  document.querySelectorAll('[data-i18n]').forEach(el => {
    const k = el.getAttribute('data-i18n');
    if (dict[k]) el.textContent = dict[k];
  });
  const lb = document.getElementById('lang-btn');
  if (lb) lb.textContent = l === 'en' ? '🌐 EN' : '🌐 ID';
  const cb = document.getElementById('btn-connect-nav');
  if (cb) cb.textContent = dict.btn_connect_nav;
}
function toggleLanguage() {
  const next = (_currLang === 'en') ? 'id' : 'en';
  fetch('/api/set_language', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({language: next})
  }).then(r => r.json()).then(d => {
    if (d.ok) applyLanguage(d.language);
  });
}

function switchStrategy() { fetch('/api/switch_strategy',  {method:'POST'}); }
function cyclePair()      { fetch('/api/cycle_pair',       {method:'POST'}); }

function toggleWallet() {
  if ((state.wallet||'DEMO') === 'DEMO') {
    document.getElementById('real-modal').style.display = 'flex';
  } else {
    fetch('/api/set_wallet?val=DEMO', {method:'POST'});
  }
}
function closeRealModal() { document.getElementById('real-modal').style.display = 'none'; }
function confirmReal()    { closeRealModal(); fetch('/api/set_wallet?val=REAL', {method:'POST'}); }

// ── Broker Assets System (150 Assets from bo-assets/v6/assets) ───────────────
let brokerAssets = [];
let selectedCategory = 'ALL';

function openPairModal() {
  document.getElementById('pair-modal').style.display = 'flex';
  if (!brokerAssets.length) {
    loadBrokerAssets();
  } else {
    renderPairModalList();
  }
}

function closePairModal() {
  document.getElementById('pair-modal').style.display = 'none';
}

function filterPairCategory(cat) {
  selectedCategory = cat;
  renderPairModalList(document.getElementById('search-pair-input').value);
}

function filterPairModal(query) {
  renderPairModalList(query);
}

function renderPairModalList(searchQuery = '') {
  const container = document.getElementById('pair-modal-list');
  if (!container) return;
  const q = (searchQuery||'').toLowerCase().trim();

  let list = brokerAssets;
  if (selectedCategory !== 'ALL') {
    list = list.filter(a => (a.category||'').toLowerCase().includes(selectedCategory.toLowerCase()));
  }
  if (q) {
    list = list.filter(a =>
      (a.ric||'').toLowerCase().includes(q) ||
      (a.name||'').toLowerCase().includes(q) ||
      (a.category||'').toLowerCase().includes(q)
    );
  }

  if (!list.length) {
    container.innerHTML = '<div style="text-align:center;color:var(--dim);font-size:12px;padding:30px">Tidak ada pair yang cocok</div>';
    return;
  }

  const cur = (state && state.pair) || 'Z-CRY/IDX';
  container.innerHTML = list.map(a => {
    const isCur = (a.ric === cur);
    const badge = a.is_turbo ? `<span class="pair-badge-turbo">TURBO 60s</span>` : `<span style="font-size:9px;color:var(--dim)">STANDAR</span>`;
    return `<div class="pair-pick-item" style="${isCur ? 'border-color:var(--green);background:#072116' : ''}" onclick="selectPair('${a.ric}')">
      <div>
        <div style="font-weight:800;font-size:12px;color:#fff">${a.name} <span style="font-size:10px;color:var(--dim)">(${a.ric})</span></div>
        <div style="font-size:10px;color:var(--dim);margin-top:2px">${a.category || 'Asset'} · Payout: <b style="color:var(--green)">${a.payout}%</b></div>
      </div>
      <div style="text-align:right">
        ${badge}
        ${isCur ? '<div style="font-size:9px;color:var(--green);font-weight:800;margin-top:2px">AKTIF</div>' : ''}
      </div>
    </div>`;
  }).join('');
}

function selectPair(ric) {
  closePairModal();
  fetch('/api/set_pair', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({pair: ric})
  }).then(r => r.json()).then(d => {
    if (d.ok) {
      showToast(`⚡ Pair diubah ke ${ric}`, 'info');
      const pv = document.getElementById('pair-val');
      if (pv) pv.textContent = ric;
      const cp = document.getElementById('chart-pair');
      if (cp) cp.textContent = ric;
      const sel = document.getElementById('inp-pair');
      if (sel) sel.value = ric;
    }
  });
}

function onPairDropdownChange() {
  const ric = document.getElementById('inp-pair').value;
  if (ric) selectPair(ric);
}

function loadBrokerAssets(forceRefresh = false) {
  const hint = document.getElementById('asset-count-hint');
  if (hint) hint.textContent = 'Memuat aset resmi broker...';
  if (forceRefresh) {
    fetch('/api/refresh_assets', {method: 'POST'});
  }
  fetch('/api/assets')
    .then(r => r.json())
    .then(assets => {
      if (assets && assets.length) {
        brokerAssets = assets;
        const cur = (state && state.pair) || 'Z-CRY/IDX';
        const turboCount = assets.filter(a => a.is_turbo).length;
        if (hint) hint.innerHTML = `✅ <b>${assets.length} Aset</b> termuat (${turboCount} Turbo aktif) dari broker!`;

        // Update dropdown #inp-pair
        const sel = document.getElementById('inp-pair');
        if (sel) {
          const byCat = {};
          assets.forEach(a => {
            const c = a.category || 'Lainnya';
            if (!byCat[c]) byCat[c] = [];
            byCat[c].push(a);
          });
          let html = '';
          for (const [cat, items] of Object.entries(byCat)) {
            html += `<optgroup label="${cat}">`;
            items.forEach(a => {
              const tag = a.is_turbo ? ` · ${a.payout}%` : ' (Std)';
              html += `<option value="${a.ric}" ${a.ric === cur ? 'selected' : ''}>${a.name} (${a.ric}${tag})</option>`;
            });
            html += `</optgroup>`;
          }
          sel.innerHTML = html;
          sel.value = cur;
        }

        renderPairModalList();
        renderMultiPairChecklist();
        if (forceRefresh) showToast(`✅ ${assets.length} aset broker berhasil dimuat!`, 'info');
      }
    })
    .catch(() => {
      if (hint) hint.textContent = 'Gagal memuat aset otomatis (Gunakan daftar bawaan).';
    });
}

function onMMModeChange() {
  const mode = document.getElementById('inp-mm-mode').value;
  const showParlay = (mode === 'PARLAY' || mode === 'HYBRID');
  const showMart   = (mode === 'MARTINGALE' || mode === 'HYBRID');
  const showHybrid = (mode === 'HYBRID');

  document.getElementById('sec-parlay').style.display     = showParlay ? 'block' : 'none';
  document.getElementById('sec-martingale').style.display = showMart   ? 'block' : 'none';
  const hInfo = document.getElementById('sec-hybrid-info');
  if (hInfo) hInfo.style.display = showHybrid ? 'block' : 'none';

  updateMMPreview();
}

function updateMMPreview() {
  const mode = document.getElementById('inp-mm-mode').value;
  const base = parseFloat(document.getElementById('inp-base-bet').value) || 14000;

  // Pratinjau Parlay jika mode PARLAY atau HYBRID
  if (mode === 'PARLAY' || mode === 'HYBRID') {
    const steps = parseInt(document.getElementById('inp-parlay-steps').value) || 2;
    const payout = (parseFloat(document.getElementById('inp-parlay-payout').value) || 82) / 100.0;

    let html = '';
    let bet = base;
    let totalProfit = 0;
    for (let i = 1; i <= steps; i++) {
      const profit = bet * payout;
      totalProfit += profit;
      const isLast = (i === steps);
      html += `<div style="display:flex;justify-content:space-between;margin-bottom:4px;color:${i===1?'#87b2ff':'#38D4A1'}">
        <span><b>Langkah ${i}</b> ${i===1?'(OP Awal)':`(Compound Lv ${i-1})`}: Bet <b>Rp ${Math.round(bet).toLocaleString('id-ID')}</b></span>
        <span>Untung: +Rp ${Math.round(profit).toLocaleString('id-ID')}</span>
      </div>`;
      if (isLast) {
        html += `<div style="margin-top:6px;padding-top:6px;border-top:1px dashed #23344d;display:flex;justify-content:space-between;color:var(--gold);font-weight:800">
          <span>🏆 Total Profit 1 Siklus:</span>
          <span>Rp ${Math.round(totalProfit).toLocaleString('id-ID')} (Selesai -> Reset ke OP Awal)</span>
        </div>`;
      }
      bet = bet + profit;
    }
    const box = document.getElementById('parlay-preview-box');
    if (box) box.innerHTML = html;
  }

  // Pratinjau Martingale jika mode MARTINGALE atau HYBRID
  if (mode === 'MARTINGALE' || mode === 'HYBRID') {
    const mult = parseFloat(document.getElementById('inp-mart-mult').value) || 2.5;
    const levels = parseInt(document.getElementById('inp-mart-levels').value) || 5;

    let html = '';
    let val = base;
    let autoLadder = [];
    for (let l = 0; l < levels; l++) {
      const rounded = Math.round(val);
      autoLadder.push(rounded);
      html += `<div style="display:flex;justify-content:space-between;margin-bottom:3px;color:${l===0?'#fff':'#ff8899'}">
        <span><b>Level ${l}</b> ${l===0?'(OP Awal)':`(Kompensasi ${l})`}:</span>
        <span style="font-family:monospace;font-weight:800">Rp ${rounded.toLocaleString('id-ID')}</span>
      </div>`;
      val *= mult;
    }
    const box = document.getElementById('martingale-preview-box');
    if (box) box.innerHTML = html;

    // Otomatis sinkronkan nilai ke input Daftar Ladder Kompensasi
    if (!ladderManualOverride) {
      const ladInput = document.getElementById('inp-mart-ladder');
      if (ladInput && document.activeElement !== ladInput) {
        ladInput.value = autoLadder.join(', ');
      }
    }
  }
}

let ladderManualOverride = false;

function onMartParamChange() {
  ladderManualOverride = false;
  updateMMPreview();
}

function toggleAutoPayout(enabled) {
  const inp = document.getElementById('inp-parlay-payout');
  if (enabled && state.broker_payout_pct) {
    inp.value = state.broker_payout_pct;
  }
  updateMMPreview();
}

function onPayoutManualInput() {
  const chk = document.getElementById('chk-auto-payout');
  if (chk) chk.checked = false;
  updateMMPreview();
}

function recalcMartingaleLadder() {
  ladderManualOverride = false;
  const base = parseFloat(document.getElementById('inp-base-bet').value) || 14000;
  const mult = parseFloat(document.getElementById('inp-mart-mult').value) || 2.5;
  const levels = parseInt(document.getElementById('inp-mart-levels').value) || 5;
  let ladder = [];
  let val = base;
  for (let l = 0; l < levels; l++) {
    ladder.push(Math.round(val));
    val *= mult;
  }
  document.getElementById('inp-mart-ladder').value = ladder.join(', ');
  updateMMPreview();
  showToast('🔄 Ladder kompensasi disinkronkan!', 'info');
}

function saveMMSettings() {
  const mm_mode = document.getElementById('inp-mm-mode').value;
  const base_bet = parseFloat(document.getElementById('inp-base-bet').value) || 14000;
  const parlay_steps = parseInt(document.getElementById('inp-parlay-steps').value) || 2;
  const parlay_payout = parseFloat(document.getElementById('inp-parlay-payout').value) || 82;
  const mart_mult = parseFloat(document.getElementById('inp-mart-mult').value) || 2.5;
  const mart_levels = parseInt(document.getElementById('inp-mart-levels').value) || 5;
  const ladderStr = document.getElementById('inp-mart-ladder').value;
  const ladder = ladderStr.split(',').map(s => parseInt(s.trim())).filter(n => !isNaN(n) && n > 0);
  const tp = parseFloat(document.getElementById('inp-tp').value) || 500000;
  const sl = parseFloat(document.getElementById('inp-sl').value) || 250000;
  const auto_order = document.getElementById('inp-auto-order').value === 'true';
  const order_expiry_seconds = parseInt(document.getElementById('inp-order-expiry') ? document.getElementById('inp-order-expiry').value : 0) || 0;
  const auto_payout_sync = document.getElementById('chk-auto-payout') ? document.getElementById('chk-auto-payout').checked : true;
  const auto_split_enabled = document.getElementById('chk-auto-split') ? document.getElementById('chk-auto-split').checked : true;
  const max_bet_per_order = parseInt(document.getElementById('inp-max-bet-order') ? document.getElementById('inp-max-bet-order').value : 72000000) || 72000000;
  const split_mode = document.getElementById('inp-split-mode') ? document.getElementById('inp-split-mode').value : 'MAX_FIRST';

  fetch('/api/set_mm_settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      mm_mode,
      base_bet,
      parlay_target_steps: parlay_steps,
      parlay_payout_pct: parlay_payout,
      auto_payout_sync: auto_payout_sync,
      martingale_multiplier: mart_mult,
      martingale_max_level: mart_levels,
      martingale_ladder: ladder.length ? ladder : null,
      tp_target: tp,
      sl_amount: sl,
      auto_order_enabled: auto_order,
      order_expiry_seconds: order_expiry_seconds,
      auto_split_enabled: auto_split_enabled,
      max_bet_per_order: max_bet_per_order,
      split_mode: split_mode
    })
  }).then(r => r.json()).then(d => {
    if (d.ok) {
      showToast('✅ Pengaturan Money Management berhasil disimpan!', 'info');
    } else {
      showToast('❌ Gagal menyimpan pengaturan', 'loss');
    }
  });
}

function resetMMSession() {
  if (!confirm('Reset profit/loss sesi dan kembali ke langkah awal?')) return;
  fetch('/api/reset_mm', {method: 'POST'}).then(r => r.json()).then(d => {
    showToast('↺ Sesi Money Management direset ke awal!', 'info');
  });
}

setTimeout(updateMMPreview, 300);

function exportCSV() {
  fetch('/api/export_csv', {method:'POST'}).then(r => r.json()).then(d => {
    if (d.ok) showToast(`📊 Ekspor: ${d.filename} (${d.count} sinyal)`, 'info', 5000);
    else showToast('❌ Ekspor gagal', 'loss');
  });
}

// ── Multi-Pair Checklist ───────────────────────────────────────────────────
let _mpFiltered = []; // current filtered list

function renderMultiPairChecklist() {
  const q = (document.getElementById('mp-search') || {}).value || '';
  const cat = (document.getElementById('mp-cat-filter') || {}).value || '';
  const onlyOpen = (document.getElementById('mp-only-open') || {}).checked !== false;
  const el = document.getElementById('multi-asset-checklist');
  if (!el) return;
  if (!brokerAssets || !brokerAssets.length) {
    el.innerHTML = '<div style="text-align:center;color:var(--dim);font-size:11px;padding:20px">Memuat daftar aset dari broker...</div>';
    return;
  }
  const totalOpen = brokerAssets.filter(a => a.is_open).length;
  const countEl = document.getElementById('mp-open-count');
  if (countEl) countEl.textContent = `${totalOpen} aset buka`;

  _mpFiltered = brokerAssets.filter(a => {
    const matchQ = !q || a.ric.toLowerCase().includes(q.toLowerCase()) || a.name.toLowerCase().includes(q.toLowerCase());
    const matchCat = !cat || (a.category||'').toLowerCase().includes(cat.toLowerCase()) || (a.name||'').toLowerCase().includes(cat.toLowerCase());
    const matchOpen = !onlyOpen || a.is_open;
    return matchQ && matchCat && matchOpen;
  });
  if (!_mpFiltered.length) {
    el.innerHTML = '<div style="text-align:center;color:var(--dim);font-size:11px;padding:20px">Tidak ada aset yang cocok</div>';
    return;
  }
  el.innerHTML = _mpFiltered.map(a => {
    const isTurbo = a.is_turbo || a.turbo;
    const isOpen = a.is_open;
    const chk = document.querySelector(`#multi-asset-checklist input[value="${a.ric}"]`);
    const checked = chk ? chk.checked : false;
    const opacity = isOpen ? '1' : '0.45';
    const statusBadge = isOpen ?
      `<span style="font-size:8px;background:rgba(56,212,161,0.18);color:var(--green);border-radius:3px;padding:1px 4px;font-weight:700">🟢 BUKA</span>` :
      `<span style="font-size:8px;background:rgba(225,28,64,0.18);color:var(--red);border-radius:3px;padding:1px 4px;font-weight:700">🔴 TUTUP</span>`;
    return `<label style="display:flex;align-items:center;gap:7px;padding:5px 4px;border-bottom:1px solid rgba(255,255,255,0.04);cursor:pointer;font-size:11px;opacity:${opacity}" title="${a.name} ${isOpen?'(Pasar Buka)':'(Pasar Tutup)'}">
      <input type="checkbox" value="${a.ric}" onchange="updateMpCounter()" ${checked?'checked':''} style="accent-color:var(--cyan);width:14px;height:14px;flex-shrink:0">
      <span style="flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">
        <span style="font-weight:700;color:var(--txt)">${a.ric}</span>
        <span style="color:var(--dim);font-size:10px;margin-left:4px">${a.name}</span>
      </span>
      <span style="display:flex;gap:3px;flex-shrink:0;align-items:center">
        ${statusBadge}
        ${isTurbo ? '<span style="font-size:8px;background:rgba(0,200,255,0.15);color:var(--cyan);border-radius:3px;padding:1px 4px">T</span>' : ''}
        <span style="font-size:8px;background:rgba(255,215,0,0.12);color:var(--gold);border-radius:3px;padding:1px 4px">${a.payout||0}%</span>
      </span>
    </label>`;
  }).join('');
  updateMpCounter();
}

function filterMultiPairList() {
  renderMultiPairChecklist();
}

function updateMpCounter() {
  const checkboxes = document.querySelectorAll('#multi-asset-checklist input[type="checkbox"]');
  const count = Array.from(checkboxes).filter(c => c.checked).length;
  const counter = document.getElementById('mp-counter');
  const warn = document.getElementById('mp-warn');
  if (counter) counter.textContent = `${count} aset dipilih`;
  if (warn) warn.style.display = count > 20 ? 'block' : 'none';
}

function selectAllTurbo() {
  const checkboxes = document.querySelectorAll('#multi-asset-checklist input[type="checkbox"]');
  checkboxes.forEach(cb => {
    const asset = brokerAssets.find(a => a.ric === cb.value);
    cb.checked = asset ? ((asset.is_turbo || asset.turbo) && asset.is_open) : false;
  });
  updateMpCounter();
  showToast('✅ Dipilih semua aset turbo yang sedang buka', 'info');
}

function selectTopN(n) {
  // Sort by payout desc, pick top N yang SEDANG BUKA dan TURBO
  const topRics = [...brokerAssets]
    .filter(a => (a.is_turbo || a.turbo) && a.is_open)
    .sort((a,b) => (b.payout||0) - (a.payout||0))
    .slice(0, n)
    .map(a => a.ric);
  const checkboxes = document.querySelectorAll('#multi-asset-checklist input[type="checkbox"]');
  checkboxes.forEach(cb => { cb.checked = topRics.includes(cb.value); });
  updateMpCounter();
  if (topRics.length) showToast(`🟢 Dipilih ${topRics.length} aset pasar buka teraktif`, 'info');
}

function clearMultiPairs() {
  document.querySelectorAll('#multi-asset-checklist input[type="checkbox"]').forEach(cb => cb.checked = false);
  updateMpCounter();
}

function saveMultiPairs() {
  const checkboxes = document.querySelectorAll('#multi-asset-checklist input[type="checkbox"]:checked');
  const pairs = Array.from(checkboxes).map(cb => cb.value);
  if (!pairs.length) { showToast('⚠️ Pilih minimal 1 aset', 'info'); return; }
  fetch('/api/set_multi_pairs', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({pairs, enabled: true})
  }).then(r => r.json()).then(d => {
    showToast(d.msg || `📡 ${pairs.length} pair diaktifkan`, 'info');
  });
}

function autoLoginConnect() {
  const broker   = document.getElementById('inp-broker').value;
  const email    = document.getElementById('inp-auto-email').value.trim();
  const password = document.getElementById('inp-auto-pass').value.trim();
  const pair     = document.getElementById('inp-pair').value;

  if (!email || !password) {
    alert('Email dan password wajib diisi!');
    return;
  }
  document.getElementById('conn-status-box').textContent = 'Melakukan login ke ' + broker + '...';

  fetch('/api/auto_login', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({broker, email, password, pair})
  }).then(r => r.json()).then(d => {
    document.getElementById('conn-status-box').textContent = (d.ok ? '✅ ' : '❌ ') + (d.msg || '');
    if (d.ok) {
      if (d.authtoken) document.getElementById('inp-authtoken').value = d.authtoken;
      if (d.device_id) document.getElementById('inp-deviceid').value = d.device_id;
      if (d.user_id)   document.getElementById('inp-userid').value = d.user_id;
    }
  }).catch(e => {
    document.getElementById('conn-status-box').textContent = 'Error: ' + e;
  });
}

function connectLive() {
  const broker    = document.getElementById('inp-broker').value;
  const authtoken = document.getElementById('inp-authtoken').value.trim();
  const device_id = document.getElementById('inp-deviceid').value.trim();
  const pair      = document.getElementById('inp-pair').value;
  const user_id   = document.getElementById('inp-userid').value.trim();
  const email     = document.getElementById('inp-email').value.trim();

  if (!authtoken) { alert('authtoken wajib diisi!'); return; }
  if (!device_id) { alert('device_id wajib diisi!');  return; }

  document.getElementById('conn-status-box').textContent = 'Menghubungkan...';

  fetch('/api/connect_live', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({broker, authtoken, device_id, pair, user_id, email})
  }).then(r => r.json()).then(d => {
    document.getElementById('conn-status-box').textContent =
      (d.ok ? 'OK · ' : 'ERROR · ') + (d.msg||'');
  });
}

function disconnectLive() {
  fetch('/api/disconnect_live', {method:'POST'}).then(() => {
    document.getElementById('conn-status-box').textContent = 'Kembali ke Simulator';
  });
}

function changeTab(tab) {
  currentTab = tab;
  const tabMap = {
    dashboard: {view:'view-dashboard', nav:'tab-dash', top:'top-tab-dash'},
    history:   {view:'view-hist',      nav:'tab-hist', top:'top-tab-hist'},
    settings:  {view:'view-sett',      nav:'tab-sett', top:'top-tab-sett'},
    multi:     {view:'view-multi',     nav:'tab-multi', top:'top-tab-multi'},
  };
  Object.entries(tabMap).forEach(([t, ids]) => {
    document.getElementById(ids.view).className = 'view-content ' + (t === tab ? 'active' : '');
    document.getElementById(ids.nav).className  = 'nav-item '     + (t === tab ? 'active' : '');
    const topEl = document.getElementById(ids.top);
    if (topEl) topEl.className = 'top-nav-btn ' + (t === tab ? 'active' : '');
  });
  // Refresh multi-pair checklist when opening settings tab
  if (tab === 'settings' || tab === 'multi') {
    if (brokerAssets && brokerAssets.length) renderMultiPairChecklist();
  }
}

// Muat kredensial otomatis saat halaman dibuka
async function loadAutoCredentials() {
  try {
    const r = await fetch('/api/credentials');
    const d = await r.json();
    if (d.authtoken) document.getElementById('inp-authtoken').value = d.authtoken;
    if (d.device_id) document.getElementById('inp-deviceid').value  = d.device_id;
    if (d.user_id)   document.getElementById('inp-userid').value    = d.user_id;
    if (d.email) {
      document.getElementById('inp-email').value      = d.email;
      const autoEmail = document.getElementById('inp-auto-email');
      if (autoEmail) autoEmail.value = d.email;
    }
    if (d.broker) {
      const bSel = document.getElementById('inp-broker');
      if (bSel) bSel.value = d.broker;
    }
    const sb = document.getElementById('conn-status-box');
    if (sb && (d.authtoken || d.logged_in)) {
      sb.textContent = '✅ Akun terhubung otomatis dari sesi tersimpan!';
    }
  } catch(e) {}
}
loadAutoCredentials();
setTimeout(loadBrokerAssets, 500);

// ── Telegram Settings Helpers ──────────────────────────────────────────────
async function loadTelegramSettings() {
  try {
    const r = await fetch('/api/telegram_status');
    const d = await r.json();
    const en = document.getElementById('inp-tg-enabled');
    const pl = document.getElementById('inp-tg-polling');
    const cid = document.getElementById('inp-tg-chatid');
    const hint = document.getElementById('tg-token-hint');
    if (en) en.value = d.telegram_enabled ? 'true' : 'false';
    if (pl) pl.value = d.telegram_polling ? 'true' : 'false';
    if (cid && d.telegram_chat_id) cid.value = d.telegram_chat_id;
    if (hint) hint.textContent = d.telegram_token_masked ? `(tersimpan: ${d.telegram_token_masked})` : '(belum ada)';
    const setChk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = !!v; };
    setChk('chk-tg-signal', d.tg_on_signal);
    setChk('chk-tg-order', d.tg_on_order);
    setChk('chk-tg-reject', d.tg_on_reject);
    setChk('chk-tg-result', d.tg_on_result);
    setChk('chk-tg-tpsl', d.tg_on_tpsl);
    setChk('chk-tg-status', d.tg_on_status);
    setChk('chk-tg-sig-listener', d.tg_signal_listener);
    const sigChats = document.getElementById('inp-tg-sig-chats');
    if (sigChats && typeof d.tg_signal_chat_ids === 'string') sigChats.value = d.tg_signal_chat_ids;
    const minExp = document.getElementById('inp-tg-min-exp');
    if (minExp && d.tg_signal_min_expiry) minExp.value = d.tg_signal_min_expiry;
    const maxAge = document.getElementById('inp-tg-max-age');
    if (maxAge && d.tg_signal_max_age) maxAge.value = d.tg_signal_max_age;
    const relayHint = document.getElementById('tg-relay-hint');
    if (relayHint) relayHint.textContent = d.tg_relay_secret_masked ? `(tersimpan: ${d.tg_relay_secret_masked})` : '(opsional)';
    const box = document.getElementById('tg-status-box');
    if (box) {
      const uTxt = d.bot_username ? ` | Bot: @${d.bot_username}` : '';
      const errTxt = d.last_error ? ` | Error: ${d.last_error}` : '';
      box.textContent = `Status: ${d.telegram_enabled ? 'AKTIF' : 'OFF'}${uTxt} | Terkirim: ${d.sent_count || 0} | Gagal: ${d.failed_count || 0} | Sinyal Masuk: ${d.signals_received_count || 0} | Queue: ${d.queue_size || 0}${d.polling_active ? ' | Remote 2-Arah: ON' : ''}${errTxt}`;
    }
  } catch (e) {}
}

async function saveTelegramSettings() {
  const payload = {
    telegram_enabled: document.getElementById('inp-tg-enabled').value === 'true',
    telegram_polling: document.getElementById('inp-tg-polling').value === 'true',
    telegram_bot_token: document.getElementById('inp-tg-token').value.trim(),
    telegram_chat_id: document.getElementById('inp-tg-chatid').value.trim(),
    tg_on_signal: document.getElementById('chk-tg-signal').checked,
    tg_on_order: document.getElementById('chk-tg-order').checked,
    tg_on_reject: document.getElementById('chk-tg-reject').checked,
    tg_on_result: document.getElementById('chk-tg-result').checked,
    tg_on_tpsl: document.getElementById('chk-tg-tpsl').checked,
    tg_on_status: document.getElementById('chk-tg-status').checked,
    tg_signal_listener: document.getElementById('chk-tg-sig-listener').checked,
    tg_signal_chat_ids: document.getElementById('inp-tg-sig-chats').value.trim(),
    tg_signal_min_expiry: parseInt(document.getElementById('inp-tg-min-exp').value, 10) || 60,
    tg_signal_max_age: parseInt(document.getElementById('inp-tg-max-age').value, 10) || 15,
    tg_relay_secret: document.getElementById('inp-tg-relay-secret').value.trim(),
  };
  const r = await fetch('/api/telegram_config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  const d = await r.json();
  if (d.ok) {
    document.getElementById('inp-tg-token').value = '';
    document.getElementById('inp-tg-relay-secret').value = '';
    showToast('✈️ Pengaturan Telegram disimpan!', 'info');
    loadTelegramSettings();
  } else {
    showToast('❌ Gagal simpan Telegram: ' + (d.error || ''), 'loss');
  }
}

async function testTelegramConnection() {
  const box = document.getElementById('tg-status-box');
  if (box) box.textContent = '⏳ Mengirim pesan uji ke Telegram...';
  const payload = {
    telegram_bot_token: document.getElementById('inp-tg-token').value.trim(),
    telegram_chat_id: document.getElementById('inp-tg-chatid').value.trim(),
  };
  const r = await fetch('/api/telegram_test', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  const d = await r.json();
  if (d.ok) {
    showToast(`✅ Pesan test terkirim${d.bot_username ? ' (@' + d.bot_username + ')' : ''}!`, 'info');
    if (box) box.textContent = `✅ Test berhasil!${d.bot_username ? ' Bot: @' + d.bot_username : ''}`;
    loadTelegramSettings();
  } else {
    showToast('❌ Test Telegram gagal: ' + (d.error || ''), 'loss', 5000);
    if (box) box.textContent = '❌ Test gagal: ' + (d.error || 'Unknown error');
  }
}

async function clearTelegramToken() {
  if (!confirm('Hapus Bot Token Telegram yang tersimpan?')) return;
  const r = await fetch('/api/telegram_config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({clear_token: true, telegram_enabled: false}),
  });
  const d = await r.json();
  if (d.ok) {
    document.getElementById('inp-tg-token').value = '';
    showToast('🗑️ Token Telegram dihapus', 'info');
    loadTelegramSettings();
  }
}
loadTelegramSettings();
</script>
</body>
</html>
"""

PAIRS = ['Z-CRY/IDX', 'Z-CRY/IDX-OTC', 'EURUSD-OTC', 'GBPUSD-OTC']


def fetch_broker_deals_history(acc_type: str = 'demo') -> list:
    """Ambil riwayat order resmi langsung dari broker Binomo/Stockity."""
    token = app_state.get('authtoken', '')
    dev_id = app_state.get('device_id', '')
    if not token or not dev_id:
        return []
    try:
        api_dom = 'stockity.com' if app_state.get('broker') == 'Stockity' else 'binomo5.com'
        url = f"https://api.{api_dom}/bo-deals-history/v3/deals/trade?type={acc_type.lower()}&locale=en"
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(
            url,
            headers={
                'authorization-token': token,
                'device-id':           dev_id,
                'device-type':         'web',
                'User-Agent':          'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Accept':              'application/json',
            }
        )
        with urllib.request.urlopen(req, context=ssl_ctx, timeout=5) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
            raw_deals = data.get('data', {}).get('standard_trade_deals', [])

            # Auto-detect payment_rate dari broker untuk pair aktif
            for d in raw_deals[:15]:
                rate = d.get('payment_rate')
                if rate and float(rate) > 0:
                    pair_name = d.get('asset_ric', '')
                    current_pair = app_state.get('pair', '')
                    if not pair_name or pair_name == current_pair:
                        with lock:
                            app_state['broker_payout_pct'] = float(rate)
                            if app_state.get('auto_payout_sync', True):
                                app_state['parlay_payout_pct'] = float(rate)
                        break

            orders = []
            for d in raw_deals[:35]:
                amt = float(d.get('amount') or d.get('bet') or 0) / 100.0
                win_val = float(d.get('win') or 0) / 100.0
                st = str(d.get('status', '')).lower()
                if st == 'won':
                    profit = win_val - amt
                    st_text = 'WIN'
                elif st == 'lost':
                    profit = -amt
                    st_text = 'LOSE'
                elif st == 'open':
                    profit = 0
                    st_text = 'RUNNING'
                else:
                    profit = 0
                    st_text = 'DRAW'

                created_str = d.get('created_at', '')
                time_str = ''
                if created_str:
                    try:
                        dt = datetime.datetime.fromisoformat(created_str.replace('Z', '+00:00'))
                        local_dt = dt.astimezone()
                        time_str = local_dt.strftime('%H:%M:%S')
                    except Exception:
                        time_str = created_str[:19].replace('T', ' ')

                trend = str(d.get('trend', '')).lower()
                direction = 'BUY' if trend == 'call' else 'SELL'

                orders.append({
                    'deal_id':   d.get('uuid'),
                    'timestamp': time_str,
                    'direction': direction,
                    'amount':    int(round(amt)),
                    'pair':      d.get('asset_ric', 'Z-CRY/IDX'),
                    'pattern':   'AUTO',
                    'ok':        True,
                    'status':    st_text,
                    'profit':    profit,
                })
            return orders
    except Exception:
        return []


def fetch_broker_assets_list(broker=None, authtoken=None, device_id=None) -> list:
    """Ambil daftar resmi 150 aset broker langsung dari API bo-assets/v6/assets."""
    global PAIRS
    if not broker:
        broker = app_state.get('broker', 'Binomo')
    if not authtoken:
        authtoken = app_state.get('authtoken', '')
    if not device_id:
        device_id = app_state.get('device_id', '')

    domain = 'stockity1.id' if str(broker).lower() == 'stockity' else 'binomo5.com'
    url = f"https://api.{domain}/bo-assets/v6/assets?locale=id"
    headers = {
        'authorization-token': authtoken,
        'device-id': device_id,
        'device-type': 'web',
        'Cookie': f'authtoken={authtoken}; device_id={device_id}',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'application/json'
    }

    try:
        ctx = ssl._create_unverified_context()
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, context=ctx, timeout=8) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            raw_assets = data.get('data', {}).get('assets', [])

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        day_str = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'][now_utc.weekday()]
        now_hm = now_utc.strftime('%H:%M')

        parsed = []
        turbo_rics = []
        for a in raw_assets:
            ric = a.get('ric', '')
            if not ric:
                continue
            name = a.get('name', ric)
            cat = a.get('type_name', 'Lainnya')
            ftt = a.get('trading_tools_settings', {}).get('ftt', {})
            types = ftt.get('enabled_trading_types', [])
            is_turbo = 'turbo' in types
            rate = float(ftt.get('base_payment_rate_turbo') or ftt.get('base_payment_rate_standard') or 0)

            sched = ftt.get('schedule', {}).get(day_str, [])
            is_open = any(len(w) == 2 and w[0] <= now_hm < w[1] for w in sched)

            user_statuses = ftt.get('user_statuses', {})
            user_allowed = any(s.get('active', False) for s in user_statuses.values()) if user_statuses else True

            item = {
                'ric': ric,
                'name': name,
                'category': cat,
                'is_turbo': is_turbo,
                'turbo': is_turbo,
                'active': is_open and user_allowed,
                'is_open': is_open,
                'payout': rate
            }
            parsed.append(item)
            if is_turbo and is_open:
                turbo_rics.append(ric)

        # Urutkan: Aset yang sedang BUKA dahulu, lalu Turbo, lalu payout tertinggi, lalu nama
        parsed.sort(key=lambda x: (not x['is_open'], not x['is_turbo'], -x['payout'], x['name']))

        with lock:
            app_state['available_assets'] = parsed
            if turbo_rics:
                PAIRS = turbo_rics

        print(f"[+] Sinkronisasi {len(parsed)} aset resmi broker berhasil ({len(turbo_rics)} Turbo).")
        return parsed
    except Exception as e:
        print(f"[-] Gagal fetch broker assets: {e}")
        return app_state.get('available_assets', [])


# ══════════════════════════════════════════════════════════════════════════════
#  HTTP Handler
# ══════════════════════════════════════════════════════════════════════════════
class DashboardHandler(BaseHTTPRequestHandler):
    def _send_json(self, data, code=200):
        body = json.dumps(data).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def do_GET(self):
        if self.path == '/' or self.path == '/index.html':
            body = DASHBOARD_HTML.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif self.path == '/logo.png':
            logo_path = os.path.join(BASE_DIR, 'logo.png')
            if not os.path.exists(logo_path):
                # Fallback jika di internal Android storage
                logo_path = os.path.join(os.environ.get('ANDROID_FILES_DIR', BASE_DIR), 'logo.png')
            if os.path.exists(logo_path):
                with open(logo_path, 'rb') as f:
                    logo_bytes = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'image/png')
                self.send_header('Content-Length', str(len(logo_bytes)))
                self.send_header('Cache-Control', 'public, max-age=86400')
                self.end_headers()
                self.wfile.write(logo_bytes)
            else:
                self.send_response(404)
                self.end_headers()

        elif self.path == '/api/state':
            with lock:
                data = {k: v for k, v in app_state.items()
                        if k not in ('authtoken', 'device_id', 'telegram_bot_token', 'tg_relay_secret')}  # Jangan expose credentials
                data['telegram_configured'] = bool(str(app_state.get('telegram_bot_token', '')).strip() and str(app_state.get('telegram_chat_id', '')).strip())
                data['telegram_polling_active'] = bool(_telegram.polling_active)
            self._send_json(data)

        elif self.path == '/api/telegram_status':
            self._send_json(_telegram.get_status())

        elif self.path == '/api/multi_state':
            with lock:
                self._send_json(app_state.get('pairs_data', {}))

        elif self.path == '/api/orders_history':
            acc_type = app_state.get('wallet', 'DEMO').lower()
            broker_deals = fetch_broker_deals_history(acc_type)
            with lock:
                local_orders = [
                    o for o in app_state.get('orders_history', [])
                    if o.get('status') in ('RUNNING', 'REJECTED')
                ][:15]
            known_ids = {o.get('deal_id') for o in broker_deals if o.get('deal_id')}
            combined = [o for o in local_orders if not o.get('deal_id') or o.get('deal_id') not in known_ids] + broker_deals
            self._send_json(combined)

        elif self.path == '/api/credentials':
            cfg = load_session_config()
            with lock:
                self._send_json({
                    'authtoken': app_state.get('authtoken', '') or cfg.get('authtoken', ''),
                    'device_id': app_state.get('device_id', '') or cfg.get('device_id', ''),
                    'user_id':   app_state.get('user_id', '') or cfg.get('user_id', ''),
                    'email':     app_state.get('email', '') or cfg.get('email', ''),
                    'broker':    app_state.get('broker', 'Binomo') or cfg.get('broker', 'Binomo'),
                    'logged_in': bool(app_state.get('logged_in') or cfg.get('authtoken')),
                })

        elif self.path == '/api/assets':
            assets = app_state.get('available_assets', [])
            if not assets and app_state.get('authtoken'):
                assets = fetch_broker_assets_list()
            self._send_json(assets)

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        path = self.path.split('?')[0]
        query = {}
        if '?' in self.path:
            query = parse_qs(self.path.split('?', 1)[1])

        # Read body jika ada
        body = {}
        clen = int(self.headers.get('Content-Length', 0))
        if clen > 0:
            try:
                body = json.loads(self.rfile.read(clen))
            except Exception:
                body = {}

        # ── Setiap handler mengambil lock SENDIRI (granular) ───────────────
        # Ini mencegah satu request blocking semua request lain
        if path == '/api/toggle_bot':
            with lock:
                action = body.get('action')
                if action == 'start' or body.get('running') is True:
                    app_state['bot_running'] = True
                elif action == 'stop' or body.get('running') is False:
                    app_state['bot_running'] = False
                else:
                    app_state['bot_running'] = not app_state['bot_running']

                if not app_state['bot_running']:
                    app_state['last_signal'] = None
                    app_state['active_order_running'] = False
                if app_state['bot_running']:
                    app_state['tp_hit'] = False
                    app_state['sl_hit'] = False
                result = {'ok': True, 'bot_running': app_state['bot_running']}
            _telegram.notify_system(
                '▶️ Bot Diaktifkan (START)' if result['bot_running'] else '⏹ Bot Dihentikan (STOP)',
                f"Pair: {app_state.get('pair')} | Strategi: {app_state.get('strategy')} | Wallet: {app_state.get('wallet')}",
            )
            self._send_json(result)
            return

        # ── Gunakan blok if/elif tanpa satu with lock global ──────────────
        elif path == '/api/reset':
            with lock:
                app_state['bot_running'] = False
                app_state['active_order_running'] = False
                app_state['signals_history'].clear()
                app_state['last_signal'] = None
                app_state['tick_count']  = 0
                app_state['session_profit'] = 0.0
                app_state['session_loss']   = 0.0
                app_state['session_wins']   = 0
                app_state['session_losses'] = 0
                app_state['session_draws']  = 0
                app_state['current_ladder_idx'] = 0
                app_state['current_martingale_lvl'] = 0
                app_state['current_parlay_step'] = 0
                app_state['tp_hit'] = False
                app_state['sl_hit'] = False
                app_state['next_bet_amount'] = calculate_current_bet()
            try:
                android_bridge.reset()
                android_bridge.reset_pc()
                _b7pro_scanner.reset()
                _b7prox15m.reset()
                _b7pro_c5.reset()
                _b7pro_fractal.reset()
                _b7pro_dseconds.reset()
            except Exception:
                pass
            self._send_json({'ok': True})

        elif path == '/api/set_mm_settings':
            with lock:
                mm_mode = body.get('mm_mode', app_state.get('mm_mode', 'HYBRID'))
                base_bet = float(body.get('base_bet', app_state.get('base_bet', 14000)))
                parlay_steps = max(2, min(16, int(body.get('parlay_target_steps', app_state.get('parlay_target_steps', 2)))))
                parlay_payout = float(body.get('parlay_payout_pct', app_state.get('parlay_payout_pct', 82.0)))
                mart_mult = float(body.get('martingale_multiplier', app_state.get('martingale_multiplier', 2.5)))
                mart_levels = max(1, min(16, int(body.get('martingale_max_level', app_state.get('martingale_max_level', 5)))))
                custom_ladder = body.get('martingale_ladder')
                tp = float(body.get('tp_target', app_state.get('tp_target', 500000)))
                sl = float(body.get('sl_amount', app_state.get('sl_amount_ao', 250000)))
                auto_order = bool(body.get('auto_order_enabled', app_state.get('auto_order_enabled', False)))
                app_state['mm_mode'] = mm_mode
                app_state['base_bet'] = int(base_bet)
                app_state['bet_amount'] = int(base_bet)
                app_state['parlay_target_steps'] = parlay_steps
                auto_payout = bool(body.get('auto_payout_sync', app_state.get('auto_payout_sync', True)))
                app_state['auto_payout_sync'] = auto_payout
                if auto_payout:
                    app_state['parlay_payout_pct'] = float(app_state.get('broker_payout_pct', parlay_payout))
                else:
                    app_state['parlay_payout_pct'] = parlay_payout
                app_state['martingale_multiplier'] = mart_mult
                app_state['martingale_max_level'] = mart_levels
                if custom_ladder and isinstance(custom_ladder, list):
                    app_state['martingale_ladder'] = [int(x) for x in custom_ladder if int(x) > 0]
                else:
                    app_state['martingale_ladder'] = generate_martingale_ladder(int(base_bet), mart_mult, mart_levels)
                app_state['tp_target'] = tp
                app_state['sl_amount_ao'] = sl
                app_state['auto_order_enabled'] = auto_order
                order_expiry_seconds = int(body.get('order_expiry_seconds', app_state.get('order_expiry_seconds', 0)) or 0)
                if order_expiry_seconds not in VALID_EXPIRY_SECONDS:
                    order_expiry_seconds = 0
                app_state['order_expiry_seconds'] = order_expiry_seconds
                auto_split_enabled = bool(body.get('auto_split_enabled', app_state.get('auto_split_enabled', True)))
                max_bet_per_order = max(14000, int(body.get('max_bet_per_order', app_state.get('max_bet_per_order', 72000000))))
                split_mode = str(body.get('split_mode', app_state.get('split_mode', 'MAX_FIRST'))).upper()
                if split_mode not in ('MAX_FIRST', 'EQUAL'):
                    split_mode = 'MAX_FIRST'
                app_state['auto_split_enabled'] = auto_split_enabled
                app_state['max_bet_per_order'] = max_bet_per_order
                app_state['split_mode'] = split_mode
                app_state['current_martingale_lvl'] = 0
                app_state['current_parlay_step'] = 0
                app_state['active_order_running'] = False
                app_state['next_bet_amount'] = calculate_current_bet()
                result = {
                    'ok': True,
                    'msg': 'Pengaturan MM berhasil disimpan',
                    'mm_mode': app_state['mm_mode'],
                    'next_bet': app_state['next_bet_amount'],
                    'order_expiry_seconds': order_expiry_seconds,
                    'auto_split_enabled': auto_split_enabled,
                    'max_bet_per_order': max_bet_per_order,
                    'split_mode': split_mode
                }
            save_session_config({
                'order_expiry_seconds': order_expiry_seconds,
                'auto_split_enabled': auto_split_enabled,
                'max_bet_per_order': max_bet_per_order,
                'split_mode': split_mode
            })
            self._send_json(result)

        elif path == '/api/reset_mm':
            with lock:
                app_state['current_martingale_lvl'] = 0
                app_state['current_parlay_step'] = 0
                app_state['session_profit'] = 0.0
                app_state['session_loss'] = 0.0
                app_state['session_wins'] = 0
                app_state['session_losses'] = 0
                app_state['session_draws'] = 0
                app_state['tp_hit'] = False
                app_state['sl_hit'] = False
                app_state['next_bet_amount'] = calculate_current_bet()
            self._send_json({'ok': True, 'msg': 'Sesi MM direset'})

        elif path == '/api/switch_broker':
            with lock:
                app_state['broker'] = 'Stockity' if app_state['broker'] == 'Binomo' else 'Binomo'
                result = {'ok': True, 'broker': app_state['broker']}
            self._send_json(result)

        elif path == '/api/switch_strategy':
            with lock:
                strats = ['ADAPTIVE_PRO', 'B7PRO_SCANNER', 'B7PROX15M', 'B7PRO_C5', 'B7PRO_FRACTAL', 'B7PRO_DSECONDS', 'OPEN_PRICE_PATTERN', 'RANGE_REACTION', 'MT4_EXTERNAL']
                curr = app_state.get('strategy', 'ADAPTIVE_PRO')
                idx = strats.index(curr) if curr in strats else 0
                app_state['strategy'] = strats[(idx + 1) % len(strats)]
                result = {'ok': True, 'strategy': app_state['strategy']}
            _telegram.notify_system('🎯 Strategi Diubah', f"Strategi aktif: {result['strategy']}")
            self._send_json(result)

        elif path == '/api/set_language':
            req_lang = str(body.get('language') or '').strip().lower()
            with lock:
                if req_lang in ('id', 'en'):
                    lang = req_lang
                else:
                    lang = 'en' if app_state.get('language', 'id') == 'id' else 'id'
                app_state['language'] = lang
            save_session_config({'language': lang})
            self._send_json({'ok': True, 'language': lang})

        elif path == '/api/cycle_pair':
            with lock:
                idx = PAIRS.index(app_state['pair']) if app_state['pair'] in PAIRS else 0
                app_state['pair'] = PAIRS[(idx + 1) % len(PAIRS)]
                result = {'ok': True, 'pair': app_state['pair']}
            self._send_json(result)

        elif path == '/api/set_pair':
            new_pair = body.get('pair', '').strip()
            if new_pair:
                with lock:
                    app_state['pair'] = new_pair
                    app_state['last_ordered_candle'] = None
                    app_state['ticks_history'].clear()
                    for a in app_state.get('available_assets', []):
                        if a.get('ric') == new_pair and a.get('payout'):
                            app_state['broker_payout_pct'] = float(a['payout'])
                            if app_state.get('auto_payout_sync', True):
                                app_state['parlay_payout_pct'] = float(a['payout'])
                            break
                    _feed_mode = app_state.get('feed_mode')
                    _auth = app_state.get('authtoken')
                    _broker = app_state.get('broker')
                    _dev_id = app_state.get('device_id')
                    _payout = app_state.get('broker_payout_pct', 82.0)
                if _feed_mode == 'LIVE' and _auth:
                    threading.Thread(target=lambda: start_live_feed(
                        _broker, _auth, _dev_id, new_pair
                    ), daemon=True).start()
                save_session_config({
                    'broker': _broker or 'Binomo',
                    'email': app_state.get('email', ''),
                    'authtoken': _auth or '',
                    'device_id': _dev_id or '',
                    'user_id': app_state.get('user_id', ''),
                    'pair': new_pair
                })
                self._send_json({'ok': True, 'pair': new_pair, 'payout': _payout})
            else:
                self._send_json({'ok': False, 'error': 'Pair kosong'})

        elif path == '/api/refresh_assets':
            threading.Thread(target=fetch_broker_assets_list, daemon=True).start()
            self._send_json({'ok': True, 'msg': 'Sinkronisasi aset broker dimulai'})

        elif path == '/api/set_wallet':
            val = str(query.get('val', ['DEMO'])[0]).upper()
            if val not in ('DEMO', 'REAL'):
                val = 'DEMO'
            with lock:
                app_state['wallet'] = val
                app_state['active_order_running'] = False
                _last_ordered_deals.clear()
                _bal_real = app_state['balance_real']
                _bal_demo = app_state['balance_demo']
                _broker = app_state.get('broker', 'Binomo')
                _auth = app_state.get('authtoken', '')
                _dev_id = app_state.get('device_id', '')
                _pair = app_state.get('pair', 'Z-CRY/IDX')
            save_session_config({'wallet': val})
            threading.Thread(target=refresh_balance, daemon=True).start()
            if _auth and _dev_id:
                try:
                    get_order_client(broker=_broker, authtoken=_auth, device_id=_dev_id, pair=_pair)
                except Exception:
                    pass
            self._send_json({
                'ok': True,
                'wallet': val,
                'balance': _bal_real if val == 'REAL' else _bal_demo
            })
            _telegram.notify_system('👛 Wallet Diubah', f"Wallet aktif: {val}")

        elif path == '/api/set_auto_order':
            with lock:
                app_state['auto_order_enabled'] = body.get('enabled', False)
                app_state['tp_target']          = float(body.get('tp_target', 500000))
                app_state['sl_amount_ao']        = float(body.get('sl_amount', 250000))
                app_state['current_ladder_idx'] = 0
                app_state['session_profit']     = 0.0
                app_state['session_loss']       = 0.0
                app_state['tp_hit']             = False
                app_state['sl_hit']             = False
                result = {'ok': True, 'auto_order_enabled': app_state['auto_order_enabled']}
            self._send_json(result)

        elif path == '/api/export_csv':
            fname, count = export_signals_csv()
            self._send_json({'ok': True, 'filename': os.path.basename(fname), 'count': count})

        elif path == '/api/set_multi_pairs':
            pairs   = body.get('pairs', [])
            enabled = body.get('enabled', False)
            if enabled and pairs and app_state.get('authtoken'):
                t = threading.Thread(target=lambda: start_multi_feeds(pairs), daemon=True)
                t.start()
                self._send_json({'ok': True, 'msg': f'Monitoring {len(pairs)} pair'})
            else:
                global _multi_feed_client
                _mc = _multi_feed_client
                _multi_feed_client = None
                if _mc:
                    try: _mc.stop()
                    except: pass
                for f in list(_multi_feeds.values()):
                    try: f.stop()
                    except: pass
                _multi_feeds.clear()
                with lock:
                    app_state['multi_pair_mode'] = False
                    app_state['pairs_data'] = {}
                self._send_json({'ok': True, 'msg': 'Multi-pair dihentikan'})

        elif path == '/api/auto_login':
            broker   = body.get('broker',   'Binomo')
            email    = body.get('email',    '').strip()
            password = body.get('password', '').strip()
            pair     = body.get('pair',     app_state['pair'])
            if not email or not password:
                self._send_json({'ok': False, 'msg': 'Email & password wajib diisi'})
                return
            res = broker_login(broker, email, password)
            if not res.get('ok'):
                self._send_json({'ok': False, 'msg': res.get('error', 'Login gagal')})
                return
            authtoken = res['authtoken']
            device_id = res['device_id']
            user_id   = res.get('user_id', '')
            with lock:
                app_state['authtoken'] = authtoken
                app_state['device_id'] = device_id
                app_state['broker']    = broker
                app_state['pair']      = pair
                app_state['user_id']   = user_id
                app_state['email']     = email
                app_state['logged_in'] = True
            
            # Simpan kredensial ke session_config.json agar tidak perlu login ulang saat app dibuka
            save_session_config({
                'broker':    broker,
                'email':     email,
                'password':  password,
                'authtoken': authtoken,
                'device_id': device_id,
                'user_id':   user_id,
                'pair':      pair,
            })
            try:
                GATE.set_session({
                    'broker':    broker.lower(),
                    'user_id':   user_id or '0',
                    'token':     authtoken,
                    'device_id': device_id,
                })
            except Exception:
                pass
            threading.Thread(
                target=lambda: start_live_feed(broker, authtoken, device_id, pair),
                daemon=True
            ).start()
            self._send_json({
                'ok': True,
                'msg': f'Login berhasil! Terhubung ke {broker} ({pair})',
                'user_id': user_id,
                'authtoken': authtoken,
                'device_id': device_id
            })

        elif path == '/api/connect_live':
            broker    = body.get('broker',    'Binomo')
            authtoken = body.get('authtoken', '').strip()
            device_id = body.get('device_id', '').strip()
            pair      = body.get('pair', app_state['pair'])
            user_id   = body.get('user_id', '').strip()
            email     = body.get('email', '').strip()
            if not authtoken:
                self._send_json({'ok': False, 'msg': 'authtoken kosong'})
                return
            if not device_id:
                self._send_json({'ok': False, 'msg': 'device_id kosong'})
                return
            with lock:
                app_state['authtoken'] = authtoken
                app_state['device_id'] = device_id
                app_state['broker']    = broker
                app_state['pair']      = pair
                app_state['logged_in'] = True
                if user_id: app_state['user_id'] = user_id
                if email:   app_state['email']   = email

            # Simpan sesi token & device_id aktif
            save_session_config({
                'broker':    broker,
                'authtoken': authtoken,
                'device_id': device_id,
                'user_id':   user_id or app_state.get('user_id', ''),
                'email':     email or app_state.get('email', ''),
                'pair':      pair,
            })
            try:
                GATE.set_session({
                    'broker':    broker.lower(),
                    'user_id':   user_id or '0',
                    'token':     authtoken,
                    'device_id': device_id,
                })
            except Exception:
                pass
            threading.Thread(
                target=lambda: start_live_feed(broker, authtoken, device_id, pair),
                daemon=True
            ).start()
            self._send_json({
                'ok':  True,
                'msg': f'Menghubungkan ke {broker} ({pair})...',
            })

        elif path == '/api/disconnect_live':
            threading.Thread(target=stop_live_feed, daemon=True).start()
            self._send_json({'ok': True, 'msg': 'Kembali ke mode simulator'})

        elif path == '/api/telegram_config':
            with lock:
                clear_tok = bool(body.get('clear_token', False))
                new_tok = '' if clear_tok else str(body.get('telegram_bot_token', '')).strip()
                if clear_tok:
                    app_state['telegram_bot_token'] = ''
                elif new_tok and '...' not in new_tok:
                    app_state['telegram_bot_token'] = new_tok

                if 'telegram_chat_id' in body:
                    app_state['telegram_chat_id'] = str(body.get('telegram_chat_id') or '').strip()
                if 'telegram_enabled' in body:
                    app_state['telegram_enabled'] = bool(body.get('telegram_enabled'))
                if 'telegram_polling' in body:
                    app_state['telegram_polling'] = bool(body.get('telegram_polling'))
                for k in ('tg_on_signal', 'tg_on_order', 'tg_on_reject', 'tg_on_result', 'tg_on_tpsl', 'tg_on_status', 'tg_signal_listener'):
                    if k in body:
                        app_state[k] = bool(body.get(k))
                if 'tg_signal_chat_ids' in body:
                    app_state['tg_signal_chat_ids'] = str(body.get('tg_signal_chat_ids') or '').strip()
                if 'tg_signal_min_expiry' in body:
                    try:
                        app_state['tg_signal_min_expiry'] = max(5, min(3600, int(body.get('tg_signal_min_expiry') or 60)))
                    except Exception:
                        pass
                if 'tg_signal_max_age' in body:
                    try:
                        app_state['tg_signal_max_age'] = max(3, min(120, int(body.get('tg_signal_max_age') or 15)))
                    except Exception:
                        pass
                new_secret = str(body.get('tg_relay_secret', '')).strip()
                if new_secret and '...' not in new_secret:
                    app_state['tg_relay_secret'] = new_secret

                persist = {
                    'telegram_enabled': app_state['telegram_enabled'],
                    'telegram_bot_token': app_state['telegram_bot_token'],
                    'telegram_chat_id': app_state['telegram_chat_id'],
                    'telegram_polling': app_state['telegram_polling'],
                    'tg_on_signal': app_state['tg_on_signal'],
                    'tg_on_order': app_state['tg_on_order'],
                    'tg_on_reject': app_state['tg_on_reject'],
                    'tg_on_result': app_state['tg_on_result'],
                    'tg_on_tpsl': app_state['tg_on_tpsl'],
                    'tg_on_status': app_state['tg_on_status'],
                    'tg_signal_listener': app_state['tg_signal_listener'],
                    'tg_signal_chat_ids': app_state['tg_signal_chat_ids'],
                    'tg_signal_min_expiry': app_state['tg_signal_min_expiry'],
                    'tg_signal_max_age': app_state['tg_signal_max_age'],
                    'tg_relay_secret': app_state['tg_relay_secret'],
                }
            save_session_config(persist)
            _telegram.configure(_build_tg_config_from_state(), start_threads=True)
            st_out = _telegram.get_status()
            st_out['ok'] = True
            self._send_json(st_out)

        elif path == '/api/telegram_test':
            with lock:
                tok = str(body.get('telegram_bot_token', '')).strip() or str(app_state.get('telegram_bot_token', '')).strip()
                cid = str(body.get('telegram_chat_id', '')).strip() or str(app_state.get('telegram_chat_id', '')).strip()
            if '...' in tok:
                with lock:
                    tok = str(app_state.get('telegram_bot_token', '')).strip()
            res = _telegram.test_connection(tok, cid)
            self._send_json(res)

        elif path in ('/api/external_signal', '/api/signal_relay'):
            if path == '/api/signal_relay':
                with lock:
                    expected_secret = str(app_state.get('tg_relay_secret', '')).strip()
                if expected_secret:
                    provided = str(self.headers.get('X-Relay-Secret') or body.get('secret') or '').strip()
                    if provided != expected_secret:
                        self._send_json({'ok': False, 'error': 'Relay secret tidak valid'})
                        return

            res = _dispatch_external_signal(
                direction=body.get('direction', ''),
                pair=body.get('pair'),
                duration_seconds=body.get('duration_seconds', 60),
                pattern=body.get('pattern') or ('RELAY' if path == '/api/signal_relay' else 'MT4_EXTERNAL'),
                reason=body.get('reason') or ('Signal Relay' if path == '/api/signal_relay' else 'MT4 External Indicator'),
                source=body.get('source') or ('RELAY' if path == '/api/signal_relay' else 'MT4'),
                price=body.get('price', 0.0),
                candle_id=body.get('candle_id'),
            )
            self._send_json(res)

        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # Suppress HTTP logs


# ══════════════════════════════════════════════════════════════════════════════
#  Telegram Remote Controller Wiring
# ══════════════════════════════════════════════════════════════════════════════
_VALID_STRATEGIES = (
    'ADAPTIVE_PRO', 'B7PRO_SCANNER', 'B7PROX15M', 'B7PRO_C5',
    'B7PRO_FRACTAL', 'B7PRO_DSECONDS', 'OPEN_PRICE_PATTERN',
    'RANGE_REACTION', 'MT4_EXTERNAL',
)


def _dispatch_external_signal(
    direction,
    pair=None,
    duration_seconds=60,
    pattern='MT4_EXTERNAL',
    reason='MT4 External Indicator',
    source='MT4',
    price=0.0,
    candle_id=None,
) -> dict:
    """Pipeline tunggal terpadu untuk sinyal dari MT4 direct, HTTP Relay, Telegram, dan MTProto."""
    raw_dir = str(direction or '').strip().upper()
    if raw_dir in ('CALL', 'UP'):
        raw_dir = 'BUY'
    elif raw_dir in ('PUT', 'DOWN'):
        raw_dir = 'SELL'
    if raw_dir not in ('BUY', 'SELL'):
        return {'ok': False, 'error': 'direction harus BUY/SELL/CALL/PUT'}

    with lock:
        pair_val = str(pair or app_state.get('pair', 'Z-CRY/IDX')).strip()
        override_exp = int(app_state.get('order_expiry_seconds', 0) or 0)
        bot_run = bool(app_state.get('bot_running', False))
        auto_ord = bool(app_state.get('auto_order_enabled', False))
        cur_price = float(price or app_state.get('price', 0.0) or 0.0)

    try:
        dur_sec = int(duration_seconds)
    except Exception:
        dur_sec = 60
    if dur_sec not in VALID_EXPIRY_SECONDS or dur_sec <= 0:
        dur_sec = 60
    if override_exp > 0:
        dur_sec = override_exp
    tf_label = _format_tf_label(dur_sec)

    pattern_val = str(pattern or 'MT4_EXTERNAL').strip()[:40]
    reason_val = str(reason or 'MT4 External Indicator').strip()[:160]
    source_val = str(source or 'MT4').strip()[:32]
    now_ts = time.time()
    c_id = int(candle_id or (int(now_ts // 60) * 60))
    sec = round(now_ts % 60, 1)

    if not bot_run:
        return {'ok': False, 'error': 'Bot sedang STOP (klik START dulu)', 'recorded': False}

    sig_found = {
        'direction': raw_dir,
        'pattern': pattern_val,
        'reason': reason_val,
        'duration_seconds': dur_sec,
        'timeframe_label': tf_label,
        'confidence': 100,
    }
    sig_entry = {
        'timestamp': time.strftime('%H:%M:%S'),
        'candle_id': c_id,
        'second': sec,
        'price': cur_price,
        'direction': raw_dir,
        'pattern': pattern_val,
        'reason': reason_val,
        'timeframe': tf_label,
        'duration_seconds': dur_sec,
        'mode': source_val,
        'pair': pair_val,
    }
    with lock:
        app_state['last_signal'] = sig_entry
        app_state['reason'] = f"[{source_val}] {raw_dir} ({tf_label}) | {reason_val}"
        app_state['signals_history'].insert(0, sig_entry)
        if len(app_state['signals_history']) > 200:
            app_state['signals_history'].pop()
        if pair_val in app_state.get('pairs_data', {}):
            app_state['pairs_data'][pair_val]['last_signal'] = sig_found

    _telegram.notify_signal(sig_entry)
    if auto_ord:
        ordered = execute_auto_order(pair_val, c_id, sec, cur_price, sig_found, source_val)
    else:
        ordered = False
    if not ordered:
        threading.Thread(target=lambda s=sig_entry: append_signal_csv(s), daemon=True).start()

    return {'ok': True, 'signal': sig_entry, 'ordered': ordered}


def _wire_telegram_controller():
    def _get_state():
        with lock:
            return {k: v for k, v in app_state.items()
                    if k not in ('authtoken', 'device_id', 'telegram_bot_token')}

    def _refresh_bal():
        refresh_balance()
        with lock:
            return {
                'balance_demo': app_state.get('balance_demo', 0.0),
                'balance_real': app_state.get('balance_real', 0.0),
                'currency': app_state.get('currency', 'IDR'),
            }

    def _set_bot_running(run_flag: bool):
        with lock:
            app_state['bot_running'] = bool(run_flag)
            if not app_state['bot_running']:
                app_state['last_signal'] = None
                app_state['active_order_running'] = False
            else:
                app_state['tp_hit'] = False
                app_state['sl_hit'] = False
        return {'ok': True, 'bot_running': bool(run_flag)}

    def _set_auto_order(enabled: bool):
        with lock:
            app_state['auto_order_enabled'] = bool(enabled)
        return {'ok': True, 'auto_order_enabled': bool(enabled)}

    def _set_strategy(name: str):
        s = str(name or '').strip().upper()
        if s not in _VALID_STRATEGIES:
            return {'ok': False, 'error': 'Strategi tidak valid'}
        with lock:
            app_state['strategy'] = s
        return {'ok': True, 'strategy': s}

    def _set_pair(new_pair: str):
        p = str(new_pair or '').strip()
        if not p:
            return {'ok': False, 'error': 'Pair kosong'}
        with lock:
            app_state['pair'] = p
            app_state['last_ordered_candle'] = None
            app_state['ticks_history'].clear()
            _feed_mode = app_state.get('feed_mode')
            _auth = app_state.get('authtoken')
            _broker = app_state.get('broker')
            _dev_id = app_state.get('device_id')
        if _feed_mode == 'LIVE' and _auth:
            threading.Thread(target=lambda: start_live_feed(_broker, _auth, _dev_id, p), daemon=True).start()
        save_session_config({'pair': p})
        return {'ok': True, 'pair': p}

    def _set_expiry(sec: int):
        if int(sec) not in VALID_EXPIRY_SECONDS:
            return {'ok': False, 'error': f'Pilih: {list(VALID_EXPIRY_SECONDS)}'}
        with lock:
            app_state['order_expiry_seconds'] = int(sec)
        save_session_config({'order_expiry_seconds': int(sec)})
        return {'ok': True, 'order_expiry_seconds': int(sec)}

    def _set_wallet(w: str):
        val = str(w or 'DEMO').upper()
        if val not in ('DEMO', 'REAL'):
            return {'ok': False, 'error': 'Harus DEMO atau REAL'}
        with lock:
            app_state['wallet'] = val
            app_state['active_order_running'] = False
            _last_ordered_deals.clear()
        save_session_config({'wallet': val})
        threading.Thread(target=refresh_balance, daemon=True).start()
        return {'ok': True, 'wallet': val}

    def _set_base_bet(amt: int):
        if int(amt) < 14000:
            return {'ok': False, 'error': 'Minimal 14.000'}
        with lock:
            app_state['base_bet'] = int(amt)
            app_state['bet_amount'] = int(amt)
            app_state['martingale_ladder'] = generate_martingale_ladder(
                int(amt),
                float(app_state.get('martingale_multiplier', 2.5)),
                int(app_state.get('martingale_max_level', 5)),
            )
            app_state['current_martingale_lvl'] = 0
            app_state['current_parlay_step'] = 0
            app_state['next_bet_amount'] = calculate_current_bet()
        return {'ok': True, 'base_bet': int(amt)}

    def _set_mm_mode(mode: str):
        m = str(mode or '').upper()
        if m not in ('FLAT', 'MARTINGALE', 'PARLAY', 'HYBRID'):
            return {'ok': False, 'error': 'Mode tidak valid'}
        with lock:
            app_state['mm_mode'] = m
            app_state['current_martingale_lvl'] = 0
            app_state['current_parlay_step'] = 0
            app_state['next_bet_amount'] = calculate_current_bet()
        return {'ok': True, 'mm_mode': m}

    def _set_tpsl(tp: float, sl: float):
        if tp <= 0 or sl <= 0:
            return {'ok': False, 'error': 'TP dan SL harus > 0'}
        with lock:
            app_state['tp_target'] = float(tp)
            app_state['sl_amount_ao'] = float(sl)
        return {'ok': True, 'tp_target': float(tp), 'sl_amount_ao': float(sl)}

    def _reset_session():
        with lock:
            app_state['current_martingale_lvl'] = 0
            app_state['current_parlay_step'] = 0
            app_state['session_profit'] = 0.0
            app_state['session_loss'] = 0.0
            app_state['session_wins'] = 0
            app_state['session_losses'] = 0
            app_state['session_draws'] = 0
            app_state['tp_hit'] = False
            app_state['sl_hit'] = False
            app_state['active_order_running'] = False
            app_state['next_bet_amount'] = calculate_current_bet()
        try:
            android_bridge.reset()
            android_bridge.reset_pc()
            _b7pro_scanner.reset()
            _b7prox15m.reset()
            _b7pro_c5.reset()
            _b7pro_fractal.reset()
            _b7pro_dseconds.reset()
        except Exception:
            pass
        return {'ok': True}

    def _get_report():
        with lock:
            cur = str(app_state.get('currency', 'IDR'))
            wins = int(app_state.get('session_wins', 0))
            losses = int(app_state.get('session_losses', 0))
            draws = int(app_state.get('session_draws', 0))
            prof = float(app_state.get('session_profit', 0.0))
            loss = float(app_state.get('session_loss', 0.0))
            net = prof - loss
            dec = wins + losses
            wr = (wins / dec * 100.0) if dec > 0 else 0.0
            strat = app_state.get('strategy', '-')
            pair = app_state.get('pair', '-')
            wallet = app_state.get('wallet', 'DEMO')
        sign = '+' if net > 0 else ('-' if net < 0 else '')
        return (
            f"<b>📈 LAPORAN SESI B7PROXTRADING</b>\n"
            f"Wallet: <b>{wallet}</b> | Pair: <b>{pair}</b>\n"
            f"Strategi: <code>{strat}</code>\n"
            f"Total: <b>{wins + losses + draws}</b> ({wins}W / {losses}L / {draws}D)\n"
            f"Winrate: <b>{wr:.1f}%</b>\n"
            f"Gross Profit: Rp {prof:,.0f}\n"
            f"Gross Loss: Rp {loss:,.0f}\n"
            f"Net PnL: <b>{sign}Rp {abs(net):,.0f}</b>"
        )

    _telegram.set_controller({
        'get_state': _get_state,
        'refresh_balance': _refresh_bal,
        'get_report': _get_report,
        'submit_external_signal': _dispatch_external_signal,
        'set_bot_running': _set_bot_running,
        'set_auto_order': _set_auto_order,
        'set_strategy': _set_strategy,
        'set_pair': _set_pair,
        'set_expiry': _set_expiry,
        'set_wallet': _set_wallet,
        'set_base_bet': _set_base_bet,
        'set_mm_mode': _set_mm_mode,
        'set_tpsl': _set_tpsl,
        'reset_session': _reset_session,
    })


# ══════════════════════════════════════════════════════════════════════════════
#  Main
# ══════════════════════════════════════════════════════════════════════════════
def main():
    print("=" * 70)
    print(">> B7PROXTRADING v1.0 - REAL LIVE WEBSOCKET DASHBOARD")
    print("=" * 70)
    print(f"[*] URL       : http://localhost:{PORT}")
    print("[*] Engine    : Chaquopy android_bridge + open_price_pattern")
    print("[*] Feed Mode : SIMULATOR (default) -> LIVE (isi credentials)")
    print("[*] Fitur Baru: Auto-Order TP/SL - Multi-Pair - CSV Export - Alert Suara")
    print("=" * 70)
    print()
    print("  -> Buka tab [KONEKSI] di dashboard")
    print("  -> Isi authtoken + device_id atau email/password Binomo/Stockity")
    print("  -> Klik CONNECT LIVE / LOGIN untuk data real")
    print("  -> Aktifkan Auto-Order di panel [Auto-Order] untuk eksekusi otomatis")
    print("  -> Monitor multi-pair di tab [MULTI]")
    print()

    # Pastikan CSV header
    ensure_csv_header()

    # Otomatis baca / pastikan authtoken & device_id aktif
    print("[*] Memeriksa & memuat credentials broker otomatis...")
    has_creds = auto_ensure_credentials()

    # Start live balance poller, broker assets sync, watchdog & Telegram
    _wire_telegram_controller()
    _telegram.configure(_build_tg_config_from_state(), start_threads=True)
    if _telegram.get_config().is_ready():
        _telegram.notify_system(
            '🟢 B7PROXTRADING Aktif',
            f"Broker: {app_state.get('broker')} | Wallet: {app_state.get('wallet')} | Strategi: {app_state.get('strategy')}",
        )
    threading.Thread(target=balance_poller, daemon=True, name='BalancePoller').start()
    threading.Thread(target=fetch_broker_assets_list, daemon=True, name='AssetFetcher').start()
    threading.Thread(target=_order_watchdog, daemon=True, name='OrderWatchdog').start()

    # Hubungkan otomatis ke LIVE broker WebSocket jika credentials siap
    if has_creds and app_state.get('authtoken') and app_state.get('device_id'):
        print(f"[*] Menghubungkan otomatis ke LIVE {app_state['broker']} ({app_state['pair']})...")
        start_live_feed(
            app_state['broker'],
            app_state['authtoken'],
            app_state['device_id'],
            app_state['pair']
        )
    else:
        start_simulator()

    server = ThreadingHTTPServer(('127.0.0.1', PORT), DashboardHandler)
    threading.Timer(1.5, lambda: webbrowser.open(f'http://localhost:{PORT}')).start()

    try:
        print(f"[+] Server berjalan di http://localhost:{PORT}")
        print("[+] Tekan Ctrl+C untuk berhenti\n")
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[!] Server dimatikan.")
        try:
            _telegram.stop()
        except Exception:
            pass
        if _live_feed:
            _live_feed.stop()
        if _multi_feed_client:
            try: _multi_feed_client.stop()
            except: pass
        for f in list(_multi_feeds.values()):
            try: f.stop()
            except: pass


if __name__ == '__main__':
    main()
