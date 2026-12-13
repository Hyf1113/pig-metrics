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


def parse_brief(title: str, raw_text: str) -> dict:
    text = clean(raw_text)
    rec: dict = {}

    m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", title) or \
        re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", text)
    if m:
        rec["year"], rec["month"] = int(m.group(1)), int(m.group(2))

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

def fetch_price() -> dict | None:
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

    ensure_len(company, month)
    idx = month - 1
    changed = False
    for field in ("vol", "rev", "price", "yoy"):
        if rec.get(field) is not None:
            if field == "yoy":
                company["yoy"] = rec[field]
            else:
                company[field][idx] = rec[field]
            changed = True

    vols = company["vol"][:month]
    revs = company["rev"][:month]
    if len(vols) == month and all(v is not None for v in vols):
        company["cumVol"] = round(sum(vols), 2)
    if len(revs) == month and all(v is not None for v in revs):
        company["cumRev"] = round(sum(revs), 2)

    data["period"] = f"{year}-{month:02d}"
    return changed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10, help="回看公告的天数")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    data = json.loads(DATA_FILE.read_text("utf-8"))
    end = dt.date.today()
    begin = end - dt.timedelta(days=args.days)
    print(f"[info] 检索 {begin} ~ {end} 的销售简报")

    announcements = search_announcements(begin, end)
    known = {c["code"] for c in data["companies"]}
    announcements = [
        a for a in announcements
        if a["code"] in known or "猪" in a["title"]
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
        if old.get("price") and old.get("date") != price["date"]:
            price["changePct"] = round((price["price"] / old["price"] - 1) * 100, 2)
        elif old.get("date") == price["date"] and old.get("changePct") is not None:
            price["changePct"] = old["changePct"]
        market["spotPrice"] = price
        print(f"[info] 猪价 {price['date']} {price['price']} 元/公斤")
    else:
        print("[warn] 未获取到新的猪价，保留原值")

    data["updatedAt"] = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="minutes")
    data["announcements"] = announcements[:30]

    if args.dry_run:
        print(f"[dry-run] 解析成功 {parsed} 条，未写回文件")
        return 0

    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
    print(f"[done] 已写入 {DATA_FILE}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
