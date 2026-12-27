# -*- coding: utf-8 -*-
"""
sp500_source.py — S&P 500 PER·PBR (블랙록 iShares IVV 상품 페이지, 일별)

원래 소스였던 multpl.com이 2026-11-24부터 서버째 접속을 거부해(러너·국내 모두
Connection refused) 옮겼다. 후보를 실측한 결과(2026-12-27):

  네이버 증권   지수(.INX)에는 항목이 없고 SPY는 PER·PBR이 "N/A"
  야후          SPY PBR이 1.72로 깨져 있다
  WSJ·worldperatio  PER만 있다
  SSGA(SPY)     PER 22.32 · PBR 4.98 — 둘 다 있으나 과거 스냅샷이 적다
  **iShares(IVV)**  PER 27.36 · PBR 5.39, 값의 날짜까지 준다. 과거 스냅샷이 2014년부터 거의 매달

⚠️ **multpl 값과 이어 붙이지 말 것 — 정의가 다르다.** iShares PER은 종목별 PER(최근
회계연도 이익, 적자 종목 제외)을 모은 값이라 지수 전체 이익으로 나누는 multpl보다 높게
나온다(같은 무렵 27대 vs 25대). 그래서 이력을 통째로 IVV로 다시 만들었다.

과거 이력은 web.archive.org 스냅샷으로 되짚었다(`--backfill`, 1회성, 달마다 하나쯤).
페이지가 값의 날짜를 말해 주므로 스냅샷 시각과 무관하게 그 날짜로 찍는다. 동시에
여러 개로 받으면 archive.org가 막고(pv_source.py 머리말), 순차라도 쉬지 않고 받으면
스무 건쯤에서 끊는다.
"""
import html
import re
import time
from datetime import date, datetime, timezone

import requests

URL = "https://www.ishares.com/us/products/239726/ishares-core-sp-500-etf"
_UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
# 이 날짜 앞의 값은 버린다 — 블랙록이 2014년 하반기에 계산 방식을 바꿔 PBR이
# 4.55(6월) → 2.82(12월)로 끊긴다(같은 기간 지수는 올랐다).
SINCE = date(2014, 12, 1)

_DATE = r"(\d{1,2}-[A-Z][a-z]{2}-\d{4}|[A-Z][a-z]{2} \d{1,2}, \d{4})"
_NUM = r"(\d{1,3}\.\d{1,2})"
_LABEL = {"per": "P/E Ratio", "pbr": "P/B Ratio"}
_RANGE = {"per": (5, 80), "pbr": (1, 15)}      # 벗어나면 다른 칸을 집은 것


def _text(page: str) -> str:
    t = re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))


def _to_date(s: str) -> date:
    return datetime.strptime(s, "%d-%b-%Y" if "-" in s else "%b %d, %Y").date()


def parse(page: str) -> dict:
    """{"per": (date, 값), "pbr": (date, 값)} — 못 찾은 항목은 뺀다.

    글자 순서가 시기마다 다르다: 지금은 `P/E Ratio 27.36 as of Dec 24, 2026`,
    예전엔 `P/E Ratio (설명문) as of 11-Aug-2016 20.07`."""
    t = _text(page)
    out = {}
    for key, label in _LABEL.items():
        m = re.search(rf"{label} {_NUM} as of {_DATE}", t)
        if m:
            v, d = m.group(1), m.group(2)
        else:
            m = re.search(rf"{label} (?:(?!P/[EB] Ratio ).){{0,700}}?as of {_DATE} {_NUM}(?!\d|%)", t)
            if not m:
                continue
            d, v = m.group(1), m.group(2)
        lo, hi = _RANGE[key]
        if lo <= float(v) <= hi:
            out[key] = (_to_date(d), float(v))
    return out


def fetch(timeout: int = 30) -> dict:
    """현재 값. 두 번 시도하고, 그래도 안 되면 예외를 올린다."""
    last = None
    for i in range(2):
        try:
            r = requests.get(URL, headers=_UA, timeout=timeout)
            r.raise_for_status()
            got = parse(r.text)
            if len(got) == len(_LABEL):
                return got
            last = ValueError(f"페이지에서 PER·PBR을 못 찾음 (찾은 것: {sorted(got)}, {len(r.text)}자)")
        except requests.RequestException as e:
            last = e
        time.sleep(3)
    raise last


def _ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)


def to_series(points) -> dict:
    """parse() 결과 여러 개 → {"per": [[epoch_ms, 값], …], "pbr": …} (오래된 것부터)."""
    by = {k: {} for k in _LABEL}
    for p in points:
        for k, (d, v) in p.items():
            if d >= SINCE:
                by[k][_ms(d)] = v
    return {k: [[ts, rows[ts]] for ts in sorted(rows)] for k, rows in by.items() if rows}


def backfill() -> dict:
    """archive.org 스냅샷을 달마다 하나씩 받아 과거 이력을 만든다(30분 이상)."""
    cdx = requests.get("https://web.archive.org/cdx/search/cdx", timeout=60, params={
        "url": URL.split("://www.")[1], "fl": "timestamp", "filter": "statuscode:200",
        "collapse": "timestamp:6", "from": SINCE.year}).text.split()
    pts = []
    for ts in cdx:
        for i in range(4):
            try:
                r = requests.get(f"https://web.archive.org/web/{ts}id_/{URL}", timeout=60)
                got = parse(r.text) if r.ok else {}
                if got:
                    pts.append(got)
                    break
            except requests.RequestException:
                pass
            time.sleep(15 * 2 ** i)     # 막히면 한동안 계속 끊는다 — 길게 쉬어야 풀린다
        else:
            print(f"[sp500] {ts}: 못 읽음")
        time.sleep(5)
    return to_series(pts)


if __name__ == "__main__":
    import json
    import os
    import sys
    if "--backfill" in sys.argv:
        out = backfill()
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "macro", "sp500_val.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(out, f, separators=(",", ":"))
        print({k: len(v) for k, v in out.items()})
    else:
        print(fetch())
