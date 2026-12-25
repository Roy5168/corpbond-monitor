#!/usr/bin/env python3
"""公司債還本付息排程：新台幣、在櫃買掛牌的普通公司債（B）與金融債（G）。

資料來源只有公開資訊觀測站「債券發行資訊查詢」月報（data/mops_ratings/YYYYMM.json，schema 2）：
發行日、到期日、票面利率、付息次數、發行總額、本月底發行餘額、本月償還本金金額、還本敘述全文。

規則（寫在網頁「還本付息」分頁的編製說明）：
- 付息日＝自發行日起每 12／付息次數 個月的同一日（月底不足取月底）；到期日一定付息。
  日期一律記名目日期；遇假日依發行辦法順延至次一營業日付款，金額不變。
- 每期利息＝付息前餘額 × 票面利率 ÷ 付息次數；到期前最後一段不足一期（例：5 年 6 個月）按實際天數 ÷ 365。
- 分期還本依「還本敘述」解析（例：屆滿第六、七年各還本二分之一）；解析不了的券依月報的
  「最近一次還本日期」與餘額推估（剩餘餘額平均分攤到該日起每滿一年的日期與到期日），畫面標示「推估」。
- 金融債附提前贖回權者一律算到到期日（使用者指定）；實際贖回後，下個月的月報餘額歸零，排程自動停止。
- 實際餘額與排程不同（提前買回、部分清償）時，之後各期以實際餘額等比例調低；月報尚未反映已到期的排程還本時不調高。
- 「完整月報」＝該月過完後才抓、且筆數達中位數 8 成的月份；月中抓的當月月報只用於餘額，不推定清償。
"""
from __future__ import annotations

import calendar
import html
import re
import unicodedata
from datetime import date

CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CN_UPPER = str.maketrans("壹貳參叁肆伍陸柒捌玖拾", "一二三三四五六七八九十")   # 大寫數字


def _cn_num(s: str) -> str:
    """中文數字（最多兩位數）轉阿拉伯數字：十→10、十五→15、二十→20、二十五→25。"""
    if "十" not in s:
        return "".join(str(CN_DIGIT[ch]) for ch in s)
    a, _, b = s.partition("十")
    tens = CN_DIGIT.get(a[-1], 1) if a else 1
    lead = "".join(str(CN_DIGIT[ch]) for ch in a[:-1]) if len(a) > 1 else ""
    return lead + str(tens * 10 + (CN_DIGIT[b[0]] if b else 0))


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKC", html.unescape(text or ""))     # 全形數字、相容字（&#63886; 是相容「年」）
    t = re.sub(r"\s+", "", t).translate(CN_UPPER)
    t = re.sub(r"[零〇一二兩三四五六七八九十]+", lambda m: _cn_num(m.group(0)), t)
    t = re.sub(r"百分之(\d+(?:\.\d+)?)", r"\1%", t)
    t = t.replace("％", "%").replace("～", "~").replace("至", "~")
    t = re.sub(r"(\d+)年(\d+)個月", lambda m: f"{int(m.group(1)) + int(m.group(2)) / 12:g}年", t)   # 4年6個月→4.5年
    t = re.sub(r"(\d+)個月", lambda m: f"{int(m.group(1)) / 12:g}年", t)                              # 第30個月→第2.5年
    t = re.sub(r"第?(\d+)年?~第?(\d+)年", r"第\1~\2年", t)                                          # 第1年至第4年→第1~4年
    t = re.sub(r"年(?=(?:及|、|和|,)(?:第)?\d)", "", t)                                               # 4.5年及5年→4.5及5年
    return t


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + b.month - a.month


TRANCHE = re.compile(r"([甲乙丙丁戊己庚])(?:類|券|種|期)")


def _segment(t: str, tenor_y: int, series: str) -> str:
    """一段敘述寫了多個券別（甲類 5 年期…乙類 7 年期…）時，挑出本券那一段。"""
    marks = [(m.start(), m.group(1)) for m in TRANCHE.finditer(t)]
    if len({x[1] for x in marks}) >= 2:
        parts = [(marks[i][1], t[marks[i][0]:(marks[i + 1][0] if i + 1 < len(marks) else len(t))])
                 for i in range(len(marks))]
        hit = [p for k, p in parts if series and k == series]
        if not hit:
            hit = [p for k, p in parts if re.search(rf"(?<!\d){tenor_y}年期", p)]
        return "".join(hit) if hit else ""
    yrs = [(m.start(), int(m.group(1))) for m in re.finditer(r"(?<![\d.])(\d+)年期", t)]
    if len({y for _, y in yrs}) >= 2:
        hit = [t[yrs[i][0]:(yrs[i + 1][0] if i + 1 < len(yrs) else len(t))] for i in range(len(yrs)) if yrs[i][1] == tenor_y]
        return "".join(hit)
    return t


def _fracs(chunk: str):
    out = []
    for m in re.finditer(r"(\d+(?:\.\d+)?)%|(\d+)分之(\d+)|(?<![\d./])(\d+)/(\d+)(?![\d./])", chunk):   # 115/5/1 是日期不是分數
        if m.group(1):
            out.append(float(m.group(1)) / 100)
        else:
            num, den = (int(m.group(3)), int(m.group(2))) if m.group(2) else (int(m.group(4)), int(m.group(5)))
            if den > 0 and num <= den:
                out.append(num / den)
    return out


def _years(spec: str):
    ys = []
    for part in re.split(r"[、,，及和第]+", spec):
        if not part:
            continue
        r = re.fullmatch(r"(\d+)[~\-](\d+)", part)
        if r:
            ys += list(range(int(r.group(1)), int(r.group(2)) + 1))
        elif re.fullmatch(r"\d+(?:\.\d+)?", part):
            ys.append(float(part))
        else:
            return None
    return ys


CALLABLE = re.compile(r"買回權|贖回權|得贖回|提前贖回|提前買回|得提前")
NEG_CALL = re.compile(r"(?:無|不得|不可|不具|未設|非)[^，,；;。]{0,6}?(?:買回權|贖回權|提前贖回|提前買回|贖回|買回)")


def is_callable(text: str) -> bool:
    """附提前贖回／買回權？「無」「0」「無買回權」「不得提前贖回」都不算。"""
    t = NEG_CALL.sub("", normalize(text or ""))
    return bool(CALLABLE.search(t))


def _fixed_installments(seg: str, tenor_m: int, amt: float | None):
    """「滿5年第1次還本，以後每半年還本1次，每次2億元，分5期攤還」→ 依金額換成比例。"""
    m = re.search(r"滿(\d+(?:\.\d+)?)年第1次還本", seg)
    k = re.search(r"分(\d+)期", seg)
    x = re.search(r"每次(?:還本|還)?(?:新台幣|新臺幣)?(\d+(?:\.\d+)?)(億|千萬|百萬|萬)?元", seg)
    if not (m and k and x):
        return None
    step = 6 if "半年" in seg else 3 if "每季" in seg else 12
    unit = {"億": 1e8, "千萬": 1e7, "百萬": 1e6, "萬": 1e4, None: 1}[x.group(2)]
    n = int(k.group(1))
    if amt and abs(float(x.group(1)) * unit * n / amt - 1) > 0.002:   # 發行額未申報（None）時無從核對，依期數均分
        return None
    first = round(float(m.group(1)) * 12)
    out = [(first + step * j, 1 / n) for j in range(n)]       # 每次金額×期數＝發行額，比例取 1/n 免尾差
    if first <= 0 or not (tenor_m - 1 <= out[-1][0] <= tenor_m):   # 末期要落在到期月
        return None
    out[-1] = (tenor_m, out[-1][1])
    return out


def parse_repay(text: str, kind: str, tenor_m: int, series: str = "", amt: float | None = None):
    """還本敘述 → [(自發行日起滿幾個月, 還本比例)]，比例合計為 1；無法解析回傳 None。
    第二個回傳值是說明（bullet／amort／callable）。"""
    t = normalize(text)
    tenor_y = round(tenor_m / 12)
    seg = _segment(t, tenor_y, series) if t else ""
    if not seg:
        blank_bullet = not t and not re.search(r"分期|開始|每", kind or "")      # 全文空白：類別是分期者改走推估
        return ([(tenor_m, 1.0)], "bullet") if (kind == "到期一次還本" or blank_bullet) else (None, "")
    callable_ = is_callable(seg)
    if callable_:                     # 贖回權是選擇權不是義務：含贖回字樣的子句（「屆滿第5年得按面額100%提前贖回」）不當還本排程
        seg = "".join(c for c in re.split(r"(?<=[，,；;。])", seg) if not CALLABLE.search(c))
    fixed = _fixed_installments(seg, tenor_m, amt)
    if fixed:
        return fixed, "amort"
    has_frac = bool(_fracs(seg))
    if not has_frac and re.search(r"(?<!第)1次還本|到期還本|(?<!第)1次償還|全數償還", seg):
        return [(tenor_m, 1.0)], ("callable" if callable_ else "bullet")
    if not has_frac and callable_:     # 只寫提前贖回條件、沒有分期比例：到期一次還本（使用者指定算到到期日）
        return [(tenor_m, 1.0)], "callable"
    # 「滿4.0年開始每1年還本50%,50%」
    m = re.search(r"滿(\d+(?:\.\d+)?)年開始每(\d+(?:\.\d+)?)年還本([\d.%,、及和]+)", seg)
    pairs = []
    if m:
        fs = _fracs(m.group(3))
        if len(fs) == 1 and 0 < fs[0] < 1 and abs(round(1 / fs[0]) * fs[0] - 1) < 0.002:
            fs = fs * round(1 / fs[0])         # 「每1年還本50%」只寫一次比例：每年同比例直到還清
        y0, st = float(m.group(1)), float(m.group(2))
        pairs = [(y0 + k * st, f) for k, f in enumerate(fs)]
    else:
        groups = list(re.finditer(r"(?:第|滿)([\d、,，及和第~\-.]+?)年", seg))
        for i, g in enumerate(groups):
            ys = _years(g.group(1))
            chunk = seg[g.end():(groups[i + 1].start() if i + 1 < len(groups) else len(seg))]
            fs = _fracs(chunk)
            if not ys or not fs:
                continue
            if len(fs) == len(ys):
                pairs += list(zip(ys, fs))
            elif len(fs) == 1:
                pairs += [(y, fs[0]) for y in ys]
            else:
                return None, ""
    if not pairs:
        return None, ""
    out = {}
    for y, f in pairs:
        mo = round(y * 12)
        if mo <= 0 or mo > tenor_m + 1:
            return None, ""
        mo = tenor_m if mo >= tenor_m - 1 else mo          # 與到期差一個月內（年期進位）視為到期
        out[mo] = out.get(mo, 0) + f
    tot = sum(out.values())
    if abs(tot - 1) > 0.002 or max(out) != tenor_m:   # 本金要在到期前還清卻沒有到期還本：多半誤抓，改走推估
        return None, ""
    return sorted((k, v / tot) for k, v in out.items()), ("amort" if len(out) > 1 else "bullet")   # 33.33%×3 的尾差攤回，到期本金歸零


def _num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _iso(d: date) -> str:
    return d.isoformat()


def nominal_schedule(issue: date, mat: date, coupon: float, freq: int, amort):
    """以發行總額 1 計：[(日期, 還本比例, 利息比例)]，利息比例＝付息前餘額比例 × 期利率。"""
    step = 12 // freq if freq in (1, 2, 3, 4, 6, 12) else 12
    dates, k = [], 1
    while True:
        d = add_months(issue, step * k)
        if d >= mat:
            break
        dates.append(d)
        k += 1
    dates.append(mat)
    prin = {}
    for mo, f in amort:                          # mo：自發行日起滿幾個月，或直接給日期（推估時用月報的還本日）
        d = mo if isinstance(mo, date) else (mat if mo >= months_between(issue, mat) else add_months(issue, mo))
        if d not in dates:                       # 還本日不在付息日上：插入（只付本金，不另付息）
            dates.append(d)
        prin[d] = prin.get(d, 0) + f
    dates.sort()
    anchors = {add_months(issue, step * j) for j in range(1, k + 1)}   # 自發行日起的名目付息日（月底不足取月底）
    coupon_days = {add_months(issue, step * j) for j in range(1, k)} | {mat}
    out, bal, prev = [], 1.0, issue
    for d in dates:
        i = 0.0
        p = prin.get(d, 0.0)
        if d in coupon_days:
            regular = d in anchors                # 只有到期日不在名目付息日上（畸零期）才按天數計息
            i = bal * coupon / 100 / freq if regular else bal * coupon / 100 * (d - prev).days / 365
            prev = d
        elif p:                                  # 非付息日還本：已還部分自上一付息日起的利息隨本金付
            i = p * coupon / 100 * (d - prev).days / 365
        out.append((d, p, i))
        bal -= p
    return out


def _next_ym(ym):
    return f"{int(ym[:4]) + 1}01" if ym[4:] == "12" else f"{ym[:4]}{int(ym[4:]) + 1:02d}"


def build_debt(months: dict, inst_names: dict | None = None):
    """months：read_rating_months() 的結果。回傳嵌入網頁的 debt 物件。

    ev 每列：[名目付款日, 券序, 還本(億), 付息(億), 註記]；註記 R＝依月報餘額減少補記的提前清償／買回。
    actual 每列：[年-月, 公司債實際還本, 檔數, 金融債實際還本, 檔數]，實際還本＝上次申報餘額 − 本月底餘額
    （月報「本月償還本金金額」在贖回後的月份會重複申報，不能直接加總）。
    單券資料有誤（日期、比例無法換算）只略過該券並記在 notes，不影響其他券。"""
    months = {ym: v for ym, v in months.items() if v.get("_meta", {}).get("schema", 1) >= 2}
    empty = {"bonds": [], "ev": [], "actual": [], "diffs": [], "odd": [], "estimated": [], "updated": "",
             "lastMonth": "", "notes": ["公開資訊觀測站月報尚未更新為含還本付息欄位的格式"]}
    if not months:
        return empty
    yms = sorted(months)
    counts = {ym: sum(1 for c in months[ym] if not c.startswith("_")) for ym in yms}
    ref = sorted(counts.values())[len(counts) // 2]

    def finished(ym):                          # 該月過完之後才抓的月報才算完整（月中抓的只是半成品）
        f = months[ym].get("_meta", {}).get("fetched", "")
        return not f or f[:7].replace("-", "") > ym

    complete = [ym for ym in yms if counts[ym] >= 0.8 * ref and finished(ym)]
    if not complete:
        return empty
    last_full = complete[-1]
    complete_set = set(complete)
    keep = lambda e, c: (c[:1] in "BG" and e.get("cur") == "新台幣" and e.get("listed") == "上櫃")
    snaps = {}
    for ym in yms:
        for c, e in months[ym].items():
            if not c.startswith("_") and keep(e, c):
                snaps.setdefault(c, {})[ym] = e
    prev_ym = lambda ym: (f"{int(ym[:4]) - 1}12" if ym[4:] == "01" else f"{ym[:4]}{int(ym[4:]) - 1:02d}")
    month_end = lambda ym: date(int(ym[:4]), int(ym[4:]), calendar.monthrange(int(ym[:4]), int(ym[4:]))[1])
    start = date(2025, 1, 1)

    def one(code):
        """單券計算，回傳 dict（bond 為 None 表示不列入）；不動外部狀態，出錯時整券略過。"""
        o = {"bond": None, "rows": [], "act": {}, "diffs": [], "odd": [], "note": "", "est": False}
        hist = snaps[code]
        hy = sorted(hist)
        last = hist[hy[-1]]
        issue = date.fromisoformat(last["issue"]) if last.get("issue") else None
        mat = date.fromisoformat(last["maturity"]) if last.get("maturity") else None
        cpn, freq = _num(last.get("coupon")), int(_num(last.get("freq")) or 0)
        bal_of = {ym: _num(hist[ym].get("bal")) for ym in hy}
        amt = _num(last.get("amt")) or 0
        amt_missing = amt <= 0
        if amt <= 0:                           # 金融債的「發行總額」多半申報 0：改用歷次月報的最大餘額／當月還本
            amt = max([v or 0 for v in bal_of.values()] + [_num(hist[y].get("paid")) or 0 for y in hy])
        if not (issue and mat and cpn is not None and freq in (1, 2, 3, 4, 6, 12) and amt > 0 and mat > issue):
            o["note"] = f"{code} 發行條件不全或有誤（發行日、到期日、票面利率、付息次數或金額），未列入"
            return o
        # 月報偶有單月誤報（餘額掉下去、下個月又回到原值）：視為未變動
        for k in range(1, len(hy) - 1):
            a, b, c = bal_of[hy[k - 1]], bal_of[hy[k]], bal_of[hy[k + 1]]
            if (None not in (a, b, c) and b < a and abs(c - a) < 1 and hy[k + 1] in complete_set
                    and hy[k - 1] == prev_ym(hy[k]) and hy[k] == prev_ym(hy[k + 1])):
                bal_of[hy[k]] = a
        chg_ym = lambda ym: (hist.get(ym, {}).get("chgDate") or "").replace("-", "")[:6]

        def bal_before(ym):                    # ym 之前最近一次申報的餘額與月份（中間缺月報時往前找）
            ys = [y for y in hy if y < ym and bal_of[y] is not None and y in complete_set]   # 月中快照不當基準
            return (bal_of[ys[-1]], ys[-1]) if ys else (None, None)

        # 實際還本（餘額減少）：與上一次申報的餘額相比；資料第一個月沒有上月，才用申報的本月償還金額
        drop = {}
        for ym in hy:
            if ym not in complete_set or bal_of[ym] is None:
                continue
            b0, _ = bal_before(ym)
            if b0 is not None:
                d = b0 - bal_of[ym]
            elif ym == yms[0]:
                d = _num(hist[ym].get("paid")) or 0
            else:
                d = 0
            if d > 0.5:
                drop[ym] = d
        nxt_after = [y for y in complete if y > hy[-1]]
        left = bal_of[hy[-1]] or 0
        mat_ym = mat.strftime("%Y%m")
        gone = nxt_after[0] if (nxt_after and left > 0) else None     # 月報消失的月份（之前仍有餘額）
        ended = bool(gone) and mat_ym > gone
        if ended:                              # 到期前就從月報消失：視為該月全數清償
            drop[gone] = left
        elif gone:                             # 到期月（或之前）月報仍列原餘額、之後消失：於到期月還本
            drop[mat_ym] = drop.get(mat_ym, 0) + left
        tenor_m = months_between(issue, mat)
        amort, how = parse_repay(last.get("repayText", ""), last.get("repay", ""), tenor_m, last.get("series", ""),
                                 None if amt_missing else amt)
        flag = ""
        nxt = last.get("nextRepay")
        nxt = date.fromisoformat(nxt) if nxt else None
        if amort is None and nxt == mat:       # 「詳見發行辦法」但月報最近一次還本日＝到期日：到期一次還本
            amort, how = [(tenor_m, 1.0)], ("callable" if (is_callable(last.get("call", "")) or is_callable(last.get("repayText", ""))) else "bullet")
        if amort is None and is_callable(last.get("call", "")):
            amort, how = [(tenor_m, 1.0)], "callable"   # 附贖回權（該欄日期可能是贖回日而非還本日）：算到到期日
        if amort is None:                      # 推估：最近一次還本日起每滿一年還本一次，到期日還清；各期平均分攤
            ds = []
            if nxt and issue < nxt < mat:      # 首期用月報申報的日期（含日），之後每滿一年
                while add_months(nxt, 12 * len(ds)) < mat:
                    ds.append(add_months(nxt, 12 * len(ds)))
            ms = ds + [tenor_m]
            amort = [(m, 1 / len(ms)) for m in ms]
            flag = "E"
        sched = nominal_schedule(issue, mat, cpn, freq, amort)
        step = 12 // freq
        anchors = {add_months(issue, step * j) for j in range(1, tenor_m // step + 2)}
        coupon_dates = sorted(d for d, _, _ in sched if d in anchors or d == mat)   # 定期付息日（不含非付息日的分期還本）

        def nominal_left(d_end):               # d_end（含）之後尚未償還的名目比例
            return 1.0 - sum(p for d, p, _ in sched if d <= d_end)

        if amt_missing:                        # 發行總額沒申報、資料起點前已分期還本：以餘額 ÷ 名目剩餘還原發行額（取最小值：晚報月份會推得過高）
            inferred = [bal_of[y] / nominal_left(month_end(y)) for y in hy
                        if bal_of[y] and nominal_left(month_end(y)) > 1e-9]
            if inferred:
                amt = max(amt, min(inferred))

        def scale(b, y):                       # 實際餘額 ÷ 名目剩餘（上限 1：排程已還、月報尚未反映時不放大後續各期）
            nl = nominal_left(month_end(y))
            return 0.0 if nl <= 1e-9 else min(1.0, b / (amt * nl))

        # 申報時間差：餘額減少的月份沒有排程還本、相鄰月份排程有還本但餘額沒減少，且金額相當者視為同一筆。
        # 月報的餘額變動日期落在本月者，確定是本月發生，不搬動；落在另一個排程月份者，直接搬過去。
        nomp = {}
        for d, p, _ in sched:
            if p > 0:
                nomp[d.strftime("%Y%m")] = nomp.get(d.strftime("%Y%m"), 0) + p * amt
        adj = dict(bal_of)
        shift = {}
        ym_list = lambda a, b: [y for y in hy if a <= y < b]
        for ym in sorted(drop):
            if ym in nomp:
                continue
            cm = chg_ym(ym)
            if cm == ym:
                continue
            cands, y = [], ym
            for k in range(1, 13):             # 晚報：往前找 12 個月內排程有還本、餘額卻沒減少的月份
                y = prev_ym(y)
                cands.append((k, y))
            y = ym
            for k in range(1, 3):              # 早報：往後找 2 個月
                y = _next_ym(y)
                cands.append((k - 0.5, y))
            for _, nb in sorted(cands):
                if nb not in nomp or nb in drop or nb in shift.values():
                    continue
                if nb > last_full or (nb not in complete_set and nb >= yms[0]):
                    continue                   # 還沒有完整月報或資料期間中缺報的月份：不搬（資料起點之前可以：晚報的舊還本不算進 2025 年）
                if cm and cm == nb:
                    shift[ym] = nb
                    break
                b0, y0 = bal_before(min(ym, nb))
                exp = nomp[nb] * (scale(b0, y0) if b0 is not None else 1.0)
                if abs(drop[ym] - exp) <= exp * 0.02 + 1e6:
                    shift[ym] = nb
                    break
        for ym, nb in shift.items():
            v = drop.pop(ym)
            drop[nb] = drop.get(nb, 0) + v
            for y in (ym_list(ym, nb) if nb > ym else ym_list(nb, ym)):
                if adj.get(y) is not None:
                    adj[y] = adj[y] + v if nb > ym else adj[y] - v   # 早報：之間月底餘額視為未減；晚報：視為已減

        def actual_bal(ym):                    # ym 月底的實際餘額與所屬月份（之前最近一次申報，已校正申報時間差）
            ys = [y for y in hy if y <= ym and adj.get(y) is not None]
            return (adj[ys[-1]], ys[-1]) if ys else (None, None)

        rows = []
        for d, p, i in sched:
            if d < start:
                continue
            ym = d.strftime("%Y%m")
            a, aym = actual_bal(prev_ym(ym))   # 付款前（上月底）實際餘額
            r = 1.0 if a is None else scale(a, aym)
            if r <= 1e-9:
                break                          # 已提前全數清償
            if ended and ym > gone:
                break
            rows.append([d, p * amt * r, i * amt * r, ""])
        # 已過月份：月報餘額減少多於排程者，補記提前清償（日期：該月餘額變動日 → 當月付息日 → 月底）
        sched_by = {}
        for d, p, _, _ in rows:
            sched_by[d.strftime("%Y%m")] = sched_by.get(d.strftime("%Y%m"), 0) + p
        for ym, dv in sorted(drop.items()):
            extra = dv - sched_by.get(ym, 0)
            if extra > 1e4:                    # 1 萬元以上才算
                cd_ = hist.get(ym, {}).get("chgDate")
                cd_ = date.fromisoformat(cd_) if cd_ and cd_.replace("-", "")[:6] == ym else None
                cdts = [x for x in coupon_dates if x.strftime("%Y%m") == ym]
                when = cd_ or (cdts[0] if cdts else month_end(ym))
                prev_c = max([x for x in coupon_dates if x < when] + [issue])
                accrued = 0.0 if when in coupon_dates else extra * cpn / 100 * max(0, (when - prev_c).days) / 365
                rows.append([when, extra, accrued, "R"])
                a0, _ = actual_bal(prev_ym(ym))
                if a0 is None:
                    a0 = amt * nominal_left(month_end(prev_ym(ym)))
                if a0:                         # 同月稍後的付息日：已清償部分不再計息
                    later = [x for x in rows if x[3] == "" and x[0] > when and x[0].strftime("%Y%m") == ym]
                    if cd_ and dv >= a0 - 1e4:  # 變動日確認當月提前全數清償：稍後的排程還本一併於清償日支付、不再付息
                        for x in later:
                            rows[-1][1] += x[1]
                            x[1] = x[2] = 0.0
                    else:
                        f = max(0.0, 1 - extra / a0)
                        for x in later:
                            x[2] *= f
            elif extra < -1e4 and ym in complete_set:
                o["diffs"].append([ym[:4] + "-" + ym[4:], code, round(dv / 1e8, 8), round(sched_by.get(ym, 0) / 1e8, 8)])
        for ym in complete:                    # 排程有還本但月報餘額沒減少
            if ym in drop or ym not in sched_by or sched_by[ym] <= 1e4:
                continue
            if ym in hy and ym > hy[0]:
                o["diffs"].append([ym[:4] + "-" + ym[4:], code, 0.0, round(sched_by[ym] / 1e8, 8)])
        rows = [x for x in rows if x[0] >= start and (x[1] > 0.5 or x[2] > 0.5)]
        rows.sort(key=lambda x: x[0])
        o["act"] = drop
        if not rows and mat < start:
            return o
        sched_prin = [d for d, p, _ in sched if p > 0]
        if nxt and nxt > issue and "E" not in flag and not any(abs((nxt - d).days) <= 5 for d in sched_prin):   # 容許假日順延
            o["odd"].append([code, _iso(nxt)])
        if "浮動" in last.get("rateType", ""):
            flag += "F"
        if how == "callable" or is_callable(last.get("call", "")):
            flag += "C"
        if len(amort) > 1:
            flag += "A"
        if any(x[3] == "R" for x in rows):
            flag += "X"
        o["est"] = "E" in flag
        bym = last_full if bal_of.get(last_full) is not None else hy[-1]   # 餘額取最新完整月份月底（該月有申報時）
        bal = bal_of[bym]
        o["bond"] = [code, last.get("name", ""), (inst_names or {}).get(code) or last.get("inst", ""),
                     "金融債" if code[0] == "G" else "公司債", cpn, freq, _iso(issue), _iso(mat),
                     round(amt / 1e8, 8), round((bal if bal is not None else amt) / 1e8, 8), bym, flag,
                     last.get("repayText", "")[:80]]
        o["rows"] = rows
        return o

    bonds, ev, unk, notes, diffs, odd = [], [], [], [], [], []
    act = {}                                   # ym → {"B": [額, 檔], "G": [...]}
    for code in sorted(snaps):
        try:
            o = one(code)
        except (ValueError, TypeError, ZeroDivisionError, KeyError, OverflowError) as e:
            notes.append(f"{code} 月報資料無法換算（{type(e).__name__}），未列入")
            continue
        if o["note"]:
            notes.append(o["note"])
        for ym, dv in o["act"].items():
            a = act.setdefault(ym, {"B": [0.0, 0], "G": [0.0, 0]})[code[0]]
            a[0] += dv
            a[1] += 1
        diffs += o["diffs"]
        if o["bond"] is None:
            continue
        odd += o["odd"]
        if o["est"]:
            unk.append(code)
        bi = len(bonds)
        bonds.append(o["bond"])
        ev += [[_iso(d), bi, round(p / 1e8, 8), round(i / 1e8, 8)] + ([f] if f else []) for d, p, i, f in o["rows"]]
    ev.sort(key=lambda x: (x[0], bonds[x[1]][0]))
    diffs.sort()
    actual = [[ym[:4] + "-" + ym[4:], round(act.get(ym, {}).get("B", [0, 0])[0] / 1e8, 8), act.get(ym, {}).get("B", [0, 0])[1],
               round(act.get(ym, {}).get("G", [0, 0])[0] / 1e8, 8), act.get(ym, {}).get("G", [0, 0])[1]] for ym in complete]
    meta = months[last_full].get("_meta", {})
    return {"bonds": bonds, "ev": ev, "actual": actual, "estimated": unk, "notes": notes, "diffs": diffs, "odd": odd,
            "updated": meta.get("fetched", ""), "lastMonth": last_full[:4] + "-" + last_full[4:]}
