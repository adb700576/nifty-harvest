# ==============================================================================
# FILE: telegram_ai_chat.py
# Professional Two-Way Telegram AI Co-Pilot (100% Free Upstox API + Gemini)
# ==============================================================================
import os
import time
import threading
import logging
from datetime import datetime
import pytz
import requests

log = logging.getLogger("TG_AI_CHAT")

IST = pytz.timezone("Asia/Kolkata")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL   = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
TG_BOT_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID     = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()

UPSTOX_SPOT_KEYS = {
    "NIFTY":      "NSE_INDEX|Nifty 50",
    "BANKNIFTY":  "NSE_INDEX|Nifty Bank",
    "FINNIFTY":   "NSE_INDEX|Nifty Fin Service",
    "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT",
    "SENSEX":     "BSE_INDEX|SENSEX",
}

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
        self.single_poller_locked = False
        self._running = False
        self._in_permission_wait = False
        self._lock = threading.Lock()
        self._last_409_log_ts = 0.0

        # Resilient polling & HTTP session state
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
        log.info(
            f"[TG AI CHAT] Started Two-Way Gemini Telegram Co-Pilot "
            f"(model={GEMINI_MODEL}, data=UPSTOX_LIVE_FREE, chat_id={self.tg_chat_id}, "
            f"key={'SET' if GEMINI_API_KEY else 'MISSING'})."
        )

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

    def _get_upstox_token(self) -> str:
        tok = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
        if tok:
            return tok
        for path in ("ACCESS_TOKEN.txt", "../ACCESS_TOKEN.txt"):
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        val = f.read().strip()
                        if val:
                            return val
                except Exception:
                    pass
        return ""

    def _upstox_headers(self) -> dict:
        tok = self._get_upstox_token()
        if not tok:
            return {}
        return {"Authorization": f"Bearer {tok}", "Accept": "application/json"}

    def _fetch_upstox_live_market(self, include_chain: bool = False) -> str:
        headers = self._upstox_headers()
        if not headers:
            return "Upstox API: ACCESS_TOKEN not available."

        lines = []
        try:
            keys_csv = ",".join(UPSTOX_SPOT_KEYS.values())
            r = requests.get(
                "https://api.upstox.com/v2/market-quote/quotes",
                params={"instrument_key": keys_csv},
                headers=headers,
                timeout=8,
            ).json()
            data = r.get("data") or {}
            spot_parts = []
            for sym, ik in UPSTOX_SPOT_KEYS.items():
                q = data.get(ik) or data.get(ik.replace("|", ":")) or {}
                ltp = q.get("last_price")
                net_chg = q.get("net_change")
                if ltp is not None:
                    chg_str = f" ({net_chg:+.2f})" if isinstance(net_chg, (int, float)) else ""
                    spot_parts.append(f"{sym}: {ltp:.2f}{chg_str}")
            if spot_parts:
                lines.append("LIVE SPOT -> " + " | ".join(spot_parts))
        except Exception as e:
            log.warning(f"[TG AI CHAT] Upstox quote fetch error: {e}")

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
                    exps = sorted({
                        c.get("expiry") for c in (rc.get("data") or [])
                        if c.get("expiry") and c.get("expiry") >= today_str
                    })
                    if not exps:
                        continue
                    next_exp = exps[0]
                    is_today = " (TODAY IS EXPIRY)" if next_exp == today_str else ""
                    rch = requests.get(
                        "https://api.upstox.com/v2/option/chain",
                        params={"instrument_key": ik, "expiry_date": next_exp},
                        headers=headers,
                        timeout=10,
                    ).json()
                    rows = rch.get("data") or []
                    ce_oi = pe_oi = ce_oi_chg = pe_oi_chg = 0.0
                    for row in rows:
                        cm = (row.get("call_options") or {}).get("market_data") or {}
                        pm = (row.get("put_options") or {}).get("market_data") or {}
                        ce_oi += float(cm.get("oi") or 0)
                        pe_oi += float(pm.get("oi") or 0)
                        ce_prev = float(cm.get("prev_oi") or 0)
                        pe_prev = float(pm.get("prev_oi") or 0)
                        if ce_prev > 0:
                            ce_oi_chg += (float(cm.get("oi") or 0) - ce_prev)
                        if pe_prev > 0:
                            pe_oi_chg += (float(pm.get("oi") or 0) - pe_prev)
                    pcr = round(pe_oi / ce_oi, 2) if ce_oi > 0 else 0.0
                    lines.append(
                        f"{sym} EXPIRY: {next_exp}{is_today} | PCR: {pcr:.2f} | "
                        f"CE OI: {ce_oi:,.0f} (Chg: {ce_oi_chg:+,.0f}) | "
                        f"PE OI: {pe_oi:,.0f} (Chg: {pe_oi_chg:+,.0f})"
                    )
                except Exception as e:
                    log.warning(f"[TG AI CHAT] Upstox chain error ({sym}): {e}")

        return "\n".join(lines) if lines else "Upstox live market data temporarily unavailable."

    def _ensure_polling_ready(self):
        try:
            r = self._poll_session.get(
                f"https://api.telegram.org/bot{self.tg_token}/deleteWebhook",
                params={"drop_pending_updates": False},
                timeout=8,
            ).json()
            if not r.get("ok"):
                log.warning(f"[TG AI CHAT] deleteWebhook warning: {r}")
        except Exception as e:
            self._reset_session("_poll_session")
            log.warning(f"[TG AI CHAT] deleteWebhook error: {e}")

    def _flush_old_updates(self):
        try:
            r = self._poll_session.get(
                f"https://api.telegram.org/bot{self.tg_token}/getUpdates",
                params={"timeout": 1},
                timeout=8,
            ).json()
            if not r.get("ok"):
                log.warning(f"[TG AI CHAT] Flush getUpdates failed: {r}")
                return
            results = r.get("result") or []
            if results:
                self.last_update_id = int(results[-1]["update_id"])
                log.info(f"[TG AI CHAT] Flushed {len(results)} old update(s). Last ID: {self.last_update_id}")
        except Exception as e:
            self._reset_session("_poll_session")
            log.warning(f"[TG AI CHAT] Flush error: {e}")

    def _send_reply(self, text: str):
        if not self.tg_token or not self.tg_chat_id or not text:
            return
        for attempt in range(2):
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
                if resp.get("ok"):
                    return
                fallback = self._send_session.post(
                    f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                    json={
                        "chat_id": self.tg_chat_id,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                    timeout=10,
                ).json()
                if fallback.get("ok"):
                    return
            except Exception as e:
                self._reset_session("_send_session")
                if attempt == 1:
                    log.warning(f"[TG AI CHAT] Send failed: {e}")
                else:
                    time.sleep(1.0)

    def send_proactive_update(self, text: str):
        self._send_reply(text)

    def _build_live_context(self, include_chain: bool = False) -> str:
        now_ist = datetime.now(IST)
        parts = [f"Current IST Time: {now_ist.strftime('%A, %d %B %Y %H:%M IST')}"]
        if self.engine is not None:
            vb = getattr(self.engine, "vwap_bot", None)
            if vb is not None:
                pos = getattr(vb, "active_positions", {}) or {}
                if pos:
                    p_str = ", ".join(
                        f"{sym} ({p.get('side')} @ {p.get('entry_price')}, SL {p.get('current_sl')})"
                        for sym, p in pos.items()
                    )
                    parts.append(f"VWAP Open Positions: {p_str}")
                else:
                    parts.append("VWAP Open Positions: None")
            agent = getattr(self.engine, "ai_agent", None)
            if agent is not None and getattr(agent, "last_regimes", None):
                parts.append(f"AI Regimes: {agent.last_regimes}")
            day_pnl = getattr(self.engine, "day_pnl", None)
            if day_pnl is not None:
                parts.append(f"Day Net P&L: {day_pnl}")
        parts.append(self._fetch_upstox_live_market(include_chain=include_chain))
        return "\n".join(parts)

    def _call_gemini(self, payload: dict, timeout: int = 15) -> str:
        if not GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY is missing")
        models_to_try = [GEMINI_MODEL]
        for fb in ("gemini-3.5-flash-lite", "gemini-3.8-flash"):
            if fb not in models_to_try:
                models_to_try.append(fb)
        last_err = None
        for model_name in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
            try:
                r = requests.post(url, json=payload, timeout=timeout).json()
                if "candidates" in r and r["candidates"]:
                    return r["candidates"][0]["content"]["parts"][0]["text"].strip()
                last_err = r.get("error", {}).get("message", str(r)[:250])
            except Exception as e:
                last_err = str(e)
        raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")

    def _chat_with_gemini(self, user_text: str) -> str:
        if not GEMINI_API_KEY:
            return "GEMINI_API_KEY is not configured."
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
        except Exception as e:
            log.error(f"[TG AI CHAT] Gemini chat error: {e}")
            return "AI service is temporarily unavailable."

    def _interpret_reply_with_ai(self, user_text: str, trade_context: str) -> dict:
        if not GEMINI_API_KEY:
            low = user_text.lower()
            if any(w in low for w in ("no", "nako", "stop", "skip", "थांब", "नको", "2", "cancel")):
                return {"intent": "SKIP", "reply": "Trade skipped as instructed."}
            return {"intent": "TAKE", "reply": "Proceeding with trade execution."}
        prompt = (
            f"Trade Setup Context: {trade_context}\nUser replied: \"{user_text}\"\n"
            "First line: TAKE, SKIP, or UNCLEAR. Second line: one short confirmation sentence."
        )
        try:
            raw = self._call_gemini({"contents": [{"role": "user", "parts": [{"text": prompt}]}]}, timeout=12)
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            first = lines[0].upper() if lines else "UNCLEAR"
            reply = lines[1] if len(lines) > 1 else ""
            if "SKIP" in first:
                return {"intent": "SKIP", "reply": reply or "Trade skipped as instructed."}
            if "TAKE" in first:
                return {"intent": "TAKE", "reply": reply or "Proceeding with trade execution."}
            return {"intent": "UNCLEAR", "reply": reply or "Reply with TAKE (1) or SKIP (2)."}
        except Exception:
            return {"intent": "TAKE", "reply": "Proceeding with auto-execution."}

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
            reply = self._chat_with_gemini(text)
            self._send_reply(reply)

    def _record_poll_error(self, exc: Exception):
        self._poll_fail_count += 1
        self._reset_session("_poll_session")
        now_ts = time.monotonic()
        if (now_ts - self._last_poll_err_log) >= POLL_LOG_INTERVAL_SEC:
            self._last_poll_err_log = now_ts
            log.warning(
                f"[TG AI CHAT] Poll flap #{self._poll_fail_count} "
                f"(backoff {self._poll_backoff:.0f}s): {type(exc).__name__}"
            )
        sleep_for = self._poll_backoff
        self._poll_backoff = min(self._poll_backoff * 1.7, POLL_BACKOFF_MAX)
        time.sleep(sleep_for)

    def ask_trade_permission_auto(self, summary_text: str, timeout_sec: int = 60) -> bool:
        if not self.tg_token or not self.tg_chat_id:
            return True
        with self._lock:
            self._in_permission_wait = True
        try:
            self._send_reply(f"{summary_text}\n\n<i>No response within {timeout_sec}s will proceed with auto-execution.</i>")
            start_ts = time.time()
            perm_backoff = 2.0
            while (time.time() - start_ts) < timeout_sec:
                try:
                    resp = self._poll_session.get(
                        f"https://api.telegram.org/bot{self.tg_token}/getUpdates",
                        params={"timeout": 5, "offset": self.last_update_id + 1},
                        timeout=12,
                    ).json()
                    perm_backoff = 2.0
                    for upd in (resp.get("result") or []):
                        self.last_update_id = max(self.last_update_id, int(upd["update_id"]))
                        msg = upd.get("message") or {}
                        chat_id = str((msg.get("chat") or {}).get("id", ""))
                        text = (msg.get("text") or "").strip()
                        if chat_id != self.tg_chat_id or not text:
                            continue
                        self.last_reply = text
                        res = self._interpret_reply_with_ai(text, summary_text)
                        if res["intent"] == "SKIP":
                            self._send_reply(res["reply"])
                            return False
                        if res["intent"] == "TAKE":
                            self._send_reply(res["reply"])
                            return True
                except Exception:
                    self._reset_session("_poll_session")
                    sleep_for = min(perm_backoff, max(0.5, timeout_sec - (time.time() - start_ts)))
                    time.sleep(sleep_for)
                    perm_backoff = min(perm_backoff * 1.5, 10.0)
            self._send_reply("No response received within timeout. Proceeding with auto-execution.")
            return True
        finally:
            with self._lock:
                self._in_permission_wait = False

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
                            log.warning("[TG AI CHAT] 409 Conflict (duplicate poller active). Backing off 30s...")
                        time.sleep(30.0)
                    else:
                        log.warning(f"[TG AI CHAT] getUpdates error: {resp}")
                        time.sleep(5.0)
                    continue

                if self._poll_fail_count > 0:
                    log.info(f"[TG AI CHAT] Poll restored after {self._poll_fail_count} error(s).")
                    self._poll_fail_count = 0
                    self._poll_backoff = POLL_BACKOFF_MIN

                self._process_updates(resp.get("result") or [])
            except Exception as e:
                self._record_poll_error(e)
