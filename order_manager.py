import time
import requests

BASE_URL = "https://api.upstox.com"

class UpstoxOrderManager:
    def __init__(self, access_token: str, paper_mode: bool = True, notify_fn=None):
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
        }
        self.paper_mode = paper_mode
        self.notify = notify_fn or (lambda msg: print(msg))

    # ---------------------------------------------------------
    # 1. LIMIT ऑर्डर टाकणे (Place LIMIT Order)
    # ---------------------------------------------------------
    def place_limit_order(self, instrument_token: str, side: str, qty: int, price: float, tag: str = "V3KING"):
        """
        side: 'BUY' किंवा 'SELL'
        Returns: (success: bool, order_id_or_reason: str)
        """
        if self.paper_mode:
            fake_id = f"PAPER-{int(time.time())}"
            self.notify(f"📝 [PAPER] LIMIT {side} {qty} @ {price} | {instrument_token} | ID: {fake_id}")
            return True, fake_id

        url = f"{BASE_URL}/v2/order/place"
        payload = {
            "quantity": int(qty),
            "product": "I",              # 'I' = Intraday (MIS), 'D' = Delivery (NRML)
            "validity": "DAY",
            "price": round(float(price), 2),
            "tag": tag,
            "instrument_token": instrument_token,
            "order_type": "LIMIT",
            "transaction_type": side.upper(),
            "disclosed_quantity": 0,
            "trigger_price": 0,
            "is_amo": False,
        }

        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=10)
            data = resp.json()

            if resp.status_code == 200 and data.get("status") == "success":
                order_id = data["data"]["order_id"]
                self.notify(f"🚀 ऑर्डर प्लेस झाली: {side} {qty} @ {price} | ID: {order_id}")
                return True, order_id

            # API कडून रिजेक्ट झाली तर (उदा. चुकीची किंमत, मार्जिन, लॉट साईझ)
            errors = data.get("errors", [])
            reason = errors[0].get("message") if errors else str(data)
            self.notify(f"❌ ऑर्डर API कडून रिजेक्ट झाली: {side} {qty} @ {price} | कारण: {reason}")
            return False, reason

        except Exception as e:
            self.notify(f"🚨 ऑर्डर एरर: {e}")
            return False, str(e)

    # ---------------------------------------------------------
    # 2. ऑर्डर स्टेटस तपासत राहणे (Check Status + Failure Reason)
    # ---------------------------------------------------------
    def wait_for_fill(self, order_id: str, timeout_sec: int = 15, poll_interval: float = 1.5):
        """
        ऑर्डर पूर्ण (filled), रिजेक्ट, कॅन्सल किंवा टाइमआउट होईपर्यंत तपासत राहते.
        Returns: (status: str, avg_price: float, reason: str)
        """
        if self.paper_mode or str(order_id).startswith("PAPER-"):
            return "complete", 0.0, "Paper trade auto-filled"

        url = f"{BASE_URL}/v2/order/details"
        start = time.time()

        while time.time() - start < timeout_sec:
            try:
                resp = requests.get(url, headers=self.headers, params={"order_id": order_id}, timeout=10)
                data = resp.json()

                if resp.status_code == 200 and data.get("status") == "success":
                    info = data.get("data", {})
                    status = str(info.get("status", "")).lower()
                    avg_price = float(info.get("average_price") or 0.0)
                    msg = info.get("status_message") or info.get("status_message_raw") or ""

                    if status == "complete":
                        self.notify(f"✅ ऑर्डर पूर्ण झाली | ID: {order_id} | Avg Price: {avg_price}")
                        return "complete", avg_price, "Filled"

                    if status in ("rejected", "cancelled"):
                        # एक्सचेंज/ब्रोकरकडून नेमकं रिजेक्शन कारण (उदा. Insufficient funds, Freeze qty)
                        self.notify(f"❌ ऑर्डर {status.upper()} | ID: {order_id} | कारण: {msg}")
                        return status, 0.0, msg

                time.sleep(poll_interval)
            except Exception as e:
                print(f"[Poll Error] {e}")
                time.sleep(poll_interval)

        # जर timeout_sec पर्यंत ऑर्डर OPEN राहिली तर ती कॅन्सल करा
        self.notify(f"⏳ ऑर्डर टाइमआउट ({timeout_sec}s) | ID: {order_id} अजून OPEN आहे. कॅन्सल करत आहे...")
        self.cancel_order(order_id)
        return "timeout_cancelled", 0.0, f"{timeout_sec} सेकंदात ऑर्डर पूर्ण झाली नाही"

    # ---------------------------------------------------------
    # 3. ऑर्डर कॅन्सल करणे (Cancel Order)
    # ---------------------------------------------------------
    def cancel_order(self, order_id: str):
        if self.paper_mode:
            return True
        url = f"{BASE_URL}/v2/order/cancel"
        try:
            resp = requests.delete(url, headers=self.headers, params={"order_id": order_id}, timeout=10)
            return resp.status_code == 200
        except Exception as e:
            self.notify(f"⚠️ {order_id} कॅन्सल करताना एरर: {e}")
            return False

    # ---------------------------------------------------------
    # 4. लाईव्ह किंमत (LTP) मिळवणे
    # ---------------------------------------------------------
    def get_ltp(self, instrument_token: str) -> float:
        url = f"{BASE_URL}/v2/market-quote/ltp"
        try:
            resp = requests.get(url, headers=self.headers, params={"instrument_key": instrument_token}, timeout=5)
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                for _, quote in data.get("data", {}).items():
                    return float(quote.get("last_price", 0.0))
        except Exception as e:
            print(f"[LTP Error] {e}")
        return 0.0

    # ---------------------------------------------------------
    # 5. Target (TR) आणि Stop Loss (SL) चे सतत मॉनिटरिंग
    # ---------------------------------------------------------
    def monitor_position(self, instrument_token: str, side: str, qty: int, target: float, sl: float, check_every: float = 1.5):
        """
        side: एन्ट्री साईड ('BUY' किंवा 'SELL')
        TR किंवा SL हिट होईपर्यंत लाईव्ह किंमत तपासून Exit ऑर्डर टाकते.
        """
        exit_side = "SELL" if side.upper() == "BUY" else "BUY"
        self.notify(f"👀 मॉनिटरिंग सुरू: {instrument_token} | Entry: {side} | TR: {target} | SL: {sl}")

        while True:
            ltp = self.get_ltp(instrument_token)
            if ltp <= 0:
                time.sleep(check_every)
                continue

            hit_tr = (ltp >= target) if side.upper() == "BUY" else (ltp <= target)
            hit_sl = (ltp <= sl) if side.upper() == "BUY" else (ltp >= sl)

            if hit_tr or hit_sl:
                reason = "TARGET_HIT" if hit_tr else "SL_HIT"
                # Exit ऑर्डर लगेच भरली जाण्यासाठी थोडा बफर
                buffer = -1.0 if exit_side == "SELL" else 1.0
                exit_price = round(ltp + buffer, 2)

                self.notify(f"🎯 {reason} @ LTP {ltp} | EXIT ऑर्डर टाकत आहे: {exit_side} {qty} @ {exit_price}")
                ok, exit_id = self.place_limit_order(instrument_token, exit_side, qty, exit_price, tag=reason)
                if ok:
                    status, avg_exit, err = self.wait_for_fill(exit_id, timeout_sec=10)
                    return {"reason": reason, "status": status, "exit_price": avg_exit or ltp, "error": err}
                return {"reason": reason, "status": "exit_failed", "exit_price": 0.0, "error": exit_id}

            time.sleep(check_every)
