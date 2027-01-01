import os
import re
import time
import threading
import logging
from datetime import datetime
import pytz
import requests

log = logging.getLogger("TG_AI_CHAT")

IST = pytz.timezone("Asia/Kolkata")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
TG_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()

GH_REPO = os.getenv("GH_REPO", "adb700576/nifty-harvest").strip()
GH_WORKFLOW = os.getenv("GH_WORKFLOW", "daily_harvest.yml").strip()
GH_BRANCH = os.getenv("GH_BRANCH", "main").strip()
GH_DISPATCH_TOKEN = os.getenv("GH_DISPATCH_TOKEN", "").strip()

UPSTOX_SPOT_KEYS = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
    "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
    "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT",
    "SENSEX": "BSE_INDEX|SENSEX",
}

CONTROL_MENU_TEXT = (
    "🤖 <b>NIFTY VWAP BOT — Control Menu</b>\n"
    "Reply with number only:\n\n"
    "<code>0</code> — Stop bot &amp; cancel active run\n"
    "<code>1</code> — Start / Resume entries (+ GitHub dispatch)\n"
    "<code>2</code> — Pause entries (keep SL/TP/EOD watch)\n"
    "<code>3 &lt;n&gt;</code> — Exit position #n (e.g. <code>3 1</code> or <code>3 #2</code>)\n"
    "<code>4</code> — Exit ALL + Kill Switch (locked until <code>1</code>)\n"
    "<code>5</code> — Status &amp; open positions"
)

POLL_BACKOFF_MIN = 3.0
POLL_BACKOFF_MAX = 60.0
POLL_LOG_INTERVAL_SEC = 60.0


class TelegramAIChat:
    def __init__(self, engine=None, tg_token: str = None, tg_chat_id: str = None):
        self.engine = engine
        self.tg_token = (tg_token or TG_BOT_TOKEN).strip()
        self.tg_chat_id = str(tg_chat_id or TG_CHAT_ID).strip()
        self.last_update_id = 0
        self.last_reply: str | None = None
        self.polling_started = False
        self._running = False
        self._in_permission_wait = False
        self._last_409_log_ts = 0.0

        self._poll_session = requests.Session()
        self._send_session = requests.Session()
        self._poll_backoff = POLL_BACKOFF_MIN
        self._poll_fail_count = 0
        self._last_poll_err_log = 0.0

    def _reset_session(self, attr_name: str):
        sess = getattr(self, attr_name, None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
        setattr(self, attr_name, requests.Session())

    def start(self):
        if not self.tg_token or not self.tg_chat_id:
            log.warning("[TG AI CHAT] Telegram token/chat_id missing. Chat disabled.")
            return
        if self._running or self.polling_started:
            return
        self._running = True
        self.polling_started = True
        self._poll_backoff = POLL_BACKOFF_MIN
        self._poll_fail_count = 0
        self._ensure_polling_ready()
        self._flush_old_updates()
        threading.Thread(target=self._poll_loop, daemon=True, name="TelegramAIChat").start()
        log.info(f"[TG AI CHAT] Started IVR Telegram Co-Pilot (chat_id={self.tg_chat_id}).")

    def stop(self):
        self._running = False
        self.polling_started = False
        for attr in ("_poll_session", "_send_session"):
            sess = getattr(self, attr, None)
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass

    def _gh_headers(self) -> dict:
        tok = os.getenv("GH_DISPATCH_TOKEN", GH_DISPATCH_TOKEN).strip()
        if not tok:
            return {}
        return {
            "Authorization": f"Bearer {tok}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def dispatch_github_workflow(self, mode: str = "start") -> bool:
        headers = self._gh_headers()
        if not headers or not GH_REPO or not GH_WORKFLOW:
            return False
        url = f"https://api.github.com/repos/{GH_REPO}/actions/workflows/{GH_WORKFLOW}/dispatches"
        try:
            r = requests.post(
                url,
                headers=headers,
                json={"ref": GH_BRANCH, "inputs": {"mode": mode}},
                timeout=10,
            )
            return r.status_code in (201, 204)
        except Exception as e:
            log.warning(f"[GH DISPATCH] Failed: {e}")
            return False

    def cancel_active_github_runs(self) -> int:
        headers = self._gh_headers()
        if not headers or not GH_REPO:
            return 0
        cancelled = 0
        try:
            base = f"https://api.github.com/repos/{GH_REPO}/actions/runs"
            for status in ("in_progress", "queued"):
                resp = requests.get(base, headers=headers, params={"status": status, "per_page": 10}, timeout=10).json()
                for run in (resp.get("workflow_runs") or []):
                    if run.get("path", "").endswith(GH_WORKFLOW):
                        rid = run.get("id")
                        if rid:
                            cr = requests.post(f"{base}/{rid}/cancel", headers=headers, timeout=10)
                            if cr.status_code in (202, 204):
                                cancelled += 1
        except Exception as e:
            log.warning(f"[GH CANCEL] Failed: {e}")
        return cancelled

    def _get_upstox_token(self) -> str:
        tok = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
        if tok:
            return tok
        for path in ("ACCESS_TOKEN.txt", "../ACCESS_TOKEN.txt"):
            if os.path.isfile(path):
                try:
                    val = open(path, "r", encoding="utf-8").read().strip()
                    if val:
                        return val
                except Exception:
                    pass
        return ""

    def _upstox_headers(self) -> dict:
        tok = self._get_upstox_token()
        return {"Authorization": f"Bearer {tok}", "Accept": "application/json"} if tok else {}

    def _fetch_upstox_live_market(self, include_chain: bool = False) -> str:
        headers = self._upstox_headers()
        if not headers:
            return "Upstox API: ACCESS_TOKEN not available."
        lines = []
        try:
            r = requests.get(
                "https://api.upstox.com/v2/market-quote/quotes",
                params={"instrument_key": ",".join(UPSTOX_SPOT_KEYS.values())},
                headers=headers,
                timeout=8,
            ).json()
            data = r.get("data") or {}
            spot_parts = []
            for sym, ik in UPSTOX_SPOT_KEYS.items():
                q = data.get(ik) or data.get(ik.replace("|", ":")) or {}
                ltp = q.get("last_price")
                if ltp is not None:
                    spot_parts.append(f"{sym}: {ltp:.2f}")
            if spot_parts:
                lines.append("LIVE SPOT -> " + " | ".join(spot_parts))
        except Exception as e:
            log.warning(f"[TG AI CHAT] Quote fetch error: {e}")

        if include_chain:
            today_str = datetime.now(IST).strftime("%Y-%m-%d")
            for sym in ("NIFTY", "BANKNIFTY"):
                ik = UPSTOX_SPOT_KEYS[sym]
                try:
                    rc = requests.get(
                        "https://api.upstox.com/v2/option/contract",
                        params={"instrument_key": ik},
                        headers=headers,
                        timeout=8,
                    ).json()
                    exps = sorted({c.get("expiry") for c in (rc.get("data") or []) if c.get("expiry") and c.get("expiry") >= today_str})
                    if not exps:
                        continue
                    rch = requests.get(
                        "https://api.upstox.com/v2/option/chain",
                        params={"instrument_key": ik, "expiry_date": exps[0]},
                        headers=headers,
                        timeout=10,
                    ).json()
                    ce_oi = pe_oi = 0.0
                    for row in (rch.get("data") or []):
                        ce_oi += float(((row.get("call_options") or {}).get("market_data") or {}).get("oi") or 0)
                        pe_oi += float(((row.get("put_options") or {}).get("market_data") or {}).get("oi") or 0)
                    pcr = round(pe_oi / ce_oi, 2) if ce_oi > 0 else 0.0
                    lines.append(f"{sym} EXPIRY: {exps[0]} | PCR: {pcr:.2f}")
                except Exception:
                    pass
        return "\n".join(lines) if lines else "Upstox live market data temporarily unavailable."

    def _ensure_polling_ready(self):
        try:
            self._poll_session.get(
                f"https://api.telegram.org/bot{self.tg_token}/deleteWebhook",
                params={"drop_pending_updates": False},
                timeout=8,
            )
        except Exception:
            self._reset_session("_poll_session")

    def _flush_old_updates(self):
        try:
            r = self._poll_session.get(
                f"https://api.telegram.org/bot{self.tg_token}/getUpdates",
                params={"timeout": 1},
                timeout=8,
            ).json()
            results = r.get("result") or [] if r.get("ok") else []
            if results:
                self.last_update_id = int(results[-1]["update_id"])
        except Exception:
            self._reset_session("_poll_session")

    def _send_reply(self, text: str):
        if not self.tg_token or not self.tg_chat_id or not text:
            return
        try:
            resp = self._send_session.post(
                f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                json={
                    "chat_id": self.tg_chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=10,
            ).json()
            if not resp.get("ok"):
                self._send_session.post(
                    f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                    json={"chat_id": self.tg_chat_id, "text": text, "disable_web_page_preview": True},
                    timeout=10,
                )
        except Exception as e:
            self._reset_session("_send_session")
            log.warning(f"[TG AI CHAT] Send failed: {e}")

    def _build_live_context(self, include_chain: bool = False) -> str:
        now_ist = datetime.now(IST)
        parts = [f"Current IST Time: {now_ist.strftime('%A, %d %B %Y %H:%M IST')}"]
        if self.engine is not None:
            vb = getattr(self.engine, "vwap_bot", None)
            pos = getattr(vb, "active_positions", {}) if vb else {}
            parts.append(f"VWAP Open Positions: {list(pos.keys()) if pos else 'None'}")
            parts.append(f"Kill Locked: {bool(getattr(self.engine, 'kill_locked', False))}")
            parts.append(f"Entries Paused: {bool(getattr(self.engine, 'entries_paused', False))}")
            parts.append(f"Day Net P&L: {getattr(self.engine, 'day_pnl', 0.0)}")
        parts.append(self._fetch_upstox_live_market(include_chain=include_chain))
        return "\n".join(parts)

    def _call_gemini(self, payload: dict, timeout: int = 15) -> str:
        if not GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY is missing")
        for model_name in (GEMINI_MODEL, "gemini-3.5-flash-lite", "gemini-3.8-flash"):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
            try:
                r = requests.post(url, json=payload, timeout=timeout).json()
                if "candidates" in r and r["candidates"]:
                    return r["candidates"][0]["content"]["parts"][0]["text"].strip()
            except Exception:
                continue
        raise RuntimeError("All Gemini models failed")

    def _chat_with_gemini(self, user_text: str) -> str:
        if not GEMINI_API_KEY:
            return CONTROL_MENU_TEXT
        low = user_text.lower()
        need_chain = any(w in low for w in ("pcr", "oi", "expiry", "option", "chain", "call", "put", "ce", "pe"))
        live_ctx = self._build_live_context(include_chain=need_chain)
        prompt = (
            "You are a professional Indian F&O trading system assistant on Telegram.\n"
            f"Live Upstox & System Snapshot:\n{live_ctx}\n\n"
            f"User Message: \"{user_text}\"\n\nRespond clearly in 2-5 concise lines."
        )
        try:
            return self._call_gemini({"contents": [{"role": "user", "parts": [{"text": prompt}]}]}, timeout=15)
        except Exception:
            return CONTROL_MENU_TEXT

    def _handle_control_command(self, text: str) -> bool:
        cmd = " ".join(text.strip().lower().split())
        eng = self.engine
        vb = getattr(eng, "vwap_bot", None) if eng else None
        om = getattr(eng, "order_manager", None) if eng else None

        if cmd in ("menu", "/menu", "help", "/help", "/start", "start"):
            self._send_reply(CONTROL_MENU_TEXT)
            return True

        if cmd in ("0", "/0"):
            if eng is not None:
                eng.stop_requested = True
                eng.bot_status_text = "BOT STOPPED (0)"
            cancelled = self.cancel_active_github_runs()
            self._send_reply(f"🛑 <b>[0] STOP</b> — Engine stopped | Cancelled GH runs: <code>{cancelled}</code>.")
            return True

        if cmd in ("1", "/1"):
            if eng is not None:
                eng.kill_locked = False
                eng.entries_paused = False
                eng.stop_requested = False
                eng.bot_status_text = "BOT LIVE"
            if vb is not None:
                vb.kill_locked = False
                vb.save_state()
            dispatched = self.dispatch_github_workflow("start")
            self._send_reply(
                "▶️ <b>[1] START</b> — Lock/pause cleared"
                + (" &amp; GitHub workflow dispatched." if dispatched else " (add <code>GH_DISPATCH_TOKEN</code> for offline start).")
            )
            return True

        if cmd in ("2", "/2"):
            if eng is not None:
                eng.entries_paused = True
                eng.bot_status_text = "BOT PAUSED (2)"
            self._send_reply("⏸️ <b>[2] PAUSE</b> — नवीन entries थांबल्या; open positions monitored आहेत.")
            return True

        m = re.match(r"^/?3(?:\s+|#)?(\d+)$", cmd)
        if m:
            idx_num = int(m.group(1))
            keys = list(vb.active_positions.keys()) if vb else []
            if idx_num < 1 or idx_num > len(keys):
                self._send_reply(f"⚠️ <b>[3]</b> invalid number. Open positions: 1..{len(keys)}")
                return True
            target_key = keys[idx_num - 1]
            pos = vb.active_positions[target_key]
            ik, qty = pos.get("instrument_key"), int(pos.get("qty") or 0)
            if om is not None and not getattr(om, "paper_mode", True) and ik and qty > 0:
                om.place_market_order(ik, "SELL", qty, tag="VWAP_EXIT", product="I")
            vb.active_positions.pop(target_key, None)
            vb.save_state()
            self._send_reply(f"✅ <b>[3] EXITED #{idx_num}</b> — <code>{pos.get('contract') or target_key}</code>.")
            return True

        if cmd in ("4", "/4"):
            if om is not None and not getattr(om, "paper_mode", True):
                om.cancel_all_open_orders()
                om.emergency_exit_all(tag="KILL_SWITCH_EXIT")
            cleared = 0
            if vb is not None:
                cleared = len(vb.active_positions)
                vb.active_positions.clear()
                vb.kill_locked = True
                vb.save_state()
            if eng is not None:
                eng.kill_locked = True
                eng.entries_paused = True
                eng.bot_status_text = "KILL LOCKED (4)"
            cancelled = self.cancel_active_github_runs()
            self._send_reply(
                f"🚨 <b>[4] KILL SWITCH</b> — Closed <code>{cleared}</code> pos | Cancelled runs: <code>{cancelled}</code>. "
                f"<code>1</code> येईपर्यंत नवीन entry बंद."
            )
            return True

        if cmd in ("5", "/5"):
            pos_list = [
                f"#{i} {p.get('contract') or k}"
                for i, (k, p) in enumerate((vb.active_positions if vb else {}).items(), start=1)
            ]
            self._send_reply(
                f"📊 <b>[5] STATUS</b> | Day: <b>₹{float(getattr(eng, 'day_pnl', 0.0)):+.2f}</b> | "
                f"Kill: <code>{bool(getattr(eng, 'kill_locked', False))}</code> | "
                f"Pause: <code>{bool(getattr(eng, 'entries_paused', False))}</code> | "
                f"Open: <code>{', '.join(pos_list) or 'None'}</code>"
            )
            return True

        return False

    def _process_updates(self, updates: list):
        for upd in updates or []:
            try:
                upd_id = int(upd["update_id"])
            except Exception:
                continue
            self.last_update_id = max(self.last_update_id, upd_id)
            msg = upd.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            text = (msg.get("text") or "").strip()
            if not text or chat_id != self.tg_chat_id:
                continue
            self.last_reply = text
            if self._handle_control_command(text):
                continue
            reply = self._chat_with_gemini(text)
            self._send_reply(reply)

    def _record_poll_error(self, exc: Exception):
        self._poll_fail_count += 1
        self._reset_session("_poll_session")
        now_ts = time.monotonic()
        if (now_ts - self._last_poll_err_log) >= POLL_LOG_INTERVAL_SEC:
            self._last_poll_err_log = now_ts
            log.warning(f"[TG AI CHAT] Poll flap #{self._poll_fail_count}: {type(exc).__name__}")
        sleep_for = self._poll_backoff
        self._poll_backoff = min(self._poll_backoff * 1.7, POLL_BACKOFF_MAX)
        time.sleep(sleep_for)

    def _poll_loop(self):
        while self._running:
            if self._in_permission_wait:
                time.sleep(0.5)
                continue
            try:
                resp = self._poll_session.get(
                    f"https://api.telegram.org/bot{self.tg_token}/getUpdates",
                    params={"timeout": 10, "offset": self.last_update_id + 1},
                    timeout=20,
                ).json()
                if not resp.get("ok"):
                    if resp.get("error_code") == 409:
                        now_ts = time.monotonic()
                        if now_ts - self._last_409_log_ts >= POLL_LOG_INTERVAL_SEC:
                            self._last_409_log_ts = now_ts
                            log.warning("[TG AI CHAT] 409 Conflict. Backing off 30s...")
                        time.sleep(30.0)
                    else:
                        time.sleep(5.0)
                    continue
                self._poll_fail_count = 0
                self._poll_backoff = POLL_BACKOFF_MIN
                self._process_updates(resp.get("result") or [])
            except Exception as e:
                self._record_poll_error(e)
