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
    "RESTING_TARGET",
}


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

    # ---------------------------------------------------------
    # HELPER: Round price to tick size (default 0.05)
    # ---------------------------------------------------------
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
    # 0. AVAILABLE FUNDS & REQUIRED MARGIN CHECK (ऑर्डरपूर्वी)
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
    # 1. PLACE LIMIT ORDER (V3 Auto-Slicing + Sandbox + Margin Check)
    # ---------------------------------------------------------
    def place_limit_order(
        self,
        instrument_token: str,
        side: str,
        qty: int,
        price: float,
        tag: str = "V3KING",
        skip_margin_check: bool = False,
        product: str = "I",
        auto_slice: bool = True,
        tick_size: float = 0.05,
    ):
        side_u = str(side).upper()
        if self.kill_switch_active and tag not in EXIT_ALLOWED_TAGS:
            msg = f"🛑 KILL SWITCH ACTIVE — नवीन ऑर्डर ब्लॉक केली: {side_u} {qty} {instrument_token}"
            self.notify(msg)
            return False, msg

        if not skip_margin_check:
            ok_margin, req, avail = self.check_margin_for_order(instrument_token, qty, side_u, price, product)
            if not ok_margin:
                return False, f"Insufficient margin (Req: {req}, Avail: {avail})"

        clean_price = self._clean_tick(price, tick_size=tick_size)

        if self.paper_mode and not self.use_sandbox:
            fake_id = f"PAPER-{tag}-{int(time.time())}"
            self.notify(f"📝 [PAPER] LIMIT {side_u} {qty} @ {clean_price} | {instrument_token} | ID: {fake_id}")
            return True, fake_id

        use_v3_endpoint = self.enable_v3 and not self.use_sandbox
        if use_v3_endpoint:
            url = f"{self.hft_url}/v3/order/place"
            payload = {
                "quantity": int(qty),
                "product": product,
                "validity": "DAY",
                "price": clean_price,
                "tag": tag,
                "instrument_token": instrument_token,
                "order_type": "LIMIT",
                "transaction_type": side_u,
                "disclosed_quantity": 0,
                "trigger_price": 0,
                "is_amo": False,
                "slice": bool(auto_slice),
            }
        else:
            url = f"{self.base_url}/v2/order/place"
            payload = {
                "quantity": int(qty),
                "product": product,
                "validity": "DAY",
                "price": clean_price,
                "tag": tag,
                "instrument_token": instrument_token,
                "order_type": "LIMIT",
                "transaction_type": side_u,
                "disclosed_quantity": 0,
                "trigger_price": 0,
                "is_amo": False,
            }

        mode_label = "SANDBOX" if self.use_sandbox else ("V3 LIVE" if use_v3_endpoint else "V2 LIVE")
        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=10)
            data = resp.json()

            if resp.status_code == 200 and data.get("status") == "success":
                order_data = data.get("data", {})
                order_ids = order_data.get("order_ids")
                order_id = order_ids[0] if order_ids else order_data.get("order_id")
                latency = data.get("metadata", {}).get("latency", "N/A")
                self.notify(
                    f"🚀 ऑर्डर प्लेस झाली ({mode_label} | {latency}ms): "
                    f"{side_u} {qty} @ {clean_price} | ID: {order_id}"
                )
                return True, order_id

            errors = data.get("errors", [])
            reason = errors[0].get("message") if errors else str(data)
            self.notify(f"❌ [{mode_label}] ऑर्डर API कडून रिजेक्ट झाली: {side_u} {qty} @ {clean_price} | कारण: {reason}")
            if tag not in EXIT_ALLOWED_TAGS:
                self._record_failure(f"REJECT:{tag}:{instrument_token}")
            return False, reason

        except Exception as e:
            self.notify(f"🚨 [{mode_label}] ऑर्डर एरर: {e}")
            if tag not in EXIT_ALLOWED_TAGS:
                self._record_failure(f"EXCEPTION:{tag}:{instrument_token}")
            return False, str(e)

    # ---------------------------------------------------------
    # 2. GET SINGLE ORDER STATUS & WAIT FOR FILL
    # ---------------------------------------------------------
    def get_order_status(self, order_id: str):
        if (self.paper_mode and not self.use_sandbox) or str(order_id).startswith("PAPER-"):
            return "open", 0.0, "paper"

        url = f"{self.base_url}/v2/order/details"
        try:
            resp = requests.get(url, headers=self.headers, params={"order_id": order_id}, timeout=10)
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                info = data.get("data", {})
                status = str(info.get("status", "")).lower()
                avg_price = float(info.get("average_price") or 0.0)
                msg = info.get("status_message") or info.get("status_message_raw") or ""
                return status, avg_price, msg
        except Exception as e:
            print(f"[Order Status Error] {e}")
        return "unknown", 0.0, ""

    def wait_for_fill(self, order_id: str, timeout_sec: int = 30, poll_interval: float = 1.5):
        if (self.paper_mode and not self.use_sandbox) or str(order_id).startswith("PAPER-"):
            return "complete", 0.0, "Paper trade auto-filled"

        start = time.time()
        while time.time() - start < timeout_sec:
            status, avg_price, msg = self.get_order_status(order_id)

            if status == "complete":
                tag = "[SANDBOX] " if self.use_sandbox else ""
                self.notify(f"✅ {tag}ऑर्डर पूर्ण झाली | ID: {order_id} | Avg Price: {avg_price}")
                self._reset_failures()
                return "complete", avg_price, "Filled"

            if status in ("rejected", "cancelled"):
                self.notify(f"❌ ऑर्डर {status.upper()} | ID: {order_id} | कारण: {msg}")
                self._record_failure(f"STATUS_{status.upper()}:{order_id}")
                return status, 0.0, msg

            time.sleep(poll_interval)

        self.notify(f"⏳ ऑर्डर टाइमआउट ({timeout_sec}s) | ID: {order_id} कॅन्सल करत आहे...")
        self.cancel_order(order_id)
        self._record_failure(f"TIMEOUT:{order_id}")
        return "timeout_cancelled", 0.0, f"{timeout_sec} सेकंदात ऑर्डर पूर्ण झाली नाही"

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
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                for order in data.get("data", []):
                    st = str(order.get("status", "")).lower()
                    if st in ("open", "pending", "trigger pending", "validation pending"):
                        if self.cancel_order(order["order_id"]):
                            cancelled += 1
            self.notify(f"🧹 एकूण {cancelled} पेंडिंग ऑर्डर्स कॅन्सल केल्या.")
        except Exception as e:
            self.notify(f"⚠️ cancel_all_open_orders error: {e}")
        return cancelled

    # ---------------------------------------------------------
    # 4. EMERGENCY EXIT & KILL SWITCH
    # ---------------------------------------------------------
    def emergency_exit_all(self, tag: str = "EMERGENCY_EXIT"):
        self.notify(f"🚨 {tag}: सर्व ओपन पोझिशन्स बंद करत आहे...")
        if self.paper_mode or self.use_sandbox:
            self.notify("📝 [PAPER/SANDBOX] सर्व पोझिशन्स सुरक्षितपणे क्लोज केल्या.")
            return True

        url = f"{self.base_url}/v2/portfolio/short-term-positions"
        closed = 0
        try:
            resp = requests.get(url, headers=self.headers, timeout=10)
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                for pos in data.get("data", []):
                    net_qty = int(pos.get("quantity") or 0)
                    if net_qty == 0:
                        continue
                    token = pos.get("instrument_token")
                    product = pos.get("product", "I")
                    exit_side = "SELL" if net_qty > 0 else "BUY"
                    qty = abs(net_qty)
                    ltp = self.get_ltp(token) or float(pos.get("last_price") or 0.0)
                    buffer = -max(1.0, ltp * 0.03) if exit_side == "SELL" else max(1.0, ltp * 0.03)
                    exit_price = self._clean_tick(ltp + buffer)

                    ok, oid = self.place_limit_order(
                        token, exit_side, qty, exit_price, tag=tag, skip_margin_check=True, product=product
                    )
                    if ok:
                        st, _, _ = self.wait_for_fill(oid, timeout_sec=30)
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
    # 5. GET LIVE LTP & EXACT CHARGES/P&L (For EOD Report)
    # ---------------------------------------------------------
    def get_ltp(self, instrument_token: str) -> float:
        url = f"{self.base_url}/v2/market-quote/ltp"
        try:
            resp = requests.get(url, headers=self.headers, params={"instrument_key": instrument_token}, timeout=5)
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                for _, quote in data.get("data", {}).items():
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
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                return data.get("data", {})
        except Exception as e:
            self.notify(f"⚠️ Charges fetch error: {e}")
        return {}

    # ---------------------------------------------------------
    # 6. RESTING TARGET + SOFTWARE SL (OCO MONITOR)
    # ---------------------------------------------------------
    def monitor_position_oco(
        self,
        instrument_token: str,
        side: str,
        qty: int,
        target: float,
        sl: float,
        product: str = "I",
        check_every: float = 1.5,
    ):
        exit_side = "SELL" if side.upper() == "BUY" else "BUY"
        target_price = self._clean_tick(target)

        ok_tr, target_order_id = self.place_limit_order(
            instrument_token,
            exit_side,
            qty,
            target_price,
            tag="RESTING_TARGET",
            skip_margin_check=True,
            product=product,
        )
        if not ok_tr:
            self.notify(f"⚠️ Resting Target ऑर्डर टाकता आली नाही ({target_order_id}). फक्त सॉफ्टवेअर मॉनिटरिंग सुरू राहील.")
            target_order_id = None
        else:
            self.notify(f"📌 Resting Target एक्सचेंजवर सेट केले: {exit_side} {qty} @ {target_price} | ID: {target_order_id}")

        while not self.kill_switch_active:
            if target_order_id and (not self.paper_mode or self.use_sandbox):
                tr_status, tr_avg, _ = self.get_order_status(target_order_id)
                if tr_status == "complete":
                    self.notify(f"🎯🎯 TARGET HIT (Exchange Filled!) @ Avg {tr_avg} | ID: {target_order_id}")
                    return {"reason": "TARGET_HIT", "status": "complete", "exit_price": tr_avg}

            ltp = self.get_ltp(instrument_token)
            if ltp <= 0:
                time.sleep(check_every)
                continue

            hit_tr = (ltp >= target) if side.upper() == "BUY" else (ltp <= target)
            hit_sl = (ltp <= sl) if side.upper() == "BUY" else (ltp >= sl)

            if hit_tr and ((self.paper_mode and not self.use_sandbox) or not target_order_id):
                self.notify(f"🎯 TARGET HIT (Fallback/Paper) @ LTP {ltp}")
                if not self.paper_mode or self.use_sandbox:
                    buffer = -max(0.5, ltp * 0.01) if exit_side == "SELL" else max(0.5, ltp * 0.01)
                    ok, eid = self.place_limit_order(
                        instrument_token, exit_side, qty, ltp + buffer, tag="TARGET_EXIT", skip_margin_check=True, product=product
                    )
                    if ok:
                        st, avg, err = self.wait_for_fill(eid, timeout_sec=30)
                        return {"reason": "TARGET_HIT", "status": st, "exit_price": avg or ltp, "error": err}
                return {"reason": "TARGET_HIT", "status": "complete", "exit_price": ltp}

            if hit_sl:
                self.notify(f"🛑 SL HIT @ LTP {ltp} | आधी Target ऑर्डर कॅन्सल करून EXIT करत आहे...")
                if target_order_id:
                    self.cancel_order(target_order_id)

                buffer = -max(1.0, ltp * 0.03) if exit_side == "SELL" else max(1.0, ltp * 0.03)
                sl_exit_price = self._clean_tick(ltp + buffer)
                ok, sl_id = self.place_limit_order(
                    instrument_token, exit_side, qty, sl_exit_price, tag="SL_EXIT", skip_margin_check=True, product=product
                )
                if ok:
                    st, avg, err = self.wait_for_fill(sl_id, timeout_sec=30)
                    return {"reason": "SL_HIT", "status": st, "exit_price": avg or ltp, "error": err}
                return {"reason": "SL_HIT", "status": "exit_failed", "exit_price": 0.0, "error": sl_id}

            time.sleep(check_every)

        return {"reason": "KILL_SWITCH", "status": "stopped", "exit_price": 0.0, "error": "Kill switch activated"}
