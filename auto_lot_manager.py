import json
import os
import requests

STATE_FILE = "live_journal/auto_lot_state.json"

DEFAULT_CONFIG = {
    "NIFTY":     {"lot_size": 65, "init_cap": 25000.0, "buffer": 4000.0, "max_lots": 5},
    "BANKNIFTY": {"lot_size": 30, "init_cap": 50000.0, "buffer": 5000.0, "max_lots": 5},
    "SENSEX":    {"lot_size": 20, "init_cap": 25000.0, "buffer": 4500.0, "max_lots": 5},
}


def load_lot_state() -> dict:
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        idx: {
            "capital": cfg["init_cap"],
            "current_lots": 1,
            "manual_topup": 0.0,
        }
        for idx, cfg in DEFAULT_CONFIG.items()
    }


def save_lot_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def get_upstox_available_margin(access_token: str) -> float:
    """LIVE मोडमध्ये Upstox मधून प्रत्यक्ष उपलब्ध Equity Margin आणते."""
    try:
        url = "https://api.upstox.com/v2/user/get-funds-and-margin"
        headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            data = r.json().get("data", {}).get("equity", {})
            return float(data.get("available_margin", 0.0))
    except Exception:
        pass
    return -1.0


def evaluate_lots_and_margin(
    index_name: str,
    cost_1lot: float,
    paper_mode: bool = True,
    access_token: str = "",
    tg_send_fn=None,
) -> tuple[bool, int, str]:
    """
    Returns: (can_trade, lots, status_message)
    PAPER मोडमध्ये INSUFFICIENT BALANCE ब्लॉक पूर्णपणे काढून टाकला आहे (किमान 1 Lot नेहमी चालेल).
    """
    idx = index_name.upper().replace(" 50", "")
    if idx not in DEFAULT_CONFIG:
        return True, 1, "Default 1 lot"

    cfg = DEFAULT_CONFIG[idx]
    state = load_lot_state()
    bucket = state.setdefault(idx, {"capital": cfg["init_cap"], "current_lots": 1, "manual_topup": 0.0})

    # 1. Manual Top-up तपासणी
    topup = float(bucket.get("manual_topup", 0.0))
    if topup > 0:
        bucket["capital"] = round(float(bucket["capital"]) + topup, 2)
        bucket["manual_topup"] = 0.0
        msg = f"✅ <b>TOP-UP RECEIVED • {idx}</b>\n➕ जोडलेली रक्कम: ₹{topup:,.2f}\n💰 नवीन कॅपिटल: ₹{bucket['capital']:,.2f}"
        if tg_send_fn:
            tg_send_fn(msg)

    cap = float(bucket["capital"])
    cur_lots = int(bucket.get("current_lots", 1))
    buf = float(cfg["buffer"])
    max_lots = int(cfg["max_lots"])

    # 2. Insufficient Balance Guard -> फक्त LIVE मोडसाठी! (PAPER मोडमध्ये ब्लॉक होणार नाही)
    if not paper_mode:
        live_margin = -1.0
        if access_token:
            live_margin = get_upstox_available_margin(access_token)
            if live_margin >= 0:
                cap = min(cap, live_margin)

        if cap < cost_1lot:
            shortfall = round(cost_1lot - cap, 2)
            alert = (
                f"⚠️ <b>INSUFFICIENT BALANCE • {idx}</b>\n"
                f"📌 लागणारा खर्च (1 Lot): <b>₹{cost_1lot:,.2f}</b>\n"
                f"💰 उपलब्ध बॅलन्स: <b>₹{cap:,.2f}</b>\n"
                f"🔻 कमतरता (Top-up करा): <b>₹{shortfall:,.2f}</b>\n"
                f"🛠️ <i>उपाय: Upstox मध्ये पैसे ॲड करा किंवा auto_lot_state.json मध्ये manual_topup अपडेट करा.</i>"
            )
            save_lot_state(state)
            if tg_send_fn:
                tg_send_fn(alert)
            return False, 0, alert

    # 3. Step-by-Step Auto Lot Scaling (+1 Lot Upgrade / Downgrade with Buffer)
    old_lots = cur_lots
    if cur_lots < max_lots and cap >= ((cur_lots + 1) * cost_1lot) + buf:
        cur_lots += 1
    elif cur_lots > 1 and cap < (cur_lots * cost_1lot):
        cur_lots -= 1

    bucket["current_lots"] = max(1, cur_lots)
    save_lot_state(state)

    if bucket["current_lots"] != old_lots and tg_send_fn:
        arrow = "⬆️ UPGRADE" if bucket["current_lots"] > old_lots else "⬇️ DOWNGRADE"
        tg_send_fn(
            f"📊 <b>AUTO LOT SWITCH • {idx}</b>\n"
            f"🔄 {old_lots} Lot → <b>{bucket['current_lots']} Lots ({arrow})</b>\n"
            f"💰 बकेट कॅपिटल: ₹{cap:,.2f} | खर्च/लॉट: ₹{cost_1lot:,.2f}"
        )

    return True, bucket["current_lots"], f"OK ({bucket['current_lots']} Lot)"


def record_bucket_pnl(index_name: str, net_pnl: float) -> None:
    """ट्रेड क्लोज झाल्यावर बकेटचे कॅपिटल अपडेट करा."""
    idx = index_name.upper().replace(" 50", "")
    if idx not in DEFAULT_CONFIG:
        return
    state = load_lot_state()
    bucket = state.setdefault(idx, {"capital": DEFAULT_CONFIG[idx]["init_cap"], "current_lots": 1, "manual_topup": 0.0})
    bucket["capital"] = round(float(bucket["capital"]) + float(net_pnl), 2)
    save_lot_state(state)
