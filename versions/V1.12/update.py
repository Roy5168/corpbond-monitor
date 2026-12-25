#!/usr/bin/env python3
"""從櫃買中心抓每日「非公債」買賣斷日檔與公平價格 CSV，累積到本機資料檔，並重新產生 HTML。

資料頁面（人工查閱用）：
  等殖成交系統 https://www.tpex.org.tw/zh-tw/bond/info/statistics-nb/day/ebts.html
  營業處所     https://www.tpex.org.tw/zh-tw/bond/info/statistics-nb/day/otc.html
  公平價格     https://www.tpex.org.tw/zh-tw/bond/quotes/fair-value/corporate.html

用法：
    python3 update.py                         # 從上次抓完的日子接著補到今天
    python3 update.py 2025-01-02 2026-09-02   # 指定期間（含頭尾）；已抓完的日子自動略過
    python3 update.py --days 10               # 只補最近 10 個日曆日
    python3 update.py --rebuild               # 不連網，只用現有資料重產 HTML
    python3 update.py --ratings               # 立即重抓公開資訊觀測站信評（平常每 7 天自動抓一次）
    加 --force 會把期間內已抓完的日子也重抓一次。

沒有成交的日子（例假日、休市）櫃買不會有日檔，會被記為「無日檔」並略過。
長期間回補每 20 個工作日存檔一次；中途斷線或按 Ctrl-C 都不會白抓，重跑同一指令會從中斷處接續。
"""
from __future__ import annotations

import http.client
import socket
import ssl
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta

import corpdata as cd


# 櫃買 www.tpex.org.tw 自 2026-09-07 換發憑證後，伺服器只送出網站憑證、漏送中間憑證
# （TWCA SSL Certification Authority），瀏覽器會自行補抓所以網頁正常，但 Python／curl 會出現
# CERTIFICATE_VERIFY_FAILED（2026-09-14 使用者實際遇到，整批下載失敗）。
# 這裡把該中間憑證（certs/TWCA_SSL_CA_2023.pem）加入驗證用的憑證串，仍完整驗證到
# 系統信任的 TWCA CYBER Root CA，不是關閉驗證。
def _ssl_context():
    ctx = ssl.create_default_context()
    pem = Path(__file__).resolve().parent / "certs" / "TWCA_SSL_CA_2023.pem"
    if pem.exists():
        ctx.load_verify_locations(cafile=str(pem))
    return ctx


SSL_CTX = _ssl_context()


# 公開資訊觀測站 mopsov.twse.com.tw 約 2026-11-28 起只接受 TLS 1.2 的 AES256-GCM-SHA384
# （RSA 金鑰交換、無前向保密）；Python 預設套件不含這組，握手被拒（SSLV3_ALERT_HANDSHAKE_FAILURE，
# 本機與 GitHub 皆重現，11 月信評月報因此下載失敗）。只對觀測站另建 context 補上這兩組 RSA-GCM 套件，
# 憑證與主機名稱照常完整驗證；櫃買仍用預設 SSL_CTX。
def _mops_ssl_context():
    ctx = _ssl_context()
    ctx.set_ciphers(":".join(c["name"] for c in ctx.get_ciphers()) + ":AES256-GCM-SHA384:AES128-GCM-SHA256")
    return ctx


MOPS_SSL_CTX = _mops_ssl_context()

BASE = "https://www.tpex.org.tw/storage/bond_zone/tradeinfo/govbond"
FAIR_BASE = "https://www.tpex.org.tw/storage/bloomberg"
FILE_CODE = {cd.MARKETS[0]: "BDdcs001", cd.MARKETS[1]: "BDdys01a"}
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"


def url_for(d: date, market: str) -> str:
    return f"{BASE}/{d:%Y}/{d:%Y%m}/{FILE_CODE[market]}.{d:%Y%m%d}-C.xls"


def fair_url(d: date) -> str:
    return f"{FAIR_BASE}/bndcrvpx_{d:%Y%m%d}.csv"


# 櫃買的檔案伺服器偶爾會在傳輸中途斷線（http.client.IncompleteRead，2026-08-28 實際發生
# 過：41KB 只收到 15KB），下一秒重抓就正常。這類暫時性錯誤重試三次，仍失敗才放棄該檔。
TRANSIENT = (http.client.IncompleteRead, http.client.RemoteDisconnected,
             ConnectionResetError, ConnectionAbortedError, TimeoutError,
             socket.timeout, urllib.error.URLError)


def fetch(url: str, timeout=30, retries=3):
    """下載檔案；HTTP 4xx/5xx 回 None，暫時性斷線重試後仍失敗則丟出最後一次的例外。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://www.tpex.org.tw/"})
    last = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                if resp.status != 200:
                    return None
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return None                           # 確定沒有這個檔（休市日、尚未發布）
            last = e                                  # 5xx、429 限流、403 等：重試，耗盡後丟出（不可當成沒檔）
            if e.code == 429:
                try:
                    time.sleep(min(30, int(e.headers.get("Retry-After", "5"))))
                except (TypeError, ValueError):
                    time.sleep(5)
        except TRANSIENT as e:
            if isinstance(e, urllib.error.URLError) and isinstance(e.reason, ssl.SSLError):
                raise RuntimeError(f"SSL 憑證驗證失敗（{e.reason}）；櫃買可能又換了憑證，"
                                   "請檢查 certs/ 內的中間憑證是否仍適用") from e
            last = e
        if attempt < retries:
            print(f"  … {url.rsplit('/', 1)[-1]} 第 {attempt} 次下載中斷（{type(last).__name__}），{attempt}s 後重試")
            time.sleep(attempt)
    raise last


def is_tpex_404(blob: bytes) -> bool:
    """櫃買對不存在的檔（休市日、尚未發布）會導向 /errors，回 HTTP 200 的「404 - 證券櫃檯買賣中心」網頁。
    只有這種頁面才算「沒有檔」；其他非預期內容（維護頁、代理錯誤頁）要當成下載失敗，下次補抓。"""
    return b"<title>404" in blob[:2000]


def fetch_day(d: date):
    """回傳（該日所有交易列, 有抓到日檔的市場清單, 略過筆數, 是否有市場下載失敗）。"""
    rows, got, skipped, failed = [], [], 0, False
    for market in cd.MARKETS:
        try:
            blob = fetch(url_for(d, market))
        except Exception as e:                        # noqa: BLE001 - 單日抓不到不該中斷整批
            print(f"  ! {d} {market} 下載失敗（重試後仍失敗）：{e}；下次執行會自動補抓")
            failed = True
            continue
        # 休市日會被導向櫃買的 404 頁，回傳的不是 Excel（BIFF 檔頭為 D0 CF 11 E0）
        if not blob or is_tpex_404(blob):
            continue
        if blob[:4] != b"\xd0\xcf\x11\xe0":
            print(f"  ! {d} {market} 下載到非日檔內容（可能是維護頁）；下次執行會自動補抓")
            failed = True
            continue
        try:
            _, rs, sk = cd.parse_daily_xls(blob, market, expect_date=d.isoformat())
        except Exception as e:                        # noqa: BLE001 - 單日壞檔不該中斷整批
            print(f"  ! {d} {market} 日檔解析失敗：{e}；下次執行會自動補抓")
            failed = True
            continue
        rows += rs
        skipped += sk
        got.append(f"{market} {len(rs)} 筆")
    return rows, got, skipped, failed


def fetch_fair(d: date):
    """回傳（該日公平價格資料列, 是否下載失敗）；沒有檔（休市日）回空清單。"""
    try:
        blob = fetch(fair_url(d))
    except Exception as e:                            # noqa: BLE001
        print(f"  ! {d} 公平價格下載失敗（重試後仍失敗）：{e}；下次執行會自動補抓")
        return [], True
    if not blob or is_tpex_404(blob):
        return [], False
    try:
        day, rows, fixed = cd.parse_fair_csv(blob, expect_date=d.isoformat())
    except Exception as e:                            # noqa: BLE001
        print(f"  ! {d} 公平價格解析失敗：{e}")
        return [], True
    for code, official, implied in fixed:
        print(f"  ! {d} {code} 官方殖利率 {official}% 與公平價格以一次還本公式反推的 {implied}% "
              f"差逾 1 個百分點（保留官方值，網頁標示 ⚠）")
    if not day:
        print(f"  ! {d} 公平價格下載到非預期內容（可能是維護頁）；下次執行會自動補抓")
        return [], True
    return rows, False


# 櫃買 OpenAPI 發行資料（新券的發行公司、發行日、年期就從這裡補）
ISSUE_APIS = ["bond_ISSBD4_data",    # 普通公司債
              "bond_ISSBD3_data",    # 金融債
              "bond_ISSBD10_data",   # 國際債券（本國與上市櫃外國發行人）
              "bond_ISSBD11_data"]   # 國際債券（其他外國發行人）


def _iso(s):
    s = str(s or "").strip()
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else None


def fetch_issues():
    """抓官方發行資料，整理成 code → 精簡欄位；回傳（資料, 是否所有端點都成功）。"""
    import gzip
    import json

    out, ok = {}, True
    for api in ISSUE_APIS:
        url = f"https://www.tpex.org.tw/openapi/v1/{api}"
        req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                   "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as resp:
                blob = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    blob = gzip.decompress(blob)
            rows = json.loads(blob)
        except Exception as e:                        # noqa: BLE001
            print(f"  ! 發行資料 {api} 抓取失敗：{e}")
            ok = False
            continue
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            print(f"  ! 發行資料 {api} 回應格式不符")
            ok = False
            continue
        for r in rows:
            code = str(r.get("BondCode", "")).strip()
            if not cd.CORP.match(code):
                continue
            ty = cd.num(r.get("TenorYear"), 0) or 0
            tm = cd.num(r.get("TenorMonth"), 0) or 0
            out[code] = {"issuer": str(r.get("IssuerName", "")).strip(),
                         "issuerCode": str(r.get("IssuerCode", "")).strip(),
                         "name": str(r.get("ShortName", "")).strip(),
                         "issue": _iso(r.get("IssueDate")),
                         "maturity": _iso(r.get("MaturityDate")),
                         "tenor": round(ty + tm / 12, 2) if ty or tm else None,
                         "coupon": cd.num(r.get("CouponRate"))}
    return out, ok


def refresh_issues_if_needed(records, force=False):
    """交易資料裡有 bonds.json 與 issues.json 都沒有的券時，抓官方發行資料補快取。"""
    import json

    bondmeta = cd.read_bondmeta()
    issues = cd.read_issues()
    # 查過但 OpenAPI 沒有的券（多半是已到期）記成 missing，7 天內不再重查，
    # 免得每天都為了幾檔舊券打 4 次 API；剛掛牌的新券隔幾天會再查一次
    recheck_before = (date.today() - timedelta(days=7)).isoformat()
    def known(c):
        e = issues.get(c)
        return e is not None and (not e.get("missing") or e.get("checked", "") > recheck_before)
    needed = {r["code"] for r in records} - set(bondmeta)
    unknown = sorted(c for c in needed if not known(c))
    if not unknown and not force:
        return False
    print(f"向櫃買 OpenAPI 抓發行資料（{'重新整理' if not unknown else '新券：' + '、'.join(unknown)}）…")
    fresh, complete = fetch_issues()
    if not complete:
        NET_ISSUES.append("櫃買發行資料（部分端點）")
    if not fresh:
        return False
    issues = {c: e for c, e in issues.items() if not e.get("missing") or not complete}   # 舊的 missing 標記重評（端點都成功才重評）
    issues.update(fresh)                 # 合併保留已下市的舊券
    still = [c for c in needed if c not in issues]   # 舊 missing 標記已清掉，強制重抓（unknown 為空）時也要重記，否則下次又全部重查
    # 有端點失敗時查不到的券可能只是在失敗的端點裡：不記 missing，下次再查
    if complete:
        for c in still:
            issues[c] = {"missing": True, "checked": date.today().isoformat()}
    cd.ISSUES.parent.mkdir(parents=True, exist_ok=True)
    cd.write_text_atomic(cd.ISSUES, json.dumps(issues, ensure_ascii=False, indent=1))
    print(f"  發行資料快取共 {len(issues)} 券（{cd.ISSUES.name}）"
          + (f"；仍查不到：{'、'.join(still)}" if still else ""))
    return True


MOPS_D1 = "https://mopsov.twse.com.tw/server-java/t120sb02_d1"
RATING_REFRESH_DAYS = 7


def post(url: str, fields: dict, timeout=240, retries=3):
    """POST 表單；暫時性斷線重試，仍失敗丟出例外。"""
    import urllib.parse
    data = urllib.parse.urlencode(fields).encode()
    last = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=data, headers={"User-Agent": UA,
                                     "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=MOPS_SSL_CTX) as resp:
                return resp.read()
        except (urllib.error.HTTPError,) + TRANSIENT as e:
            last = e
        if attempt < retries:
            time.sleep(3 * attempt)
    raise last


def fetch_mops_month(ym: str):
    """公開資訊觀測站「債券發行資訊查詢」包裹下載某申報月份（YYYYMM）的普通公司債（4）與金融債券（3）。

    每種各查「未到期」與「已到期」兩次（分次還本、當月到期的券會列在已到期），
    一次下載就含全部券的債券評等、發行公司評等、擔保機構評等，不必逐券開頁面。
    最近三個月在 MOPS「現況」資料庫（nh=n），更早的在「歷史」資料庫（nh=h），兩個都試。
    回傳 code → 評等欄位；該月尚未申報回傳 {}；下載失敗回傳 None。
    """
    blank = {k: "" for k in (
        "TYPEK filename mtypek bond_id_1 bond_id_2 issuer_stock_code_1 issuer_stock_code_2 issuer "
        "issue_date_yy_1 issue_date_mm_1 issue_date_dd_1 issue_date_yy_2 issue_date_mm_2 issue_date_dd_2 "
        "underwriter bd_currency issueFlag coupon_kind coupon_rate_1 coupon_rate_2 spec_issue guaranteed_0 "
        "eva_kind eva_unit evarank guaranteed_1 listornot maturity_hmyear_1 maturity_hmyear_2 raiseway green_bond").split()}
    out = {}
    recent = ym >= month_add(date.today().strftime("%Y%m"), -3)
    for nh in (("n", "h") if recent else ("h", "n")):
        for kind in ("4", "3"):
            for overtime in ("1", "0"):          # 未到期（0）後寫入，同券兩邊都有時以未到期為準
                f = dict(blank, encodeURIComponent="1", firstin="true", step="12", ontime="Y", nh=nh,
                         bond_kind=kind, overtime=overtime, monyr_reg=ym,
                         mature_date_yy_1="100", mature_date_mm_1="01", mature_date_dd_1="01",
                         mature_date_yy_2="199", mature_date_mm_2="12", mature_date_dd_2="31")
                try:
                    rows = cd.parse_mops_bonds(post(MOPS_D1, f))
                except Exception as e:
                    print(f"  ! MOPS {ym} 下載失敗：{e}")
                    return None
                rows = {c: e for c, e in rows.items() if e.get("ym") == ym}
                out.update(rows)
                time.sleep(1.5)
        if out:
            break
    return out


def month_add(ym: str, k: int) -> str:
    y, m = int(ym[:4]), int(ym[4:]) + k
    while m > 12:
        y, m = y + 1, m - 12
    while m < 1:
        y, m = y - 1, m + 12
    return f"{y}{m:02d}"


def refresh_ratings_if_needed(records, force=False):
    """補抓 MOPS 各月信評申報：資料期間內缺的月份一律補；最近兩個已抓月份超過 7 天重抓一次
    （月報申報後仍可能補正）；--ratings 則最近兩個月強制重抓。回傳是否有更新。"""
    if not records:
        return False
    months = cd.read_rating_months()
    first = min(r["d"] for r in records)[:7].replace("-", "")
    last = month_add(date.today().strftime("%Y%m"), -1)          # 當月申報要到次月才有
    want = []
    ym = first
    while ym <= last:
        want.append(ym)
        ym = month_add(ym, 1)
    stale_cut = (date.today() - timedelta(days=RATING_REFRESH_DAYS)).isoformat()
    todo = [m for m in want if m not in months]
    recent = set(want[-2:] + [date.today().strftime("%Y%m")])
    for m in want + [date.today().strftime("%Y%m")]:      # 半成品檢查涵蓋所有月份（久未執行時不會漏補）
        fetched_on = months.get(m, {}).get("_meta", {}).get("fetched", "")
        partial = fetched_on[:7].replace("-", "") <= m < date.today().strftime("%Y%m")   # 該月還沒過完時抓的，跨月後要補抓完整版
        old = months.get(m, {}).get("_meta", {}).get("schema", 1) < cd.MOPS_SCHEMA   # 舊格式缺還本付息欄位，重抓一次
        if m in months and m not in todo and (old or partial or (m in recent and (force or fetched_on <= stale_cut))):
            todo.append(m)
    # 本月申報可能已經出來（例：月中）：試一次，沒有就算了
    cur = date.today().strftime("%Y%m")
    if cur not in months:
        todo.append(cur)
    if not todo:
        return False
    print(f"向公開資訊觀測站抓債券信評月報（{len(todo)} 個月：{min(todo)}～{max(todo)}）…")
    before = cd.read_ratings(months)
    got = fails = 0
    for ym in sorted(set(todo), reverse=True):   # 新月份先抓：舊月份回補失敗時不影響最新資料
        rows = fetch_mops_month(ym)
        if rows is None:
            NET_ISSUES.append(f"公開資訊觀測站信評月報 {ym}")
            fails += 1
            if fails >= 3:                     # 連續 3 個月失敗多半是網路或觀測站故障，今天先停
                break
            continue
        fails = 0
        if not rows:
            if ym != cur:
                print(f"  {ym} 尚無申報資料")
            continue
        cd.write_rating_month(ym, rows)
        got += 1
        print(f"  {ym}：{len(rows)} 券")
    if not got:
        return False
    after = cd.read_ratings()
    traded = sorted({r["code"] for r in records if r["code"][:1] in ("B", "G")})
    pick = lambda e: (cd.choose_rating(e) or [""])[0] if e else ""
    changed = [c for c in traded if c in before and c in after and pick(before[c]) != pick(after[c])]
    if changed:
        print(f"  有成交券最新評等變動 {len(changed)} 檔：" + "、".join(
            f"{c} {pick(before[c]) or '無'}→{pick(after[c]) or '無'}" for c in changed[:12])
            + ("…" if len(changed) > 12 else ""))
    return True


# 已抓完的日子（含休市日）記在這裡；長期間回補中斷後重跑同一指令，會略過這些日子接著抓
FETCHED = cd.HERE / "data" / "fetched.json"
CHECKPOINT_EVERY = 20


def read_fetched():
    import json
    return json.loads(FETCHED.read_text(encoding="utf-8")) if FETCHED.exists() else {}


def day_done(entry, d: date) -> bool:
    """這天是否已確定抓完，可以永久略過。

    有抓到資料 → 完成。完全沒資料（休市日，或當天櫃買還沒發布）→ 只有在「該日之後的
    某一天」才確認得了是真的沒有；當天就檢查的結果不算數，否則會像 2026-09-07 那樣，
    早上跑一次沒抓到就被永久標記為已完成，傍晚發布後再也不會補抓。
    """
    if not entry or entry.get("failed"):
        return False
    if entry.get("rows") and entry.get("fair") and entry.get("mk", 2) >= 2:   # 兩個市場日檔都有取得
        return True
    # 只有交易沒有公平價格（公平價格 CSV 常比日檔晚上架），或完全沒資料：隔天以後檢查才算確認
    chk = entry.get("checked")
    return bool(chk) and chk > d.isoformat()


def write_fetched(fetched):
    import json
    cd.write_text_atomic(FETCHED, json.dumps(dict(sorted(fetched.items())), ensure_ascii=False, indent=0))


def cocurve_url(d: date) -> str:
    return f"https://www.tpex.org.tw/storage/bond_zone/tradeinfo/govbond/{d:%Y}/{d:%Y%m}/COCurve.{d:%Y%m%d}-C.xls"


def refresh_cocurve(quotes, keep=10):
    """補抓最近 keep 個公平價格資料日的櫃買「公司債參考利率」（批次估價用以複製櫃買公平價格算法）。失敗只警告。"""
    import json
    days = sorted({q["d"] for q in quotes})[-keep:]
    cd.COCURVE_DIR.mkdir(parents=True, exist_ok=True)
    got = 0
    for d in days:
        f = cd.COCURVE_DIR / (d.replace("-", "") + ".json")
        if f.exists():
            continue
        try:
            blob = fetch(cocurve_url(date.fromisoformat(d)))
            if not blob or is_tpex_404(blob):          # 櫃買無檔時回 HTTP 200 的 404 頁
                print(f"  ⚠ {d} 公司債參考利率檔不存在或下載失敗")
                NET_ISSUES.append(f"{d} 公司債參考利率（櫃買無檔）")
                continue
            cd.write_text_atomic(f, json.dumps(cd.parse_cocurve(blob)))
            got += 1
        except Exception as e:                  # noqa: BLE001
            print(f"  ⚠ {d} 公司債參考利率下載或解析失敗（{e}）")
            NET_ISSUES.append(f"{d} 公司債參考利率（{e}）")
    if got:
        print(f"公司債參考利率：新增 {got} 個資料日（{cd.COCURVE_DIR}）")
    return got > 0


ESG_URL = "https://www.tpex.org.tw/www/esgBond/info?lang=zh-tw&bondId=&company=ALL&type=ALL&response=csv"


# 本次執行中非日檔的下載失敗（ESG、參考利率；含 SSL 憑證失效），有的話最後以非零結束讓排程通知
NET_ISSUES = []


def exit_if_net_issues():
    if NET_ISSUES:
        print("⚠ 以下資料下載失敗，已沿用本機資料：" + "；".join(NET_ISSUES))
        sys.exit(2)


def refresh_esg():
    """櫃買「永續發展債券發行資料」CSV（只列仍流通在外者）併入 data/esg_bonds.json。
    已到期下架的券保留舊紀錄，歷史成交仍能標示 ESG；下載失敗只警告。"""
    import csv as _csv, io as _io, json
    try:
        blob = fetch(ESG_URL)
    except Exception as e:                      # noqa: BLE001
        print(f"  ⚠ ESG 債券名單下載失敗（{e}），沿用本機名單")
        NET_ISSUES.append(f"ESG 名單（{e}）")
        return False
    if not blob:
        print("  ⚠ ESG 債券名單下載失敗，沿用本機名單")
        NET_ISSUES.append("ESG 名單")
        return False
    rows = list(_csv.reader(_io.StringIO(blob.decode("cp950", errors="replace"))))
    if not rows or rows[0][:1] != ["債券代碼"]:
        print("  ⚠ ESG 債券名單格式不符，沿用本機名單")
        NET_ISSUES.append("ESG 名單（回應格式不符）")
        return False
    old = json.loads(cd.ESG.read_text(encoding="utf-8")) if cd.ESG.exists() else {}
    before = {c: {k: v for k, v in e.items() if k != "seen"} for c, e in old.items()}
    today = date.today().isoformat()
    n_new = n_cur = 0
    for r in rows[1:]:
        if len(r) < 9 or not r[0].strip():
            continue
        code = r[0].strip()
        n_cur += 1
        n_new += code not in old
        old[code] = {"name": r[1].strip(), "isin": r[2].strip(), "issuer": r[3].strip(),
                     "issue": r[4].strip().replace("/", "-"), "type": r[5].strip(),
                     "standard": r[6].strip(), "currency": r[7].strip(), "amount": r[8].strip(),
                     "seen": today}
    cd.write_text_atomic(cd.ESG, json.dumps(dict(sorted(old.items())), ensure_ascii=False, indent=0))
    print(f"ESG 債券名單：櫃買目前 {n_cur} 檔，新增 {n_new} 檔，本機累積 {len(old)} 檔")
    return before != {c: {k: v for k, v in e.items() if k != "seen"} for c, e in old.items()}


def rebuild_and_report(records, quotes, src_label):
    if not records:
        print("沒有交易資料，未重產 HTML。")
        return
    payload = cd.build_payload(records, quotes, cd.read_bondmeta(), src_label,
                               quote_source=fair_url(date.fromisoformat(
                                   max(q["d"] for q in quotes))) if quotes else "")
    out = cd.render(payload)
    print(f"已重新產生：{out}\n{cd.summary(payload)}")


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    flags = {a for a in argv if a.startswith("--")}
    records = cd.read_store()
    quotes = cd.read_quotes()
    fetched = read_fetched()

    if "--rebuild" in flags:
        if not records:
            sys.exit("本機還沒有資料檔（data/records.csv），無法重產。")
        if "--issues" in flags:
            refresh_issues_if_needed(records, force=True)
        if "--ratings" in flags:
            refresh_ratings_if_needed(records, force=True)
        if "--esg" in flags:
            refresh_esg()
        if "--curve" in flags:
            refresh_cocurve(quotes)
        rebuild_and_report(records, quotes, f"本機資料檔（{cd.STORE.name}）")
        exit_if_net_issues()
        return

    today = date.today()
    if len(args) >= 2:
        start = date.fromisoformat(args[0])
        end = date.fromisoformat(args[1])
    elif "--days" in flags or any(a.startswith("--days=") for a in flags):
        n = 10
        for a in flags:
            if a.startswith("--days="):
                n = int(a.split("=")[1])
        if "--days" in flags:
            i = argv.index("--days")
            if i + 1 < len(argv) and argv[i + 1].isdigit():
                n = int(argv[i + 1])
        start, end = today - timedelta(days=n - 1), today
    elif fetched:
        # 從「最後一個已確認完成的日子」隔天接下去；若更早還有未確認的日子
        # （當天太早檢查、或下載失敗），起點退回去把它們一併補回來
        done = [k for k, v in fetched.items() if day_done(v, date.fromisoformat(k))]
        pending = [k for k, v in fetched.items() if not day_done(v, date.fromisoformat(k))]
        after_done = date.fromisoformat(max(done)) + timedelta(days=1) if done else None
        cands = [x for x in [after_done, date.fromisoformat(min(pending)) if pending else None] if x]
        start = min(cands) if cands else today
        end = today
    elif records:
        # 起點取「交易明細、公平價格兩者較舊的最後一天」＋1：
        # 公平價格 CSV 有時比日檔晚上架，這樣下次執行才補得到；
        # 已有的日子重抓只是覆蓋相同值，不會重複。
        last = max(r["d"] for r in records)
        if quotes:
            last = min(last, max(q["d"] for q in quotes))
        start = date.fromisoformat(last) + timedelta(days=1)
        end = today
    else:
        sys.exit("本機還沒有資料檔。請指定期間：update.py 2025-01-02 2026-09-02")

    if start > end:
        print(f"資料已是最新（最後一天 {max(fetched) if fetched else max(r['d'] for r in records)}），不需更新。")
        refresh_issues_if_needed(records, force="--issues" in flags)
        refresh_ratings_if_needed(records, force="--ratings" in flags)
        refresh_esg()
        refresh_cocurve(quotes)
        rebuild_and_report(records, quotes, f"本機資料檔（{cd.STORE.name}）")
        exit_if_net_issues()
        return

    force = "--force" in flags
    have_quote_days = {q["d"] for q in quotes}
    todo = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    todo = [d for d in todo if d.weekday() < 5]   # 週末直接跳過，少打幾次網路
    already = [d for d in todo if day_done(fetched.get(d.isoformat()), d) and not force]
    todo = [d for d in todo if not day_done(fetched.get(d.isoformat()), d) or force]
    recheck = [d for d in todo if d.isoformat() in fetched]
    print(f"抓取 {start} ～ {end} 的櫃買非公債日檔與公平價格：{len(todo)} 個工作日"
          + (f"（含 {len(recheck)} 天先前查無資料、需再確認）" if recheck else "")
          + (f"（另 {len(already)} 天先前已抓完，略過；要重抓請加 --force）" if already else "")
          + "…")
    if not todo:
        refresh_issues_if_needed(records, force="--issues" in flags)
        refresh_ratings_if_needed(records, force="--ratings" in flags)
        refresh_esg()
        refresh_cocurve(quotes)
        rebuild_and_report(records, quotes, f"本機資料檔（{cd.STORE.name}）")
        exit_if_net_issues()
        return

    state = dict(records=records, quotes=quotes, fetched=fetched,
                 new_rows=[], new_quotes=[], added=0, updated=0, qadded=0, qupdated=0,
                 days_with_data=0, days_without=0, skipped=0, done=0, failures=0)

    def checkpoint(final=False):
        """把目前抓到的併入資料檔並存檔；長期間回補時每 20 天做一次，中斷也不會白抓。"""
        if state["new_rows"] or state["new_quotes"]:
            recs, a, u = cd.merge(state["records"], state["new_rows"])
            quotes, qa, qu = cd.merge(state["quotes"], state["new_quotes"], keyfn=cd.qkey)
            cd.write_store(recs)                 # 寫入途中被中斷：緩衝區與狀態都還沒動，例外處理會再寫一次
            cd.write_quotes(quotes)
            state["records"], state["quotes"] = recs, quotes
            state["added"] += a; state["updated"] += u
            state["qadded"] += qa; state["qupdated"] += qu
            state["new_rows"], state["new_quotes"] = [], []
        write_fetched(state["fetched"])          # 資料檔都寫好了才記完成
        if not final:
            print(f"  （已存檔：完成 {state['done']}/{len(todo)} 天）")

    try:
        for d in todo:
            rows, got, sk, failed = fetch_day(d)
            state["skipped"] += sk
            q, qfailed = ([], False) if d.isoformat() in have_quote_days and not force else fetch_fair(d)
            if rows or q:
                state["days_with_data"] += 1
                state["new_rows"] += rows
                state["new_quotes"] += q
                print(f"  {d} ✓ " + "、".join(got + ([f"公平價格 {len(q)} 筆"] if q else [])))
            else:
                state["days_without"] += 1
            # 一律記錄（含失敗），預設起點才會退回補抓失敗的日子；失敗的日子 day_done 為 False
            have_q = len(q) or (1 if d.isoformat() in have_quote_days else 0)
            state["fetched"][d.isoformat()] = {"rows": len(rows), "fair": have_q, "mk": len(got),
                                               "checked": date.today().isoformat(),
                                               **({"failed": True} if failed or qfailed else {})}
            if failed or qfailed:
                state["failures"] += 1
            state["done"] += 1
            if state["done"] % CHECKPOINT_EVERY == 0:
                checkpoint()
            time.sleep(0.4)                          # 對來源客氣一點
    except KeyboardInterrupt:
        print("\n使用者中斷；先把已抓到的資料存檔，之後再執行同一指令會從中斷處接續。")
        checkpoint(final=True)
        if state["records"]:
            rebuild_and_report(state["records"], state["quotes"],
                               f"櫃買日檔更新至 {max(r['d'] for r in state['records'])}")
        return

    checkpoint(final=True)
    rated = refresh_ratings_if_needed(state["records"], force="--ratings" in flags)
    esg_changed = refresh_esg()
    curve_changed = refresh_cocurve(state["quotes"])
    issues_changed = refresh_issues_if_needed(state["records"], force="--issues" in flags)   # 兩條路徑都要更新發行資料
    fail_note = (f"\n⚠ 有 {state['failures']} 個交易日的日檔或公平價格下載／解析失敗，已記錄，下次執行會自動補抓。"
                 if state["failures"] else "")
    if not state["added"] and not state["updated"] and not state["qadded"] and not state["qupdated"]:
        print("這段期間沒有抓到任何新資料（可能都是休市日，或櫃買尚未發布）。")
        # 上次回補中斷（資料檔已 checkpoint、HTML 未重產）時，資料檔比 HTML 新也要重產
        stale_html = not cd.DEFAULT_OUT.exists() or cd.data_mtime() > cd.DEFAULT_OUT.stat().st_mtime
        if rated or esg_changed or curve_changed or issues_changed or stale_html:
            rebuild_and_report(state["records"], state["quotes"], f"本機資料檔（{cd.STORE.name}）＋信評／ESG／參考利率更新")
        if state["failures"]:
            print(fail_note)
            sys.exit(2)
        exit_if_net_issues()
        return
    if state["skipped"]:
        print(f"  （{state['skipped']} 筆日檔資料列面額為 0 或缺剩餘年期，未納入）")
    print(f"\n交易明細：新增 {state['added']} 筆、更新 {state['updated']} 筆，"
          f"資料檔共 {len(state['records'])} 筆（{cd.STORE}）")
    print(f"公平價格：新增 {state['qadded']} 筆、更新 {state['qupdated']} 筆，"
          f"資料檔共 {len(state['quotes'])} 筆（data/quotes_YYYY.csv）")
    print(f"有資料 {state['days_with_data']} 天、無資料 {state['days_without']} 天")
    if state["records"]:
        rebuild_and_report(state["records"], state["quotes"],
                           f"櫃買日檔更新至 {max(r['d'] for r in state['records'])}")
    if state["failures"]:
        print(fail_note)
        sys.exit(2)
    exit_if_net_issues()


if __name__ == "__main__":
    main(sys.argv[1:])
