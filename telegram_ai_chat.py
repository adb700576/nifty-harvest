# ==============================================================================
# FILE: telegram_ai_chat.py
# Autonomous Two-Way Telegram AI Co-Pilot (Powered by Gemini API)
# - Natural Marathi/Hinglish chat with live engine/tick context
# - Auto-Take trade permission (understands "hmm", "1", "ok", "थांब", etc.)
# - Google Search Grounding for live Moneycontrol/market sentiment
# ==============================================================================
import os
import time
import threading
import logging
import requests

log = logging.getLogger("TG_AI_CHAT")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL   = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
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
        """Starts background Telegram listener for natural two-way chat."""
        if not self.tg_token or not self.tg_chat_id:
            log.warning("[TG AI CHAT] Telegram token/chat_id missing. Chat disabled.")
            return
        if self._running:
            return
        self._running = True
        self._flush_old_updates()
        threading.Thread(target=self._poll_loop, daemon=True, name="TelegramAIChat").start()
        log.info("[TG AI CHAT] Started Two-Way Gemini Telegram Co-Pilot.")

    def stop(self):
        self._running = False

    def _flush_old_updates(self):
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{self.tg_token}/getUpdates",
                params={"timeout": 1},
                timeout=5,
            ).json()
            results = r.get("result") or []
            if results:
                self.last_update_id = results[-1]["update_id"]
        except Exception:
            pass

    def _send_reply(self, text: str):
        if not self.tg_token or not self.tg_chat_id or not text:
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                json={
                    "chat_id": self.tg_chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=10,
            )
        except Exception as e:
            log.warning(f"[TG AI CHAT] Send failed: {e}")

    def send_proactive_update(self, text: str):
        """One-way proactive Marathi/Hinglish live update to Telegram."""
        self._send_reply(text)

    def _build_live_context(self) -> str:
        """Collects compact live snapshot from engine/positions/ai_agent."""
        parts = []
        if self.engine is not None:
            vb = getattr(self.engine, "vwap_bot", None)
            if vb is not None:
                pos = getattr(vb, "active_positions", {}) or {}
                if pos:
                    p_str = ", ".join(
                        f"{sym} ({p.get('side')} @ {p.get('entry_price')}, SL {p.get('current_sl')})"
                        for sym, p in pos.items()
                    )
                    parts.append(f"Open Positions: {p_str}")
                else:
                    parts.append("Open Positions: None")
            agent = getattr(self.engine, "ai_agent", None)
            if agent is not None:
                regimes = getattr(agent, "last_regimes", None)
                if regimes:
                    parts.append(f"Regimes: {regimes}")
        return " | ".join(parts) if parts else "No live engine context attached."

    def check_market_web_sentiment(self, query: str = "NIFTY BankNifty latest sentiment Moneycontrol news today") -> str:
        """Uses Gemini API Google Search Grounding (no Chrome needed)."""
        if not GEMINI_API_KEY:
            return "GEMINI_API_KEY missing."
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        payload = {
            "contents": [{
                "role": "user",
                "parts": [{
                    "text": (
                        f"Search Moneycontrol, Economic Times, LiveMint and major Indian trading sites for: {query}. "
                        "Give a short, direct Marathi/Hinglish summary for an intraday trader: "
                        "1) Overall Sentiment (Bullish / Bearish / Neutral) "
                        "2) Any sudden negative news, war risk, or heavyweights (HDFC/ICICI/SBI) alert "
                        "3) Clear trading bias (CE / PE / Wait)."
                    )
                }]
            }],
            "tools": [{"google_search": {}}],
        }
        try:
            r = requests.post(url, json=payload, timeout=15).json()
            return r["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as e:
            return f"Web search error: {e}"

    def _chat_with_gemini(self, user_text: str) -> str:
        if not GEMINI_API_KEY:
            return "GEMINI_API_KEY सेट नाहीये, त्यामुळे आत्ता मी AI रिप्लाय देऊ शकत नाही."

        live_ctx = self._build_live_context()
        needs_web = any(
            w in user_text.lower()
            for w in ("news", "sentiment", "moneycontrol", "war", "hdfc", "icici", "sbi", "बातमी", "सेटिमेंट")
        )
        if needs_web:
            return self.check_market_web_sentiment(user_text)

        prompt = (
            "You are an autonomous, mature Indian intraday F&O AI Trading Co-Pilot talking to your trader on Telegram.\n"
            "Speak naturally, warmly, and concisely in Marathi/Hinglish (no robotic templates, no extra disclaimers).\n"
            f"Live System Snapshot: {live_ctx}\n"
            f"User Message: \"{user_text}\"\n\n"
            "Reply directly in 2-4 crisp sentences like a smart trading partner."
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        try:
            r = requests.post(
                url,
                json={"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
                timeout=12,
            ).json()
            return r["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as e:
            log.warning(f"[TG AI CHAT] Gemini chat error: {e}")
            return "आत्ता AI कडून रिप्लाय यायला थोडा उशीर होतोय, जरा पुन्हा विचार."

    def _interpret_reply_with_ai(self, user_text: str, trade_context: str) -> dict:
        """Understands natural replies ('hmm', '1', 'ok', 'घे', 'थांब') via Gemini."""
        if not GEMINI_API_KEY:
            low = user_text.lower()
            if any(w in low for w in ("no", "nako", "stop", "skip", "थांब", "नको", "2")):
                return {"intent": "SKIP", "reply": "ठीक आहे, हा ट्रेड मी स्किप केला आहे."}
            return {"intent": "TAKE", "reply": "ओके, घेतोय ट्रेड!"}

        prompt = (
            f"Trade Setup Context: {trade_context}\n"
            f"User replied on Telegram: \"{user_text}\"\n\n"
            "Identify user's intent in one word on the FIRST line: TAKE, SKIP, or UNCLEAR.\n"
            "On the SECOND line, write a short, natural Marathi/Hinglish reply like a trading buddy.\n"
            "Examples:\n"
            "- 'hmm', 'ok', '1', 'ghe', 'go', 'chalel', 'bgh tujhya hishobane' -> TAKE\n"
            "- 'no', 'nako', 'thamb', 'skip', 'nahi', 'cancel', '2' -> SKIP\n"
            "No markdown, no extra lines."
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        try:
            r = requests.post(
                url,
                json={"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
                timeout=10,
            ).json()
            raw = r["candidates"][0]["content"]["parts"][0]["text"].strip()
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            first = lines[0].upper() if lines else "UNCLEAR"
            reply = lines[1] if len(lines) > 1 else ""
            if "SKIP" in first:
                return {"intent": "SKIP", "reply": reply or "ठीक आहे, हा ट्रेड मी स्किप केला आहे."}
            if "TAKE" in first:
                return {"intent": "TAKE", "reply": reply or "ओके, घेतोय ट्रेड!"}
            return {"intent": "UNCLEAR", "reply": reply}
        except Exception as e:
            log.warning(f"[TG AI CHAT] Intent parse error: {e}")
            return {"intent": "TAKE", "reply": "AI थोडा स्लो होता, म्हणून मी ऑटो-एन्ट्री घेत आहे."}

    def ask_trade_permission_auto(self, summary_text: str, timeout_sec: int = 60) -> bool:
        """
        Asks permission naturally on Telegram:
        - Any reply ('hmm', 'ok', '1', 'थांब') -> Gemini interprets intent.
        - No reply (timeout) -> Auto-Take (returns True).
        """
        if not self.tg_token or not self.tg_chat_id:
            return True

        with self._lock:
            self._in_permission_wait = True
        try:
            self._send_reply(
                f"{summary_text}\n\n"
                f"<i>({timeout_sec} सेकंदांत काहीच रिप्लाय नाही आला तर मी स्वतः घेतोय.)</i>"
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

                        res = self._interpret_reply_with_ai(text, summary_text)
                        if res["intent"] == "SKIP":
                            self._send_reply(res["reply"])
                            return False
                        if res["intent"] == "TAKE":
                            self._send_reply(res["reply"])
                            return True
                        if res["reply"]:
                            self._send_reply(res["reply"])
                except Exception:
                    time.sleep(1)

            self._send_reply("रिप्लाय आला नाही, म्हणून मी ऑटो-एन्ट्री घेतली आहे!")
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
                for upd in (resp.get("result") or []):
                    self.last_update_id = upd["update_id"]
                    msg = upd.get("message") or {}
                    chat_id = str((msg.get("chat") or {}).get("id", ""))
                    text = (msg.get("text") or "").strip()
                    if chat_id != self.tg_chat_id or not text:
                        continue
                    reply = self._chat_with_gemini(text)
                    self._send_reply(reply)
            except Exception:
                time.sleep(2)
