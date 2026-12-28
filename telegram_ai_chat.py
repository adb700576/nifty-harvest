# ==============================================================================
# FILE: telegram_ai_chat.py
# Professional Two-Way Telegram AI Co-Pilot (Powered by Gemini API)
# - Strict, concise, institutional tone (Marathi / English / Hinglish)
# - Zero hallucination: injects exact IST date/day + live engine snapshot
# - Automatic Google Search Grounding for market levels, PCR, OI, expiry & news
# - Auto-Take trade permission + detailed logging + model fallback (3.5-flash-lite / 3.8-flash)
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


class TelegramAIChat:
    def __init__(self, engine=None, tg_token: str = None, tg_chat_id: str = None):
        self.engine = engine
        self.tg_token = (tg_token or TG_BOT_TOKEN).strip()
        self.tg_chat_id = str(tg_chat_id or TG_CHAT_ID).strip()
        self.last_update_id = 0
        self._running = False
        self._in_permission_wait = False
        self._lock = threading.Lock()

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
            f"(model={GEMINI_MODEL}, chat_id={self.tg_chat_id}, key={'SET' if GEMINI_API_KEY else 'MISSING'})."
        )

    def stop(self):
        self._running = False

    def _ensure_polling_ready(self):
        """Removes any stale webhook so getUpdates polling always works."""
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
        """One-way proactive live update to Telegram."""
        self._send_reply(text)

    def _build_live_context(self) -> str:
        """Collects verified live snapshot from engine/positions/ai_agent."""
        now_ist = datetime.now(IST)
        parts = [f"Current IST Time: {now_ist.strftime('%A, %d %B %Y %H:%M IST')}"]

        if self.engine is not None:
            # 1) VWAP Bot Positions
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

            # 2) AI Agent Regimes
            agent = getattr(self.engine, "ai_agent", None)
            if agent is not None:
                regimes = getattr(agent, "last_regimes", None)
                if regimes:
                    parts.append(f"AI Regimes: {regimes}")

            # 3) Live Feed / Index 32-Bit snapshot if attached
            day_pnl = getattr(self.engine, "day_pnl", None)
            if day_pnl is not None:
                parts.append(f"Day Net P&L: {day_pnl}")

        return " | ".join(parts)

    def _call_gemini(self, payload: dict, timeout: int = 18) -> str:
        """Calls Gemini with automatic fallback and clear error logging."""
        if not GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY is missing")

        models_to_try = [GEMINI_MODEL]
        for fb in ("gemini-3.8-flash", "gemini-3.5-flash-lite"):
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

    def check_market_web_sentiment(self, query: str) -> str:
        """Uses Gemini Google Search Grounding for verified real-time market facts."""
        if not GEMINI_API_KEY:
            return "GEMINI_API_KEY missing."
        now_str = datetime.now(IST).strftime("%A, %d %B %Y %H:%M IST")
        payload = {
            "contents": [{
                "role": "user",
                "parts": [{
                    "text": (
                        f"Current date and time: {now_str}.\n"
                        f"User query: {query}\n\n"
                        "Search reliable Indian market sources (NSE, BSE, Moneycontrol, Economic Times, LiveMint) "
                        "for verified, current information.\n"
                        "Rules:\n"
                        "- Be professional, direct, and concise (3-5 lines max).\n"
                        "- No slang, no 'boss/bhai', no jokes, no emojis.\n"
                        "- State ONLY verified facts from search results. If exact live PCR, OI change, or intraday "
                        "level is not found in search, explicitly state 'Exact live data not available via web search.'"
                    )
                }]
            }],
            "tools": [{"google_search": {}}],
        }
        try:
            return self._call_gemini(payload, timeout=20)
        except Exception as e:
            log.error(f"[TG AI CHAT] Web search failed: {e}")
            return f"Web data fetch failed: {e}"

    def _chat_with_gemini(self, user_text: str) -> str:
        if not GEMINI_API_KEY:
            return "GEMINI_API_KEY is not configured."

        low = user_text.lower()
        needs_web = any(
            w in low
            for w in (
                "news", "sentiment", "setiment", "moneycontrol", "war",
                "hdfc", "icici", "sbi", "बातमी", "सेटिमेंट",
                "nifty", "banknifty", "sensex", "pcr", "oi", "expiry",
                "up", "down", "red", "green", "level", "price", "market",
            )
        )
        if needs_web:
            return self.check_market_web_sentiment(user_text)

        live_ctx = self._build_live_context()
        prompt = (
            "You are a professional, institutional-grade Indian F&O trading system assistant on Telegram.\n"
            "Strict style rules:\n"
            "- Tone: calm, factual, concise, and professional (English or clean Marathi/Hinglish matching the user).\n"
            "- NEVER use slang, 'boss', 'bhai', 'arre', jokes, or emojis.\n"
            "- NEVER invent, guess, or estimate market prices, Nifty levels, PCR, OI change, or expiry dates.\n"
            "- If a metric is not present in the Live System Snapshot below, explicitly say it is not available.\n\n"
            f"Live System Snapshot:\n{live_ctx}\n\n"
            f"User Message: \"{user_text}\"\n\n"
            "Respond clearly in 2-4 concise sentences."
        )
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        try:
            return self._call_gemini(payload, timeout=15)
        except Exception as e:
            log.error(f"[TG AI CHAT] Gemini chat error: {e}")
            return "AI service is temporarily unavailable. Please retry in a moment."

    def _interpret_reply_with_ai(self, user_text: str, trade_context: str) -> dict:
        """Interprets trade permission replies ('ok', '1', 'take', 'skip', 'no')."""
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
        """
        Asks permission on Telegram:
        - Explicit TAKE / SKIP reply -> interpreted via Gemini.
        - Timeout without reply -> Auto-Take (returns True).
        """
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
