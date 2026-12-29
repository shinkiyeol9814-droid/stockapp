"""
investor_flow.py — 개인·외국인 종목별 순매수 수집 (거래급증 탭 '수급' 화면의 개인 | 외국인).

투신은 별도 리포 kosdaq-surge가 만든 결과를 그대로 읽는다(ui_surge). 개인·외국인은 이 앱에만
보이게 해 달라는 요청(2026-12-29)이라 그 리포를 건드리지 않고 여기서 따로 받는다.

━━ 출처 ━━
KRX 정보데이터시스템 [12010] 투자자별 순매수상위종목(날짜·시장·투자자마다 전 종목)과 [12001] 전종목 시세.
- 외국인 = 외국인 + 기타외국인. 매크로 탭의 '외국인합계'와 같은 뜻이다. 2026-11-16~12-28 중 다섯 날을
  종목별로 더해 보니 시장 전체 값(index_val)과 원 단위까지 같았다(개인도 같다).
- **로그인 없이 받는다.** 2026-12-29 실측으로 두 표 모두 비로그인으로 열린다. KRX는 같은 계정의 중복
  로그인을 끊어서, 계정을 쓰는 다른 배치(지수 PER·PBR, kosdaq-surge)와 부딪히지 않는 쪽이 낫다.
  KRX가 로그인을 요구하면(LOGOUT) 그때만 KRX_ID/KRX_PW로 한 번 로그인해 이어 간다. 실패하면 되풀이하지 않는다
  (계정 잠김 방지).

━━ 언제 ━━
평일 18:30에 1차, 23:30에 다시 받아 확정한다(scheduler.yml). KRX 값은 저녁에 조금씩 고쳐진다 —
18:05에 저장된 투신 합계가 다섯 날 모두 나중 값과 달랐다(12/28은 약 20억원). 그날 안에 받은 것은 다음
실행이 한 번 더 받아 덮어쓴다: 18:30(못 받았으면 19:30) → 23:30 → 다음 거래일 18:30. 화면에는 FINAL_HHMM 뒤에 받은 것부터
'확정치'로 적는다. 빠진 날도 다음 실행이 채운다.
종가도 같다 — 다음 날 받은 [12001] 종가는 그다음 날 기준가와 맞았지만(618종목 중 617), 네이버 일봉
종가는 정규장 종가와 조금 달랐다. 그래서 3개월 그래프의 마지막 점은 KRX 종가로 바꾼다.

━━ 저장 (batch-state 브랜치의 data/flow — main에 두면 하루 두 번 앱이 재시작한다) ━━
  raw/{일자}.json         {"t": 받은 시각, "ind": {코드: 백만원}, "for": {...}} · 휴장이면 {"x": "휴장"}
  {ind|for}/{일자}.json   화면이 읽는 하루치 결과
      d 기준일, days 최근 DAYS 거래일, final 확정 여부, updated, criteria
      stocks.{코드} = {n 이름, m 시장 K/Q, p 종가, c 등락률, cap 시총(억), net 그날 순매수(억),
                       pct 시총 대비(%), bd 순매수한 날, sd 순매도한 날, st 연속일(+매수 / -매도),
                       sum 누적(억), s 일별 순매수(억) 오래된 순, px 3개월 종가,
                       l 들어가는 목록 (b 많이 산 · s 많이 판 · kb 연속 순매수 · ks 연속 순매도)}
  index.json              {"ver", "updated", "days": [{"d", "final"}]} — 최신 일자가 앞

실행: python investor_flow.py --state <batch-state 클론의 data/flow>
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import requests

import market_calendar

KST = timezone(timedelta(hours=9))
VERSION = 1                 # 결과 구조나 기준을 바꾸면 올린다 — 모든 일자를 다시 만든다

KINDS = {"ind": ("개인",), "for": ("외국인", "기타외국인")}
_INVST = {"개인": 8000, "외국인": 9000, "기타외국인": 9001}
_MARKETS = (("STK", "K"), ("KSQ", "Q"))

FIRST_HHMM = "1800"         # 이 시각 뒤에야 그날 것을 받는다
FINAL_HHMM = "2300"         # 이 시각 뒤에 받은 값이면 확정으로 친다
DAYS = 10                   # 매수일·연속일을 세는 거래일 수 (투신과 같게)
SHOW_DAYS = 30              # 화면에서 고를 수 있는 기준일 수 (투신과 같게)
KEEP_RAW = 45               # 원자료 보관 일수
MIN_CODES = 1000            # 하루치 종목 수가 이보다 적으면 덜 올라온 것으로 본다 (평소 약 2,400)

# ── 목록에 넣는 기준 ──
# '비율 또는 금액'인 이유: 비율만 쓰면 삼성전기 같은 큰 종목이, 금액만 쓰면 작은 종목이 빠진다.
# 2026-11-16~12-28 서른 날에 대 보면 목록마다 20~140종목이 나온다.
MIN_CAP = 300e8             # 시가총액 하한(원) — 거래대금 급증과 같다. 수십억짜리가 비율만으로 맨 위에 오는 것을 막는다
MIN_PCT = 0.3               # 많이 산·판 — 그날 순매수가 시총의 이 % 이상 …
BIG_NET = 100               # … 또는 이 금액(억) 이상
STREAK = 3                  # 연속 — 이 일수 이상 이어졌거나 …
BUY_DAYS = 8                # … DAYS 중 이 일수 이상. 그리고 누적이
SUM_PCT = 1.0               # 시총의 이 % 이상 …
BIG_SUM = 500               # … 또는 이 금액(억) 이상


def _num(s) -> float:
    s = str(s).replace(",", "").strip()
    try:
        return float(s) if s not in ("", "-") else 0.0
    except ValueError:
        return 0.0


# ── KRX ──────────────────────────────────────────────────────────────────────
_URL = "https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd"
_HDR = {"User-Agent": "Mozilla/5.0", "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://data.krx.co.kr/contents/MDC/MDI/outerLoader/index.cmd"}
_BLD = "dbms/MDC/STAT/standard/"
# pykrx는 import만 해도 로그인한다 — 정말 필요할 때(_login_once)만 불러온다.
_ses = requests.Session()
_login_tried = False


class KrxError(RuntimeError):
    """KRX가 끝내 표를 주지 않았다."""


def _login_once() -> bool:
    """KRX가 'LOGOUT'(로그인 필요)이라고 답했을 때만 한 번. 실패하면 다시 시도하지 않는다."""
    global _ses, _login_tried
    if _login_tried or not (os.environ.get("KRX_ID") and os.environ.get("KRX_PW")):
        return False
    _login_tried = True
    print("비로그인 조회가 막혀 KRX 계정으로 이어 갑니다")
    try:
        from pykrx.website.comm import webio     # import하면서 로그인한다
        ses = webio._session                     # get_session()은 실패하면 한 번 더 로그인한다
    except Exception as e:
        ses = None
        print(f"로그인 중 오류: {type(e).__name__}: {e}")
    if ses is None:
        print("::error title=개인·외국인 수급::KRX가 로그인을 요구하는데 로그인에 실패했습니다 — 계정 확인")
        return False
    _ses = ses.session
    return True


def _krx(bld: str, **params) -> list:
    """KRX 표 하나를 행 목록으로. 끝내 못 받으면 KRX가 뭐라고 답했는지 담아 예외를 올린다."""
    last = ""
    for wait in (3, 15, 40, 0):
        try:
            r = _ses.post(_URL, headers=_HDR, data={"bld": _BLD + bld, **params}, timeout=30)
            try:
                d = r.json()
                time.sleep(0.35)                 # KRX 부하 배려
                return d.get("output") or d.get("OutBlock_1") or []
            except ValueError:
                last = f"HTTP {r.status_code} {' '.join(r.text[:200].split())!r}"
                if "LOGOUT" in r.text[:200] and _login_once():
                    continue
        except requests.RequestException as e:
            last = f"{type(e).__name__}: {e}"
        print(f"  KRX 응답 이상 — {last}")
        time.sleep(wait)
    raise KrxError(last)


def net_buy(day: str, investor: str) -> dict:
    """{코드: 순매수(원)} — 코스피+코스닥."""
    ymd, out = day.replace("-", ""), {}
    for mkt, _ in _MARKETS:
        for r in _krx("MDCSTAT02401", strtDd=ymd, endDd=ymd, mktId=mkt, invstTpCd=_INVST[investor]):
            out[str(r["ISU_SRT_CD"]).zfill(6)] = _num(r["NETBID_TRDVAL"])
    return out


def listing(day: str) -> dict:
    """{코드: [이름, 시장, 종가, 등락률, 시가총액(원)]}."""
    ymd, out = day.replace("-", ""), {}
    for mkt, tag in _MARKETS:
        for r in _krx("MDCSTAT01501", trdDd=ymd, mktId=mkt):
            out[str(r["ISU_SRT_CD"])] = [r["ISU_ABBRV"], tag, _num(r["TDD_CLSPRC"]),
                                         _num(r["FLUC_RT"]), _num(r["MKTCAP"])]
    return out


# ── 3개월 종가 (네이버 일봉 — 수정주가라 분할·증자에도 이어진다) ─────────────
def closes(codes, start: date, end: date) -> dict:
    """{코드: [(YYYY-MM-DD, 종가), ...]}. 실패한 종목은 빠진다(화면에서 그래프만 빈다)."""
    ses = requests.Session()
    ses.headers["User-Agent"] = "Mozilla/5.0"

    def one(code):
        url = (f"https://api.stock.naver.com/chart/domestic/item/{code}/day"
               f"?startDateTime={start:%Y%m%d}0000&endDateTime={end:%Y%m%d}2359")
        for i in range(3):
            try:
                r = ses.get(url, timeout=10)
                if r.status_code == 200:
                    return code, [(f"{x['localDate'][:4]}-{x['localDate'][4:6]}-{x['localDate'][6:8]}",
                                   int(x["closePrice"])) for x in r.json() if x.get("closePrice")]
            except Exception:
                pass
            time.sleep(0.5 * (i + 1))
        return code, None

    with ThreadPoolExecutor(max_workers=8) as ex:
        got = {c: v for c, v in ex.map(one, sorted(codes)) if v}
    if len(got) < len(codes):
        print(f"3개월 종가를 못 받은 종목 {len(codes) - len(got)}/{len(codes)}")
    return got


# ── 결과 만들기 ──────────────────────────────────────────────────────────────
def build(days: list, raws: dict, rows: dict, kind: str) -> dict:
    """days 오래된 순 거래일(마지막이 기준일) → {코드: 화면용 값}."""
    series = [raws[d].get(kind, {}) for d in days]
    out = {}
    for code, (name, mkt, price, chg, cap) in rows.items():
        if cap < MIN_CAP:
            continue
        s = [v.get(code, 0) / 100 for v in series]            # 백만원 → 억
        net, total = s[-1], sum(s)
        pct, spct = net * 1e8 / cap * 100, total * 1e8 / cap * 100
        bd, sd = sum(x > 0 for x in s), sum(x < 0 for x in s)
        st = 0
        for x in reversed(s):
            if x == 0 or (st and (x > 0) != (st > 0)):
                break
            st += 1 if x > 0 else -1
        big = abs(pct) >= MIN_PCT or abs(net) >= BIG_NET
        bigsum = abs(spct) >= SUM_PCT or abs(total) >= BIG_SUM
        l = []
        if big:
            l.append("b" if net > 0 else "s")
        if bigsum and total > 0 and (st >= STREAK or bd >= BUY_DAYS):
            l.append("kb")
        if bigsum and total < 0 and (st <= -STREAK or sd >= BUY_DAYS):
            l.append("ks")
        if l:
            out[code] = {"n": name, "m": mkt, "p": price, "c": chg, "cap": round(cap / 1e8),
                         "net": round(net, 1), "pct": round(pct, 3), "bd": bd, "sd": sd, "st": st,
                         "sum": round(total, 1), "s": [round(x, 1) for x in s], "l": l}
    return out


# ── 파일 ─────────────────────────────────────────────────────────────────────
def _load(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def _dated(folder) -> list:
    if not os.path.isdir(folder):
        return []
    return sorted(f[:10] for f in os.listdir(folder) if f.endswith(".json") and f[:4].isdigit())


def _is_final(day: str, taken: str) -> bool:
    """taken 'YYYY-MM-DD HH:MM' — 화면에 '확정치'로 적을지. 그날 FINAL_HHMM 뒤나 다음 날 이후에 받은 것."""
    return bool(taken) and (taken[:10] > day or taken[11:16].replace(":", "") >= FINAL_HHMM)


def _settled(day: str, taken: str) -> bool:
    """더 받을 필요가 없는지 — 다음 날 이후에 받은 것."""
    return taken[:10] > day


def _want_days(now: datetime) -> list:
    d = now.date()
    if not (market_calendar.is_krx_open(d) and now.strftime("%H%M") >= FIRST_HHMM):
        d = market_calendar.previous_open_day(d)
    out = [d]
    while len(out) < SHOW_DAYS + DAYS:
        out.append(market_calendar.previous_open_day(out[-1]))
    return [x.isoformat() for x in reversed(out)]


def run(state: str, now: datetime | None = None) -> bool:
    """받을 게 있으면 받아 저장하고 True."""
    now = now or datetime.now(KST)
    stamp = now.strftime("%Y-%m-%d %H:%M")
    want = _want_days(now)
    raw_path = lambda d: os.path.join(state, "raw", f"{d}.json")
    raws = {d: _load(raw_path(d)) for d in want}

    changed, blank = [], []
    for d in want:
        r = raws[d]
        if r and ("x" in r or _settled(d, r.get("t", ""))):
            continue
        if r and d == now.date().isoformat() and not _is_final(d, stamp):
            continue                             # 1차는 이미 받았다 — 다음은 FINAL_HHMM 뒤
        got = {}
        for kind, names in KINDS.items():
            tot = {}
            for nm in names:
                for c, v in net_buy(d, nm).items():
                    tot[c] = tot.get(c, 0) + v
            got[kind] = {c: round(v / 1e6) for c, v in sorted(tot.items()) if round(v / 1e6)}
        n = {k: len(v) for k, v in got.items()}
        if min(n.values()) < MIN_CODES:
            blank.append(d)                       # 전에 받아 둔 값(r)이 있으면 그대로 쓴다
            print(f"::warning title=개인·외국인 수급::{d} 값이 비었거나 모자랍니다 {n} — 다음 실행이 다시 받습니다")
            continue
        raws[d] = {"t": stamp, **got}
        changed.append(d)
        _save(raw_path(d), raws[d])
        print(d, " · ".join(f"{k} {v}종목" for k, v in n.items()))

    # 달력에는 없던 휴장(임시공휴일)이면 그날만 비고 뒤 거래일은 받힌다 — 그때만 휴장으로 적는다.
    # 지난 날이 비었는데 받은 날도 없으면 접속 문제다. 빨간불이어야 메일이 온다.
    for d in blank:
        if raws[d] is None and any(c > d for c in changed):
            raws[d] = {"x": "휴장"}
            _save(raw_path(d), raws[d])
    if not changed and any(d < now.date().isoformat() for d in blank):
        print("::error title=개인·외국인 수급::KRX에서 지난 거래일 값을 받지 못했습니다")
        sys.exit(1)

    opened = [d for d in want if raws[d] and "x" not in raws[d]]
    idx = _load(os.path.join(state, "index.json")) or {}
    fresh = idx.get("ver") == VERSION
    have = {k: set(_dated(os.path.join(state, k))) if fresh else set() for k in KINDS}
    show = opened[-SHOW_DAYS:]
    # 원자료가 바뀐 날뿐 아니라 그 뒤 DAYS일도 누적·연속일이 달라진다
    dirty = {d for c in changed for d in opened[opened.index(c):opened.index(c) + DAYS]}
    todo = [d for d in show if d in dirty or any(d not in have[k] for k in KINDS)]
    if not todo:
        print(f"개인·외국인 수급 {show[-1] if show else '-'} 이미 최신")
        return False

    docs = {}
    for d in todo:
        rows = listing(d)
        if len(rows) < 1500:
            print(f"::warning title=개인·외국인 수급::{d} 시세가 {len(rows)}종목뿐이라 건너뜁니다")
            continue
        days = opened[:opened.index(d) + 1][-DAYS:]
        for k in KINDS:
            docs[(k, d)] = (days, build(days, raws, rows, k))
    codes = {c for _, st in docs.values() for c in st}
    px = closes(codes, date.fromisoformat(todo[0]) - timedelta(days=95), date.fromisoformat(todo[-1]))
    crit = {"min_cap": MIN_CAP, "min_pct": MIN_PCT, "big_net": BIG_NET, "days": DAYS, "streak": STREAK,
            "buy_days": BUY_DAYS, "sum_pct": SUM_PCT, "big_sum": BIG_SUM}
    for (k, d), (days, stocks) in docs.items():
        lo = (date.fromisoformat(d) - timedelta(days=95)).isoformat()
        for c, x in stocks.items():
            x["px"] = [p for dd, p in px.get(c, []) if lo <= dd < d] + [int(x["p"])]
        _save(os.path.join(state, k, f"{d}.json"),
              {"d": d, "days": days, "final": _is_final(d, raws[d]["t"]), "updated": raws[d]["t"],
               "criteria": crit, "stocks": stocks})

    for sub, keep in (("raw", KEEP_RAW), *((k, SHOW_DAYS) for k in KINDS)):
        for d in _dated(os.path.join(state, sub))[:-keep]:
            os.remove(os.path.join(state, sub, f"{d}.json"))
    ready = sorted(set.intersection(*(set(_dated(os.path.join(state, k))) for k in KINDS)), reverse=True)
    _save(os.path.join(state, "index.json"),
          {"ver": VERSION, "updated": stamp,
           "days": [{"d": d, "final": _is_final(d, (raws.get(d) or {}).get("t", ""))} for d in ready]})
    last = {k: docs.get((k, show[-1]), (None, {}))[1] for k in KINDS}
    print(f"::notice title=개인·외국인 수급::{len(todo)}일 만듦 · 최신 {ready[0] if ready else '-'} · "
          + " · ".join(f"{k} {len(v)}종목" for k, v in last.items()))
    return True


if __name__ == "__main__":
    if "--state" not in sys.argv:
        sys.exit("사용법: python investor_flow.py --state <data/flow 폴더>")
    try:
        run(sys.argv[sys.argv.index("--state") + 1])
    except KrxError as e:
        # KRX가 러너에 따라 표 대신 다른 화면을 줄 때가 있다(2026-12-29 네 번 중 한 번). 저녁 실행이면 뒤에
        # 다시 받을 차례가 있으니 경고만 남기고, 확정 시각 뒤까지 못 받았을 때만 빨간불(메일)을 낸다.
        early = FIRST_HHMM <= datetime.now(KST).strftime("%H%M") < FINAL_HHMM
        print(f"::{'warning' if early else 'error'} title=개인·외국인 수급::KRX에서 받지 못했습니다 — {e}")
        sys.exit(0 if early else 1)
