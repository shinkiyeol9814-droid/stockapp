# -*- coding: utf-8 -*-
"""
pv_source.py — 태양광 스팟 가격 (PVinsights 주간) · 배치·앱 공용

PVinsights 첫 화면에 폴리실리콘 / 웨이퍼 / 셀 / 모듈 네 섹션이 주간 스팟으로
올라온다. 회원 전용 행은 숫자 대신 "Visit here for more…"가 들어오고, 우리가
쓰는 두 행(결정질 모듈 평균 · PV급 폴리실리콘 9N)은 **무료로 숫자가 나온다.**

⚠️ **DRAM·리튬과 결정적으로 다른 점: 값의 날짜를 페이지가 직접 말해 준다.**
각 섹션 마지막 줄에 `Last Update: 2026-11-25`가 있다. 그래서 리튬에서 겪은
"긁은 날 ≠ 값의 날짜"(lithium_source 머리말) 문제가 구조적으로 안 생긴다 —
긁은 날로 찍지 말고 **반드시 이 날짜로** 찍을 것.

⚠️ **주간이라 평일 대부분은 값이 그대로다.** DRAM과 같은 규칙으로 직전과 값이
같으면 점을 만들지 않는다(batch_macro._append_if_new 머리말). 부작용도 같다 —
마지막 점의 날짜가 며칠 머무는 게 정상이고, 그래서 화면은 '긁은 시각'(`at`)을
같이 적어 "무변동"과 "스크래핑이 죽음"을 구분한다.

## 품목명이 세대마다 바뀐다 — 그래서 사다리로 고른다
모듈 행의 이름은 주력 제품이 바뀔 때마다 갈린다(158 → 166 → 182 → 210mm).
그중 **'일반 결정질 모듈 평균'에 해당하는 행 하나**가 이름만 바꿔 계속 있다:

    Poly Silicon Solar Module (2014-12 ~ 2018-07)
      → Poly Solar Module      (2018-07 ~ 2023-03)
      → Poly Module            (2023-03 ~ 현재)

세 이름은 **겹치는 날이 하루도 없고**, 이어지는 자리의 값 차이가 각각
1.5% · 0.0%다(2026-11-29 실측, 234점). 월물이 갈리는 WTI(AGENTS.md)와 달리
같은 계열의 개명이라 그대로 이어 붙여도 된다. 사다리 순서대로 **처음 걸리는
하나만** 쓴다 — 동시에 두 개가 나오는 날이 없으므로 모호하지 않다.

## 과거 이력은 archive.org로 되짚었다 (1회성)
이 페이지는 '이번 주' 한 줄뿐이라 그냥 붙이면 DRAM처럼 몇 달간 빈 차트가 된다.
web.archive.org 스냅샷에 표가 그대로 남아 있고 **페이지 안에 데이터 날짜가
있어** 스냅샷 시각과 무관하게 정확히 찍힌다. `--backfill`로 다시 만들 수 있다.

⚠️ **동시에 여러 개로 받지 말 것.** 4개만 돌려도 archive.org가 막아 284건 중
263건이 조용히 실패한다(예외가 아니라 빈 응답이라 더 위험하다). 순차로 받으면
284건 중 282건이 들어온다(실측). 약 10분 걸리고, 어차피 1회성이다.
"""

import io
import re
import time
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import requests

KST = timezone(timedelta(hours=9))

URL = "http://pvinsights.com/"
_UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# 사다리 — 위에서부터 처음 걸리는 하나. 위 머리말의 개명 이력 그대로다.
MODULE_ITEMS = ("Poly Module", "Poly Solar Module", "Poly Silicon Solar Module")
POLY_ITEMS = ("PV Grade PolySilicon (9N/9N+)",)

# (키, 섹션 제목에 들어 있는 말, 품목 사다리)
_WANTED = (
    ("module", "Module", MODULE_ITEMS),
    ("poly", "PolySilicon", POLY_ITEMS),
)


def _sections(html: str) -> dict:
    """{'Module': {'date': date|None, 'rows': {품목: 평균가}}, 'PolySilicon': …}"""
    try:
        tables = pd.read_html(io.StringIO(html))
    except Exception:
        return {}
    out = {}
    for t in tables:
        # 가격표는 7열(품목·High·Low·Average·AvgChg·AvgChg%·AvgCNY)이고 첫 칸이 제목이다.
        if t.shape[1] < 6 or t.shape[0] < 3:
            continue
        head = str(t.iloc[0, 0])
        if "Spot Price" not in head:
            continue
        kind = next((k for _, k, _ in _WANTED if k in head), None)
        if kind is None:
            continue
        when = None
        for v in t.iloc[-1].tolist():
            m = re.search(r"Last Update:\s*(\d{4})-(\d{2})-(\d{2})", str(v))
            if m:
                when = date(*map(int, m.groups()))
                break
        rows = {}
        # 0행=제목, 1행=헤더, 마지막 행=단위/갱신일. 그 사이가 품목이다.
        for i in range(2, len(t) - 1):
            item = str(t.iloc[i, 0]).strip()
            avg = str(t.iloc[i, 3]).strip()
            # 회원 전용 행은 "Visit here for more…"가 들어온다 — 숫자만 받는다.
            if re.fullmatch(r"\d+(?:\.\d+)?", avg):
                rows[item] = float(avg)
        if rows:
            out[kind] = {"date": when, "rows": rows}
    return out


def _pick(section, ladder):
    if not section:
        return None
    rows = section["rows"]
    for name in ladder:
        if name in rows:
            return rows[name]
    return None


def parse(html: str) -> dict:
    """HTML → {'module': 값|None, 'module_date': date|None, 'poly': …, 'poly_date': …}"""
    sec = _sections(html)
    out = {}
    for key, kind, ladder in _WANTED:
        s = sec.get(kind)
        out[key] = _pick(s, ladder)
        out[key + "_date"] = s["date"] if s else None
    return out


def fetch_spot(timeout: int = 15, tries: int = 1) -> dict:
    """
    현재 주간 스팟. 실패는 예외로 올린다 — 호출부가 삼킬지 정한다.

    돌려주는 것: module(USD/Wp) · poly(USD/kg) · 각각의 값 날짜 · at(긁은 시각, KST).
    `at`은 DRAM과 같은 용도다 — 값이 안 바뀐 것과 스크래핑이 죽은 것을 화면에서 가른다.

    💡 `tries` — **접속 단계 실패(연결 시간 초과·거부)만** 쉬었다가 다시 시도한다.
    PVinsights는 GitHub 러너에서 가끔 접속이 20초 넘게 안 열린다(2026-12-17·12-21 두 번 연속,
    그 사이 12-18 실행은 정상). 한 번 막혔다고 매크로 배치 전체가 빨간불이 되지 않게
    배치는 3을 넘긴다. 앱 화면은 기다리게 하면 안 되므로 기본값 1(재시도 없음).
    HTTP 오류(4xx/5xx)나 파싱 실패는 재시도해도 같으므로 바로 올린다.
    """
    for attempt in range(1, max(1, tries) + 1):
        try:
            r = requests.get(URL, headers=_UA, timeout=timeout)
            break
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if attempt >= tries:
                raise
            time.sleep(15 * attempt)      # 15초, 30초 …
    r.raise_for_status()
    # 💡 200인데 **가격표가 아예 없는 페이지**(사이트 오류·점검 화면)는 접속 실패와 같게 본다.
    # 2026-12-29 04:42 KST 실행이 이런 페이지를 받아 '둘 다 못 읽음'으로 빨간불이 됐고,
    # 같은 날 아침 브라우저로 열면 "upstream connect error … remote connection failure"만 떴다.
    # 표 구조·품목명이 바뀐 경우는 'Spot Price' 제목은 남으므로 지금처럼 빨간불이다.
    if "Spot Price" not in r.text:
        raise requests.exceptions.ConnectionError(
            f"가격표 없는 페이지(HTTP {r.status_code}, {len(r.text)}자) — 사이트 오류·점검 화면으로 봄")
    out = parse(r.text)
    out["at"] = datetime.now(KST)
    return out


# ── archive.org 되짚기 (1회성) ──────────────────────────────────────────────
_CDX = "http://web.archive.org/cdx/search/cdx"


def backfill(since: str = "2014", verbose: bool = True) -> dict:
    """
    {'module': [[epoch_ms, 값], …], 'poly': […]} — 오래된 것부터.

    ⚠️ 순차로만 받는다(머리말 참고). 날짜는 **페이지가 말하는 값의 날짜**이고,
    스냅샷 시각은 쓰지 않는다 — 같은 주에 여러 번 찍힌 스냅샷은 같은 날짜로
    모여 자연히 하나가 된다.
    """
    s = requests.Session()
    s.headers.update(_UA)
    stamps = [row[0] for row in s.get(
        _CDX,
        params={"url": "pvinsights.com", "output": "json", "from": since,
                "to": str(date.today().year), "filter": "statuscode:200",
                "collapse": "timestamp:8", "fl": "timestamp"},
        timeout=90,
    ).json()[1:]]
    if verbose:
        print("[pv_source] 스냅샷 %d개" % len(stamps))

    got = {"module": {}, "poly": {}}
    bad = 0
    for n, ts in enumerate(stamps, 1):
        html = None
        for _ in range(3):
            try:
                r = s.get("http://web.archive.org/web/%sid_/%s" % (ts, URL), timeout=60)
                if r.status_code == 200:
                    html = r.text
                    break
            except requests.RequestException:
                pass
            time.sleep(3)
        if html is None:
            bad += 1
            continue
        d = parse(html)
        for key in ("module", "poly"):
            v, when = d.get(key), d.get(key + "_date")
            if v is not None and when is not None:
                got[key][when] = v
        if verbose and n % 40 == 0:
            print("[pv_source]   %d/%d (실패 %d)" % (n, len(stamps), bad))
        time.sleep(0.4)

    out = {}
    for key, by_date in got.items():
        rows = []
        for d in sorted(by_date):
            v = by_date[d]
            # 값이 그대로인 날은 점을 만들지 않는다 — 쌓는 쪽과 같은 규칙
            # (batch_macro._append_if_new). 그래야 화면의 전일대비가 0%로 묻히지 않는다.
            if rows and rows[-1][1] == v:
                continue
            rows.append([int(datetime(d.year, d.month, d.day,
                                      tzinfo=timezone.utc).timestamp() * 1000), v])
        out[key] = rows
        if verbose and rows:
            f = datetime.fromtimestamp(rows[0][0] / 1000, timezone.utc).date()
            l = datetime.fromtimestamp(rows[-1][0] / 1000, timezone.utc).date()
            print("[pv_source] %s: %d점  %s ~ %s  %s → %s"
                  % (key, len(rows), f, l, rows[0][1], rows[-1][1]))
    if verbose and bad:
        print("[pv_source] 못 받은 스냅샷 %d개" % bad)
    return out


if __name__ == "__main__":
    import argparse
    import json
    import os
    import sys

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true",
                    help="archive.org로 과거 이력을 다시 만들어 캐시 파일에 쓴다(약 10분)")
    ap.add_argument("--since", default="2014")
    a = ap.parse_args()

    if a.backfill:
        out = backfill(a.since)
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "macro")
        os.makedirs(here, exist_ok=True)
        for key, name in (("module", "pv_module_cache.json"),
                          ("poly", "pv_poly_cache.json")):
            if out.get(key):
                with open(os.path.join(here, name), "w", encoding="utf-8") as f:
                    json.dump(out[key], f)
                print("[pv_source] %s 저장 %d점" % (name, len(out[key])))
    else:
        d = fetch_spot()
        print("모듈       %s USD/Wp  (%s)" % (d["module"], d["module_date"]))
        print("폴리실리콘 %s USD/kg  (%s)" % (d["poly"], d["poly_date"]))
        print("긁은 시각  %s" % d["at"].strftime("%Y-%m-%d %H:%M:%S"))
