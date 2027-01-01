import time
import requests

BASE_URL = "https://api.upstox.com"
HFT_BASE_URL = "https://api-hft.upstox.com"
SANDBOX_BASE_URL = "https://api-sandbox.upstox.com"

EXIT_ALLOWED_TAGS = {
    "EMERGENCY_EXIT",
    "KILL_SWITCH_EXIT",
    "SL_EXIT",
    "TARGET_EXIT",
    "EOD_EXIT",
    "EOD_SQ_OFF",
    "VWAP_EXIT",
    "RESTING_TARGET",
}

TERMINAL_FAILED_STATUSES = {"rejected", "cancelled", "cancelled after market order"}


class UpstoxOrderManager:
    def __init__(
        self,
        access_token: str,
        paper_mode: bool = True,
        notify_fn=None,
        enable_v3: bool = True,
        use_sandbox: bool = False,
        max_consecutive_failures: int = 3,
    ):
        self.use_sandbox = bool(use_sandbox)
        self.base_url = SANDBOX_BASE_URL if self.use_sandbox else BASE_URL
        self.hft_url = SANDBOX_BASE_URL if self.use_sandbox else HFT_BASE_URL
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
        }
        self.paper_mode = bool(paper_mode)
        self.notify = notify_fn or (lambda msg: print(msg))
        self.enable_v3 = bool(enable_v3)
        self.kill_switch_active = False
        self.consecutive_failures = 0
        self.max_consecutive_failures = int(max_consecutive_failures)

    @staticmethod
    def _clean_tag(tag: str) -> str:
        return str(tag or "VWAP_NIFTY")[:40]

    def update_auth_token(self, access_token: str):
        tok = str(access_token or "").strip()
        if tok:
            self.headers["Authorization"] = f"Bearer {tok}"

    def sync_mode(self, paper_mode: bool, use_sandbox: bool, access_token: str = ""):
        self.paper_mode = bool(paper_mode)
        self.use_sandbox = bool(use_sandbox)
        self.base_url = SANDBOX_BASE_URL if self.use_sandbox else BASE_URL
        self.hft_url = SANDBOX_BASE_URL if self.use_sandbox else HFT_BASE_URL
        if access_token:
            self.update_auth_token(access_token)

    def _clean_tick(self, price: float, tick_size: float = 0.05) -> float:
        ts = float(tick_size) if tick_size and float(tick_size) > 0 else 0.05
        decimals = max(0, len(f"{ts:.10f}".rstrip("0").split(".")[1])) if "." in f"{ts:.10f}".rstrip("0") else 0
        return max(ts, round(round(float(price) / ts) * ts, decimals))

    def _record_failure(self, context: str):
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.max_consecutive_failures and not self.kill_switch_active:
            self.activate_kill_switch(
                reason=f"Auto-triggered after {self.consecutive_failures} consecutive order failures ({context})"
            )

    def _reset_failures(self):
        self.consecutive_failures = 0

    # ---------------------------------------------------------
    # 0. AVAILABLE FUNDS & REQUIRED MARGIN CHECK
    # ---------------------------------------------------------
    def get_available_margin(self) -> float:
        if self.paper_mode or self.use_sandbox:
            return 9999999.0
        url = f"{self.base_url}/v2/user/get-funds-and-margin"
        try:
            resp = requests.get(url, headers=self.headers, timeout=10)
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                eq = data.get("data", {}).get("equity", {})
                return float(eq.get("available_margin") or 0.0)
        except Exception as e:
            self.notify(f"⚠️ Funds check error: {e}")
        return 0.0

    def check_margin_for_order(self, instrument_token: str, qty: int, side: str, price: float, product: str = "I"):
        if self.paper_mode or self.use_sandbox:
            return True, 0.0, 9999999.0

        available = self.get_available_margin()
        url = f"{self.base_url}/v2/charges/margin"
        payload = {
            "instruments": [
                {
                    "instrument_key": instrument_token,
                    "quantity": int(qty),
                    "transaction_type": side.upper(),
                    "product": product,
                    "price": round(float(price), 2),
                }
            ]
        }
        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=10)
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                required = float(data.get("data", {}).get("required_margin") or 0.0)
                if available >= required:
                    return True, required, available
                self.notify(
                    f"⛔ INSUFFICIENT MARGIN | लागणारे: ₹{required:,.2f} | उपलब्ध: ₹{available:,.2f} | ऑर्डर थांबवली!"
                )
                return False, required, available
        except Exception as e:
            self.notify(f"⛔ Margin API check failed (fail-closed in LIVE): {e}")
            return False, 0.0, available

        self.notify("⛔ Margin API invalid response (fail-closed in LIVE) — ऑर्डर थांबवली!")
        return False, 0.0, available

    # ---------------------------------------------------------
    # 1. PLACE LIMIT / MARKET ORDER (V3 Auto-Slicing + MPP)
    # ---------------------------------------------------------
    def place_limit_order(
        self,
        instrument_token: str,
        side: str,
        qty: int,
        price: float,
        tag: str = "VWAP_NIFTY",
        skip_margin_check: bool = False,
        product: str = "I",
        auto_slice: bool = True,
        tick_size: float = 0.05,
        order_type: str = "LIMIT",
        market_protection: int = -1,
    ):
        side_u = str(side).upper()
        clean_tag = self._clean_tag(tag)
        order_type_u = str(order_type).upper()

        if self.kill_switch_active and clean_tag not in EXIT_ALLOWED_TAGS:
            msg = f"🛑 KILL SWITCH ACTIVE — नवीन ऑर्डर ब्लॉक केली: {side_u} {qty} {instrument_token}"
            self.notify(msg)
            return False, msg

        if not skip_margin_check and side_u == "BUY":
            ok_margin, req, avail = self.check_margin_for_order(instrument_token, qty, side_u, price, product)
            if not ok_margin:
                return False, f"Insufficient margin (Req: {req}, Avail: {avail})"

        clean_price = 0.0 if order_type_u in ("MARKET", "SL-M") else self._clean_tick(price, tick_size=tick_size)

        if self.paper_mode and not self.use_sandbox:
            fake_id = f"PAPER-{clean_tag}-{int(time.time())}"
            self.notify(f"📝 [PAPER] {order_type_u} {side_u} {qty} @ {clean_price or price} | {instrument_token} | ID: {fake_id}")
            return True, fake_id

        use_v3_endpoint = self.enable_v3 and not self.use_sandbox
        url = f"{self.hft_url}/v3/order/place" if use_v3_endpoint else f"{self.base_url}/v2/order/place"
        payload = {
            "quantity": int(qty),
            "product": product,
            "validity": "DAY",
            "price": clean_price,
            "tag": clean_tag,
            "instrument_token": instrument_token,
            "order_type": order_type_u,
            "transaction_type": side_u,
            "disclosed_quantity": 0,
            "trigger_price": 0,
            "is_amo": False,
        }
        if use_v3_endpoint:
            payload["slice"] = bool(auto_slice)
        if order_type_u in ("MARKET", "SL-M"):
            payload["market_protection"] = int(market_protection)

        mode_label = "SANDBOX" if self.use_sandbox else ("V3 LIVE" if use_v3_endpoint else "V2 LIVE")
        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=10)
            data = resp.json() if resp.content else {}

            if resp.status_code == 200 and str(data.get("status", "")).lower() == "success":
                order_data = data.get("data") or {}
                order_ids = order_data.get("order_ids") or []
                order_id = order_ids[0] if order_ids else order_data.get("order_id")
                latency = (data.get("metadata") or {}).get("latency", "N/A")
                self.notify(
                    f"🚀 ऑर्डर प्लेस झाली ({mode_label} | {latency}ms): "
                    f"{order_type_u} {side_u} {qty} @ {clean_price or 'MKT'} | ID: {order_id}"
                )
                return True, order_id

            errors = data.get("errors") or []
            reason = errors[0].get("message") if errors else (data.get("message") or str(data))
            self.notify(f"❌ [{mode_label}] ऑर्डर API कडून रिजेक्ट झाली: {side_u} {qty} @ {clean_price} | कारण: {reason}")
            if clean_tag not in EXIT_ALLOWED_TAGS:
                self._record_failure(f"REJECT:{clean_tag}:{instrument_token}")
            return False, reason

        except Exception as e:
            self.notify(f"🚨 [{mode_label}] ऑर्डर एरर: {e}")
            if clean_tag not in EXIT_ALLOWED_TAGS:
                self._record_failure(f"EXCEPTION:{clean_tag}:{instrument_token}")
            return False, str(e)

    def place_market_order(
        self,
        instrument_token: str,
        side: str,
        qty: int,
        tag: str = "VWAP_EXIT",
        product: str = "I",
        auto_slice: bool = True,
        market_protection: int = -1,
    ):
        return self.place_limit_order(
            instrument_token=instrument_token,
            side=side,
            qty=qty,
            price=0.0,
            tag=tag,
            skip_margin_check=True,
            product=product,
            auto_slice=auto_slice,
            order_type="MARKET",
            market_protection=market_protection,
        )

    # ---------------------------------------------------------
    # 2. GET SINGLE ORDER STATUS & WAIT FOR FILL
    # ---------------------------------------------------------
    def get_order_status(self, order_id: str):
        if (self.paper_mode and not self.use_sandbox) or str(order_id).startswith("PAPER-"):
            return "complete", 0.0, "paper"

        url = f"{self.base_url}/v2/order/details"
        try:
            resp = requests.get(url, headers=self.headers, params={"order_id": order_id}, timeout=10)
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and str(data.get("status", "")).lower() == "success":
                info = data.get("data") or {}
                status = str(info.get("status", "")).lower()
                avg_price = float(info.get("average_price") or info.get("price") or 0.0)
                msg = info.get("status_message") or info.get("status_message_raw") or ""
                return status, avg_price, msg
        except Exception as e:
            print(f"[Order Status Error] {e}")
        return "unknown", 0.0, ""

    def wait_for_fill(self, order_id: str, timeout_sec: int = 30, poll_interval: float = 1.5, is_exit: bool = False):
        if (self.paper_mode and not self.use_sandbox) or str(order_id).startswith("PAPER-"):
            return "complete", 0.0, "Paper trade auto-filled"

        start = time.time()
        last_status = "pending"
        last_msg = ""
        while time.time() - start < timeout_sec:
            status, avg_price, msg = self.get_order_status(order_id)
            if status and status != "unknown":
                last_status = status
            if msg:
                last_msg = msg

            if status == "complete":
                tag = "[SANDBOX] " if self.use_sandbox else ""
                self.notify(f"✅ {tag}ऑर्डर पूर्ण झाली | ID: {order_id} | Avg Price: {avg_price}")
                if not is_exit:
                    self._reset_failures()
                return "complete", avg_price, "Filled"

            if status in TERMINAL_FAILED_STATUSES:
                self.notify(f"❌ ऑर्डर {status.upper()} | ID: {order_id} | कारण: {msg}")
                if not is_exit:
                    self._record_failure(f"STATUS_{status.upper()}:{order_id}")
                return status, 0.0, msg

            time.sleep(poll_interval)

        self.notify(f"⏳ ऑर्डर टाइमआउट ({timeout_sec}s, status={last_status}) | ID: {order_id} कॅन्सल करत आहे...")
        self.cancel_order(order_id)
        if not is_exit:
            self._record_failure(f"TIMEOUT:{order_id}")
        return "timeout_cancelled", 0.0, last_msg or f"{timeout_sec} सेकंदात ऑर्डर पूर्ण झाली नाही"

    # ---------------------------------------------------------
    # 3. CANCEL SINGLE & ALL PENDING ORDERS
    # ---------------------------------------------------------
    def cancel_order(self, order_id: str):
        if (self.paper_mode and not self.use_sandbox) or str(order_id).startswith("PAPER-"):
            return True
        use_v3_endpoint = self.enable_v3 and not self.use_sandbox
        url = f"{self.hft_url}/v3/order/cancel" if use_v3_endpoint else f"{self.base_url}/v2/order/cancel"
        try:
            resp = requests.delete(url, headers=self.headers, params={"order_id": order_id}, timeout=10)
            return resp.status_code == 200
        except Exception as e:
            self.notify(f"⚠️ {order_id} कॅन्सल करताना एरर: {e}")
            return False

    def cancel_all_open_orders(self):
        if self.paper_mode and not self.use_sandbox:
            self.notify("📝 [PAPER] सर्व ओपन ऑर्डर्स कॅन्सल केल्या.")
            return 0

        url = f"{self.base_url}/v2/order/retrieve-all"
        cancelled = 0
        try:
            resp = requests.get(url, headers=self.headers, timeout=10)
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and str(data.get("status", "")).lower() == "success":
                for order in data.get("data") or []:
                    st = str(order.get("status", "")).lower()
                    if st in ("open", "pending", "trigger pending", "validation pending", "open pending"):
                        if self.cancel_order(order["order_id"]):
                            cancelled += 1
            self.notify(f"🧹 एकूण {cancelled} पेंडिंग ऑर्डर्स कॅन्सल केल्या.")
        except Exception as e:
            self.notify(f"⚠️ cancel_all_open_orders error: {e}")
        return cancelled

    # ---------------------------------------------------------
    # 4. EXIT ALL POSITIONS API (V2) + EMERGENCY EXIT & KILL SWITCH
    # ---------------------------------------------------------
    def exit_all_positions_api(self, segment: str = "NSE_FO", tag: str | None = None) -> dict:
        if self.paper_mode or self.use_sandbox:
            return {"status": "success", "data": {"order_ids": []}}
        params = {"segment": segment}
        if tag:
            params["tag"] = self._clean_tag(tag)
        try:
            resp = requests.post(
                f"{self.base_url}/v2/order/positions/exit",
                headers=self.headers,
                params=params,
                timeout=10,
            )
            data = resp.json() if resp.content else {"status": "error"}
            if str(data.get("status", "")).lower() in ("partial_success", "error"):
                self.notify(f"⚠️ Exit All Positions ({data.get('status')}): {data.get('errors')}")
            return data
        except Exception as e:
            self.notify(f"⚠️ exit_all_positions_api error: {e}")
            return {"status": "error", "message": str(e)}

    def emergency_exit_all(self, tag: str = "EMERGENCY_EXIT"):
        self.notify(f"🚨 {tag}: सर्व ओपन पोझिशन्स बंद करत आहे...")
        if self.paper_mode or self.use_sandbox:
            self.notify("📝 [PAPER/SANDBOX] सर्व पोझिशन्स सुरक्षितपणे क्लोज केल्या.")
            return True

        res = self.exit_all_positions_api(segment="NSE_FO")
        if str(res.get("status", "")).lower() == "success":
            self.notify(f"✅ {tag} पूर्ण (V2 Exit All Positions).")
            return True

        url = f"{self.base_url}/v2/portfolio/short-term-positions"
        closed = 0
        try:
            resp = requests.get(url, headers=self.headers, timeout=10)
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and str(data.get("status", "")).lower() == "success":
                for pos in data.get("data") or []:
                    net_qty = int(pos.get("quantity") or 0)
                    if net_qty == 0:
                        continue
                    token = pos.get("instrument_token")
                    product = pos.get("product", "I")
                    exit_side = "SELL" if net_qty > 0 else "BUY"
                    qty = abs(net_qty)
                    ok, oid = self.place_market_order(token, exit_side, qty, tag=tag, product=product)
                    if ok:
                        st, _, _ = self.wait_for_fill(oid, timeout_sec=30, is_exit=True)
                        if st == "complete":
                            closed += 1
            self.notify(f"✅ {tag} पूर्ण: {closed} पोझिशन्स बंद झाल्या.")
            return True
        except Exception as e:
            self.notify(f"🚨 emergency_exit_all error: {e}")
            return False

    def activate_kill_switch(self, reason: str = "Manual / Max Loss Trigger"):
        if self.kill_switch_active:
            return
        self.kill_switch_active = True
        self.notify(f"🛑🛑🛑 KILL SWITCH ACTIVATED! कारण: {reason}")
        self.cancel_all_open_orders()
        self.emergency_exit_all(tag="KILL_SWITCH_EXIT")

    def reset_kill_switch(self):
        self.kill_switch_active = False
        self.consecutive_failures = 0
        self.notify("🟢 Kill Switch रिसेट केला. नवीन ऑर्डर्स पुन्हा सुरू आहेत.")

    # ---------------------------------------------------------
    # 5. GET LIVE LTP & EXACT CHARGES/P&L
    # ---------------------------------------------------------
    def get_ltp(self, instrument_token: str) -> float:
        url = f"{self.base_url}/v2/market-quote/ltp"
        try:
            resp = requests.get(url, headers=self.headers, params={"instrument_key": instrument_token}, timeout=5)
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and str(data.get("status", "")).lower() == "success":
                for _, quote in (data.get("data") or {}).items():
                    return float(quote.get("last_price", 0.0))
        except Exception as e:
            print(f"[LTP Error] {e}")
        return 0.0

    def get_trade_charges(self, segment: str = "FO", financial_year: str = "2627"):
        if self.paper_mode or self.use_sandbox:
            return {"status": "paper_or_sandbox", "charges": 0.0}
        url = f"{self.base_url}/v2/trade/profit-loss/charges"
        params = {"segment": segment, "financial_year": financial_year}
        try:
            resp = requests.get(url, headers=self.headers, params=params, timeout=10)
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and str(data.get("status", "")).lower() == "success":
                return data.get("data", {})
        except Exception as e:
            self.notify(f"⚠️ Charges fetch error: {e}")
        return {}
