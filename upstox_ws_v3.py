# ==============================================================================
# FILE: upstox_ws_v3.py
# Upstox Market Data Feed V3 Client (using upstox_client.MarketDataStreamerV3)
# Supports: ltpc, option_greeks, full, full_d30 | Methods: sub, change_mode, unsub
# Captures: LTPC, Greeks (delta/theta/gamma/vega/rho), OHLC (1d/I1), ATP, OI, CAS
# Includes: on_tick_cb hook for real-time tick-by-tick AI Agent capture
# ==============================================================================
import threading
import logging
import time

try:
    import upstox_client
    HAS_UPSTOX_WS = True
except ImportError:
    HAS_UPSTOX_WS = False

log = logging.getLogger("UPSTOX_WS_V3")


class UpstoxMarketFeedV3:
    def __init__(self, access_token: str, initial_keys: list = None, mode: str = "full", on_tick_cb=None):
        self.access_token = access_token
        self.mode = mode  # "ltpc" | "option_greeks" | "full" | "full_d30"
        self.on_tick_cb = on_tick_cb
        self.subscribed_keys = list(dict.fromkeys(initial_keys or []))
        self._lock = threading.Lock()
        self._cache = {}
        self.segment_status = {}
        self.cas_market_status = {}
        self.pre_open_status = {}
        self._streamer = None
        self._running = False

    def start(self):
        if not HAS_UPSTOX_WS or not self.access_token:
            log.warning("[WS V3] upstox_client SDK or token missing. Using REST fallback.")
            return
        if self._running:
            return
        self._running = True

        def _run():
            try:
                cfg = upstox_client.Configuration()
                cfg.access_token = self.access_token
                api_client = upstox_client.ApiClient(cfg)

                self._streamer = upstox_client.MarketDataStreamerV3(
                    api_client, self.subscribed_keys, self.mode
                )
                self._streamer.on("message", self._on_message)
                self._streamer.on("error", lambda err: log.warning(f"[WS V3 ERROR] {err}"))
                self._streamer.on("close", lambda *args: log.info("[WS V3] Connection closed."))
                self._streamer.auto_reconnect(True, 5, 10)
                log.info(f"[WS V3] Connecting {len(self.subscribed_keys)} keys in '{self.mode}' mode...")
                self._streamer.connect()
            except Exception as e:
                log.warning(f"[WS V3] Streamer exception: {e}")
                self._running = False

        threading.Thread(target=_run, daemon=True, name="UpstoxWSV3").start()

    def subscribe(self, keys: list, mode: str = None):
        """method: 'sub' — subscribes new instrument keys."""
        new_keys = [k for k in dict.fromkeys(keys) if k and k not in self.subscribed_keys]
        if not new_keys:
            return
        self.subscribed_keys.extend(new_keys)
        if self._streamer is not None:
            try:
                self._streamer.subscribe(new_keys, mode or self.mode)
            except Exception as e:
                log.warning(f"[WS V3] Subscribe warning: {e}")

    def change_mode(self, keys: list, new_mode: str):
        """method: 'change_mode' — switches mode without re-subscribing."""
        if not keys or not new_mode or self._streamer is None:
            return
        try:
            self._streamer.change_mode(list(dict.fromkeys(keys)), new_mode)
        except Exception as e:
            log.warning(f"[WS V3] change_mode warning: {e}")

    def unsubscribe(self, keys: list):
        """method: 'unsub' — unsubscribes instrument keys."""
        rem = [k for k in keys if k in self.subscribed_keys]
        if not rem:
            return
        for k in rem:
            self.subscribed_keys.remove(k)
        if self._streamer is not None:
            try:
                self._streamer.unsubscribe(rem)
            except Exception as e:
                log.warning(f"[WS V3] Unsubscribe warning: {e}")

    def _on_message(self, message: dict):
        if not isinstance(message, dict):
            return

        msg_type = message.get("type")

        # 1) First tick: market_info
        if msg_type == "market_info":
            mi = message.get("marketInfo") or {}
            with self._lock:
                self.segment_status = mi.get("segmentStatus") or {}
                self.cas_market_status = mi.get("casMarketStatus") or {}
                self.pre_open_status = mi.get("preOpenSessionStatus") or {}
            return

        # 2) Subsequent ticks: live_feed snapshot & real-time updates
        feeds = message.get("feeds") or {}
        if not feeds:
            return
        now_ts = time.time()

        tick_dispatch = []
        with self._lock:
            for ik, data in feeds.items():
                norm_key = ik.replace(":", "|")
                entry = self._cache.get(norm_key, {})
                entry["ts"] = now_ts
                entry["current_ts"] = message.get("currentTs")

                # Mode: ltpc
                if "ltpc" in data:
                    ltpc = data["ltpc"] or {}
                    entry["ltp"] = float(ltpc.get("ltp") or entry.get("ltp", 0.0))
                    entry["cp"] = float(ltpc.get("cp") or entry.get("cp", 0.0))
                    entry["ltt"] = ltpc.get("ltt", entry.get("ltt"))
                    entry["ltq"] = ltpc.get("ltq", entry.get("ltq"))
                    if ltpc.get("iep") is not None:
                        entry["iep"] = float(ltpc["iep"])

                # Mode: option_greeks (firstLevelWithGreeks)
                if "firstLevelWithGreeks" in data:
                    fg = data["firstLevelWithGreeks"] or {}
                    ltpc = fg.get("ltpc") or {}
                    fd = fg.get("firstDepth") or {}
                    greeks = fg.get("optionGreeks") or {}

                    entry["ltp"] = float(ltpc.get("ltp") or entry.get("ltp", 0.0))
                    entry["cp"] = float(ltpc.get("cp") or entry.get("cp", 0.0))
                    if ltpc.get("iep") is not None:
                        entry["iep"] = float(ltpc["iep"])

                    entry["bid_p"] = float(fd.get("bidP") or entry.get("bid_p", 0.0))
                    entry["ask_p"] = float(fd.get("askP") or entry.get("ask_p", 0.0))
                    entry["oi"] = float(fg.get("oi") or entry.get("oi", 0.0))
                    entry["vtt"] = float(fg.get("vtt") or entry.get("vtt", 0.0))
                    entry["iv"] = float(fg.get("iv") or entry.get("iv", 0.0))
                    if greeks:
                        entry["delta"] = float(greeks.get("delta", entry.get("delta", 0.50)))
                        entry["theta"] = float(greeks.get("theta", entry.get("theta", 0.0)))
                        entry["gamma"] = float(greeks.get("gamma", entry.get("gamma", 0.0)))
                        entry["vega"] = float(greeks.get("vega", entry.get("vega", 0.0)))
                        entry["rho"] = float(greeks.get("rho", entry.get("rho", 0.0)))

                # Mode: full / full_d30 (fullFeed.marketFF)
                if "fullFeed" in data:
                    mff = (data["fullFeed"] or {}).get("marketFF") or {}
                    ltpc = mff.get("ltpc") or {}
                    greeks = mff.get("optionGreeks") or {}

                    entry["ltp"] = float(ltpc.get("ltp") or entry.get("ltp", 0.0))
                    entry["cp"] = float(ltpc.get("cp") or entry.get("cp", 0.0))
                    entry["atp"] = float(mff.get("atp") or entry.get("atp", 0.0))
                    entry["vtt"] = float(mff.get("vtt") or entry.get("vtt", 0.0))
                    entry["oi"] = float(mff.get("oi") or entry.get("oi", 0.0))
                    entry["iv"] = float(mff.get("iv") or entry.get("iv", 0.0))
                    entry["tbq"] = float(mff.get("tbq") or entry.get("tbq", 0.0))
                    entry["tsq"] = float(mff.get("tsq") or entry.get("tsq", 0.0))

                    # CAS fields
                    if mff.get("iep") is not None:
                        entry["iep"] = float(mff["iep"])
                    elif ltpc.get("iep") is not None:
                        entry["iep"] = float(ltpc["iep"])
                    for cas_k in ("rp", "ieq", "iiqTotal", "iiqM", "casEligible"):
                        if cas_k in mff:
                            entry[cas_k] = mff[cas_k]

                    # Option Greeks
                    if greeks:
                        entry["delta"] = float(greeks.get("delta", entry.get("delta", 0.50)))
                        entry["theta"] = float(greeks.get("theta", entry.get("theta", 0.0)))
                        entry["gamma"] = float(greeks.get("gamma", entry.get("gamma", 0.0)))
                        entry["vega"] = float(greeks.get("vega", entry.get("vega", 0.0)))
                        entry["rho"] = float(greeks.get("rho", entry.get("rho", 0.0)))

                    # OHLC (1d & I1)
                    ohlc_list = ((mff.get("marketOHLC") or {}).get("ohlc")) or []
                    for bar in ohlc_list:
                        ivl = bar.get("interval")
                        if ivl == "I1":
                            entry["ohlc_1m"] = bar
                        elif ivl == "1d":
                            entry["ohlc_1d"] = bar

                self._cache[norm_key] = entry
                if self.on_tick_cb is not None:
                    tick_dispatch.append((norm_key, dict(entry)))

        # Invoke AI Agent tick callback outside lock
        for nk, tick_copy in tick_dispatch:
            try:
                self.on_tick_cb(nk, tick_copy)
            except Exception:
                pass

    def get_tick(self, instrument_key: str) -> dict:
        with self._lock:
            return dict(self._cache.get(instrument_key.replace(":", "|"), {}))

    def get_live_delta(self, instrument_key: str, fallback: float = 0.50) -> float:
        t = self.get_tick(instrument_key)
        d = abs(float(t.get("delta") or 0.0))
        return d if 0.05 <= d <= 1.0 else fallback

    def get_quotes_map(self, instrument_keys: list) -> dict:
        """Drop-in replacement format for live_engine.py's fetch_ltp_quote()."""
        out = {}
        with self._lock:
            for k in instrument_keys:
                nk = k.replace(":", "|")
                t = self._cache.get(nk)
                if t and t.get("ltp", 0.0) > 0:
                    out[nk] = {
                        "last_price": t["ltp"],
                        "atp": t.get("atp", 0.0),
                        "oi": t.get("oi", 0.0),
                        "delta": t.get("delta", 0.50),
                        "iv": t.get("iv", 0.0),
                    }
        return out
