"""Unit tests for telegram_notifier.py (notifications, security, & 2-way commands)."""
from __future__ import annotations

import unittest

from telegram_notifier import (
    TelegramConfig,
    TelegramService,
    mask_token,
    parse_chat_ids,
    parse_signal_text,
)
from telegram_mtproto_listener import MTProtoSignalListener, is_telethon_available


class TestTelegramNotifier(unittest.TestCase):
    def _make_service(self):
        calls = []

        def fake_api(token, method, payload, timeout):
            calls.append((method, payload))
            if method == "getMe":
                return {"ok": True, "result": {"username": "b7pro_test_bot"}}
            return {"ok": True, "result": {"message_id": len(calls)}}

        state = {
            "broker": "Binomo",
            "wallet": "DEMO",
            "currency": "IDR",
            "balance_demo": 10_000_000.0,
            "balance_real": 500_000.0,
            "pair": "Z-CRY/IDX",
            "strategy": "B7PRO_DSECONDS",
            "bot_running": False,
            "auto_order_enabled": False,
            "order_expiry_seconds": 0,
            "mm_mode": "FLAT",
            "base_bet": 14000,
            "next_bet_amount": 14000,
            "session_profit": 25000.0,
            "session_loss": 14000.0,
            "session_wins": 2,
            "session_losses": 1,
            "session_draws": 0,
            "tp_target": 500000.0,
            "sl_amount_ao": 250000.0,
            "signals_history": [],
            "orders_history": [],
            "pairs_watching": ["Z-CRY/IDX"],
            "pairs_data": {},
        }

        def set_running(flag):
            state["bot_running"] = bool(flag)
            return {"ok": True, "bot_running": state["bot_running"]}

        def set_strategy(s):
            state["strategy"] = s
            return {"ok": True, "strategy": s}

        def set_wallet(w):
            state["wallet"] = w
            return {"ok": True, "wallet": w}

        def set_expiry(sec):
            state["order_expiry_seconds"] = int(sec)
            return {"ok": True, "order_expiry_seconds": int(sec)}

        def set_auto(flag):
            state["auto_order_enabled"] = bool(flag)
            return {"ok": True}

        def set_bet(amt):
            state["base_bet"] = int(amt)
            return {"ok": True, "base_bet": int(amt)}

        def set_mm(mode):
            state["mm_mode"] = mode
            return {"ok": True, "mm_mode": mode}

        def set_tpsl(tp, sl):
            state["tp_target"] = tp
            state["sl_amount_ao"] = sl
            return {"ok": True, "tp_target": tp, "sl_amount_ao": sl}

        def reset_sess():
            state["session_wins"] = 0
            state["session_losses"] = 0
            state["session_profit"] = 0.0
            state["session_loss"] = 0.0
            return {"ok": True}

        submitted = []

        def submit_ext(**kwargs):
            submitted.append(kwargs)
            return {"ok": True, "ordered": bool(state["auto_order_enabled"])}

        cfg = TelegramConfig(
            enabled=True,
            bot_token="123456789:AAFakeTokenValueXYZ987",
            chat_id="111222333, -100999",
            polling_enabled=False,
            signal_listener_enabled=True,
            signal_chat_ids="-100555666",
            signal_min_expiry_sec=60,
            signal_max_age_sec=15,
            min_interval_sec=0.0,
        )
        svc = TelegramService(
            config=cfg,
            api_call=fake_api,
            controller={
                "get_state": lambda: dict(state),
                "refresh_balance": lambda: dict(state),
                "submit_external_signal": submit_ext,
                "set_bot_running": set_running,
                "set_strategy": set_strategy,
                "set_wallet": set_wallet,
                "set_expiry": set_expiry,
                "set_auto_order": set_auto,
                "set_base_bet": set_bet,
                "set_mm_mode": set_mm,
                "set_tpsl": set_tpsl,
                "reset_session": reset_sess,
            },
        )
        # Override enqueue to inspect synchronously without spawning background sleep
        queued = []
        svc.enqueue = lambda text, reply_markup=None, chat_id=None: (queued.append((chat_id, text, reply_markup)), True)[1]
        svc._test_submitted = submitted
        return svc, calls, queued, state

    def test_mask_token_and_parse_chat_ids(self) -> None:
        self.assertEqual(mask_token(""), "")
        self.assertEqual(mask_token("short"), "*****")
        self.assertEqual(mask_token("123456789:AAFakeTokenValueXYZ987"), "123456...Y987" if False else "123456...Z987")
        self.assertEqual(parse_chat_ids("111, 222; -100333"), {"111", "222", "-100333"})

    def test_unauthorized_chat_is_ignored(self) -> None:
        svc, _, queued, state = self._make_service()
        res = svc.handle_update({"message": {"chat": {"id": 999999}, "text": "/run"}})
        self.assertIsNone(res)
        self.assertFalse(state["bot_running"])
        self.assertEqual(queued, [])

    def test_notifications_and_html_escape(self) -> None:
        svc, _, queued, _ = self._make_service()
        self.assertTrue(svc.notify_signal({
            "pair": "Z-CRY/IDX",
            "direction": "BUY",
            "pattern": "B7PRO_DSECONDS_15S",
            "timeframe": "15s",
            "duration_seconds": 15,
            "price": 641.86724,
            "reason": "EMA<5>x<13> & RSI",
            "mode": "LIVE",
            "timestamp": "12:00:00",
        }))
        self.assertIn("&lt;5&gt;", queued[-1][1])
        self.assertTrue(svc.notify_order_rejected("Z-AUD/CAD3", "BUY", 14000, "DEMO", 5, 'REJECTED {"field":"expire_at"}'))
        self.assertIn("ORDER DITOLAK", queued[-1][1])
        self.assertTrue(svc.notify_deal_result("WIN", 11480, 14000, "Z-CRY/IDX", "BUY", "B7PRO_DSECONDS_15S", {"session_wins": 1, "session_losses": 0, "session_profit": 11480, "session_loss": 0, "next_bet_amount": 14000, "mm_mode": "FLAT"}))
        self.assertIn("HASIL: WIN", queued[-1][1])
        self.assertTrue(svc.notify_tp_sl("TP", 500000, 500000, {"session_wins": 10, "session_losses": 2}))
        self.assertIn("TAKE PROFIT", queued[-1][1])

    def test_remote_commands_and_real_wallet_confirmation(self) -> None:
        svc, _, queued, state = self._make_service()
        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/run"}})
        self.assertTrue(state["bot_running"])

        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/auto on"}})
        self.assertTrue(state["auto_order_enabled"])

        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/strategy B7PRO_FRACTAL"}})
        self.assertEqual(state["strategy"], "B7PRO_FRACTAL")

        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/expiry 15"}})
        self.assertEqual(state["order_expiry_seconds"], 15)

        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/bet 28000"}})
        self.assertEqual(state["base_bet"], 28000)

        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/mm HYBRID"}})
        self.assertEqual(state["mm_mode"], "HYBRID")

        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/tpsl 750000 300000"}})
        self.assertEqual(state["tp_target"], 750000.0)
        self.assertEqual(state["sl_amount_ao"], 300000.0)

        # Switching to REAL must ask for confirmation first
        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/wallet real"}})
        self.assertEqual(state["wallet"], "DEMO")
        self.assertIn("Konfirmasi", queued[-1][1])

        # Inline button confirmation completes switch
        svc.handle_update({
            "callback_query": {
                "id": "cb1",
                "data": "wallet:CONFIRM_REAL",
                "message": {"chat": {"id": 111222333}},
            }
        })
        self.assertEqual(state["wallet"], "REAL")

        svc.handle_update({"message": {"chat": {"id": 111222333}, "text": "/reset"}})
        self.assertEqual(state["session_wins"], 0)

    def test_connection_uses_get_me_and_send(self) -> None:
        svc, calls, _, _ = self._make_service()
        res = svc.test_connection("123456789:AAFakeTokenValueXYZ987", "111222333")
        self.assertTrue(res["ok"])
        self.assertEqual(res["bot_username"], "b7pro_test_bot")
        self.assertEqual(calls[0][0], "getMe")
        self.assertEqual(calls[1][0], "sendMessage")

    def test_parse_signal_text_formats_and_min_expiry(self) -> None:
        p1 = parse_signal_text("/signal BUY Z-CRY/IDX 60")
        self.assertTrue(p1["ok"])
        self.assertEqual((p1["direction"], p1["pair"], p1["duration_seconds"]), ("BUY", "Z-CRY/IDX", 60))

        p2 = parse_signal_text("SIGNAL: PUT EURUSD-OTC EXP: 2m")
        self.assertTrue(p2["ok"])
        self.assertEqual((p2["direction"], p2["pair"], p2["duration_seconds"]), ("SELL", "EURUSD-OTC", 120))

        p3 = parse_signal_text("CALL GBPUSD-OTC M5", require_pair_for_free_text=True)
        self.assertTrue(p3["ok"])
        self.assertEqual((p3["direction"], p3["pair"], p3["duration_seconds"]), ("BUY", "GBPUSD-OTC", 300))

        # Reject expiry below 60s minimum when min_expiry_sec=60
        p4 = parse_signal_text("/signal BUY Z-CRY/IDX 15", min_expiry_sec=60)
        self.assertFalse(p4["ok"])

        # Ignore random chat noise without pair/direction
        self.assertIsNone(parse_signal_text("halo apa kabar", require_pair_for_free_text=True))
        self.assertIsNone(parse_signal_text("BUY saja tanpa pair", require_pair_for_free_text=True))

    def test_telegram_signal_dispatch_dedup_and_stale_guard(self) -> None:
        import time
        svc, _, queued, state = self._make_service()
        state["bot_running"] = True
        state["auto_order_enabled"] = True
        now = time.time()

        # Valid channel_post from whitelisted signal channel
        svc.handle_update({
            "channel_post": {
                "chat": {"id": -100555666},
                "message_id": 42,
                "date": now,
                "text": "SIGNAL: BUY EURUSD-OTC M1",
            }
        })
        self.assertEqual(len(svc._test_submitted), 1)
        self.assertEqual(svc._test_submitted[0]["pair"], "EURUSD-OTC")
        self.assertEqual(svc._test_submitted[0]["duration_seconds"], 60)

        # Duplicate within same minute ignored
        svc.handle_update({
            "channel_post": {
                "chat": {"id": -100555666},
                "message_id": 43,
                "date": now,
                "text": "SIGNAL: BUY EURUSD-OTC M1",
            }
        })
        self.assertEqual(len(svc._test_submitted), 1)

        # Stale message ignored (> 15s old)
        svc.handle_update({
            "message": {
                "chat": {"id": 111222333},
                "message_id": 44,
                "date": now - 45,
                "text": "/signal SELL GBPUSD-OTC 120",
            }
        })
        self.assertEqual(len(svc._test_submitted), 1)

        # Unauthorized channel ignored
        svc.handle_update({
            "channel_post": {
                "chat": {"id": -100000000},
                "message_id": 45,
                "date": now,
                "text": "BUY GBPUSD-OTC M2",
            }
        })
        self.assertEqual(len(svc._test_submitted), 1)

        # Fresh /signal command works
        svc.handle_update({
            "message": {
                "chat": {"id": 111222333},
                "message_id": 46,
                "date": now,
                "text": "/signal SELL GBPUSD-OTC 120",
            }
        })
        self.assertEqual(len(svc._test_submitted), 2)
        self.assertEqual(svc._test_submitted[1]["duration_seconds"], 120)

    def test_mtproto_listener_graceful_without_telethon(self) -> None:
        listener = MTProtoSignalListener(on_signal=lambda **kw: {"ok": True})
        st = listener.status()
        self.assertIn("telethon_installed", st)
        if not is_telethon_available():
            res = listener.start(12345, "hash", "@channel")
            self.assertFalse(res["ok"])


if __name__ == "__main__":
    unittest.main()
