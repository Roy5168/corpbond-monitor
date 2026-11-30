#!/usr/bin/env python3
"""產生公司債週報 PDF（A4 直式，最多 2 頁），不受瀏覽器字級、文字縮放等個人設定影響。

用法：
    python3 weekly_pdf.py               # 最近一個完整週
    python3 weekly_pdf.py 2026-09-07    # 指定週（該週任一天皆可）

原理：用 Chrome 無介面模式（全新暫存設定檔）開啟 公司債市場觀測.html#print-week:週一，
直接列印成 PDF，版面與網頁「列印／存成 PDF」相同（範圍：新台幣公司債＋金融債、市場別合併）。
輸出到 out/。
"""
from __future__ import annotations

import csv
import shutil
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

import corpdata as cd

HERE = Path(__file__).resolve().parent
HTML = HERE / "公司債市場觀測.html"
RECORDS = HERE / "data" / "records.csv"
OUT = HERE / "out"
CHROMES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]


def find_chrome() -> str:
    for c in CHROMES:
        if Path(c).exists():
            return c
    for name in ("google-chrome", "chromium", "chrome"):
        if shutil.which(name):
            return shutil.which(name)
    sys.exit("找不到 Google Chrome（或 Edge／Chromium），無法產生 PDF。")


def trade_days() -> list[date]:
    """新台幣公司債（B）與金融債（G）有成交的日子，與網頁週報範圍相同。"""
    if not RECORDS.exists():
        sys.exit("本機還沒有資料檔，請先執行 update.py。")
    days = set()
    with RECORDS.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if r["cur"] == "TWD" and r["code"][:1] in ("B", "G"):
                days.add(date.fromisoformat(r["d"]))
    if not days:
        sys.exit("資料檔沒有新台幣公司債／金融債成交。")
    return sorted(days)


def all_dates() -> list[date]:
    with RECORDS.open(encoding="utf-8-sig", newline="") as f:
        return sorted({date.fromisoformat(r["d"]) for r in csv.DictReader(f)})


def pick_week(arg: str | None) -> tuple[date, date]:
    """與網頁相同的規則：沒指定就取資料中最近一個「週五已在資料最後一日之前或當天」的週。"""
    days = trade_days()
    mondays = sorted({d - timedelta(days=d.weekday()) for d in days})
    if arg:
        d = date.fromisoformat(arg)
        mon = d - timedelta(days=d.weekday())
        if mon not in mondays:
            sys.exit(f"{mon} 那一週沒有新台幣公司債／金融債成交資料。")
    else:
        end = all_dates()[-1]
        done = [m for m in mondays if m + timedelta(days=4) <= end]
        mon = done[-1] if done else mondays[-1]
    return mon, mon + timedelta(days=4)


def pdf_complete(path: Path) -> bool:
    """PDF 是否完整：有檔頭、結尾有 %%EOF（Chrome 寫到一半崩潰或被終止的檔沒有）。"""
    try:
        blob = path.read_bytes()
    except OSError:
        return False
    return blob[:5] == b"%PDF-" and blob[-1024:].rstrip().endswith(b"%%EOF")


def print_pdf(mon: date, final: Path) -> None:
    # 先印到暫存檔，確認完整才取代原檔；失敗時保留原有同名週報
    out = final.with_name(final.stem + ".tmp.pdf")
    if out.exists():
        out.unlink()
    with tempfile.TemporaryDirectory() as prof:            # 全新設定檔：不帶入個人字級設定
        cmd = [find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run",
               "--no-default-browser-check", f"--user-data-dir={prof}", "--no-pdf-header-footer",
               "--virtual-time-budget=8000", f"--print-to-pdf={out}",
               f"{HTML.as_uri()}#print-week:{mon.isoformat()}"]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 有些環境 Chrome 印完不會自己結束：等 PDF 寫完（大小不再變動）就收掉
        last, stable, t0 = -1, 0, time.time()
        while time.time() - t0 < 90:
            if proc.poll() is not None:              # Chrome 已結束（成功或失敗）就不再等
                break
            size = out.stat().st_size if out.exists() else -1
            done = size > 0 and out.read_bytes()[-1024:].rstrip().endswith(b"%%EOF")   # PDF 寫完才有結尾標記
            stable = stable + 1 if done and size == last else 0
            if stable >= 3:
                break
            last = size
            time.sleep(0.5)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    if not pdf_complete(out):
        out.unlink(missing_ok=True)
        sys.exit("PDF 產生失敗（檔案不完整），原有週報未變動。")
    os.replace(out, final)


def main(argv):
    if not HTML.exists():
        sys.exit("找不到 公司債市場觀測.html，請先執行 update.py。")
    # 週次依 data/records.csv 決定，但列印的是 HTML 內嵌資料：資料檔較新時先重產 HTML，避免檔名與內容週次不符
    srcs = [RECORDS] + cd.quote_files() + [HERE / "data" / "bonds.json", HERE / "data" / "issues.json",
            HERE / "data" / "esg_bonds.json"] + sorted((HERE / "data" / "mops_ratings").glob("*.json"))
    if any(p.exists() and p.stat().st_mtime > HTML.stat().st_mtime for p in srcs):
        print("資料檔比 HTML 新，先重新產生 HTML…")
        subprocess.run([sys.executable, str(HERE / "update.py"), "--rebuild"], check=True)
    mon, fri = pick_week(argv[0] if argv else None)
    OUT.mkdir(exist_ok=True)
    out = OUT / f"公司債週報_{mon:%Y%m%d}-{fri:%Y%m%d}.pdf"
    print_pdf(mon, out)
    print(f"已產生：{out}")


if __name__ == "__main__":
    main(sys.argv[1:])
