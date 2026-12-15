#!/usr/bin/env python3
"""每日更新 data.json。

数据来源：
  1. 巨潮资讯网公告接口（月度生猪销售简报）——结构化、可长期依赖
  2. 搜猪网首页的全国瘦肉型猪出栏均价——日度行情，站点改版时自动跳过

用法：
  python scripts/update_data.py --days 10 --dry-run
  python scripts/update_data.py --days 10

只有成功解析出的字段才会被覆盖，解析失败时保留旧值，不会写入猜测数据。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import re
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_FILE = ROOT / "data.json"
CACHE_DIR = Path(tempfile.gettempdir()) / "pig_brief_cache"

CNINFO_QUERY = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_STATIC = "https://static.cninfo.com.cn/"
PRICE_PAGE = "https://www.soozhu.com/"
CVONET_LIST = "http://www.cvonet.com/price/"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
TITLE_KEYS = ("销售简报", "销售情况", "经营数据", "主产品销售", "销售数据")

NUM = r"([0-9][0-9,]*(?:\.[0-9]+)?)"


# ---------------------------------------------------------------- HTTP

def http_get(url: str, data: bytes | None = None, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/html, */*",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Referer": "http://www.cninfo.com.cn/",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def decode(raw: bytes) -> str:
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


# ---------------------------------------------------------------- 公告检索

def search_announcements(begin: dt.date, end: dt.date) -> list[dict]:
    found: dict[str, dict] = {}
    for column in ("szse", "sse"):
        for keyword in ("生猪销售", "销售简报", "养殖业务"):
            payload = urllib.parse.urlencode({
                "pageNum": "1", "pageSize": "50", "column": column,
                "tabName": "fulltext", "plate": "", "stock": "",
                "searchkey": keyword, "seDate": f"{begin}~{end}",
                "tdate": "", "type": "", "isHLtitle": "true",
            }).encode()
            try:
                body = json.loads(decode(http_get(CNINFO_QUERY, payload)))
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] 公告查询失败 {column}/{keyword}: {exc}")
                continue
            for item in body.get("announcements") or []:
                title = re.sub(r"<[^>]+>", "", item.get("announcementTitle") or "")
                if not any(k in title for k in TITLE_KEYS):
                    continue
                adj = item.get("adjunctUrl") or ""
                if not adj:
                    continue
                url = CNINFO_STATIC + adj.lstrip("/")
                found[url] = {
                    "code": item.get("secCode") or "",
                    "name": item.get("secName") or "",
                    "title": title,
                    "url": url,
                    "date": dt.datetime.fromtimestamp(
                        (item.get("announcementTime") or 0) / 1000
                    ).strftime("%Y-%m-%d"),
                }
    return sorted(found.values(), key=lambda x: x["date"], reverse=True)


# ---------------------------------------------------------------- PDF 解析

def pdf_text(url: str) -> str:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.md5(url.encode()).hexdigest()
    cached = CACHE_DIR / f"{key}.txt"
    if cached.exists():
        return cached.read_text("utf-8")
    import pdfplumber  # 延迟导入：无新公告时无需安装
    raw = http_get(url)
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    cached.write_text(text, "utf-8")
    return text


def clean(text: str) -> str:
    # PDF 常把词语拆到两行（如“销售收/入”），这里直接拼接再压缩空格
    return re.sub(r"[ \u3000]+", " ", text.replace("\n", ""))


def first_float(pattern: str, text: str) -> float | None:
    m = re.search(pattern, text)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def search_float(pattern: str, text: str) -> tuple[float | None, int]:
    m = re.search(pattern, text)
    if not m:
        return None, -1
    try:
        return float(m.group(1).replace(",", "")), m.start()
    except ValueError:
        return None, -1


def parse_monthly_table(text: str) -> dict[int, dict[int, tuple[float, float, float]]]:
    """解析“当月 累计”成对出现的月度表格，并用累计列校验，防止列序误读。

    形如：2026年10 月 27.77 347.96 3.92 47.69 10.11
    → 当月销量、累计销量、当月收入、累计收入、当月均价。
    """
    # PDF 表格行常被拼成“12.712026年2月”，在年份前补空格便于切分
    norm = re.sub(r"(?<=[0-9])(20\d{2}\s*年\s*\d{1,2}\s*月)", r" \1", text)
    pattern = re.compile(
        r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s+"
        r"((?:[0-9][0-9,]*(?:\.[0-9]+)?\s+){4}[0-9][0-9,]*(?:\.[0-9]+)?)")
    raw: dict[int, dict[int, list[float]]] = {}
    for m in pattern.finditer(norm):
        year, month = int(m.group(1)), int(m.group(2))
        nums = [float(x.replace(",", "")) for x in m.group(3).split()]
        if len(nums) != 5:
            continue
        vol, cumvol, rev, cumrev, price = nums
        price = round(price, 2)
        nums[4] = price
        if not (1 <= month <= 12 and 0 < vol < 1e5 and 0 < rev < 1e4 and 1 < price < 100):
            continue
        if cumvol + 0.05 < vol or cumrev + 0.05 < rev:
            continue
        raw.setdefault(year, {})[month] = nums

    valid: dict[int, dict[int, tuple[float, float, float]]] = {}
    for year, months in raw.items():
        if len(months) < 2:
            continue
        ok, prev_cv, prev_cr = True, 0.0, 0.0
        for mo in sorted(months):
            v, cv, r, cr, _ = months[mo]
            if abs(prev_cv + v - cv) > 0.15 or abs(prev_cr + r - cr) > 0.2:
                ok = False
                break
            prev_cv, prev_cr = cv, cr
        if ok:
            # 收入单位可能为亿元或万元，按量级归一到亿元
            revs = [months[mo][2] for mo in months]
            scale = 10000.0 if max(revs) > 500 else 1.0
            valid[year] = {
                mo: (months[mo][0], round(months[mo][2] / scale, 2), months[mo][4])
                for mo in months
            }
    return valid


def parse_brief(title: str, raw_text: str) -> dict:
    text = clean(raw_text)
    rec: dict = {}

    m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", title) or \
        re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", text)
    if m:
        rec["year"], rec["month"] = int(m.group(1)), int(m.group(2))

    table = parse_monthly_table(text)
    if table:
        rec["table"] = table

    vol, vol_pos = None, -1
    for pat in (
        r"(?<!累计)商品肥猪销(?:售)?(?:数量|量)(?:为)?[^0-9]{0,10}?" + NUM + r"\s*万头",
        r"(?<!累计)销售(?:商品猪|生猪|肉猪|商品肥猪|生猪产品)[^0-9]{0,20}?" + NUM + r"\s*万头",
        r"(?<!累计)生猪销(?:售)?量[^0-9]{0,8}?" + NUM + r"\s*万头",
        r"(?<!累计)共销售生猪[^0-9]{0,8}?" + NUM + r"\s*万头",
    ):
        vol, vol_pos = search_float(pat, text)
        if vol:
            break
    if not vol:
        # 华统等按“头”披露，如：生猪销售数量155,742头
        m = re.search(r"生猪销(?:售)?数量\s*([0-9][0-9,]*)\s*头", text)
        if m:
            vol = round(float(m.group(1).replace(",", "")) / 10000, 2)
            vol_pos = m.start()
    if not vol:
        # 巨星等表头写法：商品肥猪 25.72 -44.39
        m = re.search(r"商品肥猪\s+([0-9]+(?:\.[0-9]+)?)\s+([+-]?[0-9]+(?:\.[0-9]+)?)", text)
        if m:
            vol = float(m.group(1))
            vol_pos = m.start()
            rec["yoy"] = float(m.group(2))
    if vol:
        rec["vol"] = vol
        # 只在本月销量之后的窗口里找收入和均价，避免命中累计列或其它业务
        window = text[max(0, vol_pos - 30): vol_pos + 260]
    else:
        window = text

    for m in re.finditer(r"(累计)?(?:销售)?收入(?:合计)?[^0-9]{0,20}?" + NUM + r"\s*(亿元|万元)", window):
        if m.group(1):  # 跳过“累计销售收入”
            continue
        value = float(m.group(2).replace(",", ""))
        rec["rev"] = round(value if m.group(3) == "亿元" else value / 10000, 2)
        break

    price = first_float(r"商品肥猪(?:销售)?均价(?:为)?[^0-9]{0,8}?" + NUM + r"\s*元", window)
    if price is None:
        price = first_float(
            r"(?:商品猪|毛猪|肥猪)?(?:销售)?(?:均价|销价|销售价格)[^0-9]{0,8}?" + NUM + r"\s*元\s*/\s*(?:公斤|kg)",
            window)
    if price:
        rec["price"] = price

    # 表格数据经过累计列校验，可信度最高，仅用于补全文本未解析出的字段
    year, month = rec.get("year"), rec.get("month")
    if table and year and month in table.get(year, {}):
        tv, tr, tp = table[year][month]
        for field, val in (("vol", tv), ("rev", tr), ("price", tp)):
            if rec.get(field) is None:
                rec[field] = val

    # 累计值（如“1-11月累计销售生猪…”），用于跨月汇总
    m = re.search(r"累计销售(?:生猪|商品猪|肉猪|商品肥猪)[^0-9]{0,6}?" + NUM + r"\s*万头", text)
    if m:
        rec["cumVol"] = round(float(m.group(1).replace(",", "")), 2)
    m = re.search(r"累计销售(?:收入|金额)[^0-9]{0,6}?" + NUM + r"\s*(亿元|万元)", text)
    if m:
        value = float(m.group(1).replace(",", ""))
        rec["cumRev"] = round(value if m.group(2) == "亿元" else value / 10000, 2)

    # 同比只在该月销量所在的同一句里解析，避免误取累计同比
    if vol:
        for sentence in re.split(r"[。\n]", text):
            if f"{vol:g}" not in sentence.replace(",", "") or "同比" not in sentence:
                continue
            y = re.search(
                r"同比(?:变动)?[^0-9]{0,16}?(上升|增加|增长|下降|减少|下滑|回落|升|降)?\s*"
                r"([+-]?[0-9]+(?:\.[0-9]+)?)\s*%", sentence)
            if y:
                value = float(y.group(2))
                if y.group(1) in ("下降", "减少", "下滑", "回落", "降"):
                    value = -abs(value)
                rec["yoy"] = value
            break
    return rec


# ---------------------------------------------------------------- 价格

def fetch_cvonet_price() -> dict | None:
    """现代畜牧网每日《全国生猪市场价格日报》，含生猪最低/最高/均价与前日均价。"""
    today = dt.date.today()
    try:
        html = decode(http_get(CVONET_LIST))
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] cvonet 列表抓取失败: {exc}")
        return None
    links = re.findall(
        r'href="(/price/detail/\d+\.html)"[^>]*>\s*(20\d{2})年(\d{1,2})月(\d{1,2})日全国生猪市场价格日报',
        html)
    best = None
    for href, y, mo, d in links:
        try:
            day = dt.date(int(y), int(mo), int(d))
        except ValueError:
            continue
        if day <= today and (today - day).days <= 10:
            if best is None or day > best[0]:
                best = (day, href)
    if not best:
        return None
    day, href = best
    try:
        detail = clean(re.sub(r"<[^>]+>", " ", decode(http_get("http://www.cvonet.com" + href))))
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] cvonet 日报抓取失败: {exc}")
        return None
    m = re.search(
        r"生猪（元/公斤）\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([+-]?[0-9.]+)",
        detail)
    if not m:
        return None
    low, high, avg, prev = (float(m.group(i)) for i in range(1, 5))
    change = float(m.group(5))
    return {
        "date": day.isoformat(),
        "price": avg,
        "low": low,
        "high": high,
        "prev": prev,
        "change": change,
        "changePct": round((avg / prev - 1) * 100, 2) if prev else None,
        "unit": "元/公斤",
        "source": "现代畜牧网",
        "stale": (today - day).days > 3,
    }


def fetch_soozhu_price() -> dict | None:
    try:
        text = clean(re.sub(r"<[^>]+>", " ", decode(http_get(PRICE_PAGE))))
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 猪价页面抓取失败: {exc}")
        return None
    today = dt.date.today()
    best = None
    for mon, day, price in re.findall(
            r"(\d{1,2})月(\d{1,2})日[^0-9]{0,12}?"
            r"(?:今日全国瘦肉型猪出栏均价|全国瘦肉型猪出栏均价)[^0-9]{0,4}?([0-9]+(?:\.[0-9]+)?)\s*元\s*/\s*公斤",
            text):
        try:
            d = dt.date(today.year, int(mon), int(day))
        except ValueError:
            continue
        if d > today:
            d = d.replace(year=d.year - 1)
        if (today - d).days > 45:
            continue
        if best is None or d > best[0]:
            best = (d, float(price))
    if not best:
        return None
    return {
        "date": best[0].isoformat(),
        "price": best[1],
        "unit": "元/公斤",
        "source": "搜猪网",
        "stale": (today - best[0]).days > 3,
    }


def fetch_price() -> dict | None:
    return fetch_cvonet_price() or fetch_soozhu_price()


def fetch_cvonet_kind(title_kw: str, row_label: str) -> dict | None:
    """抓取现代畜牧网其它品种每日价格日报（肉牛/肉羊等）。"""
    today = dt.date.today()
    try:
        html = decode(http_get(CVONET_LIST))
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] cvonet 列表抓取失败: {exc}")
        return None
    links = re.findall(
        r'href="(/price/detail/\d+\.html)"[^>]*>\s*(20\d{2})年(\d{1,2})月(\d{1,2})日[^<]{0,12}?'
        + re.escape(title_kw), html)
    best = None
    for href, y, mo, d in links:
        try:
            day = dt.date(int(y), int(mo), int(d))
        except ValueError:
            continue
        if day <= today and (today - day).days <= 10:
            if best is None or day > best[0]:
                best = (day, href)
    if not best:
        return None
    day, href = best
    try:
        detail = clean(re.sub(r"<[^>]+>", " ", decode(http_get("http://www.cvonet.com" + href))))
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] cvonet 日报抓取失败: {exc}")
        return None
    m = re.search(
        re.escape(row_label) + r"\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([+-]?[0-9.]+)",
        detail)
    if not m:
        return None
    low, high, avg, prev = (float(m.group(i)) for i in range(1, 5))
    change = float(m.group(5))
    return {
        "date": day.isoformat(),
        "price": avg,
        "low": low,
        "high": high,
        "prev": prev,
        "change": change,
        "changePct": round((avg / prev - 1) * 100, 2) if prev else None,
        "unit": "元/公斤",
        "source": "现代畜牧网",
        "stale": (today - day).days > 3,
    }


# ---------------------------------------------------------------- 牛羊鸡

CHICKEN_SLICES = {
    "300498": ("鸡产品销售情况", ("肉猪销售情况", "二、")),
    "300761": ("肉鸡销售情况汇总", ("肉猪销售情况汇总", "（二）")),
    "002982": ("销售情况汇总", ("三、特别提示",)),
}


def parse_chicken_brief(code: str, text: str) -> dict[int, dict[int, tuple[float, float, float]]]:
    t = clean(text)
    start, ends = CHICKEN_SLICES.get(code, ("", ()))
    if start:
        a = t.find(start)
        if a < 0:
            a = 0
        cand = [t.find(k, a + 5) for k in ends]
        cand = [x for x in cand if x > 0]
        b = min(cand) if cand else len(t)
        t = t[a:b]
    t = re.sub(r"[\u4e00-\u9fa5]{2,20}股份有限公司", " ", t)
    return parse_monthly_table(t)


def update_species(data: dict, all_announcements: list[dict]) -> None:
    """更新牛/羊/鸡分类：日度行业价 + 鸡/牛公司月度简报。"""
    cats = data.get("categories") or {}
    year = str(data.get("year") or "2026")

    # 牛、羊日度价格
    for key, kw, row in (
        ("cattle", "肉牛市场价格日报", "活牛（元/公斤）"),
        ("sheep", "肉羊市场价格日报", "活羊（元/公斤）"),
    ):
        cat = cats.get(key)
        if not cat:
            continue
        spot = fetch_cvonet_kind(kw, row)
        if spot:
            cat.setdefault("market", {})["spotPrice"] = spot
            print(f"[info] {cat['name']}价 {spot['date']} {spot['price']} 元/公斤")

    # 鸡：温氏/立华/湘佳 最新销售简报（含全年月度表）
    chicken = cats.get("chicken")
    if chicken:
        by_code = {c["code"]: c for c in chicken.get("companies", [])}
        for ann in sorted(all_announcements, key=lambda x: x.get("date", "")):
            code = ann["code"]
            if code not in by_code:
                continue
            title = ann["title"]
            if not any(k in title for k in ("销售", "主产品")):
                continue
            try:
                text = pdf_text(ann["url"])
                tb = parse_chicken_brief(code, text)
                rows = tb.get(int(year), {})
                if not rows:
                    continue
                company = by_code[code]
                max_m = max(rows)
                ensure_len(company, max_m)
                for mo, (v, r, p) in rows.items():
                    company["vol"][mo - 1] = v
                    company["rev"][mo - 1] = r
                    company["price"][mo - 1] = p
                m = re.search(r"同比变动分别为([+-]?[\d.]+)%", clean(text))
                if m:
                    company["yoy"] = float(m.group(1))
                vols = company["vol"]
                if all(v is not None for v in vols):
                    company["cumVol"] = round(sum(vols), 2)
                revs = company["rev"]
                if all(r is not None for r in revs):
                    company["cumRev"] = round(sum(revs), 2)
                print(f"  ✓ 鸡 {company['name']} {title} -> 最新月 vol={company['vol'][max_m-1]}")
            except Exception as exc:  # noqa: BLE001
                print(f"  ! 鸡 {ann['name']} {title} 解析失败: {exc}")

    # 牛：天山生物月度活畜简报
    cattle = cats.get("cattle")
    if cattle:
        ts = next((c for c in cattle.get("companies", []) if c["code"] == "300313"), None)
        if ts:
            latest = None
            for ann in sorted(all_announcements, key=lambda x: x.get("date", "")):
                if ann["code"] == "300313" and "活畜销售" in ann["title"]:
                    latest = ann
            if latest:
                try:
                    t = clean(pdf_text(latest["url"]))
                    m = re.search(
                        r"销售活畜\s*([0-9,]+)\s*头[^0-9]*?销售收入\s*([0-9,\.]+)\s*万元", t)
                    ym = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", latest["title"] + t)
                    if m and ym and ym.group(1) == year:
                        mo = int(ym.group(2))
                        ensure_len(ts, mo)
                        ts["vol"][mo - 1] = float(m.group(1).replace(",", ""))
                        ts["rev"][mo - 1] = float(m.group(2).replace(",", ""))
                        ym2 = re.search(r"销量同比(减少|增加)([\d.]+)%", t)
                        if ym2:
                            ts["yoy"] = (-1 if ym2.group(1) == "减少" else 1) * float(ym2.group(2))
                        vols = [v for v in ts["vol"] if v is not None]
                        revs = [r for r in ts["rev"] if r is not None]
                        ts["cumVol"] = round(sum(vols), 0)
                        ts["cumRev"] = round(sum(revs), 2)
                        print(f"  ✓ 牛 天山生物 {latest['title']} -> vol={ts['vol'][mo-1]} 头")
                except Exception as exc:  # noqa: BLE001
                    print(f"  ! 牛 天山生物解析失败: {exc}")


# ---------------------------------------------------------------- 写回

def ensure_len(company: dict, length: int) -> None:
    for field in ("vol", "rev", "price"):
        arr = company.setdefault(field, [])
        while len(arr) < length:
            arr.append(None)


def upsert(data: dict, ann: dict, rec: dict) -> bool:
    year, month = rec.get("year"), rec.get("month")
    if not year or not month:
        return False
    if year != data.get("year"):
        if year > (data.get("year") or 0):
            data["year"] = year
            for c in data["companies"]:
                c["vol"], c["rev"], c["price"] = [], [], []

    code = ann["code"]
    company = next((c for c in data["companies"] if c["code"] == code), None)
    if company is None:
        if "vol" not in rec:
            return False
        company = {
            "code": code, "name": ann["name"], "vol": [], "rev": [], "price": [],
            "yoy": None, "cumVol": None, "cumRev": None,
            "cal": "自动抓取，口径待确认", "note": "", "auto": True,
        }
        data["companies"].append(company)

    table = rec.get("table") or {}
    max_month = max([month] + list(table.get(year, {}).keys()))
    ensure_len(company, max_month)
    idx = month - 1
    changed = False
    for field in ("vol", "rev", "price", "yoy"):
        if rec.get(field) is not None:
            if field == "yoy":
                company["yoy"] = rec[field]
            else:
                company[field][idx] = rec[field]
            changed = True

    # 用已验证的月度表补齐历史空缺（不覆盖已有值）；若表格口径与正文当月值不一致
    # （如正文为生猪合计、表格仅商品猪），则不补历史，避免序列口径混杂
    table_month = table.get(year, {}).get(month)
    consistent = not table_month or rec.get("vol") is None or abs(float(rec["vol"]) - table_month[0]) < 0.02
    if consistent:
        for mo, (tv, tr, tp) in table.get(year, {}).items():
            for field, val in (("vol", tv), ("rev", tr), ("price", tp)):
                arr = company[field]
                if val is not None and arr[mo - 1] is None:
                    arr[mo - 1] = val
                    changed = True

    if changed:
        # 新的正式月份数据已到，清掉此前的占位标注
        if company.get("period"):
            company.pop("period", None)
        note = company.get("note") or ""
        if "10月数据" in note or note.startswith("仅披露"):
            company["note"] = ""

    vols = company["vol"]
    revs = company["rev"]
    if rec.get("cumVol") is not None:
        company["cumVol"] = rec["cumVol"]
    elif vols and all(v is not None for v in vols):
        company["cumVol"] = round(sum(vols), 2)
    if rec.get("cumRev") is not None:
        company["cumRev"] = rec["cumRev"]
    elif revs and all(v is not None for v in revs):
        company["cumRev"] = round(sum(revs), 2)

    data["period"] = f"{year}-{month:02d}"
    return changed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10, help="回看公告的天数")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    raw = json.loads(DATA_FILE.read_text("utf-8"))
    categories = raw.get("categories") or {}
    if categories:
        pig_cat = categories.get("pig") or {}
        data = {
            "year": raw.get("year"), "period": raw.get("period"),
            "updatedAt": raw.get("updatedAt"), "sourceNote": raw.get("sourceNote"),
            "alerts": raw.get("alerts") or {},
            "market": pig_cat.get("market") or {},
            "companies": pig_cat.get("companies") or [],
            "announcements": pig_cat.get("announcements") or [],
            "categories": categories,
        }
    else:
        data = raw

    end = dt.date.today()
    begin = end - dt.timedelta(days=args.days)
    print(f"[info] 检索 {begin} ~ {end} 的销售简报")

    all_announcements = search_announcements(begin, end)
    announcements = all_announcements
    known = {c["code"] for c in data["companies"]}
    announcements = [
        a for a in announcements
        if (a["code"] in known or "猪" in a["title"])
        and not ("鸡" in a["title"] and "生猪" not in a["title"])
    ]
    print(f"[info] 命中公告 {len(announcements)} 条")

    parsed = 0
    for ann in announcements:
        try:
            text = pdf_text(ann["url"])
            rec = parse_brief(ann["title"], text)
            if upsert(data, ann, rec):
                parsed += 1
                print(f"  ✓ {ann['name']} {ann['title']} -> "
                      f"vol={rec.get('vol')} rev={rec.get('rev')} price={rec.get('price')}")
            else:
                print(f"  · {ann['name']} {ann['title']} 未解析到关键字段")
        except Exception as exc:  # noqa: BLE001
            print(f"  ! {ann['name']} {ann['title']} 解析失败: {exc}")

    price = fetch_price()
    if price:
        market = data.setdefault("market", {})
        old = market.get("spotPrice") or {}
        if price.get("changePct") is None:
            if old.get("price") and old.get("date") != price["date"]:
                price["changePct"] = round((price["price"] / old["price"] - 1) * 100, 2)
            elif old.get("date") == price["date"] and old.get("changePct") is not None:
                price["changePct"] = old["changePct"]
        market["spotPrice"] = price
        print(f"[info] 猪价 {price['date']} {price['price']} 元/公斤（{price.get('source')}）")
    else:
        print("[warn] 未获取到新的猪价，保留原值")

    # 预警配置：整数关口由页面按最新价动态定位，趋势预警看连续 trendMonths 个月
    alerts = data.setdefault("alerts", {})
    alerts.pop("priceThresholds", None)
    alerts.setdefault("trendMonths", 3)
    alerts.setdefault("unit", "元/公斤")

    data["updatedAt"] = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="minutes")
    data["announcements"] = announcements[:30]

    # 组装 v2 多品类结构
    cats = data.pop("categories", {}) or {}
    pig_cat = cats.get("pig") or {
        "id": "pig", "name": "猪", "en": "PIG",
        "volUnit": "万头", "revUnit": "亿元", "priceUnit": "元/公斤", "verb": "出栏",
        "coverageNote": "", "lede": "",
    }
    pig_cat.update({
        "market": data.get("market", {}),
        "companies": data["companies"],
        "announcements": data["announcements"],
    })
    cats["pig"] = pig_cat
    out = {
        "schemaVersion": 3,
        "year": data.get("year"),
        "period": data.get("period"),
        "updatedAt": data["updatedAt"],
        "sourceNote": data.get("sourceNote", ""),
        "alerts": data.get("alerts", {}),
        "categories": cats,
    }
    update_species(out, all_announcements)

    if args.dry_run:
        print(f"[dry-run] 解析成功 {parsed} 条，未写回文件")
        return 0

    DATA_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", "utf-8")
    print(f"[done] 已写入 {DATA_FILE}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
