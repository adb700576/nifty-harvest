import os
import json
import gspread
from datetime import datetime
import pytz

IST = pytz.timezone("Asia/Kolkata")
SHEET_ID = "17NC91VerU4oDJK2b78shPE3KML0P-VVR8sj7v4iu0AU"

HEADERS = [
    "date", "time", "trade_id", "symbol", "side",
    "qty", "entry_price", "exit_price", "net_pnl", "status", "reason"
]

def _get_sheet():
    creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON")
    if creds_json:
        creds_dict = json.loads(creds_json)
        gc = gspread.service_account_from_dict(creds_dict)
    else:
        gc = gspread.service_account(filename="service_account.json")

    sh = gc.open_by_key(SHEET_ID).sheet1
    if not sh.row_values(1):
        sh.append_row(HEADERS)
    return sh

def save_trade(trade_id, symbol, side, qty, entry_price, exit_price, net_pnl, status, reason=""):
    sh = _get_sheet()
    now = datetime.now(IST)
    row = [
        now.strftime("%Y-%m-%d"),
        now.strftime("%H:%M:%S"),
        str(trade_id),
        symbol,
        side,
        qty,
        round(float(entry_price), 2),
        round(float(exit_price), 2),
        round(float(net_pnl), 2),
        status,
        reason
    ]
    sh.append_row(row)

def get_today_trades():
    sh = _get_sheet()
    today = datetime.now(IST).strftime("%Y-%m-%d")
    records = sh.get_all_records()
    return [r for r in records if str(r.get("date")) == today]

def get_today_pnl():
    trades = get_today_trades()
    return round(sum(float(t["net_pnl"]) for t in trades if t.get("status") == "CLOSED"), 2)
