"""
value_screen.py — 저평가 종목 고르기 (거래급증 탭의 '저평가' 화면). 수집(배치)과 거르는 규칙(배치·앱 공용).

상장 종목을 네 단계로 거른 뒤 점수 순으로 보여 준다. 규칙은 전부 screen() 하나에 있고 앱이 그 자리에서
다시 계산하므로, 화면에서 기준을 바꾸면 바로 결과가 바뀐다. 배치는 재료(지표)만 모은다.

━━ 단계 ━━
  1 위험·거래   거래정지 · 관리종목 · 투자주의환기 · 스팩 · 리츠 · 거래가 거의 없는 곳 · 재무가 없거나 묵은 곳
  2 저평가     이익(PER) · 현금(PCR = 시총 ÷ 영업현금흐름) · 재산(PBR)을 같은 업종 흑자 기업의 중앙값과 견준다
  3 함정       줄어드는 이익 · 반짝 이익 · 영업 밖 이익 · 현금이 안 들어오는 이익 · 많은 빚 · 지주사
  4 기본 체력   최근 3년 영업흑자 · 시가총액 · 거래대금
숫자와 고른 까닭은 DEFAULTS와 screen()의 주석에 있다. **과거 수익률로 검증한 기준이 아니다.**

━━ 출처 ━━
- 시세·거래대금·소속부: fdr 캐시 리포의 날짜별 CSV(krx_listing과 같은 곳). 저녁~다음 날 새벽에 올라온다.
- 업종: 네이버 업종 79개. KIND(KSIC) 분류는 '기타 금융업'에 지주사 106개가 몰려 있어 견줄 상대로 못 쓴다.
  그 대신 지주사를 가려내는 데 쓴다(data/listing/krx_industry.csv).
- 손익·재무상태: DART 다중회사 주요계정(100개사씩). 최근 4개 분기 합 = 지난 사업연도 + 올해 누적 − 작년 같은 때 누적.
- 영업현금흐름·지배주주 몫: DART 전체 재무제표. 회사당 두 번 불러야 해서 1단계를 지난 흑자 기업만 받고,
  받은 값은 detail.json에 남겨 다시 받지 않는다.
- ⚠️ DART 한도는 키 하나에 하루 20,000회다. Stkler 새벽 배치가 많게는 15,000회를 쓰므로 여기서는 MAX_CALLS까지만 쓴다.
  모자라면 시총 큰 순으로 받고 나머지는 다음 실행이 이어 받는다.

━━ 저장 (batch-state 브랜치의 data/value — main에 두면 날마다 앱이 재시작한다) ━━
  latest.json    {"ver", "asof" 시세 날짜, "made", "k": [열], "d": [[값]], "note"} — 금액은 억원
  detail.json    {종목코드: {"2025.4.CFS": [영업현금흐름, 전년 같은 때, 지배순이익, 전년 같은 때, 지배자본]}} — 억원
  groups.json    {"industry": {코드: 업종}, "watch": [관리종목 코드]} — 네이버가 막힌 날 쓰는 지난 값
  picks.json     {날짜: [[코드, 이름, 점수, 종가]]} — 기본 기준으로 뽑힌 상위 PICKS개. 나중에 성과를 재려고 남긴다

실행: python value_screen.py --state <batch-state 클론의 data/value>
"""
import csv
import io
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from statistics import median

import requests

KST = timezone(timedelta(hours=9))
_DIR = os.path.dirname(os.path.abspath(__file__))
VERSION = 1
PICKS = 5                    # 최종 후보 수
PER_IND = 2                  # 그중 같은 업종은 이만큼까지 (2026-12-31 첫 실행에서 상위 5곳이 모두 반도체 장비였다)
MAX_CALLS = int(os.environ.get("VALUE_MAX_CALLS", "2000"))     # 한 번 실행에서 DART를 부르는 횟수
AMT_DAYS = 20                # 평균 거래대금을 재는 거래일 수
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}

# 현금흐름·부채비율이 뜻을 갖지 않는 업종(네이버 이름). PER·PBR 두 가지로만 본다.
FINANCE = {"은행", "증권", "손해보험", "생명보험", "카드", "기타금융", "창업투자"}
# KIND 업종이 이것이면서 네이버 업종이 금융이 아니면 지주사로 본다 — (주)LG·GS·HD현대·SK스퀘어 등
_HOLD_KSIC = {"기타 금융업", "회사 본부 및 경영 컨설팅 서비스업"}
_HOLD_MORE = {"000210"}      # KIND가 사업회사로 적는 지주사: DL

COLS = ["code", "name", "mkt", "ind", "price", "chg", "cap", "amt", "flag", "hold", "per_end",
        "op", "op0", "np", "opy", "opq", "opq0", "cfo", "eq", "debt", "own", "per", "pcr", "pbr", "r3", "r6"]


# ═════════════════════════════════════════════════════════════════════════════
# 거르는 규칙 — 배치와 앱이 같이 쓴다
# ═════════════════════════════════════════════════════════════════════════════
DEFAULTS = {
    "min_amt0": 1.0,      # 1단계: 20일 평균 거래대금(억). 이보다 적으면 사고 싶을 때 못 산다
    "disc": 20,           # 2단계: 업종 중앙값보다 이만큼(%) 싸야 '싸다'로 친다
    "min_peers": 6,       # 견줄 흑자 기업이 이보다 적은 업종은 시장 전체 중앙값과 견준다
    "op_drop": 10,        # 3단계: 최근 1년 영업이익이 그 전 1년보다 이만큼(%) 넘게 줄면 탈락
    "q_drop": 30,         #        최근 분기가 작년 같은 분기보다 이만큼(%) 넘게 줄어도 탈락
    "spike": 3.0,         #        최근 1년 영업이익이 지난 3년 평균의 이 배를 넘으면 반짝 이익
    "one_q": 60,          #        한 분기가 1년 이익의 이 % 를 넘어도 반짝 이익
    "np_op": 1.2,         #        순이익이 영업이익의 이 배를 넘으면 영업 밖 이익(세금을 빼면 보통 0.8배)
    "max_debt": 200,      #        부채비율(%) 상한
    "hold": False,        #        지주사도 넣을지
    "min_cap": 1000,      # 4단계: 시가총액(억)
    "min_amt": 5.0,       #        20일 평균 거래대금(억)
}
STAGES = ["전체 상장 종목", "위험·거래 부족 빼기", "같은 업종보다 싼 곳", "함정 걸러내기", "기본 체력 확인"]


def rows_of(doc: dict) -> list:
    """latest.json → [dict]."""
    return [dict(zip(doc["k"], v)) for v in doc["d"]]


def _is_fin(r):
    return r["ind"] in FINANCE


def _ratio(v, m):
    return v / m if v and m and v > 0 else None


def _risk1(r, p):
    if r["flag"]:
        return r["flag"]
    if r["op"] is None or r["np"] is None or not r["eq"]:
        return r["per_end"] if r["per_end"] and not r["per_end"][0].isdigit() else "재무 자료가 없거나 모자람"
    if (r["amt"] or 0) < p["min_amt0"]:
        return "거래가 거의 없음"
    return ""


def _trap(r, p):
    """함정이면 이유, 아니면 ''. 앞에 있는 이유가 먼저다."""
    op, op0, np_ = r["op"], r["op0"], r["np"]
    if r["hold"] and not p["hold"]:
        return "지주사 (자회사 지분은 늘 할인돼 싸 보임)"
    if op <= 0:
        return "영업적자"
    if op0 is not None and op < op0 * (1 - p["op_drop"] / 100):
        return "이익이 줄어드는 중"
    q, q0 = (r["opq"] or [None])[-1], r["opq0"]
    if q is not None and q0 is not None and q0 > 0 and q < q0 * (1 - p["q_drop"] / 100):
        return "이익이 줄어드는 중"
    past = [max(x, 0) for x in (r["opy"] or []) if x is not None]
    if past and op > p["spike"] * (sum(past) / len(past)):
        return "반짝 이익 (지난 3년 평균을 크게 넘음)"
    if r["opq"] and None not in r["opq"] and max(r["opq"]) > op * p["one_q"] / 100:
        return "반짝 이익 (한 분기에 몰림)"
    if np_ > op * p["np_op"]:
        return "영업 밖에서 생긴 이익"
    if _is_fin(r):
        return ""
    if r["cfo"] is not None and r["cfo"] <= 0:
        return "이익이 현금으로 안 들어옴"
    if r["debt"] is None or r["debt"] > p["max_debt"]:
        return "빚이 많음"
    return ""


def _weak(r, p):
    ys = [x for x in (r["opy"] or []) if x is not None]
    if not ys or ys[0] <= 0 or sum(x > 0 for x in ys) < min(2, len(ys)):
        return "최근 3년에 영업적자가 있음"
    if (r["cap"] or 0) < p["min_cap"]:
        return "시가총액이 작음"
    if (r["amt"] or 0) < p["min_amt"]:
        return "거래대금이 적음"
    return ""


def _growth(r):
    return (r["op"] / r["op0"] - 1) * 100 if r["op0"] and r["op0"] > 0 else None


def score(r) -> dict:
    """100점 = 싼 정도 60 (이익·현금·재산 20씩, 업종보다 60% 싸면 만점)
             + 이익의 질 25 (영업이익 증가 10 · 현금 전환 10 · 3년 연속 흑자 5) + 안정성 15 (부채 10 · ROE 5)."""
    cheap = sum(20 * min(max(1 - x, 0) / 0.6, 1) for x in (r["x_per"], r["x_pcr"], r["x_pbr"]) if x is not None)
    if _is_fin(r):
        cheap *= 1.5                                  # 두 가지로만 보므로 60점 만점으로 맞춘다
    g = _growth(r)
    ys = [x for x in (r["opy"] or []) if x is not None]
    qual = 10 * min(max(g or 0, 0) / 30, 1) + (5 if len(ys) >= 3 and min(ys) > 0 else 0)
    if _is_fin(r):
        qual += 5                                     # 현금 전환은 못 재니 중간값
        safe = 5
    else:
        qual += 10 * min(max((r["cfo"] or 0) / r["np"], 0), 1)
        safe = 10 * min(max((200 - r["debt"]) / 150, 0), 1)
    safe += 5 * min(max(r["np"] / r["eq"] * 100, 0) / 10, 1)
    return {"cheap": round(cheap, 1), "qual": round(qual, 1), "safe": round(safe, 1),
            "score": round(cheap + qual + safe, 1)}


def reason(r) -> str:
    """왜 뽑혔나 — 업종보다 싼 항목을 많이 싼 순으로."""
    out = []
    for x, v, m, nm in ((r["x_per"], r["per"], r["m_per"], "PER"), (r["x_pcr"], r["pcr"], r["m_pcr"], "PCR"),
                        (r["x_pbr"], r["pbr"], r["m_pbr"], "PBR")):
        if x is not None and x < 1:
            d = 2 if nm == "PBR" else 1
            out.append((x, f"{nm} {v:.{d}f}배 (업종 {m:.{d}f}배, {(1 - x) * 100:.0f}% 쌈)"))
    txt = [t for _, t in sorted(out)]
    g = _growth(r)
    if g is not None and g >= 5:
        txt.append(f"영업이익 1년 새 +{g:,.0f}%")
    return " · ".join(txt)


def risks(r, p) -> list:
    """걸러질 정도는 아니지만 사기 전에 볼 것."""
    out = []
    past = [max(x, 0) for x in (r["opy"] or []) if x is not None]
    avg = sum(past) / len(past) if past else 0
    if avg and r["op"] > 2 * avg:
        out.append(f"영업이익이 지난 3년 평균의 {r['op'] / avg:.1f}배 — 이어질지 확인")
    q, q0 = (r["opq"] or [None])[-1], r["opq0"]
    if q is not None and q0 and q0 > 0 and q < q0 * 0.95:
        out.append(f"최근 분기 영업이익은 1년 전보다 {(1 - q / q0) * 100:.0f}% 적음")
    g = _growth(r)
    if g is not None and g < 0:
        out.append(f"1년 영업이익이 {-g:.0f}% 줄었음")
    if not _is_fin(r):
        if r["cfo"] is None:
            out.append("현금흐름 자료를 아직 못 받음")
        elif r["cfo"] < 0.7 * r["np"]:
            out.append("번 돈에 비해 들어온 현금이 적음")
        if r["debt"] and r["debt"] > 130:
            out.append(f"부채비율 {r['debt']:.0f}%")
    if r["np"] > r["op"]:
        out.append("순이익이 영업이익보다 큼 — 영업 밖 이익 확인")
    if r["hold"]:
        out.append("지주사")
    elif r["own"] is not None and r["own"] < 70:
        out.append(f"순이익의 {r['own']:.0f}%만 이 회사 주주 몫 (나머지는 자회사의 다른 주주 몫)")
    if r["r6"] is not None and r["r6"] <= -30:
        out.append(f"6개월 새 주가 {r['r6']:.0f}% — 내린 까닭 확인")
    if r["wide"]:
        out.append("견줄 업종 기업이 적어 시장 전체와 견줌")
    if r["amt"] < 10:
        out.append(f"하루 거래대금 {r['amt']:.0f}억으로 적은 편")
    return out


def screen(rows: list, params: dict | None = None) -> dict:
    """rows(rows_of 결과) → {"n": [단계마다 남은 수], "drop": [{이유: 수}] × 4, "out": [점수순 통과 종목]}."""
    p = {**DEFAULTS, **(params or {})}
    drop = [{}, {}, {}, {}]

    def cut(i, why):
        drop[i][why] = drop[i].get(why, 0) + 1

    s1 = []
    for r in rows:
        why = _risk1(r, p)
        if why:
            cut(0, why)
        else:
            s1.append(dict(r))

    # 견줄 값은 '1단계를 지난 흑자 기업'의 중앙값. 적자 기업은 PER이 없고, 섞으면 PBR 기준도 흐려진다.
    # 지주사는 할인이 붙은 값이라 뺀다.
    peers, every = {}, []
    for r in s1:
        if r["op"] > 0 and r["np"] > 0 and not r["hold"]:
            peers.setdefault(r["ind"], []).append(r)
            if not _is_fin(r):
                every.append(r)
    mid = lambda g, k: (lambda v: median(v) if len(v) >= p["min_peers"] else None)([r[k] for r in g if r[k] and r[k] > 0])
    keys = ("per", "pcr", "pbr")
    wide = {k: mid(every, k) for k in keys}
    med = {ind: {k: mid(g, k) for k in keys} for ind, g in peers.items()}

    s2, line = [], 1 - p["disc"] / 100
    for r in s1:
        m = med.get(r["ind"]) or {}
        r["wide"] = not m.get("per") or not m.get("pbr")
        if r["wide"]:
            m = wide
        for k in keys:
            r["m_" + k] = m.get(k) or wide[k]
            r["x_" + k] = _ratio(r[k], r["m_" + k])
        if _is_fin(r):
            r["x_pcr"] = None
        cheap = {k: r["x_" + k] is not None and r["x_" + k] <= line for k in keys}
        # 이익이 싸야 하고, 현금이나 재산 중 하나도 싸야 한다. 재산만 싼 곳은 오래 싼 채로 남기 쉽다.
        if not cheap["per"]:
            cut(1, "적자라 이익과 견줄 수 없음" if r["np"] <= 0 else "이익에 비해 싸지 않음")
        elif not (cheap["pcr"] or cheap["pbr"]):
            cut(1, "현금·재산에 비해 싸지 않음")
        else:
            s2.append(r)

    s3 = []
    for r in s2:
        why = _trap(r, p)
        cut(2, why) if why else s3.append(r)
    s4 = []
    for r in s3:
        why = _weak(r, p)
        cut(3, why) if why else s4.append(r)
    for r in s4:
        r.update(score(r), why=reason(r), risk=risks(r, p), g=_growth(r), roe=r["np"] / r["eq"] * 100)
    s4.sort(key=lambda r: (-r["score"], r["code"]))
    return {"n": [len(rows), len(s1), len(s2), len(s3), len(s4)], "drop": drop, "out": s4}


def top(out: list) -> list:
    """최종 후보 — 점수순으로 PICKS곳. 한 업종이 다 차지하지 않게 업종마다 PER_IND곳까지만."""
    got, n = [], {}
    for r in out:
        if n.get(r["ind"], 0) < PER_IND:
            n[r["ind"]] = n.get(r["ind"], 0) + 1
            got.append(r)
    return got[:PICKS]


# ═════════════════════════════════════════════════════════════════════════════
# 수집 — 배치만 쓴다
# ═════════════════════════════════════════════════════════════════════════════
def _get(url, tries=3, timeout=20, **kw):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, headers=_UA, timeout=timeout, **kw)
            if r.status_code == 200:
                return r
            last = RuntimeError(f"HTTP {r.status_code}")
            if r.status_code == 404:
                break
        except requests.RequestException as e:
            last = RuntimeError(type(e).__name__)        # 예외 글에는 주소(키)가 들어갈 수 있다
        time.sleep(1 + i)
    raise last


def _f(s):
    s = str(s if s is not None else "").replace(",", "").strip()
    try:
        return float(s) if s not in ("", "-") else None
    except ValueError:
        return None


# ── 시세 ──
def _day_csv(d: str) -> dict:
    """그날의 {코드: 행}. 휴장일이거나 아직 안 올라왔으면 {}."""
    from krx_listing import _FDR_CACHE_REPO
    try:
        text = _get(_FDR_CACHE_REPO.format(date=d)).content.decode("utf-8-sig")
    except RuntimeError:
        return {}
    rows = {r["Code"].zfill(6): r for r in csv.DictReader(io.StringIO(text))}
    return rows if sum(_f(r["Close"]) is not None for r in rows.values()) > 1000 else {}


def prices(today: date) -> tuple:
    """(시세 날짜, {코드: {...}}) — 평균 거래대금과 3·6개월 등락률까지."""
    import market_calendar as mc
    days, d = [], today + timedelta(days=1)
    for _ in range(AMT_DAYS + 12):                  # 덜 올라온 날을 감안해 넉넉히
        d = mc.previous_open_day(d)
        rows = _day_csv(d.isoformat())
        if rows:
            days.append((d, rows))
        if len(days) == AMT_DAYS:
            break
    if len(days) < 10:
        raise RuntimeError(f"시세 파일이 {len(days)}일치뿐입니다")
    asof, now = days[0]

    def back(n):
        t = mc.previous_open_day(asof - timedelta(days=n) + timedelta(days=1))
        for _ in range(5):
            rows = _day_csv(t.isoformat())
            if rows:
                return rows
            t = mc.previous_open_day(t)
        return {}

    old = {"r3": back(91), "r6": back(182)}

    def ret(r, o):
        c, c0, n, n0 = _f(r["Close"]), _f((o or {}).get("Close")), _f(r["Stocks"]), _f((o or {}).get("Stocks"))
        if not (c and c0 and n and n0):
            return None
        if not 0.67 < n / n0 < 1.5:                 # 액면분할·병합이면 시총으로 견준다
            c, c0 = c * n, c0 * n0
        return round((c / c0 - 1) * 100, 1)

    pref = {}                                       # 우선주 시총 — 앞 다섯 자리가 같은 보통주에 더한다
    for c, r in now.items():
        if c[5] != "0":
            pref[c[:5]] = pref.get(c[:5], 0) + (_f(r["Marcap"]) or 0)
    out = {}
    for c, r in now.items():
        if not r["Market"].startswith(("KOSPI", "KOSDAQ")) or c[5] != "0":      # 코넥스·우선주
            continue
        amt = [_f(x.get(c, {}).get("Amount")) or 0 for _, x in days if c in x]
        dept, name = r.get("Dept") or "", r["Name"]
        flag = ("스팩" if "스팩" in name or "SPAC" in dept else "리츠" if "리츠" in name else
                "관리종목" if "관리" in dept else "투자주의환기종목" if "환기" in dept else
                "거래정지" if not _f(r["Volume"]) else "")
        out[c] = {"code": c, "name": name, "mkt": "K" if r["Market"] == "KOSPI" else "Q",
                  "price": _f(r["Close"]), "chg": _f(r["ChagesRatio"]), "cap": (_f(r["Marcap"]) or 0) / 1e8,
                  "cap_all": ((_f(r["Marcap"]) or 0) + pref.get(c[:5], 0)) / 1e8,
                  "amt": round(sum(amt) / len(amt) / 1e8, 2) if amt else 0, "flag": flag,
                  **{k: ret(r, o.get(c)) for k, o in old.items()}}
    return asof.isoformat(), out


# ── 업종·관리종목 (네이버) ──
def industries() -> dict:
    base = "https://m.stock.naver.com/api/stocks/industry"
    groups = _get(f"{base}?page=1&pageSize=100").json()["groups"]

    def members(g):
        out, page = [], 1
        while True:
            st = _get(f"{base}/{g['no']}?page={page}&pageSize=100").json().get("stocks") or []
            out += [(s["itemCode"], g["name"]) for s in st if s.get("stockEndType") == "stock"]
            if len(st) < 100:
                return out
            page += 1

    with ThreadPoolExecutor(6) as ex:
        return {c: nm for got in ex.map(members, groups) for c, nm in got}


def watchlist() -> list:
    """관리종목 코드(코스피·코스닥). 시세 파일의 소속부는 코스닥만 알려 준다."""
    r = _get("https://stock.naver.com/market/stock/kr/management")
    r.encoding = "utf-8"
    return sorted(set(re.findall(r'itemCode\\*"\s*:\s*\\*"([0-9A-Z]{6})', r.text)))


def _groups(path) -> tuple:
    """(업종, 관리종목). 못 받은 쪽은 지난번 값을 쓴다."""
    old = _load(path) or {}
    new, note = dict(old), []
    for key, fn, least, what in (("industry", industries, 2000, "업종"), ("watch", watchlist, 20, "관리종목")):
        try:
            got = fn()
            if len(got) < least:
                raise RuntimeError(f"{len(got)}건뿐")
            new[key] = got
        except Exception as e:
            print(f"::warning title=저평가::네이버 {what} 목록을 못 받아 지난 값을 씁니다 — {type(e).__name__}: {e}")
            note.append(f"{what} 목록은 지난 값" if old.get(key) else f"{what} 목록을 못 받음")
    if not new.get("industry"):
        raise RuntimeError("업종 목록이 없습니다")
    if new != old:
        _save(path, new)
    return new["industry"], set(new.get("watch") or []), note


# ── DART ──
_BASE = "https://opendart.fss.or.kr/api"
_REPRT = {1: "11013", 2: "11012", 3: "11014", 4: "11011"}
_ACCT = {"영업이익": "op", "당기순이익": "np", "부채총계": "liab", "자본총계": "eq"}
calls = 0


class Limit(RuntimeError):
    """오늘 쓸 만큼 썼거나 DART가 한도 초과라고 했다."""


def _dart(path, **params):
    global calls
    if calls >= MAX_CALLS:
        raise Limit("이번 실행 몫을 다 씀")
    calls += 1
    j = _get(f"{_BASE}/{path}", timeout=60, params={"crtfc_key": os.environ["DART_API_KEY"].strip(), **params}).json()
    st = j.get("status")
    if st == "020":
        raise Limit("DART 하루 한도 초과")
    if st not in ("000", "013"):
        raise RuntimeError(f"DART {path} {st} {j.get('message')}")
    return j.get("list") or []


def _acct(nm):
    n = re.sub(r"\s|\(손실\)", "", nm or "")
    return _ACCT.get(re.sub(r"^(분기|반기)순이익", "당기순이익", n))


def due(today: date) -> tuple:
    """제출 기한이 지난 가장 최근 보고서 (연도, 분기). 이보다 묵은 재무는 쓰지 않는다. 기한 뒤 닷새는 봐준다."""
    y, t = today.year, today - timedelta(days=5)
    for lim, k in ((date(y, 11, 14), (y, 3)), (date(y, 8, 14), (y, 2)), (date(y, 5, 15), (y, 1)), (date(y, 3, 31), (y - 1, 4))):
        if t >= lim:
            return k
    return y - 1, 3


def _next(yq):
    return (yq[0], yq[1] + 1) if yq[1] < 4 else (yq[0] + 1, 1)


def reports(corps: dict, today: date) -> dict:
    """{종목코드: {(연도, 분기): {"CFS"|"OFS": {계정: 행}}}} — 다중회사 주요계정."""
    last = due(today)
    want, nxt = [], _next(last)                       # 기한 전에 일찍 낸 회사는 새 보고서를 쓴다
    y, q = nxt
    for _ in range(9):
        want.append((y, q))
        y, q = (y, q - 1) if q > 1 else (y - 1, 4)
    codes = sorted(corps)
    jobs = [(yq, codes[i:i + 100]) for yq in want for i in range(0, len(codes), 100)]

    def one(job):
        (y, q), part = job
        return job[0], _dart("fnlttMultiAcnt.json", corp_code=",".join(corps[c] for c in part),
                             bsns_year=str(y), reprt_code=_REPRT[q])

    out = {}
    with ThreadPoolExecutor(4) as ex:
        for yq, rows in ex.map(one, jobs):
            for r in rows:
                k = _acct(r.get("account_nm"))
                if k:
                    fs = out.setdefault(r["stock_code"].strip(), {}).setdefault(yq, {}).setdefault(r["fs_div"], {})
                    fs.setdefault(k, {f: _f(r.get(f)) for f in ("thstrm_amount", "thstrm_add_amount", "frmtrm_amount",
                                                                "frmtrm_add_amount", "bfefrmtrm_amount")}
                                  | {"dt": r.get("thstrm_dt") or "", "cur": r.get("currency") or "KRW"})
    return out


def _cum(row, q, col):
    """보고서 한 줄의 누적 손익. 1분기는 누적 칸이 비기도 한다(3개월 값과 같다)."""
    if not row:
        return None
    v = row[f"{col}_add_amount"]
    return row[f"{col}_amount"] if q in (1, 4) and v is None else v


def summarize(rep: dict, due_yq: tuple) -> dict:
    """한 종목의 보고서들 → 최근 4개 분기 합 등(억원). 못 쓰면 {"per_end": 이유}."""
    have = [yq for yq, fs in rep.items() if any({"op", "eq"} <= f.keys() for f in fs.values())]
    if not have:
        return {"per_end": "재무 자료가 없거나 모자람"}
    y, q = yq = max(have)
    if yq < due_yq:
        return {"per_end": "최근 재무 보고서가 없음"}
    fs = next(k for k in ("CFS", "OFS") if {"op", "eq"} <= rep[yq].get(k, {}).keys())
    cur = rep[yq][fs]
    if cur["eq"]["cur"] != "KRW":
        return {"per_end": "재무제표가 외화"}
    # 12월 결산이 아니면 '2026년 3분기' 보고서의 끝 날짜가 9월 30일이 아니다 — 네 분기 합이 어긋나므로 뺀다
    m = re.search(r"(\d{4})\.(\d{2})\.\d{2}", cur["eq"]["dt"])
    if m and (int(m[1]), int(m[2])) != (y, q * 3):
        return {"per_end": "12월 결산이 아님"}
    g = lambda yy, qq, k: rep.get((yy, qq), {}).get(fs, {}).get(k)
    amt = lambda row, col="thstrm": None if not row else row[f"{col}_amount"]

    def ttm(k):
        if q == 4:
            return amt(cur.get(k)), amt(cur.get(k), "frmtrm")
        ann = g(y - 1, 4, k)
        now, was = _cum(cur.get(k), q, "thstrm"), _cum(cur.get(k), q, "frmtrm")
        # 작년 4분기 = 작년 연간 - '작년에 낸' 보고서의 누적. 올해 보고서에 다시 적힌 작년 값(was)은 사업을 접으면
        # 고쳐 적혀 연간 값과 기준이 다르다(2026-12-31 Stkler와 대조: 삼양홀딩스 1,046억 ↔ 898억).
        first, was2 = _cum(g(y - 1, q, k), q, "thstrm"), _cum(g(y - 1, q, k), q, "frmtrm")
        a, b, first = amt(ann), amt(ann, "frmtrm"), was if first is None else first
        t = a + now - first if None not in (a, now, first) else None
        return t, (b + was - was2 if None not in (b, was, was2) else None)

    def quarter(yy, qq):
        """그 분기 석 달의 영업이익."""
        if qq < 4:
            return amt(g(yy, qq, "op"))
        a, c = amt(g(yy, 4, "op")), _cum(g(yy, 3, "op"), 3, "thstrm")
        return a - c if None not in (a, c) else None

    op, op0 = ttm("op")
    np_, _ = ttm("np")
    ann = cur if q == 4 else rep.get((y - 1, 4), {}).get(fs, {})
    a = ann.get("op")
    opy = [amt(a, c) for c in (("frmtrm", "bfefrmtrm") if q == 4 else ("thstrm", "frmtrm", "bfefrmtrm"))]
    qs, t = [], yq
    for _ in range(4):
        qs.insert(0, quarter(*t))
        t = (t[0], t[1] - 1) if t[1] > 1 else (t[0] - 1, 4)
    q0 = quarter(y - 1, q) if q == 4 else amt(cur.get("op"), "frmtrm")
    e = lambda v: None if v is None else round(v / 1e8, 2)
    eq, liab = amt(cur["eq"]), amt(cur.get("liab"))
    return {"per_end": f"{y}.{q}Q", "fs": fs, "yq": yq, "op": e(op), "op0": e(op0), "np": e(np_), "opy": [e(x) for x in opy],
            "opq": [e(x) for x in qs], "opq0": e(q0), "eq": e(eq),
            "debt": round(liab / eq * 100, 1) if liab is not None and eq and eq > 0 else None}


_CFO = ("ifrs-full_CashFlowsFromUsedInOperatingActivities", "ifrs_CashFlowsFromUsedInOperatingActivities")
_NPC = ("ifrs-full_ProfitLossAttributableToOwnersOfParent", "ifrs_ProfitLossAttributableToOwnersOfParent")
_EQC = ("ifrs-full_EquityAttributableToOwnersOfParent", "ifrs_EquityAttributableToOwnersOfParent")


def detail(corp: str, y: int, q: int, fs: str) -> list:
    """[영업현금흐름, 전년 같은 때, 지배순이익, 전년 같은 때, 지배자본] — 누적·억원."""
    rows = _dart("fnlttSinglAcntAll.json", corp_code=corp, bsns_year=str(y), reprt_code=_REPRT[q], fs_div=fs)
    cfo = npc = eqc = None
    for r in rows:
        i, sj, nm = r.get("account_id"), r.get("sj_div"), re.sub(r"[\s·ㆍ]", "", r.get("account_nm") or "")
        if cfo is None and sj == "CF" and (i in _CFO or re.fullmatch(r"(영업활동(으로인한|에의한)?(순)?현금흐름)(\(.*\))?", nm)):
            cfo = r
        elif npc is None and sj in ("IS", "CIS") and i in _NPC:
            npc = r
        elif eqc is None and sj == "BS" and i in _EQC:
            eqc = r
    e = lambda v: None if v is None else round(v / 1e8, 2)
    one = lambda r, *cs: next((v for v in (_f((r or {}).get(c)) for c in cs) if v is not None), None)
    # 현금흐름표는 thstrm_amount가 누적이다(손익은 thstrm_add_amount가 누적). 1분기·사업보고서만 손익 누적 칸이 빌 수 있다.
    th, fr = ["thstrm_add_amount"], ["frmtrm_add_amount"]
    if q in (1, 4):
        th.append("thstrm_amount")
        fr += ["frmtrm_q_amount", "frmtrm_amount"]
    return [e(one(cfo, "thstrm_amount")), e(one(cfo, "frmtrm_amount", "frmtrm_q_amount", "frmtrm_add_amount")),
            e(one(npc, *th)), e(one(npc, *fr)), e(one(eqc, "thstrm_amount"))]


def fill_detail(todo: list, corps: dict, store: dict) -> int:
    """todo [(코드, 연도, 분기, 연결|별도)] 중 store에 없는 것을 받는다. 못 받은 수를 돌려준다."""
    todo = [t for t in todo if f"{t[1]}.{t[2]}.{t[3]}" not in store.get(t[0], {})]
    stop, left = [], [0]

    def one(t):
        c, y, q, fs = t
        if not stop:
            try:
                return t, detail(corps[c], y, q, fs)
            except Limit as e:
                stop.append(str(e))
            except Exception as e:
                print(f"  {c} {y}.{q} 실패: {type(e).__name__}: {e}")
        left[0] += 1
        return t, None

    with ThreadPoolExecutor(5) as ex:
        for (c, y, q, fs), v in ex.map(one, todo):
            if v:
                store.setdefault(c, {})[f"{y}.{q}.{fs}"] = v
    print(f"현금흐름·지배 몫: {len(todo) - left[0]}건 받음, {left[0]}건 남음" + (f" ({stop[0]})" if stop else ""))
    return left[0]


def _apply_detail(r: dict, s: dict, got: dict) -> None:
    """영업현금흐름(최근 4개 분기)·지배순이익·지배자본을 r에 넣는다. 없는 값은 전체 순이익·자본 그대로."""
    (y, q), fs = s["yq"], s["fs"]
    now, ann = got.get(f"{y}.{q}.{fs}"), got.get(f"{y - 1}.4.{fs}")
    t = lambda i: (now[i] if q == 4 else ann[i] + now[i] - now[i + 1]
                   if now and ann and None not in (ann[i], now[i], now[i + 1]) else None) if now else None
    r["cfo"] = t(0)
    if t(2) is not None:
        r["own"] = round(t(2) / r["np"] * 100) if r["np"] else None
        r["np"] = round(t(2), 2)
    if now and now[4]:
        r["eq"] = now[4]


# ── 파일 ──
def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def run(state: str) -> None:
    from dart_fin import get_corp_map
    now = datetime.now(KST)
    asof, px = prices(now.date() - timedelta(days=1) if now.hour < 18 else now.date())
    print(f"시세 {asof} · {len(px)}종목")
    ind, watch, note = _groups(os.path.join(state, "groups.json"))
    print(f"업종 {len(ind)}종목 · 관리종목 {len(watch)}곳 (코스피 {sum(px[c]['mkt'] == 'K' for c in watch if c in px)}곳, "
          f"소속부로 안 코스닥 관리종목과 겹침 {sum(px[c]['flag'] == '관리종목' for c in watch if c in px)}곳)")
    with open(os.path.join(_DIR, "data", "listing", "krx_industry.csv"), encoding="utf-8-sig") as f:
        ksic = {r["Code"].zfill(6): r["업종명"] for r in csv.DictReader(f)}
    for c, r in px.items():
        r["ind"] = ind.get(c, "")
        r["flag"] = r["flag"] or ("관리종목" if c in watch else "")
        r["hold"] = (ksic.get(c) in _HOLD_KSIC or c in _HOLD_MORE or "홀딩스" in r["name"]) and r["ind"] not in FINANCE

    corps = {c: v[0] for c, v in get_corp_map().items() if c in px and not px[c]["flag"]}
    reps = reports(corps, now.date())
    print(f"주요계정 {len(reps)}종목 · DART {calls}회")
    if len(reps) < 1500:
        raise RuntimeError(f"DART 주요계정이 {len(reps)}종목뿐입니다")
    due_yq = due(now.date())
    sums = {c: summarize(reps.get(c, {}), due_yq) for c in px}

    # 현금흐름은 견줄 상대가 될 종목만: 1단계를 지난 흑자 기업, 시총 큰 순
    store = _load(os.path.join(state, "detail.json")) or {}
    cand = [c for c in sorted(px, key=lambda c: -px[c]["cap"])
            if not px[c]["flag"] and px[c]["amt"] >= DEFAULTS["min_amt0"]
            and (sums[c].get("op") or 0) > 0 and (sums[c].get("np") or 0) > 0]
    todo = []
    for c in cand:
        (y, q), fs = sums[c]["yq"], sums[c]["fs"]
        todo += [(c, y, q, fs)] + ([(c, y - 1, 4, fs)] if q < 4 else [])
    left = fill_detail(todo, corps, store)
    keep = {(c, f"{y}.{q}.{fs}") for c, y, q, fs in todo}
    _save(os.path.join(state, "detail.json"),
          {c: got for c, v in sorted(store.items()) if (got := {k: x for k, x in v.items() if (c, k) in keep})})
    if left:
        note.append(f"현금흐름 {left}건은 다음 실행에서 받음")

    out = []
    for c, r in sorted(px.items()):
        s = sums[c]
        r.update({k: s.get(k) for k in ("per_end", "op", "op0", "np", "opy", "opq", "opq0", "eq", "debt")}, cfo=None, own=None)
        if s.get("yq"):
            _apply_detail(r, s, store.get(c, {}))
        for k, base in (("per", "np"), ("pcr", "cfo"), ("pbr", "eq")):
            r[k] = round(r["cap_all"] / r[base], 2) if r[base] and r[base] > 0 else None
        r["cap"] = round(r["cap"], 1)
        out.append([r[k] for k in COLS])
    doc = {"ver": VERSION, "asof": asof, "made": now.strftime("%Y-%m-%d %H:%M"), "k": COLS, "d": out, "note": " · ".join(note)}
    _save(os.path.join(state, "latest.json"), doc)

    res = screen(rows_of(doc))
    best = top(res["out"])
    path = os.path.join(state, "picks.json")
    _save(path, {**(_load(path) or {}), asof: [[r["code"], r["name"], r["score"], r["price"]] for r in best]})
    print("남은 종목:", " → ".join(map(str, res["n"])))
    for st, dr in zip(STAGES[1:], res["drop"]):
        print(f"  {st}:", ", ".join(f"{k} {v}" for k, v in sorted(dr.items(), key=lambda x: -x[1])))
    for r in res["out"][:20]:
        print(f"  {r['score']:5.1f} {r['name']} [{r['ind']}] {r['why']} | {'; '.join(r['risk'])}")
    print(f"::notice title=저평가::{asof} · {' → '.join(map(str, res['n']))} · DART {calls}회 · " + ", ".join(r["name"] for r in best))


if __name__ == "__main__":
    if "--state" not in sys.argv:
        sys.exit("사용법: python value_screen.py --state <data/value 폴더>")
    try:
        run(sys.argv[sys.argv.index("--state") + 1])
    except Exception as e:
        msg = re.sub(r"(crtfc_key=)[^&\s'\")]+", r"\1***", f"{type(e).__name__}: {e}")
        print(f"::error title=저평가::{msg}")
        sys.exit(1)
