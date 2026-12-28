# ==============================================================================
# FILE: telegram_dashboard.py
# Clean & Detailed Live Telegram Dashboard for V7.4_BITMASK_VWAP_WS3_AI
# Features: VWAP + MCX + 32-Bit + EQ Open Positions, Safe P&L, MTM Fallback, Spot SL
#           + Leg-Wise MTM Breakdown for Multi-Leg Baskets
# ==============================================================================
import json
import os
import requests
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
DASHBOARD_STATE_FILE = "live_journal/dashboard_state_classic.json"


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

    realized = round(sum(_sf(t.get("pnl")) for t in all_closed), 2)
    wins = sum(1 for x in all_closed if _sf(x.get("pnl")) > 0)
    losses = len(all_closed) - wins
    wr = round((wins / len(all_closed) * 100)) if all_closed else 0

    idx_syms = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
    mcx_syms = ("CRUDEOIL", "NATURALGAS", "GOLD", "SILVER", "COPPER")

    idx_closed = [t for t in all_closed if str(t.get("symbol", "")).upper() in idx_syms]
    mcx_closed = [t for t in all_closed if str(t.get("symbol", "")).upper() in mcx_syms]
    eq_closed  = [t for t in all_closed if t not in idx_closed and t not in mcx_closed]

    def _seg_str(label, icon, trades_list):
        if not trades_list:
            return f"• {icon} {label}: ₹+0.00 (0T)"
        pnl_val = round(sum(_sf(t.get("pnl")) for t in trades_list), 2)
        w = sum(1 for x in trades_list if _sf(x.get("pnl")) > 0)
        w_pct = round(w / len(trades_list) * 100)
        p_dot = "🟢" if pnl_val >= 0 else "🔴"
        return f"• {icon} {label}: {p_dot} <b>₹{pnl_val:+,.2f}</b> ({len(trades_list)}T | {w_pct}%W)"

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
            if p.get("instrument_key") or p.get("token"):
                keys.append(str(p.get("instrument_key") or p.get("token")))
            for leg in (p.get("legs") or []):
                if isinstance(leg, dict) and leg.get("instrument_key"):
                    keys.append(str(leg["instrument_key"]))
        quotes = fetch_quotes_fn(list(dict.fromkeys(keys))) if (keys and callable(fetch_quotes_fn)) else {}

        for raw_key, p in pos_dict.items():
            if not isinstance(p, dict):
                continue
            status_u = str(p.get("status", "OPEN")).upper()
            if status_u in ("CLOSED", "EXITED", "DONE"):
                continue

            sym = str(p.get("symbol") or str(raw_key).split("__")[0]).strip().upper()
            tno = p.get("trade_no") or p.get("id") or ""
            etime = str(p.get("entry_time", ""))[:5]
            dedup_key = f"{tag}:{tno}:{sym}:{etime}:{p.get('instrument_key') or p.get('token') or raw_key}"
            if dedup_key in seen_open_keys:
                continue
            seen_open_keys.add(dedup_key)

            # Multi-leg baskets (Index 32-Bit / Straddles / Spreads)
            if "legs" in p and isinstance(p["legs"], list) and p["legs"]:
                leg_lines = []
                basket_mtm = 0.0
                for leg in p["legs"]:
                    if not isinstance(leg, dict):
                        continue
                    ik = str(leg.get("instrument_key") or "")
                    q = quotes.get(ik) or quotes.get(ik.replace("|", ":")) or {}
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

            # Single-leg positions (VWAP Bot, MCX 12-Bit & Equity 2-SELL)
            side = str(p.get("side", "")).upper()
            opt_type = str(p.get("opt_type") or p.get("option_type") or "").upper()
            side_label = f"{side} {opt_type}".strip()
            ep = _sf(p.get("entry_price") or p.get("entry_px"), 0.0)
            units = _sf(p.get("pnl_units") or p.get("qty"), 1.0)
            ik = str(p.get("instrument_key") or p.get("token") or "")
            q = quotes.get(ik) or quotes.get(ik.replace("|", ":")) or {}
            ltp = _sf(q.get("last_price") or q.get("ltp") or p.get("last_ltp") or p.get("current_price"), 0.0)

            prev_peak = _sf(p.get("peak_price") or p.get("best_price"), 0.0)
            if ltp > 0 and ep > 0:
                if side == "SELL":
                    peak_px = min(prev_peak, ltp) if prev_peak > 0 else min(ep, ltp)
                else:
                    peak_px = max(prev_peak, ltp) if prev_peak > 0 else max(ep, ltp)
            else:
                peak_px = prev_peak if prev_peak > 0 else ep

            sl_px = _sf(p.get("current_sl") or p.get("sl_price") or p.get("sl"), 0.0)
            tp_px = _sf(p.get("tp_price") or p.get("target"), 0.0)
            if sl_px == 0 and ep > 0:
                sl_px = round(ep * (1.0020 if side == "SELL" else 0.9980), 2)
            if tp_px == 0 and ep > 0:
                tp_px = round(ep * (0.9965 if side == "SELL" else 1.0035), 2)

            sl_label = "Spot SL" if (ep > 0 and sl_px > ep * 5) else "SL"

            tsl = p.get("trail_sl_pnl") if p.get("trail_sl_pnl") is not None else p.get("trail_sl")
            if tsl is not None:
                tsl_v = _sf(tsl, -1.0)
                if tsl_v == 0:
                    sl_badge = "🛡️ <b>C2C (₹0)</b>"
                elif tsl_v > 0:
                    sl_badge = f"🔒 <b>TRAIL ₹{tsl_v:+,.0f}</b>"
                else:
                    sl_badge = f"{sl_label}: ₹{sl_px:,.1f}"
            else:
                sl_badge = f"{sl_label}: ₹{sl_px:,.1f}"

            if ltp > 0 and ep > 0:
                diff = (ltp - ep) if side == "BUY" else (ep - ltp)
                upnl = round(diff * units, 2)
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
                    open_lines.append(
                        f"• <b>#{tno} {sym} {side_label}</b> ({tag}) | In: <code>₹{ep:,.1f}</code> | {sl_badge}"
                    )

    _calc_open(getattr(engine, "vwap_bot", None), "VWAP")
    _calc_open(getattr(engine, "mcx_12bit", None), "MCX")
    _calc_open(getattr(engine, "bitmask_32", None), "32B")
    _calc_open(getattr(engine, "eq_2sell", None), "EQ")

    net_total = round(realized + running_pnl_total, 2)
    net_dot = "🟢" if net_total >= 0 else "🔴"

    lines = [
        f"{dot} <b>{engine.bot_status_text}</b> | <code>{hhmm} IST</code> | <b>{mode_prefix}</b>",
        f"🏷️ <code>{engine_version}</code>",
        "──────────────────────────",
        f"💼 <b>Day Net P&amp;L: {net_dot} ₹{net_total:+,.2f}</b>",
        f"• Realized: ₹{realized:+,.2f} | MTM: ₹{running_pnl_total:+,.2f}",
        f"• Trades: {len(all_closed)} ({wins}W / {losses}L) | WR: <b>{wr}%</b>",
        _seg_str("Index", "📈", idx_closed),
        _seg_str("MCX", "🛢️", mcx_closed),
        _seg_str("Equity", "📉", eq_closed),
        "──────────────────────────",
    ]

    if open_lines:
        lines.append(f"🔥 <b>OPEN POSITIONS ({len(open_lines)})</b>")
        lines.extend(open_lines)
    else:
        lines.append("🟡 <b>RUNNING:</b> <i>None</i>")

    if all_closed:
        lines.append("")
        lines.append("📒 <b>TODAY'S CLOSED TRADES</b>")
        for t in sorted(all_closed, key=lambda x: _si(x.get("trade_no"), 0)):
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
