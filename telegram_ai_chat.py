# ==============================================================================
# FILE: telegram_ai_chat.py
# Professional Two-Way Telegram AI Co-Pilot (100% Free Upstox API + Gemini)
# - Zero google_search quota errors: fetches LIVE Spot, Expiry, PCR & OI from Upstox API
# - Strict, concise, institutional tone (Marathi / English / Hinglish)
# - Zero hallucination: answers strictly from verified Upstox + Engine snapshot
# - Auto-Take trade permission + detailed logging + model fallback + 409 backoff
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


class TelegramAIChat:
    def __init__(self, engine=None, tg_token: str = None, tg_chat_id: str = None):
        self.engine = engine
        self.tg_token = (tg_token or TG_BOT_TOKEN).strip()
        self.tg_chat_id = str(tg_chat_id or TG_CHAT_ID).strip()
        self.last_update_id = 0
        self._running = False
        self._in_permission_wait = False
        self._lock = threading.Lock()
        self._last_409_log_ts = 0.0

    def start(self):
        """Starts background Telegram listener for two-way chat."""
        if not self.tg_token or not self.tg_chat_id:
            log.warning("[TG AI CHAT] Telegram token/chat_id missing. Chat disabled.")
            return
        if self._running:
            return
        self._running = True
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
        return {
            "Authorization": f"Bearer {tok}",
            "Accept": "application/json",
        }

    def _fetch_upstox_live_market(self, include_chain: bool = False) -> str:
        """Fetches real-time Spot LTP, next Expiry, Total CE/PE OI & PCR from Upstox API."""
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
                    ce_oi = 0.0
                    pe_oi = 0.0
                    ce_oi_chg = 0.0
                    pe_oi_chg = 0.0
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
                        f"{sym} EXPIRY: {next_exp}{is_today} | "
                        f"PCR: {pcr:.2f} | "
                        f"CE OI: {ce_oi:,.0f} (Chg: {ce_oi_chg:+,.0f}) | "
                        f"PE OI: {pe_oi:,.0f} (Chg: {pe_oi_chg:+,.0f})"
                    )
                except Exception as e:
                    log.warning(f"[TG AI CHAT] Upstox chain error ({sym}): {e}")

        return "\n".join(lines) if lines else "Upstox live market data temporarily unavailable."

    def _ensure_polling_ready(self):
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{self.tg_token}/deleteWebhook",
                params={"drop_pending_updates": False},
                timeout=8,
            ).json()
            if not r.get("ok"):
                log.warning(f"[TG AI CHAT] deleteWebhook warning: {r}")
        except Exception as e:
            log.warning(f"[TG AI CHAT] deleteWebhook error: {e}")

    def _flush_old_updates(self):
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{self.tg_token}/getUpdates",
                params={"timeout": 1},
                timeout=5,
            ).json()
            if not r.get("ok"):
                log.warning(f"[TG AI CHAT] Flush getUpdates failed: {r}")
                return
            results = r.get("result") or []
            if results:
                self.last_update_id = results[-1]["update_id"]
                log.info(f"[TG AI CHAT] Flushed {len(results)} old update(s). Last ID: {self.last_update_id}")
        except Exception as e:
            log.warning(f"[TG AI CHAT] Flush error: {e}")

    def _send_reply(self, text: str):
        if not self.tg_token or not self.tg_chat_id or not text:
            return
        try:
            resp = requests.post(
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
                log.warning(f"[TG AI CHAT] HTML send failed ({resp.get('description')}), retrying plain text...")
                requests.post(
                    f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                    json={"chat_id": self.tg_chat_id, "text": text, "disable_web_page_preview": True},
                    timeout=10,
                )
        except Exception as e:
            log.warning(f"[TG AI CHAT] Send failed: {e}")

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
            if agent is not None:
                regimes = getattr(agent, "last_regimes", None)
                if regimes:
                    parts.append(f"AI Regimes: {regimes}")

            day_pnl = getattr(self.engine, "day_pnl", None)
            if day_pnl is not None:
                parts.append(f"Day Net P&L: {day_pnl}")

        upstox_ctx = self._fetch_upstox_live_market(include_chain=include_chain)
        parts.append(upstox_ctx)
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
                err_msg = r.get("error", {}).get("message", str(r)[:250])
                log.warning(f"[TG AI CHAT] Model '{model_name}' error: {err_msg}")
                last_err = err_msg
            except Exception as e:
                log.warning(f"[TG AI CHAT] Model '{model_name}' exception: {e}")
                last_err = str(e)
        raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")

    def _chat_with_gemini(self, user_text: str) -> str:
        if not GEMINI_API_KEY:
            return "GEMINI_API_KEY is not configured."

        low = user_text.lower()
        need_chain = any(
            w in low
            for w in ("pcr", "oi", "expiry", "option", "chain", "call", "put", "ce", "pe", "up", "down", "red", "green")
        )
        live_ctx = self._build_live_context(include_chain=need_chain)

        prompt = (
            "You are a professional, institutional-grade Indian F&O trading system assistant on Telegram.\n"
            "Strict rules:\n"
            "- Tone: calm, factual, concise, and professional (English or clean Marathi/Hinglish matching the user).\n"
            "- NEVER use slang, 'boss', 'bhai', 'arre', jokes, or emojis.\n"
            "- Use ONLY the verified numbers from the Live Upstox & System Snapshot below.\n"
            "- NEVER invent, guess, or estimate prices, PCR, OI change, or expiry dates.\n"
            "- If a metric is missing from the snapshot, explicitly state it is not available.\n\n"
            f"Live Upstox & System Snapshot:\n{live_ctx}\n\n"
            f"User Message: \"{user_text}\"\n\n"
            "Respond clearly in 2-5 concise lines."
        )
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        try:
            return self._call_gemini(payload, timeout=15)
        except Exception as e:
            log.error(f"[TG AI CHAT] Gemini chat error: {e}")
            return "AI service is temporarily unavailable. Please retry in a moment."

    def _interpret_reply_with_ai(self, user_text: str, trade_context: str) -> dict:
        if not GEMINI_API_KEY:
            low = user_text.lower()
            if any(w in low for w in ("no", "nako", "stop", "skip", "थांब", "नको", "2", "cancel")):
                return {"intent": "SKIP", "reply": "Trade skipped as instructed."}
            return {"intent": "TAKE", "reply": "Proceeding with trade execution."}

        prompt = (
            f"Trade Setup Context: {trade_context}\n"
            f"User replied on Telegram: \"{user_text}\"\n\n"
            "Identify user's intent on the FIRST line with one word only: TAKE, SKIP, or UNCLEAR.\n"
            "On the SECOND line, write one short, professional confirmation sentence (no slang, no emojis).\n"
            "Examples:\n"
            "- 'ok', '1', 'yes', 'take', 'ghe', 'go', 'hmm' -> TAKE\n"
            "- 'no', 'nako', 'thamb', 'skip', 'nahi', 'cancel', '2' -> SKIP\n"
            "No markdown, no extra lines."
        )
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        try:
            raw = self._call_gemini(payload, timeout=12)
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            first = lines[0].upper() if lines else "UNCLEAR"
            reply = lines[1] if len(lines) > 1 else ""
            if "SKIP" in first:
                return {"intent": "SKIP", "reply": reply or "Trade skipped as instructed."}
            if "TAKE" in first:
                return {"intent": "TAKE", "reply": reply or "Proceeding with trade execution."}
            return {"intent": "UNCLEAR", "reply": reply or "Please reply with TAKE (1) or SKIP (2)."}
        except Exception as e:
            log.warning(f"[TG AI CHAT] Intent parse error: {e}")
            return {"intent": "TAKE", "reply": "Intent service delayed. Proceeding with auto-execution."}

    def ask_trade_permission_auto(self, summary_text: str, timeout_sec: int = 60) -> bool:
        if not self.tg_token or not self.tg_chat_id:
            return True

        with self._lock:
            self._in_permission_wait = True
        try:
            self._send_reply(
                f"{summary_text}\n\n"
                f"<i>No response within {timeout_sec}s will proceed with auto-execution.</i>"
            )
            start_ts = time.time()
            while (time.time() - start_ts) < timeout_sec:
                try:
                    resp = requests.get(
                        f"https://api.telegram.org/bot{self.tg_token}/getUpdates",
                        params={"timeout": 5, "offset": self.last_update_id + 1},
                        timeout=8,
                    ).json()
                    for upd in (resp.get("result") or []):
                        self.last_update_id = upd["update_id"]
                        msg = upd.get("message") or {}
                        chat_id = str((msg.get("chat") or {}).get("id", ""))
                        text = (msg.get("text") or "").strip()
                        if chat_id != self.tg_chat_id or not text:
                            continue

                        log.info(f"[TG AI CHAT] Permission reply received: '{text}'")
                        res = self._interpret_reply_with_ai(text, summary_text)
                        if res["intent"] == "SKIP":
                            self._send_reply(res["reply"])
                            return False
                        if res["intent"] == "TAKE":
                            self._send_reply(res["reply"])
                            return True
                        if res["reply"]:
                            self._send_reply(res["reply"])
                except Exception as e:
                    log.warning(f"[TG AI CHAT] Permission poll error: {e}")
                    time.sleep(1)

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
                resp = requests.get(
                    f"https://api.telegram.org/bot{self.tg_token}/getUpdates",
                    params={"timeout": 10, "offset": self.last_update_id + 1},
                    timeout=15,
                ).json()
                if not resp.get("ok"):
                    err_code = resp.get("error_code")
                    if err_code == 409:
                        now_ts = time.time()
                        if now_ts - self._last_409_log_ts >= 60:
                            self._last_409_log_ts = now_ts
                            log.warning("[TG AI CHAT] 409 Conflict (duplicate poller active). Backing off 15s...")
                        time.sleep(15)
                    else:
                        log.warning(f"[TG AI CHAT] getUpdates error: {resp}")
                        time.sleep(3)
                    continue
                for upd in (resp.get("result") or []):
                    self.last_update_id = upd["update_id"]
                    msg = upd.get("message") or {}
                    chat_id = str((msg.get("chat") or {}).get("id", ""))
                    text = (msg.get("text") or "").strip()
                    if not text:
                        continue
                    if chat_id != self.tg_chat_id:
                        log.warning(
                            f"[TG AI CHAT] Ignored message from unauthorized chat_id={chat_id} "
                            f"(expected={self.tg_chat_id})"
                        )
                        continue
                    log.info(f"[TG AI CHAT] Incoming: '{text}'")
                    reply = self._chat_with_gemini(text)
                    log.info(f"[TG AI CHAT] Replying ({len(reply)} chars)...")
                    self._send_reply(reply)
            except Exception as e:
                log.warning(f"[TG AI CHAT] Poll loop error: {e}")
                time.sleep(2)
