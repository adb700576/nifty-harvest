import time
import requests


def _fmt_signed_inr(val: float) -> str:
    sign = "+" if val >= 0 else "-"
    return f"₹{sign}{abs(val):,.2f}"


def _fmt_signed_tag(val: float) -> str:
    val_r = round(val)
    return f"{val_r}+" if val_r >= 0 else f"{abs(val_r)}-"


def format_basket_card(basket: dict) -> str:
    trade_no = basket.get("trade_no", "?")
    symbol = basket.get("symbol", "")
    engine_tag = basket.get("engine_tag", "32B")
    entry_time = basket.get("entry_time", "")
    legs = basket.get("legs", [])

    lines = [f"#{trade_no} {symbol} ({engine_tag} | {entry_time})"]
    total_mtm = 0.0

    for leg in legs:
        strike = leg.get("strike", "")
        opt_type = leg.get("opt_type", "")
        label = f"{strike}{opt_type}" if (strike or opt_type) else leg.get("instrument_key", "LEG")
        tx = str(leg.get("tx_side", "BUY")).upper()
        qty = int(leg.get("qty", 1))
        entry = float(leg.get("entry_price", 0.0))
        ltp = float(leg.get("last_ltp", entry))

        leg_mtm = (ltp - entry) * qty if tx == "BUY" else (entry - ltp) * qty
        total_mtm += leg_mtm

        icon = "🟢" if leg_mtm >= 0 else "🔴"
        lines.append(
            f"  • {label} ({tx} {qty}) @ ₹{entry:.2f} → LTP ₹{ltp:.2f} | "
            f"MTM: {icon} {_fmt_signed_inr(leg_mtm)} ({_fmt_signed_tag(leg_mtm)})"
        )

    tot_icon = "🟢" if total_mtm >= 0 else "🔴"
    lines.append(
        f"  └ Total MTM: {tot_icon} {_fmt_signed_inr(total_mtm)} ({_fmt_signed_tag(total_mtm)})"
    )
    return "\n".join(lines)


class TelegramDashboardRouter:
    def __init__(self, bot_token: str, routes: dict, edit_in_place: bool = True):
        self.bot_token = bot_token
        self.base_url = f"https://api.telegram.org/bot{bot_token}" if bot_token else ""
        self.routes = {k.upper(): str(v) for k, v in (routes or {}).items() if v}
        self.edit_in_place = bool(edit_in_place)
        self._message_ids: dict[str, int] = {}
        self._last_text: dict[str, str] = {}
        self._last_push_ts: dict[str, float] = {}

        self.strategy_state = {
            "32B": {"realized": 0.0, "mtm": 0.0, "trades": 0, "wins": 0, "cards": []},
            "VWAP": {"realized": 0.0, "mtm": 0.0, "trades": 0, "wins": 0, "cards": []},
            "MCX": {"realized": 0.0, "mtm": 0.0, "trades": 0, "wins": 0, "cards": []},
            "EQUITY": {"realized": 0.0, "mtm": 0.0, "trades": 0, "wins": 0, "cards": []},
        }

    def _post(self, method: str, payload: dict):
        if not self.base_url:
            return None
        try:
            resp = requests.post(f"{self.base_url}/{method}", json=payload, timeout=10)
            data = resp.json()
            if resp.status_code == 200 and data.get("ok"):
                return data.get("result")
            if "message is not modified" in str(data.get("description", "")).lower():
                return {"not_modified": True}
        except Exception as e:
            print(f"[TG Router {method} Error] {e}")
        return None

    def _push(self, key: str, text: str, min_interval_sec: float = 2.0, force: bool = False):
        key = key.upper()
        chat_id = self.routes.get(key)
        if not chat_id or not self.base_url:
            return

        now = time.time()
        if not force and (now - self._last_push_ts.get(key, 0.0)) < min_interval_sec:
            return
        if not force and self._last_text.get(key) == text:
            return

        self._last_push_ts[key] = now
        self._last_text[key] = text

        msg_id = self._message_ids.get(key)
        if self.edit_in_place and msg_id:
            edited = self._post(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if edited:
                return

        sent = self._post(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        if sent and "message_id" in sent:
            self._message_ids[key] = sent["message_id"]

    def send_alert(self, engine: str, text: str):
        engine = engine.upper()
        chat_id = self.routes.get(engine)
        if not chat_id or not self.base_url:
            return
        self._post(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    def update_strategy(
        self,
        engine: str,
        realized: float,
        mtm: float,
        trades: int,
        wins: int,
        cards: list[str] | None = None,
        force: bool = False,
    ):
        engine = engine.upper()
        if engine not in self.strategy_state:
            self.strategy_state[engine] = {"realized": 0.0, "mtm": 0.0, "trades": 0, "wins": 0, "cards": []}

        self.strategy_state[engine] = {
            "realized": float(realized),
            "mtm": float(mtm),
            "trades": int(trades),
            "wins": int(wins),
            "cards": list(cards or []),
        }

        wr = (wins / trades * 100.0) if trades else 0.0
        net = realized + mtm
        body = [
            f"📊 <b>{engine} DASHBOARD</b>",
            f"Net: <b>{_fmt_signed_inr(net)}</b> (Realized: {_fmt_signed_inr(realized)} | MTM: {_fmt_signed_inr(mtm)})",
            f"Trades: {trades} | WR: {wr:.0f}%",
            "─" * 26,
            "\n\n".join(cards) if cards else "🟡 <b>RUNNING:</b> <i>None</i>",
        ]
        self._push(engine, "\n".join(body), force=force)
        self.publish_main_dashboard(force=force)

    def publish_main_dashboard(self, force: bool = False):
        s = self.strategy_state
        idx_net = (
            s["32B"]["realized"] + s["32B"]["mtm"]
            + s["VWAP"]["realized"] + s["VWAP"]["mtm"]
        )
        mcx_net = s["MCX"]["realized"] + s["MCX"]["mtm"]
        eq_net = s["EQUITY"]["realized"] + s["EQUITY"]["mtm"]

        tot_realized = sum(v["realized"] for v in s.values())
        tot_mtm = sum(v["mtm"] for v in s.values())
        tot_net = tot_realized + tot_mtm
        tot_trades = sum(v["trades"] for v in s.values())
        tot_wins = sum(v["wins"] for v in s.values())
        wr = (tot_wins / tot_trades * 100.0) if tot_trades else 0.0

        msg = [
            "🏦 <b>MAIN P&amp;L DASHBOARD (ALL STRATEGIES)</b>",
            f"Day Net: <b>{_fmt_signed_inr(tot_net)}</b> | Realized: {_fmt_signed_inr(tot_realized)} | MTM: {_fmt_signed_inr(tot_mtm)}",
            f"Trades: {tot_trades} ({tot_wins}W) | WR: {wr:.0f}%",
            "─" * 28,
            f"📈 Index (32B + VWAP): <b>{_fmt_signed_inr(idx_net)}</b>",
            f"🛢️ MCX (12-Bit):        <b>{_fmt_signed_inr(mcx_net)}</b>",
            f"📉 Equity (2-SELL):     <b>{_fmt_signed_inr(eq_net)}</b>",
        ]
        self._push("MAIN", "\n".join(msg), force=force)
