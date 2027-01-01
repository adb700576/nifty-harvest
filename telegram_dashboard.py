# ==============================================================================
# FILE: telegram_dashboard.py
# Full NIFTY-Only Telegram Dashboard + Quant Desk Briefing Card
# Features: Pinned Live Dashboard, NIFTY 5m VWAP/PCR/Arm Radar, 32-Bit Status,
#           Day -1,500 / Month -3,500 Guards, Safe HTML, MCX & Equity Removed
# ==============================================================================
import json
import os
import requests
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
DASHBOARD_STATE_FILE = "live_journal/dashboard_state_classic.json"

DAILY_LOSS_GUARD_INR = -1500.0
MONTHLY_LOSS_GUARD_INR = -3500.0


def _sf(val, default: float = 0.0) -> float:
    try:
        if val is None or str(val).strip() == "":
            return default
        return float(val)
    except (ValueError, TypeError):
        return default


def _si(val, default: int = 0) -> int:
    try:
        if val is None or str(val).strip() == "":
            return default
        return int(float(val))
    except (ValueError, TypeError):
        return default


def _signed_tag(val: float) -> str:
    r = round(val)
    return f"{r}+" if r >= 0 else f"{abs(r)}-"


def _safe_html(text: str, max_len: int = 3950) -> str:
    if len(text) <= max_len:
        return text
    lines = text.splitlines()
    out, curr_len = [], 0
    for ln in lines:
        if curr_len + len(ln) + 1 > max_len - 50:
            out.append("\n<i>... (पूर्ण यादी CSV / Google Sheet मध्ये पहा) ...</i>")
            break
        out.append(ln)
        curr_len += len(ln) + 1
    return "\n".join(out)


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
            desc = str(resp.get("description", "")).lower()
            if resp.get("ok") or "message is not modified" in desc:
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


def send_nifty_desk_briefing(
    tg_token: str,
    tg_chat_id: str,
    build_tag: str,
    mode_label: str,
    spot: float,
    vwap: float,
    atr_val: float,
    atr_ratio: float,
    atr_exp: bool,
    pcr: float,
    pcr_delta: float,
    oi_chg: float,
    arm_side: str,
    arm_time: str,
    setup_state: str,
    s1_status: str,
    s2_status: str,
    day_pnl: float,
    month_pnl: float,
    trades_today: int,
    wins_today: int,
    silent: bool = True,
):
    if not tg_token or not tg_chat_id:
        return
    now_ist = datetime.now(IST)
    wr = int(round((wins_today / trades_today) * 100)) if trades_today > 0 else 0
    day_ic = "🟢" if day_pnl >= 0 else "🔴"
    mon_ic = "🟢" if month_pnl >= 0 else "🔴"
    pcr_arrow = "↑" if pcr_delta >= 0 else "↓"
    exp_lbl = "EXP" if atr_exp else "FLAT"

    text = "\n".join([
        "🏛️ <b>NIFTY QUANT DESK • LIVE BRIEFING</b>",
        f"📅 <code>{now_ist.strftime('%d-%b-%Y %H:%M IST')}</code> | <b>{mode_label}</b>",
        f"🏷️ <code>{build_tag}</code>",
        "────────────────────────────",
        f"🛡️ <b>Guards:</b> Day <code>₹{DAILY_LOSS_GUARD_INR:,.0f}</code> | Month <code>₹{MONTHLY_LOSS_GUARD_INR:,.0f}</code>",
        f"💼 <b>Day:</b> {day_ic} <b>₹{day_pnl:+,.2f}</b> | <b>Month:</b> {mon_ic} <b>₹{month_pnl:+,.2f}</b>",
        f"📊 <b>Today:</b> {trades_today}T ({wins_today}W/{max(trades_today - wins_today, 0)}L • {wr}%)",
        "────────────────────────────",
        "1️⃣ <b>NIFTY 5m VWAP &amp; ARM RADAR</b>",
        f"• Spot: <code>{spot:,.2f}</code> | VWAP: <code>{vwap:,.2f}</code> | ATR: <code>{atr_val:.2f} ({exp_lbl} {atr_ratio:.2f}x)</code>",
        f"• PCR: <code>{pcr:.2f}</code> (<code>Δ{pcr_delta:+.3f}{pcr_arrow}</code>) | OI Δ: <code>{oi_chg:+,.0f}</code>",
        f"• Arm: <code>{arm_side or 'NONE'}</code> @ <code>{arm_time or '-'}</code> | Status: <code>{setup_state}</code>",
        "",
        "2️⃣ <b>32-BIT SNAPSHOT (S1: 10:00 | S2: 13:00)</b>",
        f"• NIFTY: <code>{s1_status}</code> | <code>{s2_status}</code>",
        "",
        "3️⃣ <b>EXIT &amp; RISK RULES</b>",
        "• SL: Swing + buf | Target: <code>1:2 min</code> | <code>15:10</code> SL Tight | <code>15:15</code> EOD Flat",
    ])
    try:
        requests.post(
            f"https://api.telegram.org/bot{tg_token}/sendMessage",
            json={
                "chat_id": tg_chat_id,
                "text": _safe_html(text),
                "parse_mode": "HTML",
                "disable_notification": silent,
            },
            timeout=10,
        )
    except Exception:
        pass


def render_v7_dashboard(engine, hhmm: str, fetch_quotes_fn, tg_token: str, tg_chat_id: str, engine_version: str, paper_mode: bool):
    engine.dashboard_pulse = not engine.dashboard_pulse
    if "CLOSED" in engine.bot_status_text or "STOPPED" in engine.bot_status_text:
        dot = "🔴"
    else:
        dot = "🟢" if engine.dashboard_pulse else "⚪"

    mode_prefix = "PAPER" if paper_mode else "LIVE"

    pos_lock = getattr(engine, "pos_lock", None)
    if pos_lock:
        with pos_lock:
            all_closed = list(getattr(engine, "closed_trades", []) or [])
    else:
        all_closed = list(getattr(engine, "closed_trades", []) or [])

    nifty_closed = [t for t in all_closed if str(t.get("symbol", "")).upper() == "NIFTY"]
    realized = round(sum(_sf(t.get("pnl")) for t in nifty_closed), 2)
    wins = sum(1 for x in nifty_closed if _sf(x.get("pnl")) > 0)
    losses = len(nifty_closed) - wins
    wr = round((wins / len(nifty_closed) * 100)) if nifty_closed else 0
    month_pnl = _sf(getattr(engine, "month_pnl", 0.0), 0.0)

    open_lines = []
    running_pnl_total = 0.0
    seen_open_keys = set()

    def _calc_open(engine_obj, tag: str):
        nonlocal running_pnl_total
        if engine_obj is None:
            return
        pos_dict = (
            getattr(engine_obj, "active_positions", None)
            or getattr(engine_obj, "active_baskets", None)
            or {}
        )
        if not isinstance(pos_dict, dict) or not pos_dict:
            return

        keys = []
        for p in pos_dict.values():
            if not isinstance(p, dict):
                continue
            ik_cand = p.get("trade_key") or p.get("instrument_key") or p.get("token")
            if ik_cand:
                keys.append(str(ik_cand))
            for leg in (p.get("legs") or []):
                if isinstance(leg, dict) and leg.get("instrument_key"):
                    keys.append(str(leg["instrument_key"]))
        quotes = fetch_quotes_fn(list(dict.fromkeys(keys))) if (keys and callable(fetch_quotes_fn)) else {}

        for raw_key, p in pos_dict.items():
            if not isinstance(p, dict):
                continue
            if str(p.get("status", "OPEN")).upper() in ("CLOSED", "EXITED", "DONE"):
                continue

            sym = str(p.get("symbol") or str(raw_key).split("__")[0]).strip().upper()
            if sym != "NIFTY":
                continue

            tno = p.get("trade_no") or p.get("id") or ""
            etime = str(p.get("entry_time", ""))[:5]
            ik = str(p.get("trade_key") or p.get("instrument_key") or p.get("token") or "")
            dedup_key = f"{tag}:{tno}:{sym}:{etime}:{ik or raw_key}"
            if dedup_key in seen_open_keys:
                continue
            seen_open_keys.add(dedup_key)

            if "legs" in p and isinstance(p["legs"], list) and p["legs"]:
                leg_lines = []
                basket_mtm = 0.0
                for leg in p["legs"]:
                    if not isinstance(leg, dict):
                        continue
                    lik = str(leg.get("instrument_key") or "")
                    q = quotes.get(lik) or quotes.get(lik.replace("|", ":")) or {}
                    ep = _sf(leg.get("entry_price"), 0.0)
                    ltp = _sf(q.get("last_price") or q.get("ltp") or leg.get("last_ltp"), ep)
                    qty = _si(leg.get("qty"), 1)
                    tx = str(leg.get("tx_side", "BUY")).upper()
                    leg_mtm = round(((ltp - ep) if tx == "BUY" else (ep - ltp)) * qty, 2)
                    basket_mtm = round(basket_mtm + leg_mtm, 2)
                    lic = "🟢" if leg_mtm >= 0 else "🔴"
                    lbl = f"{leg.get('strike', '')}{leg.get('opt_type', '')}"
                    leg_lines.append(
                        f"  • <code>{lbl}</code> ({tx} {qty}) @ ₹{ep:.2f} → ₹{ltp:.2f} | "
                        f"{lic} <b>₹{leg_mtm:+,.2f}</b> ({_signed_tag(leg_mtm)})"
                    )
                p["last_net_mtm"] = basket_mtm
                running_pnl_total = round(running_pnl_total + basket_mtm, 2)
                p_icon = "🟢" if basket_mtm >= 0 else "🔴"
                open_lines.append(
                    f"• <b>#{tno} {sym}</b> ({tag} | {etime})\n"
                    + "\n".join(leg_lines)
                    + f"\n  └ Total MTM: {p_icon} <b>₹{basket_mtm:+,.2f}</b> ({_signed_tag(basket_mtm)})"
                )
                continue

            side = str(p.get("side", "")).upper()
            opt_type = str(p.get("opt_type") or p.get("option_type") or "").upper()
            side_label = f"{side} {opt_type}".strip()
            ep = _sf(p.get("entry_price") or p.get("entry_px"), 0.0)
            units = _sf(p.get("pnl_units") or p.get("qty"), 1.0)
            q = quotes.get(ik) or quotes.get(ik.replace("|", ":")) or {}
            ltp = _sf(q.get("last_price") or q.get("ltp") or p.get("last_trade_ltp") or p.get("last_ltp") or p.get("current_price"), 0.0)

            prev_peak = _sf(p.get("peak_price") or p.get("peak_px") or p.get("best_price"), 0.0)
            peak_px = max(prev_peak, ltp) if (ltp > 0 and ep > 0) else (prev_peak if prev_peak > 0 else ep)

            sl_px = _sf(p.get("current_sl") or p.get("spot_sl") or p.get("sl_price") or p.get("sl"), 0.0)
            tp_px = _sf(p.get("spot_target") or p.get("tp_price") or p.get("target"), 0.0)
            sl_label = "Spot SL" if (ep > 0 and sl_px > ep * 5) else "SL"

            if p.get("trailed"):
                sl_badge = "🛡️ <b>TRAIL BE+BROK</b>"
            elif p.get("tightened_1510"):
                sl_badge = "⏱️ <b>15:10 TIGHT</b>"
            else:
                sl_badge = f"{sl_label}: ₹{sl_px:,.1f}"

            if ltp > 0 and ep > 0:
                upnl = round((ltp - ep) * units, 2)
                running_pnl_total = round(running_pnl_total + upnl, 2)
                p_icon = "🟢" if upnl >= 0 else "🔴"
                open_lines.append(
                    f"• <b>#{tno} {sym} {side_label}</b> ({tag} | {etime})\n"
                    f"  In: <code>{ep:,.1f}</code> → LTP: <code>{ltp:,.1f}</code> | Peak: <code>{peak_px:,.1f}</code>\n"
                    f"  {sl_label}: <code>{sl_px:,.1f}</code> | TP: <code>{tp_px:,.1f}</code>\n"
                    f"  MTM: {p_icon} <b>₹{upnl:+,.2f}</b> ({_signed_tag(upnl)}) | {sl_badge}"
                )
            else:
                fallback_mtm = _sf(p.get("last_net_mtm") or p.get("unrealized_pnl"), 0.0)
                if fallback_mtm != 0.0:
                    running_pnl_total = round(running_pnl_total + fallback_mtm, 2)
                    p_icon = "🟢" if fallback_mtm >= 0 else "🔴"
                    open_lines.append(
                        f"• <b>#{tno} {sym} {side_label}</b> ({tag}) | In: <code>₹{ep:,.1f}</code> | "
                        f"MTM: {p_icon} <b>₹{fallback_mtm:+,.2f}</b> ({_signed_tag(fallback_mtm)}) | {sl_badge}"
                    )
                else:
                    open_lines.append(f"• <b>#{tno} {sym} {side_label}</b> ({tag}) | In: <code>₹{ep:,.1f}</code> | {sl_badge}")

    _calc_open(getattr(engine, "vwap_bot", None), "VWAP")
    _calc_open(getattr(engine, "bitmask_32", None), "32B")

    net_total = round(realized + running_pnl_total, 2)
    net_dot = "🟢" if net_total >= 0 else "🔴"
    m_dot = "🟢" if month_pnl >= 0 else "🔴"

    vb = getattr(engine, "vwap_bot", None)
    arm_side = (getattr(vb, "armed_side", None) or {}).get("NIFTY") or "NONE"
    arm_time = (getattr(vb, "armed_time", None) or {}).get("NIFTY") or "-"

    bm = getattr(engine, "bitmask_32", None)
    s1_info = (getattr(bm, "latest_scan_info", None) or {}).get("NIFTY") or {}
    s1_status = s1_info.get("status") or "WAITING SNAPSHOT (09:58 / 12:58)"

    lines = [
        f"{dot} <b>{engine.bot_status_text}</b> | <code>{hhmm} IST</code> | <b>{mode_prefix}: NIFTY</b>",
        f"🏷️ <code>{engine_version}</code>",
        "────────────────────────────",
        f"💼 <b>Day Net P&amp;L: {net_dot} ₹{net_total:+,.2f}</b>",
        f"• Realized: ₹{realized:+,.2f} | MTM: ₹{running_pnl_total:+,.2f}",
        f"• Month P&amp;L: {m_dot} ₹{month_pnl:+,.2f} | Guards: Day ₹{DAILY_LOSS_GUARD_INR:,.0f} / Month ₹{MONTHLY_LOSS_GUARD_INR:,.0f}",
        f"• Trades: {len(nifty_closed)} ({wins}W / {losses}L) | WR: <b>{wr}%</b>",
        "────────────────────────────",
        "📡 <b>NIFTY 5m VWAP &amp; 32-BIT RADAR</b>",
        f"• Arm: <code>{arm_side}</code> @ <code>{arm_time}</code> | 32B: <code>{s1_status}</code>",
        "────────────────────────────",
    ]

    if open_lines:
        lines.append(f"🔥 <b>OPEN POSITIONS ({len(open_lines)})</b>")
        lines.extend(open_lines)
    else:
        lines.append("🟡 <b>RUNNING:</b> <i>None</i>")

    if nifty_closed:
        lines.append("")
        lines.append("📒 <b>TODAY'S NIFTY CLOSED TRADES</b>")
        for t in sorted(nifty_closed, key=lambda x: _si(x.get("trade_no"), 0)):
            pnl_v = _sf(t.get("pnl"), 0.0)
            icon = "✅" if pnl_v >= 0 else "❌"
            e_t = str(t.get("entry_time", ""))[:5]
            x_t = str(t.get("exit_time", ""))[:5]
            ep = _sf(t.get("entry_price"), 0.0)
            xp = _sf(t.get("exit_price"), 0.0)
            pk = _sf(t.get("peak_price"), max(ep, xp))
            mr = _sf(t.get("max_r"), 0.0)
            pts = _sf(t.get("points"), 0.0)
            units = _si(t.get("pnl_units") or t.get("qty"), 1)
            gpnl = _sf(t.get("gross_pnl"), 0.0)
            rsn = str(t.get("exit_reason", ""))
            lines.append(
                f"• <b>#{_si(t.get('trade_no'), 0)} {t.get('contract', '')}</b> {icon} <b>₹{pnl_v:+,.2f}</b>\n"
                f"  {e_t}→{x_t} | <code>{ep:,.1f}</code>→<code>{xp:,.1f}</code> | Peak: <code>{pk:,.1f}</code> (1:{mr:.1f}R)\n"
                f"  {pts:+.1f}pt × {units} = ₹{gpnl:+,.0f} | <i>{rsn}</i>"
            )

    new_msg_id = _upsert_msg("\n".join(lines), tg_token, tg_chat_id, engine.dashboard_msg_id)
    if new_msg_id and new_msg_id != engine.dashboard_msg_id:
        engine.dashboard_msg_id = new_msg_id
        _save_msg_id(new_msg_id)
