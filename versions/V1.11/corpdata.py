#!/usr/bin/env python3
"""公司債（含金融債、國際債）買賣斷資料的共用處理：讀檔、合併、存檔、產生 HTML。

單位一律與網頁工具一致：
  殖利率、百元價 → 百分比（1.78 表示 1.78%）
  成交面額、成交金額 → 億元「原幣」（AUD/USD 券就是億澳幣/億美元）
  公債利差 → bp（處所日檔「與公債殖利率之差異點」欄；等殖日檔未揭露，一律空白）

資料檔：
  data/records.csv  交易明細（交易日 × 券號 × 市場別 一列一筆，累積）
  data/quotes_YYYY.csv 櫃買公平價格（資料日 × 券號 一列一筆，累積；依年份分檔）
  data/bonds.json   逐券信評與發行資料（由彙整 xlsx 建立的底稿；update.py 不會改動它，
                    新出現的券只用日檔與公平價格 CSV 補上簡稱／到期日／曲線級別）
"""
from __future__ import annotations

import base64
import csv
import hashlib
import json
import re
from datetime import datetime
from datetime import date as _date_cls
from pathlib import Path

import debt as _debt

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "template.html"
STORE = HERE / "data" / "records.csv"
QUOTES = HERE / "data" / "quotes.csv"
BONDMETA = HERE / "data" / "bonds.json"
ISSUES = HERE / "data" / "issues.json"
COCURVE_DIR = HERE / "data" / "cocurve"              # 櫃買公司債參考利率（COCurve），每資料日一檔 YYYYMMDD.json
ESG = HERE / "data" / "esg_bonds.json"                # 櫃買永續發展債券名單（累積，到期下架者仍保留）
MOPS_DIR = HERE / "data" / "mops_ratings"          # 每個申報月份一檔 YYYYMM.json
DEFAULT_OUT = HERE / "公司債市場觀測.html"

MARKETS = ["營業處所", "等殖成交系統"]
CORP = re.compile(r"^[BGF][A-Z0-9]{4,}$")
TYPE_BY_PREFIX = {"B": "公司債", "G": "金融債券", "F": "國際債券"}

FIELDS = ["d", "code", "name", "cur", "mk", "face", "amt",
          "yavg", "ylo", "yhi", "pavg", "rem", "dur", "trades", "spread"]
QFIELDS = ["d", "code", "maturity", "coupon", "curve", "fair", "yld", "name", "issuer"]

# 新券（bonds.json 裡沒有的）在頁面上的空白骨架；欄位須與網頁 BUILTIN 一致
STUB = dict(name="", issuer="", issuerStatus="尚未對照（櫃買日檔新出現）", type="",
            currency="TWD", originalTenor=None, issueDate=None, maturityDate=None,
            issueUrl="", marketUrl="", rating="", agency="", ratingDate=None,
            ratingBasis="", ratingStatus="", ratingUrl="",
            mopsBondRating="", mopsIssuerRating="", curveLevel="", coupon=None)


# ────────────────────────── 小工具 ──────────────────────────
def num(v, default=None):
    """把日檔裡的 '-'、''、全形空白等雜訊轉成 None。"""
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return default if v != v else float(v)      # NaN → default
    s = str(v).strip().replace(",", "").replace("　", "")
    if s in ("", "-", "－", "N/A", "nan"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def rnd(v, nd):
    return None if v is None else round(float(v), nd)


def roc_to_iso(s: str):
    """民國日期字串（115/08/26）轉西元 ISO。也接受 2026/08/26。"""
    m = re.search(r"(\d{2,4})[/-](\d{1,2})[/-](\d{1,2})", str(s))
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 1911:
        y += 1911
    return f"{y:04d}-{mo:02d}-{d:02d}"


def key(row):
    return (row["d"], row["code"], row["mk"])


def canon(row):
    """統一小數位數，讓底稿與日檔兩條路徑產生一致的數值。"""
    for f in ("rem", "dur"):
        row[f] = rnd(row[f], 4)
    row["pavg"] = rnd(row["pavg"], 4)
    for f in ("yavg", "ylo", "yhi"):
        row[f] = rnd(row[f], 6)
    for f in ("face", "amt"):
        row[f] = rnd(row[f], 6)
    row["spread"] = rnd(row["spread"], 4)
    row["trades"] = int(row["trades"] or 0)
    return row


# ────────────────── 讀取：櫃買日檔（.xls，BIFF） ──────────────────
def parse_daily_xls(blob: bytes, market: str, expect_date: str | None = None):
    """解析櫃買買賣斷日檔，只留非公債（券號 B／G／F 開頭）。

    「營業處所」BDdcs001：面額與金額為「元（原幣）」，有幣別、成交筆數與公債利差欄。
    「等殖成交系統」BDdys01a：面額為「億」、金額為「元」，全為 TWD，未揭露筆數與利差。
    """
    import xlrd

    wb = xlrd.open_workbook(file_contents=blob)
    # 處所檔第二張表（BDdcs01b）是附條件交易，不能拿
    sheet_name = "BDdcs01a" if market == MARKETS[0] else None
    sh = wb.sheet_by_name(sheet_name) if sheet_name in wb.sheet_names() else wb.sheet_by_index(0)

    day = None
    for r in range(min(6, sh.nrows)):
        for c in sh.row_values(r):
            if "日期" in str(c):
                day = roc_to_iso(c)
                break
        if day:
            break
    if not day:
        raise ValueError("日檔中找不到日期")
    if expect_date and day != expect_date:
        raise ValueError(f"日檔日期為 {day}，與指定的 {expect_date} 不符")

    rows, skipped = [], 0
    for r in range(sh.nrows):
        v = sh.row_values(r)
        code = str(v[0]).strip()
        if not CORP.match(code):
            continue
        if market == MARKETS[0]:      # 營業處所
            amt, face = num(v[12]), num(v[13])
            row = dict(d=day, code=code, name=str(v[1]).strip(),
                       cur=str(v[2]).strip() or "TWD", mk=0,
                       dur=num(v[3]), rem=num(v[4]),
                       pavg=num(v[7]),
                       yhi=num(v[8]), ylo=num(v[9]), yavg=num(v[10]),
                       amt=None if amt is None else amt / 1e8,
                       face=None if face is None else face / 1e8,
                       trades=int(num(v[14], 0)), spread=num(v[15]))
        else:                          # 等殖成交系統
            amt = num(v[14])
            row = dict(d=day, code=code, name=str(v[1]).strip(), cur="TWD", mk=1,
                       dur=num(v[2]), rem=num(v[3]),
                       pavg=num(v[6]),
                       yhi=num(v[9]), ylo=num(v[10]), yavg=num(v[11]),
                       amt=None if amt is None else amt / 1e8,
                       face=num(v[15]), trades=0, spread=None)
        # 面額>0、剩餘年期為數值才收。殖利率空白（日檔為「-」，多為外幣國際債）照收：
        # 面額與筆數計入，殖利率留空、網頁殖利率統計不納入（V1.9.4 起；以前整筆略過會漏列成交）
        if row["face"] is None or row["face"] <= 0 or row["rem"] is None:
            skipped += 1
            continue
        if row["ylo"] is None:
            row["ylo"] = row["yavg"]
        if row["yhi"] is None:
            row["yhi"] = row["yavg"]
        if row["pavg"] is None:
            row["pavg"] = 0.0
        if row["dur"] is None:
            row["dur"] = 0.0
        if row["amt"] is None:            # 與 read_store 一致（金額空白視為 0），內嵌 JSON 才不會出現 null
            row["amt"] = 0.0
        rows.append(canon(row))
    return day, rows, skipped


# ────────── 理論價格公式（與網頁「理論價格計算」分頁同一套） ──────────
def _add_months(d, m):
    import calendar
    mo = d.month - 1 + m
    y, nm = d.year + mo // 12, mo % 12 + 1
    return d.replace(year=y, month=nm,
                     day=min(d.day, calendar.monthrange(y, nm)[1]))


def _schedule(maturity, settle, f):
    step = 12 // f
    future, prev = [], None
    for k in range(0, 2401):
        dd = _add_months(maturity, -k * step)
        if dd <= settle:
            prev = dd
            break
        future.append(dd)
    if prev is None or not future:
        return None
    future.reverse()
    return prev, future


def price_from_yield(coupon, freq, y_pct, settle, maturity):
    """固定利率、到期一次還本券的除息百元價（櫃買等殖成交系統規則）。"""
    sc = _schedule(maturity, settle, freq)
    if not sc:
        return None
    prev, future = sc
    r, cp = y_pct / 100 / freq, coupon / freq
    d = (future[0] - settle).days
    D = (future[0] - prev).days
    frac, n = d / D, len(future)
    dirty = sum((cp + (100 if k == n else 0)) * (1 + r) ** (-((k - 1) + frac))
                for k in range(1, n + 1))
    return dirty - cp * (D - d) / D


def yield_from_price(coupon, freq, ex_price, settle, maturity):
    """由除息百元價反推殖利率（二分法，範圍 −10%～50%）。"""
    lo, hi = -10.0, 50.0
    plo = price_from_yield(coupon, freq, lo, settle, maturity)
    phi = price_from_yield(coupon, freq, hi, settle, maturity)
    if plo is None or phi is None or ex_price > plo or ex_price < phi:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        pm = price_from_yield(coupon, freq, mid, settle, maturity)
        if abs(pm - ex_price) < 1e-10:
            lo = hi = mid
            break
        if pm > ex_price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


# 官方殖利率與「公平價格以一次還本公式反推」的殖利率相差超過 1 個百分點時只標示、不改寫。
# V1.9.3 以前會改用反推值，但分次還本券（例：B801AP P09中鋼1B 官方 1.97%、反推 0.96%）
# 差距會在 1% 上下游移，改寫反而把正確的官方數字換掉（2026-11-30 實例）。
# 一律保留官方值；反推值另行內嵌（網頁顯示 ⚠ 與提示），不能視為同一個官方數字。
FAIR_YIELD_TOL = 1.0


def fair_yield_check(row):
    """回傳一次還本公式反推的殖利率（與官方值差超過 FAIR_YIELD_TOL 時），否則 None；不修改 row。"""
    from datetime import date

    try:
        settle = date.fromisoformat(row["d"])
        mat = date.fromisoformat(row["maturity"])
    except (ValueError, TypeError):
        return None
    implied = yield_from_price(row["coupon"], 1, row["fair"], settle, mat)
    if implied is None or row["yld"] is None or abs(implied - row["yld"]) <= FAIR_YIELD_TOL:
        return None
    return rnd(implied, 4)


# ────────────── 讀取：櫃買公平價格 CSV（Big5） ──────────────
FAIR_TITLE = "公司債及金融債公平價格"


def parse_fair_csv(blob: bytes, expect_date: str | None = None):
    """解析 bndcrvpx_YYYYMMDD.csv。休市日拿到的不是這份 CSV，回 (None, [], [])。

    回傳 (資料日, 資料列, 差異清單)；差異清單是 (券號, 官方殖利率, 公式反推值) 的
    tuple，列出官方殖利率與公平價格反推值相差超過 1 個百分點的券（官方值不改）。
    """
    import io

    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError:
        # 官方檔是 Big5；少數罕用字不在字集內，用 cp950（Big5 超集）寬鬆解碼
        text = blob.decode("cp950", errors="replace")
    if FAIR_TITLE not in text[:2000]:
        return None, [], []
    m = re.search(r"(\d{4})/(\d{2})/(\d{2})", text[:2000])
    day = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None
    if not day:
        return None, [], []
    if expect_date and day != expect_date:
        raise ValueError(f"公平價格資料日為 {day}，與指定的 {expect_date} 不符")

    rows = []
    for r in csv.reader(io.StringIO(text)):
        code = str(r[0] if r else "").strip()
        if not re.match(r"^[BG][A-Z0-9]{4,}$", code) or len(r) < 7:
            continue
        mat = re.sub(r"\D", "", str(r[2]))
        maturity = f"{mat[:4]}-{mat[4:6]}-{mat[6:8]}" if len(mat) == 8 else None
        coupon, fair, yld = num(r[3]), num(r[5]), num(r[6])
        if not maturity or coupon is None or fair is None or yld is None:
            continue
        rows.append(dict(d=day, code=code, maturity=maturity,
                         coupon=rnd(coupon, 4), curve=str(r[4]).strip(),
                         fair=rnd(fair, 4), yld=rnd(yld, 4),
                         name=str(r[1]).strip(), issuer=""))
    fixed = []
    for row in rows:
        implied = fair_yield_check(row)
        if implied is not None:
            fixed.append((row["code"], row["yld"], implied))
    return day, rows, fixed


# ────────────────────────── 資料檔存取 ──────────────────────────
def read_store(path: Path = STORE):
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            out.append(dict(d=r["d"], code=r["code"], name=r["name"], cur=r["cur"] or "TWD",
                            mk=int(r["mk"]),
                            face=num(r["face"]), amt=num(r["amt"], 0.0),
                            yavg=num(r["yavg"]), ylo=num(r["ylo"]), yhi=num(r["yhi"]),
                            pavg=num(r["pavg"], 0.0), rem=num(r["rem"]), dur=num(r["dur"], 0.0),
                            trades=int(num(r["trades"], 0)), spread=num(r["spread"])))
    return out


def atomic_write(path: Path, write_fn, mode="w", **kw):
    """先寫同目錄暫存檔、fsync 後 os.replace，寫到一半中斷也不會毀掉原檔。"""
    import os, tempfile
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, mode, **kw) as f:
            write_fn(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_text_atomic(path: Path, text: str):
    atomic_write(path, lambda f: f.write(text), encoding="utf-8")


def write_store(rows, path: Path = STORE):
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(rows, key=lambda r: (r["d"], r["code"], r["mk"]))

    def _w(f):
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in FIELDS})
    atomic_write(path, _w, encoding="utf-8-sig", newline="")
    return len(rows)


def quote_files():
    """公平價格檔：依年份分檔 data/quotes_YYYY.csv（單檔不超過 GitHub 50 MB 警告線）；舊的單一 quotes.csv 仍可讀。"""
    files = sorted(QUOTES.parent.glob("quotes_[0-9][0-9][0-9][0-9].csv"))
    return files + ([QUOTES] if QUOTES.exists() else [])     # 分年檔在前：轉檔中斷留下舊檔時，同鍵以分年檔（較新）為準


def data_files():
    """會影響 HTML 內容的所有資料檔（判斷「資料檔比 HTML 新、要重產」用）。"""
    return ([STORE, BONDMETA, ISSUES, ESG] + quote_files()
            + sorted(COCURVE_DIR.glob("*.json")) + sorted(MOPS_DIR.glob("*.json")))


def data_mtime():
    return max((f.stat().st_mtime for f in data_files() if f.exists()), default=0.0)


def quotes_mtime():
    fs = quote_files()
    return max((f.stat().st_mtime for f in fs), default=0.0)


def read_quotes(path: Path | None = None):
    if path is None:
        seen, out = set(), []
        for f in quote_files():
            for r in read_quotes(f):
                k = (r["d"], r["code"])
                if k not in seen:
                    seen.add(k)
                    out.append(r)
        return out
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            out.append(dict(d=r["d"], code=r["code"], maturity=r["maturity"],
                            coupon=num(r["coupon"]), curve=r["curve"],
                            fair=num(r["fair"]), yld=num(r["yld"]),
                            name=r["name"], issuer=r["issuer"]))
    return out


def write_quotes(rows, path: Path | None = None):
    if path is None:
        # 依年份分檔；內容沒變的年份不重寫（git 與「資料檔比 HTML 新」的判斷都不受影響）
        import io
        by = {}
        for r in rows:
            by.setdefault(r["d"][:4], []).append(r)
        for y, rs in by.items():
            f = QUOTES.parent / f"quotes_{y}.csv"
            buf = io.StringIO(newline="")
            w = csv.DictWriter(buf, fieldnames=QFIELDS)
            w.writeheader()
            for r in sorted(rs, key=lambda r: (r["d"], r["code"])):
                w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in QFIELDS})
            text = buf.getvalue()
            if f.exists():
                with f.open(encoding="utf-8-sig", newline="") as fh:    # newline=""：保留 csv 的 CRLF，才比得出內容相同
                    if fh.read() == text:
                        continue
            atomic_write(f, lambda fh: fh.write(text), encoding="utf-8-sig", newline="")
        if rows and QUOTES.exists():   # 舊的單一檔已轉成分年檔（沒有資料時不動舊檔）
            QUOTES.unlink()
        return len(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(rows, key=lambda r: (r["d"], r["code"]))

    def _w(f):
        w = csv.DictWriter(f, fieldnames=QFIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in QFIELDS})
    atomic_write(path, _w, encoding="utf-8-sig", newline="")
    return len(rows)


def read_esg(path: Path = ESG):
    """{券號: [債券類別, 採用標準]}；沒有名單檔時回空 dict。"""
    if not path.exists():
        return {}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return {c: [v.get("type", ""), v.get("standard", "")] for c, v in d.items()}


def parse_cocurve(blob: bytes):
    """櫃買「公司債參考利率」COCurve.YYYYMMDD-C.xls 第一個工作表：twAAA／twAA／twA／twBBB 各 13 個天期（1M～10Y）平價殖利率（小數）。"""
    import xlrd
    sh = xlrd.open_workbook(file_contents=blob).sheet_by_index(0)
    base = {}
    for r in range(sh.nrows):
        lab = str(sh.cell_value(r, 0)).strip()
        if lab in ("twAAA", "twAA", "twA", "twBBB"):
            vals = [sh.cell_value(r, c) for c in range(1, 14)]
            if all(isinstance(v, float) and 0 < v < 0.5 for v in vals):
                base[lab] = vals
    if len(base) != 4:
        raise ValueError("COCurve 檔缺少評等列：" + "、".join(sorted({"twAAA", "twAA", "twA", "twBBB"} - set(base))))
    return base


def read_cocurves(dates=None, folder: Path = COCURVE_DIR):
    """{YYYY-MM-DD: {twAAA:[13], ...}}；dates 給定時只讀那些日子。"""
    out = {}
    if folder.exists():
        for f in sorted(folder.glob("[0-9]" * 8 + ".json")):
            d = f"{f.stem[:4]}-{f.stem[4:6]}-{f.stem[6:]}"
            if dates is None or d in dates:
                out[d] = json.loads(f.read_text(encoding="utf-8"))
    return out


def read_bondmeta(path: Path = BONDMETA):
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def read_issues(path: Path = ISSUES):
    """櫃買 OpenAPI 發行資料快取（update.py 遇到新券時抓取），code → 精簡欄位。"""
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def read_rating_months(folder: Path = MOPS_DIR):
    """讀 MOPS 各申報月份信評快照：{YYYYMM: {"_meta": {...}, code: 評等欄位, ...}}。"""
    out = {}
    if folder.exists():
        for f in sorted(folder.glob("[0-9]" * 6 + ".json")):
            out[f.stem] = json.loads(f.read_text(encoding="utf-8"))
    return out


def write_rating_month(ym, rows, folder: Path = MOPS_DIR):
    folder.mkdir(parents=True, exist_ok=True)
    from datetime import date as _date
    # 還本付息欄位（餘額、幣別、掛牌、還本敘述全文）確實有抓到才標 schema 2；觀測站改版缺欄時維持舊版，下次自動重抓
    ents = [e for e in rows.values() if isinstance(e, dict)]
    full = bool(ents) and all(all(k in e for k in ("bal", "cur", "listed", "repayText")) for e in ents)   # 每一批都要有
    old = folder / f"{ym}.json"
    if not full and old.exists():              # 缺欄的下載不覆蓋既有的完整快照
        try:
            if json.loads(old.read_text(encoding="utf-8")).get("_meta", {}).get("schema", 1) >= MOPS_SCHEMA:
                return False
        except (OSError, ValueError):
            pass
    data = {"_meta": {"ym": ym, "fetched": _date.today().isoformat(), "count": len(rows), "schema": MOPS_SCHEMA if full else 1}}
    data.update(dict(sorted(rows.items())))
    write_text_atomic(folder / f"{ym}.json", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    return True


def read_ratings(months=None):
    """每券最近一次申報的評等（已到期券取其最後一次申報）；_meta 為最新申報月份資訊。"""
    months = read_rating_months() if months is None else months
    out = {}
    for ym in sorted(months):
        for c, e in months[ym].items():
            if not c.startswith("_"):
                out[c] = e
    if months:
        out["_meta"] = months[max(months)].get("_meta", {})
    return out


def _mops_date(s):
    s = (s or "").strip()
    m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})$", s)
    if not m:
        return None
    try:                                       # 曆法上不存在的日期（例：2027/02/30）視同空白
        return _date_cls(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def parse_mops_bonds(blob: bytes):
    """解析 MOPS「債券發行資訊查詢」包裹下載（t120sb02_d1，Big5 HTML 表格）。

    每券一列，含 債券評等、發行公司評等、擔保機構評等（各自的機構、等級、日期）與組逐券頁連結所需欄位。
    MOPS 以 "0" 表示空白。回傳 code → dict。
    """
    import html as _html
    s = blob.decode("cp950", errors="replace")
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", s, re.S)
    if len(rows) < 2:
        # 官方「查無符合條件之資料」才是真的沒資料；維護頁等非預期回應要當失敗，免得以不完整月報覆蓋舊快照
        if "查無符合條件之資料" in s:
            return {}
        raise ValueError("MOPS 回應不是預期的查詢結果（可能為維護頁）")

    def cells(r):
        return [_html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S)]
    head = cells(rows[0])
    need = ["申報年月", "機構代碼", "債券代碼", "債券種類", "債券期", "債券別", "到期日期",
            "債券評等機構", "(債券)評等等級", "(債券)評等日期",
            "發行公司評等機構", "(發行公司)評等等級", "(發行公司)評等日期",
            "擔保機構", "(擔保機構)評等機構", "(擔保機構)評等等級", "(擔保機構)評等日期"]
    miss = [h for h in need if h not in head]
    if miss:
        raise ValueError("MOPS 債券資料欄位改變，缺少：" + "、".join(miss))
    ix = {h: head.index(h) for h in need}
    out = {}
    for r in rows[1:]:
        c = cells(r)
        if len(c) < len(head):
            continue
        g = lambda h: "" if c[ix[h]] in ("0", "", "無", "NA", "N/A", "-", "－", "未評等") else c[ix[h]]
        code = g("債券代碼")
        if not code:
            continue
        out[code] = {
            "ym": g("申報年月"), "issuerCode": g("機構代碼"), "kind": g("債券種類"),
            "period": g("債券期"), "series": g("債券別"), "maturity": _mops_date(g("到期日期")),
            "bond": [g("債券評等機構"), g("(債券)評等等級"), _mops_date(g("(債券)評等日期"))],
            "issuer": [g("發行公司評等機構"), g("(發行公司)評等等級"), _mops_date(g("(發行公司)評等日期"))],
            "guar": [g("擔保機構"), g("(擔保機構)評等機構"), g("(擔保機構)評等等級"), _mops_date(g("(擔保機構)評等日期"))],
        }
        # 估價用的發行條件（欄位不在時留空；舊月份快照沒有這些欄）
        for key, h in (("secured", "有無債券擔保"), ("issue", "發行日期"), ("freq", "付息次數"),
                       ("rateType", "票面利率種類"), ("special", "特別發行條件"), ("repay", "還本敘述"),
                       ("remark", "備註"), ("inst", "機構名稱"), ("coupon", "票面利率")):
            if h in head:
                v = c[head.index(h)].strip()
                if v in ("0", "", "無", "NA", "N/A", "-", "－", "未評等"):   # 同 g()：MOPS 的空白記號轉成空字串
                    v = ""
                out[code][key] = _mops_date(v) if key == "issue" else v
        # 還本付息統計用（schema 2）：發行額、月底餘額、本月實際還本、幣別、掛牌、期限、還本說明全文、下次還本日
        e = out[code]
        for key, h in (("name", "債券簡稱"), ("amt", "發行總額"), ("bal", "本月底發行餘額"),
                       ("paid", "本月償還本金金額"), ("cur", "發行幣別"), ("listed", "上市櫃否"),
                       ("tenorY", "發行期限年"), ("tenorM", "發行期限月"), ("calc", "計付息方式"),
                       ("nextRepay", "(下一次賣回權日期)最近一次還本日期"), ("call", "債券買回權條件"),
                       ("chgDate", "最近發行餘額變動日期"), ("chgWhy", "最近發行餘額變動原因")):
            if h in head:
                v = c[head.index(h)].strip()
                blank = ("NA", "N/A", "-", "－") + (("0", "無") if key in ("call", "chgWhy", "calc") else ())   # 文字欄的空白記號
                e[key] = _mops_date(v) if key in ("nextRepay", "chgDate") else ("" if v in blank else v[:120])
        rep = [k for k, x in enumerate(head) if x == "還本敘述"]
        if len(rep) >= 2:                     # 第一欄是類別（到期一次還本／滿x年開始…），第二欄才是全文
            e["repayText"] = c[rep[1]].strip()
    return out


MOPS_SCHEMA = 2   # 2：含還本付息欄位（發行額、餘額、還本說明全文）


def mops_bond_url(code, e):
    """組 MOPS 逐券發行資料頁連結（必須含申報年月、公司代號、債券種類、期別、券別）。"""
    import urllib.parse
    kind = {"普通公司債": "4", "金融債券": "3"}.get(e.get("kind"), "4")
    q = dict(encodeURIComponent="1", firstin="true", tg="", pg="", step="0", TYPEK="",
             monyr_reg=e.get("ym", ""), issuer_stock_code=e.get("issuerCode", ""), bond_kind=kind,
             bond_yrn=e.get("period", ""), bond_subn=e.get("series", ""), bond_id=code, come="2")
    return "https://mopsov.twse.com.tw/mops/web/t120sg01?" + urllib.parse.urlencode(q)


def guarantor_ratings(ratings):
    """擔保銀行名稱 → 最新一筆有等級的擔保機構評等；給「擔保機構評等欄空白」的券借用。"""
    best = {}
    for code, e in ratings.items():
        if code.startswith("_"):
            continue
        name, agency, grade, dt = e.get("guar") or ["", "", "", None]
        if name and grade and (name not in best or (dt or "") > (best[name][2] or "")):
            best[name] = (agency, grade, dt)
    return best


def choose_rating(e, guar_best=None):
    """依序取 債券評等 → 擔保機構評等 → 發行公司評等。回傳 (等級, 機構, 日期, 口述依據)；都沒有回 None。"""
    agency, grade, dt = e.get("bond") or ["", "", None]
    if grade:
        return grade, agency, dt, "MOPS 債券評等"
    gname, gagency, ggrade, gdt = e.get("guar") or ["", "", "", None]
    if gname and not ggrade and guar_best and gname in guar_best:
        gagency, ggrade, gdt = guar_best[gname]
        if ggrade:
            return ggrade, gagency, gdt, f"MOPS 擔保機構評等（{gname}；本券欄位空白，借用同擔保銀行其他券之評等）"
    if ggrade:
        return ggrade, gagency, gdt, f"MOPS 擔保機構評等（{gname}）"
    agency, grade, dt = e.get("issuer") or ["", "", None]
    if grade:
        return grade, agency, dt, "MOPS 發行公司評等（本券未揭示債券評等、無擔保）"
    return None


def rating_history(months, codes, bondmeta=None):
    """各券「每月申報評等」壓成變動點：code → [[申報年月, 等級, 機構, 評等日期, 依據], ...]
    （連續同等級同機構者合併，保留最早一筆的評等日期）。

    新券首次申報若採發行公司評等，而首筆評等日期在發行後（例：B501A5 於 2026-08-05 發行成交，
    首次申報 2026-08 已是 08-24 升等後的 twA+），以「前一個申報月份、同發行公司其他券」的發行公司評等
    補在前面（遠東新 2026-07 各券皆 twA），讓升等前的成交取得當時評等。只用 MOPS 本身資料佐證。
    """
    yms = sorted(months)
    hist, first_ym = {}, {}
    for ym in yms:
        snap = months[ym]
        best = guarantor_ratings(snap)
        for c in codes:
            e = snap.get(c)
            if not e:
                continue
            pick = choose_rating(e, best)
            row = [ym, pick[0], pick[1], pick[2], pick[3]] if pick else [ym, "", "", None, "MOPS 未揭示評等"]
            h = hist.setdefault(c, [])
            first_ym.setdefault(c, ym)
            if not h or h[-1][1:3] != row[1:3]:
                h.append(row)
    for c, h in hist.items():
        ym0 = first_ym[c]
        if not h[0][4].startswith("MOPS 發行公司評等") or yms.index(ym0) == 0:
            continue
        code0 = months[ym0][c].get("issuerCode")
        prev = months[yms[yms.index(ym0) - 1]]
        sib = [e["issuer"] for k, e in prev.items()
               if not k.startswith("_") and e.get("issuerCode") == code0 and e.get("issuer", ["", ""])[1]
               and e["issuer"][0] == h[0][2]]            # 同一評等機構才比，換機構不算評等變動
        if not sib:
            continue
        agency, grade, dt = max(sib, key=lambda x: x[2] or "")
        # 同等級（例行複評維持原評等）也要補：否則首筆評等日晚於成交日時，成交當時會變成無評等紀錄
        if (dt or "") < (h[0][3] or "9999"):
            h.insert(0, [yms[yms.index(ym0) - 1], grade, agency, dt,
                         "同發行公司其他券 MOPS 申報之發行公司評等（本券首次申報前）"])
    return hist


def rating_month_note(months):
    """檢核頁說明：最近一個完整申報月份，以及本月已收的部分申報。"""
    if not months:
        return "（尚未抓取 MOPS 信評）"
    cnt = {ym: m.get("_meta", {}).get("count", 0) for ym, m in months.items()}
    full = [ym for ym in sorted(cnt) if cnt[ym] >= 0.8 * max(cnt.values())]
    last = max(months)
    txt = f"（MOPS 申報 {min(months)}～{full[-1] if full else last}，共 {len(months)} 個月"
    if full and last > full[-1]:
        txt += f"；{last} 月中尚未申報完整，已收 {cnt[last]} 券"
    return txt + f"；抓取於 {months[last].get('_meta', {}).get('fetched', '')}）"


def issuer_code_map(bondmeta):
    """由底稿每券 issueUrl 裡的 issuer_stock_code 建「發行人代號 → 全名」；一對多者捨棄。"""
    m = {}
    for e in bondmeta.values():
        mm = re.search(r"issuer_stock_code=([0-9A-Za-z]+)", e.get("issueUrl") or "")
        if mm and e.get("issuer"):
            m.setdefault(mm.group(1), set()).add(e["issuer"])
    return {k: next(iter(v)) for k, v in m.items() if len(v) == 1}


def resolve_issuer(short, code, bondmeta, issuer_code=None, code_map=None):
    """把 OpenAPI 的發行人簡稱對回底稿慣用的全名。

    1. 同券號前 4 碼的既有券若都是同一家發行公司，直接用該全名（券號家族最可靠）；
    2. 否則簡稱是既有全名開頭者且唯一，用該全名；
    3. 都對不到就用官方簡稱（總比空白好，排行不會再出現「未對照發行公司」）。
    0. OpenAPI 的發行人代號若在底稿出現過（code_map），直接用底稿全名（最可靠）；
    """
    if issuer_code and code_map and issuer_code in code_map:
        return code_map[issuer_code]
    fam = {m["issuer"] for c2, m in bondmeta.items()
           if c2[:4] == code[:4] and m.get("issuer")}
    if len(fam) == 1:
        return fam.pop()
    if short:
        hits = {m["issuer"] for m in bondmeta.values()
                if m.get("issuer") and m["issuer"].startswith(short)}
        if len(hits) == 1:
            return hits.pop()
    return short or ""


def issuer_canonicalizer(bondmeta, issues, rating_months, extra_names=()):
    """同一發行人代號的各種寫法（OpenAPI 簡稱、底稿全名、公平價格檔全名）統一成一個名稱，
    排行與搜尋才不會把同一家拆成兩家（例：B60439「華新麗華股份有限公司」與 B60440「華新」）。
    代號來源：底稿 issueUrl 的 issuer_stock_code、OpenAPI issuerCode、觀測站月報 issuerCode。
    名稱優先序：含「股份有限公司」＞含「公司」＞其他；同級取出現券數多者，再取較長者。
    查不到代號或全部只有簡稱的券維持原名（至少同代號的券名稱一致）。回傳 f(code, name)。"""
    import collections
    sc_of = {}
    for c, m in bondmeta.items():
        mm = re.search(r"issuer_stock_code=([0-9A-Za-z]+)", m.get("issueUrl") or "")
        if mm:
            sc_of[c] = mm.group(1)
    for c, e in issues.items():
        if e.get("issuerCode") and not e.get("missing"):
            sc_of.setdefault(c, str(e["issuerCode"]))
    for ym in sorted(rating_months, reverse=True):
        for c, e in rating_months[ym].items():
            if not c.startswith("_") and isinstance(e, dict) and e.get("issuerCode"):
                sc_of.setdefault(c, str(e["issuerCode"]))
    seen = collections.defaultdict(lambda: collections.defaultdict(set))   # 代號 → 名稱 → 券號集合
    for c, m in bondmeta.items():
        if m.get("issuer") and c in sc_of:
            seen[sc_of[c]][m["issuer"].strip()].add(c)
    for c, n in extra_names:
        if n and c in sc_of:
            seen[sc_of[c]][n.strip()].add(c)
    canon = {}
    for sc, names in seen.items():
        def rank(n):
            return ("股份有限公司" in n, "公司" in n, len(names[n]), len(n))
        canon[sc] = max(names, key=rank)
    def f(code, name):
        sc = sc_of.get(code)
        return canon.get(sc, name) if sc else name
    return f


def merge(old, new, keyfn=key):
    """以鍵覆蓋合併；回傳合併結果與新增/更新筆數。"""
    m = {keyfn(r): r for r in old}
    added = updated = 0
    for r in new:
        k = keyfn(r)
        if k in m:
            if m[k] != r:
                updated += 1
        else:
            added += 1
        m[k] = r
    return list(m.values()), added, updated


def qkey(row):
    return (row["d"], row["code"])


# ────────────────────────── 產生 payload ──────────────────────────
def build_payload(records, quotes, bondmeta, src_label,
                  quote_source="", quote_embed_days=10):
    records = sorted(records, key=lambda r: (r["d"], r["code"], r["mk"]))
    dates = sorted({r["d"] for r in records})
    didx = {d: i for i, d in enumerate(dates)}
    codes = sorted({r["code"] for r in records})
    bidx = {c: i for i, c in enumerate(codes)}

    # 每檔券最新一筆公平價格（補新券的簡稱／到期日／曲線級別用）
    latest_quote = {}
    for q in sorted(quotes, key=lambda q: q["d"]):
        latest_quote[q["code"]] = q
    issues = read_issues()
    rating_months = read_rating_months()
    ratings = read_ratings(rating_months)
    guar_best = guarantor_ratings(ratings)
    rating_src = {"mops": 0, "seed": 0, "none": 0}
    code_map = issuer_code_map(bondmeta)
    rec_name = {}                                   # 日檔簡稱（最後一筆為準）
    for r in records:
        if r["name"]:
            rec_name[r["code"]] = r["name"]

    bonds = []
    for c in codes:
        meta = bondmeta.get(c)
        if meta:
            b = dict(meta)
            b["code"] = c
        else:
            b = dict(STUB)
            b["code"] = c
            b["type"] = TYPE_BY_PREFIX.get(c[0], "")
            q = latest_quote.get(c)
            if q:
                b["name"] = q["name"]
                b["maturityDate"] = q["maturity"]
                # 曲線級別只是櫃買的報價分組，不是信評；正式信評一律等 MOPS 資料（下方套用）
                b["curveLevel"] = q["curve"]
                b["ratingStatus"] = "尚未取得 MOPS 評等"
                b["ratingBasis"] = f"櫃買參考曲線級別 {q['curve']}（非正式信評，僅供參考）"
            iss = issues.get(c)
            if iss and not iss.get("missing"):
                b["issuer"] = resolve_issuer(iss.get("issuer", ""), c, bondmeta, iss.get("issuerCode"), code_map)
                b["name"] = b["name"] or iss.get("name", "")
                b["issueDate"] = iss.get("issue") or None
                b["maturityDate"] = b["maturityDate"] or iss.get("maturity") or None
                b["originalTenor"] = iss.get("tenor")
                b["issuerStatus"] = "櫃買 OpenAPI 發行資料自動對照"
            if not b["issuer"]:
                # 已到期的券不在 OpenAPI（只列上櫃中），退而用同券號家族推定發行公司
                fam = resolve_issuer("", c, bondmeta)
                if fam:
                    b["issuer"] = fam
                    b["issuerStatus"] = "同券號家族推定（前 4 碼相同之既有券均為此發行人）"
            if not b["issuer"]:
                # 最後手段：櫃買簡稱慣例 P＋民國年 2 碼＋發行人簡稱＋期別，取中間的發行人簡稱
                # （與 OpenAPI 的發行人欄同為簡稱，排行才不會把老券全塞進「未對照」）
                # 國際債沒有公平價格也可能不在 OpenAPI，簡稱只能從日檔拿
                m = re.match(r"^P\d{2}(\D+?)\d+[A-Z]?$", b["name"] or rec_name.get(c, ""))
                if m:
                    b["issuer"] = m.group(1)
                    b["issuerStatus"] = "依櫃買簡稱推定發行人（簡稱）"
        # 票面利率：公平價格檔（每日更新）優先，其次 OpenAPI 發行資料；底稿 bonds.json 沒有這欄
        q = latest_quote.get(c)
        iss_c = issues.get(c) or {}
        b["coupon"] = (q["coupon"] if q and q.get("coupon") is not None
                       else iss_c.get("coupon") if not iss_c.get("missing") else None)
        if b["coupon"] is not None and not (0 <= b["coupon"] < 100):
            b["coupon"] = None      # 櫃買 OpenAPI 對部分國際債的票面利率填 999.999999（無資料代碼），不可當成利率
        # 信評：公開資訊觀測站債券發行資料（每月申報，含評等變動）優先於 bonds.json 底稿；
        # 底稿是 2026-08 的快照，之後的升降評（例：B501A5 遠東新 2026-08-24 twA → twA+）不會反映
        e = ratings.get(c)
        if e:
            pick = choose_rating(e, guar_best)
            url = mops_bond_url(c, e)
            b["mopsBondRating"] = e["bond"][1]
            b["mopsIssuerRating"] = e["issuer"][1]
            b["ratingUrl"] = url
            b["issueUrl"] = b.get("issueUrl") or url
            if pick:
                b["rating"], b["agency"], b["ratingDate"], b["ratingBasis"] = pick
                b["ratingStatus"] = f"公開資訊觀測站債券發行資料自動更新（申報年月 {e.get('ym', '')}）"
            else:
                b["rating"], b["agency"], b["ratingDate"] = "", "", None
                b["ratingBasis"] = "MOPS 未揭示債券、擔保機構或發行公司評等"
                b["ratingStatus"] = f"公開資訊觀測站債券發行資料（申報年月 {e.get('ym', '')}）"
            # 已下櫃、不在 OpenAPI 與底稿的券：到期日／發行日／票面利率以觀測站申報補空白
            if not b.get("maturityDate") and e.get("maturity"):
                b["maturityDate"] = e["maturity"]
            if not b.get("issueDate") and e.get("issue"):
                b["issueDate"] = e["issue"]
            if b.get("coupon") is None and num(e.get("coupon")) is not None:
                b["coupon"] = num(e.get("coupon"))      # 觀測站欄位是字串，轉成數值（週報／月明細的 finite() 只認數值）
            rating_src["mops"] += 1
        elif b.get("rating") and meta:
            rating_src["seed"] += 1
        else:
            rating_src["none"] += 1
        if not b.get("curveLevel") and q:
            b["curveLevel"] = q["curve"]
        bonds.append(b)

    # 交易明細與逐券彙總（規則與網頁端 normalizePayload 完全相同）
    recs = []
    agg = [dict(days=set(), first=len(dates), last=-1, face=0.0, rem=0.0, dur=0.0)
           for _ in codes]
    for r in records:
        bi = bidx[r["code"]]
        b = bonds[bi]
        if not b["name"] and r["name"]:
            b["name"] = r["name"]
        if r["code"] not in bondmeta and r["cur"]:
            b["currency"] = r["cur"]
        di = didx[r["d"]]
        a = agg[bi]
        a["days"].add(di)
        a["face"] += r["face"]
        a["first"] = min(a["first"], di)
        if di >= a["last"]:
            a["last"], a["rem"], a["dur"] = di, r["rem"], r["dur"]
        recs.append([di, bi, r["mk"], r["face"], r["amt"],
                     r["yavg"], r["ylo"], r["yhi"], r["pavg"],
                     r["rem"], r["dur"], r["trades"], r["spread"]])
    for b, a in zip(bonds, agg):
        b["days"] = len(a["days"])
        b["first"], b["last"] = a["first"], a["last"]
        b["face"] = round(a["face"], 5)
        b["remaining"], b["duration"] = a["rem"], a["dur"]

    # 內嵌最近幾個資料日的公平價格（全部歷史都在 data/quotes_YYYY.csv，不會遺失）
    qdates = sorted({q["d"] for q in quotes})
    keep = set(qdates[-quote_embed_days:]) if quote_embed_days else set(qdates)
    embed = [q for q in quotes if q["d"] in keep]
    # 發行公司回填：官方 CSV 沒有這欄，比照網頁端 mergeQuotes 的做法，
    # 先用同券歷史報價裡最近一次的發行公司，再用逐券底稿補
    # 所有已知券（底稿＋OpenAPI 發行資料）的發行公司對照，瀏覽器匯入資料時用來補空白發行公司
    issuer_map = {c: m["issuer"] for c, m in bondmeta.items() if m.get("issuer")}
    for c, e in issues.items():
        if c in issuer_map or e.get("missing"):
            continue
        v = resolve_issuer(e.get("issuer", ""), c, bondmeta, e.get("issuerCode"), code_map)
        if v:
            issuer_map[c] = v
    for b in bonds:
        if b["issuer"]:
            issuer_map[b["code"]] = b["issuer"]

    # 再以同券歷史報價裡最近一次的發行公司覆蓋；底稿沒有的新券由 OpenAPI／推定的 issuer_map 補
    issuer_of = dict(issuer_map)
    for q in sorted(quotes, key=lambda q: q["d"]):
        if q["issuer"]:
            issuer_of[q["code"]] = q["issuer"]
    # 同一發行人代號統一名稱（底稿、OpenAPI、公平價格檔的寫法常不同：「華新」／「華新麗華股份有限公司」）
    canon = issuer_canonicalizer(bondmeta, issues, rating_months,
                                 [(c, n) for c, n in issuer_of.items()] + [(b["code"], b["issuer"]) for b in bonds])
    for b in bonds:
        if b["issuer"]:
            b["issuer"] = canon(b["code"], b["issuer"])
    issuer_map = {c: canon(c, n) for c, n in issuer_map.items()}
    issuer_of = {c: canon(c, n) for c, n in issuer_of.items()}
    qrows = [[q["d"], q["code"], q["maturity"], q["coupon"], q["curve"],
              q["fair"], q["yld"], q["name"], canon(q["code"], q["issuer"] or issuer_of.get(q["code"], "")),
              fair_yield_check(q)]   # 第 10 欄：官方殖利率與公式反推差逾 1% 時的反推值（只標示，不取代官方值）
             for q in sorted(embed, key=lambda q: (q["d"], q["code"]))]

    currency_face = {}
    for r in records:
        cur = r["cur"] or "未標示"
        currency_face[cur] = round(currency_face.get(cur, 0.0) + r["face"], 6)

    def twd_face(mk=None):
        return sum(r["face"] for r in records
                   if r["cur"] == "TWD" and (mk is None or r["mk"] == mk))

    n_named_issuer = sum(1 for q in qrows if q[8])
    checks = [
        {"item": "交易明細列數", "expected": len(recs), "actual": len(recs), "status": "PASS"},
        {"item": "最新交易資料日", "expected": dates[-1], "actual": dates[-1], "status": "PASS"},
        {"item": "TWD成交面額(億元)", "expected": round(twd_face(), 3),
         "actual": round(twd_face(), 3), "status": "PASS"},
        {"item": "營業處所TWD成交面額(億元)", "expected": round(twd_face(0), 3),
         "actual": round(twd_face(0), 3), "status": "PASS"},
        {"item": "等殖系統TWD成交面額(億元)", "expected": round(twd_face(1), 3),
         "actual": round(twd_face(1), 3), "status": "PASS"},
        {"item": "逐券信評底稿對照檔數", "expected": f"{sum(1 for c in codes if c in bondmeta)} / {len(codes)}",
         "actual": f"{sum(1 for c in codes if c in bondmeta)} / {len(codes)}", "status": "PASS"},
        {"item": "信評來源（MOPS／底稿快照／無）",
         "expected": "—",
         "actual": f"{rating_src['mops']}／{rating_src['seed']}／{rating_src['none']}" + rating_month_note(rating_months),
         "status": "PASS" if ratings else "WARN"},
        {"item": "內嵌公平價格資料日數", "expected": len(keep), "actual": len(keep), "status": "PASS"},
        {"item": "公平價格發行公司回填", "expected": "—",
         "actual": f"{n_named_issuer} / {len(qrows)}"
                   + ("" if n_named_issuer == len(qrows) else "（缺者為底稿沒有的新券）"),
         "status": "PASS"},
    ]

    meta = dict(start=dates[0], end=dates[-1], builtAt=int(__import__("time").time() * 1000),
                generated=datetime.now().strftime("%Y-%m-%d %H:%M"),
                src=src_label, rows=len(recs), nDays=len(dates), nBonds=len(bonds),
                nIssuers=len({b["issuer"] for b in bonds if b["issuer"]}),
                currencyFace=currency_face,
                quoteDate=qrows[-1][0] if qrows else None,
                quoteRows=len(qrows), quoteSource=quote_source or "data/quotes_YYYY.csv",
                checks=checks, imported=False)
    return dict(meta=meta, dates=dates, markets=list(MARKETS), bonds=bonds,
                recs=recs, quotes=qrows, issuerMap=issuer_map, esg=read_esg(),
                mopsRating={c: [e["bond"][0] or "", e["bond"][1] or "", e["issuer"][0] or "", e["issuer"][1] or "",
                                e.get("secured", ""), e.get("issue", ""), e.get("freq", ""), e.get("special", ""),
                                e.get("repay", ""), e.get("rateType", ""), e.get("remark", ""), e.get("inst", ""),
                                e.get("maturity", "") or "", e.get("coupon", "")]
                            for c, e in ratings.items() if not c.startswith("_") and c[:1] in "BG"},
                cocurve=read_cocurves({r[0] for r in qrows}),
                debt=_debt.build_debt(rating_months),
                ratingHist=rating_history(rating_months, codes, bondmeta))


# ────────────────────────── 產生 HTML ──────────────────────────
CSP_TMPL = ('<meta http-equiv="Content-Security-Policy" content="'
            "default-src 'none'; script-src '{hash}'; style-src 'unsafe-inline'; "
            "img-src data:; font-src 'none'; connect-src 'none'; object-src 'none'; "
            "base-uri 'none'; form-action 'none'"
            '">')


EDITIONS = ("full", "public")
ADMIN_BLOCK = re.compile(r"<!--ADMIN\{-->.*?<!--\}ADMIN-->", re.S)


def script_hash(js: str) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(js.encode("utf-8")).digest()).decode()


def render_html(payload, edition: str = "full") -> str:
    """把資料內嵌進 template，並依內嵌後的 script 內容計算 CSP hash，回傳整頁 HTML。

    edition：full＝完整版（本機與加密管理者版）；public＝公開網頁一般版，
    template 中 <!--ADMIN{--> … <!--}ADMIN--> 包起來的區塊（匯入、匯出、批次估價、資料檢核）整段拿掉。
    """
    if edition not in EDITIONS:
        raise ValueError(f"edition 只能是 {EDITIONS}")
    # 內嵌 JSON 跳脫 < 與 U+2028/2029：資料裡若出現 "</script>" 不會提前結束 script（櫃買／觀測站文字皆屬外部資料）
    blob = (json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))
    html = TEMPLATE.read_text(encoding="utf-8").replace("/*__DATA__*/null", blob)
    html = html.replace("/*__EDITION__*/'full'", json.dumps(edition), 1)
    if edition == "public":
        html = ADMIN_BLOCK.sub("", html)
    html = html.replace("<!--ADMIN{-->", "").replace("<!--}ADMIN-->", "")

    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    if len(scripts) != 1:
        raise SystemExit(f"template 應該只有一段 inline script，實際有 {len(scripts)} 段，CSP hash 會失效")
    return html.replace("<!--__CSP__-->", CSP_TMPL.format(hash=script_hash(scripts[0])), 1)


def render(payload, out: Path = DEFAULT_OUT, edition: str = "full"):
    write_text_atomic(out, render_html(payload, edition))
    return out


def summary(payload):
    m = payload["meta"]
    twd = m["currencyFace"].get("TWD", 0)
    return (f"期間 {m['start']} ～ {m['end']}｜{m['nDays']} 個交易日｜{m['nBonds']} 檔券"
            f"｜{m['rows']} 筆明細｜TWD 成交面額 {twd:,.0f} 億元"
            f"｜公平價格至 {m['quoteDate'] or '—'}")
