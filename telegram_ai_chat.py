CONTROL_MENU_TEXT = (
    "🤖 <b>NIFTY VWAP BOT — Control Menu</b>\n"
    "Reply with number only:\n\n"
    "<code>0</code> — Stop bot\n"
    "<code>1</code> — Start / Resume entries\n"
    "<code>2</code> — Pause entries (keep SL/TP/EOD watch)\n"
    "<code>3 &lt;n&gt;</code> — Exit position #n (e.g. <code>3 1</code> or <code>3 #2</code>)\n"
    "<code>4</code> — Exit ALL + Kill Switch (locked until <code>1</code>)\n"
    "<code>5</code> — Status &amp; open positions"
)

def _handle_control_command(self, text: str) -> bool:
    cmd = " ".join(text.strip().lower().split())
    eng = self.engine
    vb = getattr(eng, "vwap_bot", None) if eng else None
    om = getattr(eng, "order_manager", None) if eng else None

    if cmd in ("menu", "/menu", "help", "/help"):
        self._send_reply(CONTROL_MENU_TEXT)
        return True

    if cmd == "0":
        if eng is not None:
            eng.stop_requested = True
            eng.bot_status_text = "BOT STOPPED (0)"
        self._send_reply("🛑 <b>[0] STOP</b> — Engine loop थांबवला.")
        return True

    if cmd == "1":
        if eng is not None:
            eng.kill_locked = False
            eng.entries_paused = False
            eng.stop_requested = False
            eng.bot_status_text = "BOT LIVE"
        if vb is not None:
            vb.kill_locked = False
            vb.save_state()
        self._send_reply("▶️ <b>[1] START</b> — Kill lock/pause काढून entries सुरू केल्या.")
        return True

    if cmd == "2":
        if eng is not None:
            eng.entries_paused = True
            eng.bot_status_text = "BOT PAUSED (2)"
        self._send_reply("⏸️ <b>[2] PAUSE</b> — नवीन entries थांबल्या; open positions monitored आहेत.")
        return True

    m = re.match(r"^3(?:\s+|#)?(\d+)$", cmd)
    if m:
        idx_num = int(m.group(1))
        keys = list(vb.active_positions.keys()) if vb else []
        if idx_num < 1 or idx_num > len(keys):
            self._send_reply(f"⚠️ <b>[3]</b> invalid number. Open positions: 1..{len(keys)}")
            return True
        target_key = keys[idx_num - 1]
        pos = vb.active_positions[target_key]
        ik, qty = pos.get("instrument_key"), int(pos.get("qty") or 0)
        if om is not None and not getattr(om, "paper_mode", True) and ik and qty > 0:
            om.place_market_order(ik, "SELL", qty, tag="VWAP_EXIT", product="I")
        vb.active_positions.pop(target_key, None)
        vb.save_state()
        self._send_reply(f"✅ <b>[3] EXITED #{idx_num}</b> — <code>{pos.get('contract') or target_key}</code>.")
        return True

    if cmd == "4":
        if om is not None and not getattr(om, "paper_mode", True):
            om.cancel_all_open_orders()
            om.emergency_exit_all(tag="KILL_SWITCH_EXIT")
        cleared = 0
        if vb is not None:
            cleared = len(vb.active_positions)
            vb.active_positions.clear()
            vb.kill_locked = True
            vb.save_state()
        if eng is not None:
            eng.kill_locked = True
            eng.entries_paused = True
            eng.bot_status_text = "KILL LOCKED (4)"
        self._send_reply(
            f"🚨 <b>[4] KILL SWITCH</b> — Closed <code>{cleared}</code> tracked pos. "
            f"<code>1</code> येईपर्यंत नवीन entry बंद."
        )
        return True

    if cmd == "5":
        pos_list = [f"#{i} {p.get('contract') or k}" for i, (k, p) in enumerate((vb.active_positions if vb else {}).items(), start=1)]
        self._send_reply(
            f"📊 <b>[5] STATUS</b> | Day: <b>₹{float(getattr(eng, 'day_pnl', 0.0)):+.2f}</b> | "
            f"Kill: <code>{bool(getattr(eng, 'kill_locked', False))}</code> | "
            f"Pause: <code>{bool(getattr(eng, 'entries_paused', False))}</code> | "
            f"Open: <code>{', '.join(pos_list) or 'None'}</code>"
        )
        return True

    # Strict numeric gate: Gemini ला न पाठवता फक्त menu दाखवा
    self._send_reply(CONTROL_MENU_TEXT)
    return True
