import os
import sys
import json
import logging
import pandas as pd
import numpy as np
from datetime import datetime, timezone, timedelta

try:
    import gspread
    HAS_GSPREAD = True
except ImportError:
    HAS_GSPREAD = False

from bitmask_core import (
    BIT_CHOP_FILTER,
    BIT_1R_C2C_LOCK,
    BIT_WAVE2_TURBO,
    BIT_GR4_TIGHT_SL,
    BIT_OPP_ARM_EXIT,
    BIT_KALMAN_SMOOTH,
    BIT_UNCAPPED_RALLY,
    BIT_REGIME_GUARD,
    DEFAULT_INDEX_MASK,
    DEFAULT_MCX_MASK,
    PROFILES_FILE,
    has_bit,
    decode_bitmask,
    save_symbol_profiles,
)

IST = timezone(timedelta(hours=5, minutes=30))
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("EOD_SELF_LEARNER")

JOURNAL_FILE = "live_journal/trade_journal.csv"
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
GSHEET_ID = os.getenv("GSHEET_ID", "17NC91VerU4oDJK2b78shPE3KML0P-VVR8sj7v4iu0AU").strip()

ALL_SYMBOLS = {
    "NIFTY": "INDEX_OPT",
    "BANKNIFTY": "INDEX_OPT",
    "FINNIFTY": "INDEX_OPT",
    "MIDCPNIFTY": "INDEX_OPT",
    "SENSEX": "INDEX_OPT",
    "CRUDEOIL": "MCX_FUT",
    "NATURALGAS": "MCX_FUT",
    "GOLD": "MCX_FUT",
    "SILVER": "MCX_FUT",
    "COPPER": "MCX_FUT",
}


def sync_profiles_to_gsheet(profiles: dict):
    if not HAS_GSPREAD or not GSHEET_ID:
        return
    try:
        if GOOGLE_CREDENTIALS_JSON:
            gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
        elif os.path.isfile("service_account.json"):
            gc = gspread.service_account(filename="service_account.json")
        else:
            return
        book = gc.open_by_key(GSHEET_ID)
        try:
            ws = book.worksheet("SymbolProfiles")
        except gspread.WorksheetNotFound:
            ws = book.add_worksheet(title="SymbolProfiles", rows=25, cols=6)

        rows = [["symbol", "mask_int", "mask_bin", "decoded", "reason", "updated_at"]]
        for sym, info in profiles.items():
            m = int(info.get("mask", 0))
            rows.append([
                sym,
                m,
                f"0b{m:08b}",
                decode_bitmask(m),
                str(info.get("reason", "")),
                str(info.get("updated_at", "")),
            ])
        ws.clear()
        ws.update(range_name=f"A1:F{len(rows)}", values=rows)
        log.info("[GSHEET] Synced learned SymbolProfiles to Google Sheets.")
    except Exception as e:
        log.warning(f"[GSHEET] Profile sync warning: {e}")


def run_eod_self_learning():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")

    profiles = {}
    if os.path.isfile(PROFILES_FILE):
        try:
            with open(PROFILES_FILE, "r", encoding="utf-8") as f:
                profiles = json.load(f) or {}
        except Exception:
            profiles = {}

    for sym, seg in ALL_SYMBOLS.items():
        if sym not in profiles:
            profiles[sym] = {
                "mask": DEFAULT_MCX_MASK if seg == "MCX_FUT" else DEFAULT_INDEX_MASK,
                "reason": "DEFAULT_V4_BASELINE",
                "updated_at": now_ist.strftime("%Y-%m-%d %H:%M"),
                "confidence_trades": 0,
            }

    if not os.path.isfile(JOURNAL_FILE):
        log.info("No trade_journal.csv found yet. Saving baseline profiles.")
        save_symbol_profiles(profiles)
        sync_profiles_to_gsheet(profiles)
        return

    df = pd.read_csv(JOURNAL_FILE)
    if df.empty:
        save_symbol_profiles(profiles)
        sync_profiles_to_gsheet(profiles)
        return

    for col in ("pnl", "points", "entry_price", "exit_price", "peak_price", "max_r", "sl"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    # Analyze recent rolling window (last 15 trades per symbol) to prevent single-day overfitting
    changes_made = []
    for sym, seg in ALL_SYMBOLS.items():
        sub = df[df["symbol"].astype(str).str.upper() == sym].tail(15)
        if sub.empty:
            continue

        curr_mask = int(profiles[sym]["mask"])
        new_mask = curr_mask
        reasons = []

        # 1. Check Missed Big Rallies (Target Hit exits where Post-Exit Peak ran far beyond 1:3.5R)
        tgt_exits = sub[sub["exit_reason"].astype(str).str.contains("TARGET", na=False)]
        if len(tgt_exits) >= 1:
            big_leaks = 0
            max_leak_r = 0.0
            for _, r in tgt_exits.iterrows():
                ep = float(r["entry_price"])
                xp = float(r["exit_price"])
                pk = float(r["peak_price"])
                sl = float(r["sl"])
                risk = abs(ep - sl) if abs(ep - sl) > 0 else max(abs(xp - ep) / 2.0, 1.0)
                captured_r = abs(xp - ep) / risk
                peak_r = max(float(r.get("max_r", 0.0)), abs(pk - ep) / risk)
                if (peak_r - captured_r) >= 0.80 or peak_r >= 4.2:
                    big_leaks += 1
                    max_leak_r = max(max_leak_r, peak_r)

            if big_leaks >= 1 and not has_bit(new_mask, BIT_UNCAPPED_RALLY):
                new_mask |= BIT_UNCAPPED_RALLY
                reasons.append(f"UNLOCK_UNCAPPED_RALLY(PostExitPeak=1:{max_leak_r:.1f}R)")

        # 2. Check if Chop / Early SL rate is high (> 55% losses on SL_HIT) -> ensure Regime Guard & Kalman are ON
        if len(sub) >= 4:
            sl_losses = sub[(sub["pnl"] < 0) & (sub["exit_reason"].astype(str).str.contains("SL_HIT", na=False))]
            if (len(sl_losses) / len(sub)) > 0.55:
                if not has_bit(new_mask, BIT_REGIME_GUARD):
                    new_mask |= BIT_REGIME_GUARD
                    reasons.append("ENABLE_REGIME_GUARD")
                if not has_bit(new_mask, BIT_KALMAN_SMOOTH):
                    new_mask |= BIT_KALMAN_SMOOTH
                    reasons.append("ENABLE_KALMAN_SMOOTH")

        if new_mask != curr_mask:
            profiles[sym]["mask"] = int(new_mask)
            profiles[sym]["reason"] = " + ".join(reasons)
            profiles[sym]["updated_at"] = now_ist.strftime("%Y-%m-%d %H:%M")
            profiles[sym]["confidence_trades"] = int(len(sub))
            changes_made.append(f"{sym}: {decode_bitmask(new_mask)} ({profiles[sym]['reason']})")

    save_symbol_profiles(profiles)
    sync_profiles_to_gsheet(profiles)

    if changes_made:
        for ch in changes_made:
            log.info(f"[SELF-LEARNED UPDATE] {ch}")
    else:
        log.info("[EOD LEARNER] All symbol Bitmasks optimal. No switch changes needed today.")


if __name__ == "__main__":
    run_eod_self_learning()
