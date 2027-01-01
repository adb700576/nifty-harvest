import os
import time
import json
import requests
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()
GH_TOKEN = os.getenv("GH_DISPATCH_TOKEN", "").strip()
GH_REPO = os.getenv("GH_REPO", "adb700576/nifty-harvest").strip()
GH_WORKFLOW = os.getenv("GH_WORKFLOW", "daily_harvest.yml").strip()
GH_BRANCH = os.getenv("GH_BRANCH", "main").strip()

MENU_MSG = (
    "🤖 <b>NIFTY VWAP REMOTE MENU</b>\n"
    "<code>0</code> — Stop &amp; cancel active GH run\n"
    "<code>1</code> — Start bot (GitHub workflow_dispatch)\n"
    "<code>4</code> — Kill / Cancel active GH runs\n"
    "<code>5</code> — Remote status"
)


def send_tg(text: str):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=10,
    )


def gh_headers() -> dict:
    return {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def dispatch_start() -> bool:
    if not GH_TOKEN:
        return False
    r = requests.post(
        f"https://api.github.com/repos/{GH_REPO}/actions/workflows/{GH_WORKFLOW}/dispatches",
        headers=gh_headers(),
        json={"ref": GH_BRANCH, "inputs": {"mode": "start"}},
        timeout=10,
    )
    return r.status_code in (201, 204)


def cancel_runs() -> int:
    if not GH_TOKEN:
        return 0
    cancelled = 0
    base = f"https://api.github.com/repos/{GH_REPO}/actions/runs"
    for st in ("in_progress", "queued"):
        runs = requests.get(base, headers=gh_headers(), params={"status": st, "per_page": 10}, timeout=10).json().get("workflow_runs") or []
        for run in runs:
            if run.get("path", "").endswith(GH_WORKFLOW) and run.get("id"):
                cr = requests.post(f"{base}/{run['id']}/cancel", headers=gh_headers(), timeout=10)
                if cr.status_code in (202, 204):
                    cancelled += 1
    return cancelled


def main():
    if not TG_TOKEN or not TG_CHAT_ID:
        raise SystemExit("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID required.")
    offset = 0
    while True:
        try:
            resp = requests.get(
                f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                params={"timeout": 25, "offset": offset + 1},
                timeout=35,
            ).json()
            for upd in resp.get("result") or []:
                offset = max(offset, int(upd["update_id"]))
                msg = upd.get("message") or {}
                if str((msg.get("chat") or {}).get("id", "")) != TG_CHAT_ID:
                    continue
                cmd = (msg.get("text") or "").strip().lower()
                if cmd in ("menu", "/menu", "help", "/help", "/start", "start"):
                    send_tg(MENU_MSG)
                elif cmd in ("1", "/1"):
                    ok = dispatch_start()
                    send_tg("▶️ <b>[1] START</b> — GitHub workflow queued." if ok else "❌ <b>[1]</b> failed (check GH_DISPATCH_TOKEN).")
                elif cmd in ("0", "/0"):
                    c = cancel_runs()
                    send_tg(f"🛑 <b>[0] STOP</b> — Cancelled <code>{c}</code> GH run(s).")
                elif cmd in ("4", "/4"):
                    c = cancel_runs()
                    send_tg(f"🚨 <b>[4] KILL</b> — Cancelled <code>{c}</code> GH run(s).")
                elif cmd in ("5", "/5"):
                    now = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
                    send_tg(f"📊 <b>[5] REMOTE</b> | <code>{now}</code> | Repo: <code>{GH_REPO}</code>")
        except Exception:
            time.sleep(5)


if __name__ == "__main__":
    main()
