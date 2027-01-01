import json
import os
import requests
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
DASHBOARD_STATE_FILE = "live_journal/dashboard_state_classic.json"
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


def _signed_tag(val: float) -> str:
    r = round(val)
    return f"{r}+" if r >= 0 else f"{abs(r)}-"


def _safe_html(text: str, max_len: int = 3950) -> str:
    if len(text) <= max_len:
        return text
    lines, out, curr = text.splitlines(), [], 0
    for ln in lines:
        if curr + len(ln) + 1 > max_len - 50:
            out.append("\n<i>... (पूर्ण यादी CSV / Google Sheet मध्ये पहा) ...</i>")
            break
        out.append(ln)
        curr += len(ln) + 1
    return "\n".join(out)


def format_vwap_telemetry_msg(t: dict) -> str:
    pcr = t.get("pcr") or {}
    return (
        f"📡 <b>NIFTY 5m VWAP TELEMETRY</b> | <code>{t.get('ts', '')} IST</code>\n"
        f"• Close: <code>{_sf(t.get('close')):.2f}</code> | VWAP: <code>{_sf(t.get('vwap')):.2f}</code>\n"
        f"• ATR: <code>{_sf(t.get('atr')):.2f}</code> (EXP={bool(t.get('atr_exp'))}, {_sf(t.get('atr_ratio')):.2f}x)\n"
        f"• {pcr.get('tag', 'PCR10=N/A')} | OI Δ: <code>{_sf(t.get('oi_chg')):+.0f}</code>\n"
        f"• Arm: <code>{t.get('armed') or 'NONE'}</code> @ <code>{t.get('arm_t') or '-'}</code> "
        f"(XOver: <code>{t.get('xover_t') or '-'}</code>) | Status: <code>{t.get('status', '')}</code>"
    )


def send_tg_message(tg_token: str, tg_chat_id: str, text: str, silent: bool = False):
    if not tg_token or not tg_chat_id or not text:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{tg_token}/sendMessage",
            json={"chat_id": tg_chat_id, "text": _safe_html(text), "parse_mode": "HTML", "disable_notification": silent},
            timeout=10,
        )
    except Exception:
        pass


def _upsert_msg(text: str, tg_token: str, tg_chat_id: str, message_id: int = None) -> int:
    if not tg_token or not tg_chat_id:
        return message_id
    safe_text = _safe_html(text)
    if message_id:
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{tg_token}/editMessageText",
                json={"chat_id": tg_chat_id, "message_id": message_id, "text": safe_text, "parse_mode": "HTML"},
                timeout=10,
            ).json()
            if resp.get("ok") or "message is not modified" in str(resp.get("description", "")).lower():
                return message_id
        except Exception:
            return message_id
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{tg_token}/sendMessage",
            json={"chat_id": tg_chat_id, "text": safe_text, "parse_mode": "HTML", "disable_notification": True},
            timeout=10,
        ).json()
        if resp.get("ok"):
            new_id = resp["result"]["message_id"]
            requests.post(
                f"https://api.telegram.org/bot{tg_token}/pinChatMessage",
                json={"chat_id": tg_chat_id, "message_id": new_id, "disable_notification": True},
                timeout=6,
            )
            return new_id
    except Exception:
        pass
    return message_id


def _save_msg_id(msg_id: int):
    if not msg_id:
        return
    os.makedirs("live_journal", exist_ok=True)
    try:
        with open(DASHBOARD_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"date": datetime.now(IST).strftime("%Y-%m-%d"), "message_id": int(msg_id)}, f)
    except Exception:
        pass


def render_v7_dashboard(engine, hhmm: str, fetch_quotes_fn, tg_token: str, tg_chat_id: str, engine_version: str, paper_mode: bool):
    engine.dashboard_pulse = not engine.dashboard_pulse
    dot = "🔴" if ("CLOSED" in engine.bot_status_text or "STOPPED" in engine.bot_status_text) else ("🟢" if engine.dashboard_pulse else "⚪")
    mode_prefix = "PAPER" if paper_mode else "LIVE"

    with engine.pos_lock:
        nifty_closed = [t for t in (engine.closed_trades or []) if str(t.get("symbol", "")).upper() == "NIFTY"]
    realized = round(sum(_sf(t.get("pnl")) for t in nifty_closed), 2)
    wins = sum(1 for x in nifty_closed if _sf(x.get("pnl")) > 0)
    losses = len(nifty_closed) - wins
    wr = round((wins / len(nifty_closed) * 100)) if nifty_closed else 0
    month_pnl = _sf(getattr(engine, "month_pnl", 0.0), 0.0)

    vb = getattr(engine, "vwap_bot", None)
    pos_dict = getattr(vb, "active_positions", {}) or {}
    quotes = fetch_quotes_fn([p.get("instrument_key") for p in pos_dict.values() if p.get("instrument_key")]) if (pos_dict and callable(fetch_quotes_fn)) else {}

    open_lines, running_pnl_total = [], 0.0
    for p in pos_dict.values():
        ik = str(p.get("instrument_key") or "")
        ep = _sf(p.get("entry_price"), 0.0)
        units = _sf(p.get("qty"), 1.0)
        q = quotes.get(ik) or quotes.get(ik.replace("|", ":")) or {}
        ltp = _sf(q.get("last_price") or q.get("ltp"), ep)
        upnl = round((ltp - ep) * units, 2)
        running_pnl_total = round(running_pnl_total + upnl, 2)
        open_lines.append(f"• <b>{p.get('contract')}</b> | In ₹{ep:.2f} → ₹{ltp:.2f} | MTM <b>₹{upnl:+.2f}</b>")

    net_total = round(realized + running_pnl_total, 2)
    arm_side = (getattr(vb, "armed_side", {}) or {}).get("NIFTY") or "NONE"
    arm_time = (getattr(vb, "armed_time", {}) or {}).get("NIFTY") or "-"

    lines = [
        f"{dot} <b>{engine.bot_status_text}</b> | <code>{hhmm} IST</code> | <b>{mode_prefix}: NIFTY</b>",
        f"🏷️ <code>{engine_version}</code>",
        "────────────────────────────",
        f"💼 <b>Day Net P&amp;L: {'🟢' if net_total >= 0 else '🔴'} ₹{net_total:+,.2f}</b>",
        f"• Realized: ₹{realized:+,.2f} | MTM: ₹{running_pnl_total:+,.2f}",
        f"• Month P&amp;L: {'🟢' if month_pnl >= 0 else '🔴'} ₹{month_pnl:+,.2f} | Guards: Day ₹{DAILY_LOSS_GUARD_INR:,.0f} / Month ₹{MONTHLY_LOSS_GUARD_INR:,.0f}",
        f"• Trades: {len(nifty_closed)} ({wins}W / {losses}L) | WR: <b>{wr}%</b>",
        "────────────────────────────",
        f"📡 <b>Arm:</b> <code>{arm_side}</code> @ <code>{arm_time}</code>",
        "🔥 <b>OPEN POSITIONS</b>" if open_lines else "🟡 <b>RUNNING:</b> <i>None</i>",
        *open_lines,
    ]
    new_msg_id = _upsert_msg("\n".join(lines), tg_token, tg_chat_id, engine.dashboard_msg_id)
    if new_msg_id and new_msg_id != engine.dashboard_msg_id:
        engine.dashboard_msg_id = new_msg_id
        _save_msg_id(new_msg_id)
