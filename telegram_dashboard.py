import os
import json
import requests
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
PIN1_STATE_FILE = "live_journal/dashboard_pin1_state.json"
PIN2_STATE_FILE = "live_journal/dashboard_pin2_state.json"

DAILY_LOSS_GUARD_INR = -1500.0
MONTHLY_LOSS_GUARD_INR = -3500.0


def _sf(val, default: float = 0.0) -> float:
    try:
        return float(val) if val not in (None, "") else default
    except (ValueError, TypeError):
        return default


def _si(val, default: int = 0) -> int:
    try:
        return int(float(val)) if val not in (None, "") else default
    except (ValueError, TypeError):
        return default


def _safe_html(text: str, max_len: int = 3950) -> str:
    if len(text) <= max_len:
        return text
    lines, out, curr = text.splitlines(), [], 0
    for ln in lines:
        if curr + len(ln) + 1 > max_len - 40:
            out.append("<i>... (पूर्ण जर्नल CSV / Sheet मध्ये पहा) ...</i>")
            break
        out.append(ln)
        curr += len(ln) + 1
    return "\n".join(out)


def _load_pin_id(path: str, today_str: str):
    if not os.path.isfile(path):
        return None
    try:
        st = json.load(open(path, "r", encoding="utf-8"))
        if st.get("date") == today_str and st.get("message_id"):
            return int(st["message_id"])
    except Exception:
        pass
    return None


def _save_pin_id(path: str, today_str: str, msg_id: int):
    if not msg_id:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"date": today_str, "message_id": int(msg_id)}, f)


def _upsert_pinned(text: str, tg_token: str, tg_chat_id: str, msg_id: int | None, state_path: str, today_str: str) -> int | None:
    if not tg_token or not tg_chat_id:
        return msg_id
    safe = _safe_html(text)
    if msg_id:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{tg_token}/editMessageText",
                json={"chat_id": tg_chat_id, "message_id": msg_id, "text": safe, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=10,
            ).json()
            if r.get("ok") or "message is not modified" in str(r.get("description", "")).lower():
                return msg_id
        except Exception:
            return msg_id
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{tg_token}/sendMessage",
            json={"chat_id": tg_chat_id, "text": safe, "parse_mode": "HTML", "disable_notification": True, "disable_web_page_preview": True},
            timeout=10,
        ).json()
        if r.get("ok"):
            new_id = int(r["result"]["message_id"])
            requests.post(
                f"https://api.telegram.org/bot{tg_token}/pinChatMessage",
                json={"chat_id": tg_chat_id, "message_id": new_id, "disable_notification": True},
                timeout=6,
            )
            _save_pin_id(state_path, today_str, new_id)
            return new_id
    except Exception:
        pass
    return msg_id


def send_tg_message(tg_token: str, tg_chat_id: str, text: str, silent: bool = False):
    if not tg_token or not tg_chat_id or not text:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{tg_token}/sendMessage",
            json={"chat_id": tg_chat_id, "text": _safe_html(text), "parse_mode": "HTML", "disable_notification": silent, "disable_web_page_preview": True},
            timeout=10,
        )
    except Exception:
        pass


def format_vwap_telemetry_msg(t: dict) -> str:
    pcr = t.get("pcr") or {}
    return (
        f"📡 <b>VWAP BAR</b> | <code>{t.get('ts', '')}</code> | C: <code>{_sf(t.get('close')):.2f}</code> | "
        f"VWAP: <code>{_sf(t.get('vwap')):.2f}</code> | {pcr.get('tag', 'PCR=N/A')} | "
        f"Arm: <code>{t.get('armed') or 'NONE'}</code> @ <code>{t.get('arm_t') or '-'}</code>"
    )


def _dot_flag(ok: bool) -> str:
    return "🟢 PASS" if ok else "🔴 FAIL"


def render_v7_dashboard(engine, hhmm: str, fetch_quotes_fn, tg_token: str, tg_chat_id: str, engine_version: str, paper_mode: bool):
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")

    engine.dashboard_pulse = not getattr(engine, "dashboard_pulse", False)
    status_txt = str(getattr(engine, "bot_status_text", "BOT LIVE"))
    is_stopped = any(k in status_txt.upper() for k in ("STOP", "CLOSED", "KILL"))
    hb_dot = "🔴" if is_stopped else ("🟢" if engine.dashboard_pulse else "💚")
    mode_lbl = "PAPER" if paper_mode else "LIVE"

    vb = getattr(engine, "vwap_bot", None)
    telem = (getattr(vb, "last_telemetry", None) or {}) if vb else {}
    pcr_info = telem.get("pcr") or {}

    spot_key = "NSE_INDEX|Nifty 50"
    fut_ik = (getattr(engine, "fut_contracts", {}) or {}).get("NIFTY", {}).get("instrument_key", "")
    pos_dict = (getattr(vb, "active_positions", None) or {}) if vb else {}

    q_keys = [spot_key] + ([fut_ik] if fut_ik else []) + [
        str(p.get("instrument_key")) for p in pos_dict.values() if p.get("instrument_key")
    ]
    quotes = fetch_quotes_fn(list(dict.fromkeys(q_keys))) if callable(fetch_quotes_fn) else {}

    def _q_ltp(ik: str, fallback: float = 0.0) -> float:
        if not ik:
            return fallback
        q = quotes.get(ik) or quotes.get(ik.replace("|", ":")) or {}
        return _sf(q.get("last_price") or q.get("ltp") or q.get("close_price"), fallback)

    spot_px = _q_ltp(spot_key, _sf(telem.get("close"), 0.0))
    fut_px = _q_ltp(fut_ik, _sf(telem.get("close"), 0.0))
    vwap_px = _sf(telem.get("vwap"), 0.0)

    pcr_val = _sf(pcr_info.get("cum_pcr"), 1.0)
    pcr_delta = _sf(pcr_info.get("pcr_delta"), 0.0)
    pcr_vs_open = _sf(pcr_info.get("pcr_vs_open"), 0.0)

    arm_side = (getattr(vb, "armed_side", {}) or {}).get("NIFTY") or "NONE"
    arm_time = (getattr(vb, "armed_time", {}) or {}).get("NIFTY") or "-"

    # Interlocks (true = green pass, false = red dot)
    regime_state = str(getattr(vb, "regime_state", "NEUTRAL")) if vb else "NEUTRAL"
    atr_exp = bool(telem.get("atr_exp", False))
    pcr_ok = abs(pcr_vs_open) >= 0.02 and regime_state != "NEUTRAL"
    vwap_ok = (spot_px > 0 and vwap_px > 0) and ((spot_px > vwap_px and arm_side == "CE") or (spot_px < vwap_px and arm_side == "PE") or arm_side == "NONE")
    guard_ok = (
        _sf(getattr(engine, "day_pnl", 0.0)) > DAILY_LOSS_GUARD_INR
        and _sf(getattr(engine, "month_pnl", 0.0)) > MONTHLY_LOSS_GUARD_INR
        and not bool(getattr(engine, "kill_locked", False))
    )
    in_win = ("09:20" <= hhmm <= "14:45")

    with engine.pos_lock:
        all_closed = list(getattr(engine, "closed_trades", []) or [])
    nifty_closed = [t for t in all_closed if str(t.get("symbol", "")).upper() == "NIFTY"]
    realized_today = round(sum(_sf(t.get("pnl")) for t in nifty_closed if str(t.get("date", today_str)) == today_str), 2)

    # Running positions (#1, #2, ...)
    live_mtm = 0.0
    run_lines = []
    for idx, (k, p) in enumerate(pos_dict.items(), start=1):
        ik = str(p.get("instrument_key") or "")
        qty = _si(p.get("qty"), 65)
        entry_px = _sf(p.get("entry_price"), 0.0)
        ltp = _q_ltp(ik, entry_px)
        pts = round(ltp - entry_px, 2)
        pnl = round(pts * qty, 2)
        live_mtm = round(live_mtm + pnl, 2)
        c_dot = "🟢" if pnl >= 0 else "🔴"
        contract = str(p.get("contract") or k)
        side = str(p.get("side") or "BUY").upper()
        run_lines.append(
            f"{c_dot} <b>#{idx} {contract}</b> ({side}) | In <code>{entry_px:.2f}</code>, LTP <code>{ltp:.2f}</code>, "
            f"PnL <b>{pts:+.1f}×{qty} = ₹{pnl:+,.2f}</b>"
        )

    today_pnl = round(realized_today + live_mtm, 2)
    pnl_dot = "🟢" if today_pnl >= 0 else "🔴"
    mtm_dot = "🟢" if live_mtm >= 0 else "🔴"

    # Closed positions today
    closed_lines = []
    for idx, t in enumerate(sorted(nifty_closed, key=lambda x: _si(x.get("trade_no"), 0)), start=1):
        pnl_v = _sf(t.get("pnl"), 0.0)
        c_dot = "🟢" if pnl_v >= 0 else "🔴"
        closed_lines.append(
            f"{c_dot} Close #{idx} <b>{t.get('contract', '')}</b> <b>₹{pnl_v:+,.2f}</b> (<i>{t.get('exit_reason', '')}</i>)"
        )

    pin1_text = "\n".join([
        f"{hb_dot} <b>LIVE</b> | <code>{today_str}</code> | <code>{hhmm} IST</code> | <b>{mode_lbl}</b>",
        f"Today PnL: {pnl_dot} <b>₹{today_pnl:+,.2f}</b> | Live MTM: {mtm_dot} <b>₹{live_mtm:+,.2f}</b>",
        "────────────────────────",
        f"Spot: <code>{spot_px:,.2f}</code> | Fut: <code>{fut_px:,.2f}</code> | VWAP: <code>{vwap_px:,.2f}</code>",
        f"PCR: <code>{pcr_val:.2f}</code> (Δ <code>{pcr_delta:+.3f}</code>, ref <code>{pcr_vs_open:+.2f}</code>) | Arm <code>{arm_side}</code> @ <code>{arm_time}</code>",
        f"• ATR Exp: {_dot_flag(atr_exp)} | PCR Lock: {_dot_flag(pcr_ok)} | VWAP Align: {_dot_flag(vwap_ok)}",
        f"• Window 09:20-14:45: {_dot_flag(in_win)} | Risk Guards: {_dot_flag(guard_ok)}",
        "────────────────────────",
        "<b>RUNNING POSITIONS</b>",
        *(run_lines if run_lines else ["<i>No open positions</i>"]),
        "────────────────────────",
        "<b>CLOSED POSITIONS</b>",
        *(closed_lines if closed_lines else ["<i>No closed positions today</i>"]),
    ])

    pin1_id = _load_pin_id(PIN1_STATE_FILE, today_str) or getattr(engine, "dashboard_msg_id", None)
    pin1_id = _upsert_pinned(pin1_text, tg_token, tg_chat_id, pin1_id, PIN1_STATE_FILE, today_str)
    if pin1_id:
        engine.dashboard_msg_id = pin1_id

    # Pin #2: Day / Week / Month / Year PnL & Strategy Summary
    month_str = now_ist.strftime("%Y-%m")
    year_str = now_ist.strftime("%Y")
    week_num = now_ist.isocalendar().week

    def _sum_period(pred):
        return round(sum(_sf(t.get("pnl")) for t in all_closed if pred(t)), 2)

    day_total = _sum_period(lambda t: str(t.get("date", "")) == today_str)
    week_total = _sum_period(lambda t: str(t.get("date", "")).startswith(year_str) and datetime.strptime(str(t.get("date", today_str))[:10], "%Y-%m-%d").isocalendar().week == week_num) if all_closed else 0.0
    month_total = _sum_period(lambda t: str(t.get("date", "")).startswith(month_str))
    year_total = _sum_period(lambda t: str(t.get("date", "")).startswith(year_str))

    wins = sum(1 for t in nifty_closed if _sf(t.get("pnl")) > 0)
    tot_t = len(nifty_closed)
    wr = int(round((wins / tot_t) * 100)) if tot_t > 0 else 0

    pin2_text = "\n".join([
        f"📌 <b>LEDGER &amp; RISK</b> | <code>{engine_version}</code>",
        f"• Day: <b>₹{day_total:+,.2f}</b> | Week (W{week_num}): <b>₹{week_total:+,.2f}</b>",
        f"• Month ({month_str}): <b>₹{month_total:+,.2f}</b> | Year ({year_str}): <b>₹{year_total:+,.2f}</b>",
        f"• Strategy: <code>NIFTY 5m VWAP</code> | 1-Lot | Trades: {tot_t} ({wins}W) | WR: {wr}%",
        f"• Guards: Day <code>₹{DAILY_LOSS_GUARD_INR:,.0f}</code> | Month <code>₹{MONTHLY_LOSS_GUARD_INR:,.0f}</code> | 15:10 Tight | 15:15 EOD",
    ])

    pin2_id = _load_pin_id(PIN2_STATE_FILE, today_str) or getattr(engine, "dashboard_pin2_id", None)
    pin2_id = _upsert_pinned(pin2_text, tg_token, tg_chat_id, pin2_id, PIN2_STATE_FILE, today_str)
    if pin2_id:
        engine.dashboard_pin2_id = pin2_id
