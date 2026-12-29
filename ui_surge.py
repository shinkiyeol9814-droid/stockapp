"""
ui_surge.py — 거래대금 급증 스크리너 탭.

같은 시각 최근 20거래일 누적거래대금 중앙값보다 몇 배로 불어난 종목을 하루 네 번
(10:05 · 12:05 · 14:05 · 종가) 잡아낸 결과를 보여준다.

━━ 데이터는 별도 리포가 만든다 ━━
수집·포착은 shinkiyeol9814-droid/kosdaq-surge(GitHub Actions + cron-job.org)가 하고,
결과 JSON을 GitHub Pages로 공개한다. 이 탭은 그 JSON을 읽어 표로 그리기만 한다
— 시장 전체 스냅샷(4천 종목 × 하루 4번)을 이 리포에 커밋하면 배치 커밋이 앱을 재시작시키고
리포가 불어난다(AGENTS.md 리포지토리 비대화 방지). 기준 숫자는 index.json의 criteria를 따른다.

일자 파일 구조(kosdaq-surge/surge/screen.py):
  slots.{slot}.hits.{코드} = [배수, 시장 내 대금순위, 등급, 현재가, 등락률, 거래대금(억), 회전율%]
  stocks.{코드} = {n, m(K/Q), p, c, v(억), cap(억), turn, news[제목,언론사,URL,시각], k[[시,고,저,종]...]}

━━ 수급 화면 — 투신 | 개인 | 외국인 (개인·외국인은 2026-12-29) ━━
투신은 kosdaq-surge가, 개인·외국인은 이 리포의 investor_flow.py(flow_batch.yml)가 만든다. 개인·외국인은
이 앱에만 보여 달라는 요청이라 kosdaq-surge 사이트에는 없다. 결과는 batch-state 브랜치의 data/flow에
있고 구조는 investor_flow.py 머리말에 있다. 세 화면은 같은 표(_render_flow)를 쓰고, 다른 점은 _FLOW에 모았다.

투신 (2026-11-04, kosdaq-surge의 '투신 수급' 탭을 옮긴 것)
시총 300억~1조에서 투신이 많이 산 종목(오늘 많이 산)·연속 순매수 종목을 KRX 장 마감 뒤 확정치로 뽑은
결과(data/flow/index.json, data/flow/{기준일}.json — 구조는 kosdaq-surge/surge/flow.py 머리말)를 그린다.
  stocks.{코드} = {n, m, p 종가, c 등락률, cap 시총(억), net 그날 순매수(억), pct 시총 대비(%),
                   bd 매수일 수, st 연속 매수일, sum 누적(억), s 일별 순매수(억) 오래된 순,
                   t/k 1이면 '오늘 많이 산'/'연속 순매수', ohlc 3개월 일봉}
"""
import base64
import html

import pandas as pd
import requests
import streamlit as st

from ui_common import page_header, naver_link, naver_name_column
from ui_company import notion_grade_links, notion_grade_column, clear_notion_cache
from ui_mobile import disable_keyboard

# Pages가 1순위(CDN), 실패하면 raw. 둘 다 공개 URL이라 토큰이 필요 없다.
_SOURCES = [
    "https://shinkiyeol9814-droid.github.io/kosdaq-surge/data",
    "https://raw.githubusercontent.com/shinkiyeol9814-droid/kosdaq-surge/main/docs/data",
]
_SITE = "https://shinkiyeol9814-droid.github.io/kosdaq-surge/"
SLOTS = ["1005", "1205", "1405", "close"]
LABEL = {"all": "종합", "1005": "10:05", "1205": "12:05", "1405": "14:05", "close": "종가"}
_WD = "월화수목금토일"

_UP, _DOWN, _FLAT = "#ef5350", "#1565C0", "#888"
_STAR = "#f5a623"


def _fetch(path: str):
    last = None
    for base in _SOURCES:
        try:
            r = requests.get(f"{base}/{path}", timeout=8)
            if r.status_code == 200:
                return r.json()
            last = RuntimeError(f"HTTP {r.status_code}")
        except Exception as e:
            last = e
    raise last


@st.cache_data(ttl=300, show_spinner=False)
def _get_index():
    """일자 목록·시각별 건수·기준값. 실패는 예외로 — 빈 결과를 5분간 붙잡지 않게."""
    return _fetch("index.json")


@st.cache_data(ttl=3600, show_spinner=False)
def _get_day(day: str, updated: str):
    """일자 파일. updated를 키에 넣어, 새 수집이 올라오면(색인 갱신) 자동으로 다시 받는다."""
    return _fetch(f"days/{day}.json")


# 개인·외국인 수급은 이 리포의 batch-state 브랜치에 있다(investor_flow.py). raw는 CDN이 몇 분 늦어
# 토큰이 있으면 Contents API를 먼저 쓴다 — earnings_store와 같은 이유.
_REPO = "shinkiyeol9814-droid/stockapp"


def _fetch_state(path: str):
    try:
        tok = st.secrets.get("GH_PAT") or st.secrets.get("GITHUB_TOKEN", "")
    except Exception:            # secrets.toml이 없는 로컬
        tok = ""
    raw = (f"https://raw.githubusercontent.com/{_REPO}/batch-state/data/flow/{path}", {})
    api = (f"https://api.github.com/repos/{_REPO}/contents/data/flow/{path}?ref=batch-state",
           {"Accept": "application/vnd.github.raw", **({"Authorization": f"token {tok}"} if tok else {})})
    last = None
    for url, headers in ([api, raw] if tok else [raw, api]):
        try:
            r = requests.get(url, headers=headers, timeout=8)
            if r.status_code == 200:
                return r.json()
            last = RuntimeError(f"HTTP {r.status_code}")
        except Exception as e:
            last = e
    raise last


@st.cache_data(ttl=300, show_spinner=False)
def _get_flow_index(kind: str = "inv"):
    """수급 일자 목록 {ver, updated, days: [{d, ...}]} — 최신 일자가 앞. kind는 _FLOW의 키."""
    return _fetch("flow/index.json") if kind == "inv" else _fetch_state("index.json")


@st.cache_data(ttl=3600, show_spinner=False)
def _get_flow_day(day: str, updated: str, kind: str = "inv"):
    return _fetch(f"flow/{day}.json") if kind == "inv" else _fetch_state(f"{kind}/{day}.json")


# ── 화면 조각 ────────────────────────────────────────────────────────────────
def _clr(v):
    return _UP if v > 0 else _DOWN if v < 0 else _FLAT


def _rules_html(c: dict) -> str:
    eok = lambda w: f"{w / 1e8:,.0f}"
    scale = dict((s, r) for r, s in c["scale"])
    turn = dict((s, p) for p, s in c["turnover"])
    rows = "".join(
        f'<tr><td style="color:{_STAR};padding:3px 10px 3px 0;">{"★" * s}</td>'
        f'<td style="padding:3px 10px 3px 0;">시장 내 대금 {scale.get(s, "-")}위 이내</td>'
        f'<td style="padding:3px 0;">회전율 {turn.get(s, "-")}% 이상</td></tr>'
        for s in (3, 2, 1))
    return (
        f'<div style="font-size:12.5px;color:#555;line-height:1.55;">'
        f'시가총액 <b>{eok(c["min_mcap"])}억</b> 이상 · 최근 <b>{c["base_days"]}거래일</b> 같은 시각 '
        f'누적거래대금 <b>중앙값의 {c["multiple"]:g}배</b> 이상 · 누적거래대금 장중 '
        f'<b>{eok(c["min_value"]["1005"])}억</b> / 종가 <b>{eok(c["min_value"]["close"])}억</b> 이상'
        f'<div style="margin:6px 0 2px;">등급은 두 기준 중 높은 쪽 — 규모(같은 시장 안 거래대금 순위)는 큰 종목에, '
        f'손바뀜(거래대금 ÷ 시총)은 작은 종목에 유리하다. 별이 없으면 배수로는 급증이지만 시장 전체로는 크지 않다는 뜻.</div>'
        f'<table style="border-collapse:collapse;font-size:12.5px;">{rows}</table>'
        f'<div style="margin-top:4px;">점 네 개 = 10:05 · 12:05 · 14:05 · 종가 중 잡힌 시각. '
        f'여러 시각에 걸쳐 잡힐수록 하루 내내 이어진 급증이다.</div></div>'
    )


# ── 표 데이터 ────────────────────────────────────────────────────────────────
def _rows(doc: dict, slot: str) -> list:
    stocks = doc.get("stocks", {})
    slots = doc.get("slots", {})
    hit_on = lambda code: [s for s in SLOTS if code in slots.get(s, {}).get("hits", {})]
    out = []
    if slot == "all":
        for code, st_ in stocks.items():
            on = hit_on(code)
            hs = [slots[s]["hits"][code] for s in on]
            if not hs:
                continue
            out.append({"code": code, "st": st_, "on": on, "cnt": len(on),
                        "grade": max(h[2] for h in hs), "mult": max(h[0] for h in hs),
                        "price": st_.get("p", 0), "chg": st_.get("c", 0), "value": st_.get("v", 0),
                        "turn": st_.get("turn", 0), "cap": st_.get("cap", 0)})
    else:
        for code, h in slots.get(slot, {}).get("hits", {}).items():
            st_ = stocks.get(code, {})
            on = hit_on(code)
            out.append({"code": code, "st": st_, "on": on, "cnt": len(on), "grade": h[2], "mult": h[0],
                        "price": h[3], "chg": h[4], "value": h[5], "turn": h[6], "cap": st_.get("cap", 0)})
    return out


# ── 표(정렬 가능) ─────────────────────────────────────────────────────────────
# st.dataframe은 헤더를 누르면 그 열로 정렬된다. 열 순서는 사용자가 정했다(2026-10-26):
# 시각 · 등급 · 종목 · 등락률 · 3개월 · 뉴스 · 배수 · 현재가 · 시총 · 거래대금 · 회전율.
# 카드 보기(일봉 캔들·뉴스 링크)는 같은 날 요청으로 없앴다 — 표 하나만 둔다.
_TABLE_COLS = {
    "포착":        dict(kind="text",   label="포착 시각", width="small",
                        help="왼쪽부터 10:05 · 12:05 · 14:05 · 종가. ●는 그 시각에 잡힌 것"),
    "등급":        dict(kind="text",   label="등급", width="small"),
    # 종목명 자체에 네이버 금융 링크를 건다 — 만드는 쪽도 읽는 쪽도 ui_common의
    # naver_link / naver_name_column이다(왜 프래그먼트로 실어 보내는지, 왜 뒤에
    # 공백을 채우는지는 그쪽 머리말에 적어 두었다).
    # 폭은 픽셀로 — "medium"(약 200px)은 이름에 비해 빈칸이 너무 컸다.
    "종목":        dict(kind="namelink", label="종목", width=110),
    # 노션 기업분석 DB의 등급 — 신고가 표와 같은 열(2026-11-14 요청).
    "노션":        dict(kind="notion", label="노션", width="small"),
    "등락률":      dict(kind="num",    label="등락률", fmt="%+.2f%%", width="small"),
    "3개월":       dict(kind="chart",  label="3개월 종가"),
    "최근 뉴스":   dict(kind="text",   label="최근 뉴스", width="large"),
    "배수":        dict(kind="num",    label="배수", fmt="%.1f배", width="small"),
    "현재가":      dict(kind="num",    label="현재가", fmt="%,d", width="small"),
    "시총(억)":    dict(kind="num",    label="시총(억)", fmt="%,d", width="small"),
    "거래대금(억)": dict(kind="num",   label="거래대금(억)", fmt="%,.1f", width="small"),
    "회전율":      dict(kind="num",    label="회전율", fmt="%.1f%%", width="small"),
}


def _table_df(rows) -> pd.DataFrame:
    out = []
    for r in rows:
        st_ = r["st"]
        nw = st_.get("news")
        closes = [c[3] for c in (st_.get("k") or [])]
        out.append({
            # 점 네 개로 '어느 시각에 잡혔는지' — 10:05 · 12:05 · 14:05 · 종가 순서.
            "포착": "".join("●" if sl in r["on"] else "○" for sl in SLOTS),
            "등급": "★" * (r["grade"] or 0),
            # 이름이 비면 정규식이 안 걸려 URL이 그대로 보이므로 코드로 메운다.
            # (뒤에 붙는 공백은 탭 영역 — ui_common.pad_tap_target 머리말 참고)
            "종목": naver_link(r["code"], st_.get("n")),
            "노션": str(st_.get("n") or ""),      # 아래에서 링크로 바꾼다
            "최근 뉴스": str(nw[0]) if nw else "",
            "3개월": closes or None,
            "배수": float(r["mult"] or 0),
            "현재가": float(r["price"] or 0),
            "등락률": float(r["chg"] or 0),
            "시총(억)": float(r["cap"] or 0),
            "거래대금(억)": float(r["value"] or 0),
            "회전율": float(r["turn"] or 0),
        })
    df = pd.DataFrame(out, columns=list(_TABLE_COLS))
    # 노션은 행마다 부르지 않고 한 번만 읽는다(10분 캐시).
    df["노션"] = notion_grade_links(df["노션"])
    return df


def _render_table(rows) -> None:
    df = _table_df(rows)
    cfg = {}
    for col, spec in _TABLE_COLS.items():
        kind, label, width = spec["kind"], spec["label"], spec.get("width")
        if kind == "num":
            cfg[col] = st.column_config.NumberColumn(label, format=spec["fmt"], width=width)
        elif kind == "chart":
            cfg[col] = st.column_config.LineChartColumn(label, width=width)
        elif kind == "notion":
            cfg[col] = notion_grade_column(label, width=width)
        elif kind == "namelink":
            cfg[col] = naver_name_column(label, width=width,
                                         help="누르면 네이버 금융 종목 페이지가 열립니다")
        else:
            cfg[col] = st.column_config.TextColumn(label, width=width, help=spec.get("help"))
    # 등락률만 한국 관례 색을 입힌다(상승 빨강·하락 파랑). 숫자 열에 Styler를
    # 걸어도 헤더 정렬은 그대로 동작한다.
    styled = df.style.map(lambda v: f"color:{_clr(v)};font-weight:600", subset=["등락률"])
    st.dataframe(styled, column_config=cfg, hide_index=True,
                 use_container_width=True,
                 height=min(len(df) * 35 + 38, 760))


# ── 다중 정렬·필터 ──────────────────────────────────────────────────────────
# 정렬 기준은 multiselect에서 고른 순서가 곧 우선순위다(예: 등급 높은순 → 등락률 높은순 =
# 같은 별 안에서 많이 오른 순). 표 보기도 이 순서로 처음 그려지고, 머리글을 누르면 그 열로
# 다시 정렬된다(st.dataframe 기본 동작).
_SORT_FIELDS = {"등급": "grade", "등락률": "chg", "배수": "mult",
                "거래대금": "value", "회전율": "turn", "포착 시각 수": "cnt"}
# '상승 종목 먼저'는 등락률 > 0인 종목을 한 덩어리로 위에 올린다(그 안의 순서는 뒤 기준이 정함).
_UP_FIRST = "상승 종목 먼저"
_SORT_OPTS = [_UP_FIRST] + [f"{name} {d}" for name in _SORT_FIELDS for d in ("높은순", "낮은순")]
# 기본 정렬(2026-11-04 사용자 요청): 오른 종목 중 등급 높은 것 → 그 안에서 많이 오른 순이 맨 위
_SORT_DEFAULT = [_UP_FIRST, "등급 높은순", "등락률 높은순"]
_GRADE_MIN = {"전체": 0, "★1+": 1, "★2+": 2, "★3": 3}
_CHG_DIR = ["전체", "상승", "하락"]


def _apply_sort(rows: list, slot: str, picks: list) -> None:
    """기본 순서를 깐 뒤 고른 기준을 우선순위 낮은 것부터 안정 정렬로 덧씌운다."""
    if slot == "all":
        rows.sort(key=lambda r: (-r["cnt"], -r["mult"]))     # 여러 시각에 걸칠수록 위로
    else:
        rows.sort(key=lambda r: -r["mult"])
    seen, keys = set(), []
    for p in picks:                      # 같은 항목을 두 방향으로 고르면 먼저 고른 쪽만
        if p == _UP_FIRST:
            keys.append((lambda r: (r["chg"] or 0) > 0, True))
            continue
        name, d = p.rsplit(" ", 1)
        if name not in seen:
            seen.add(name)
            keys.append(((lambda f: lambda r: r[f] or 0)(_SORT_FIELDS[name]), d == "높은순"))
    for key, desc in reversed(keys):
        rows.sort(key=key, reverse=desc)


def _sort_filter_controls(slot: str):
    """(정렬 기준 목록, 시장, 최소 등급, 등락 방향, 최소 포착 시각 수)."""
    # ⚠️ 펼침 제목에 현재 상태를 넣으면 고를 때마다 제목이 바뀌어 펼침이 새 요소로 취급돼
    # 닫혀 버린다(key를 줘도 마찬가지 — 하나 고를 때마다 다시 열어야 했다). 제목은 고정하고
    # 지금 적용된 정렬·필터는 아래 요약 줄(_active_text)에 보인다.
    with st.expander("정렬 · 필터", expanded=False, key="surge_sf"):
        picks = st.multiselect(
            "정렬 기준 (고른 순서가 우선순위)", _SORT_OPTS, default=_SORT_DEFAULT, key="surge_sortkeys",
            placeholder="모두 지우면: 여러 시각에 걸친 순 → 배수 큰 순")
        mkt = st.segmented_control("시장", ["전체", "코스피", "코스닥"], default="전체",
                                   key="surge_mkt") or "전체"
        # 등급(4칸)과 등락(3칸)을 한 줄에 두면 휴대폰 폭(375px)에서 '하락'이 화면 밖으로 나가 따로 둔다
        g = st.segmented_control("등급", list(_GRADE_MIN), default="전체", key="surge_fgrade") or "전체"
        d = st.segmented_control("등락", _CHG_DIR, default="전체", key="surge_fchg") or "전체"
        if slot == "all":
            n = st.segmented_control("포착 시각 수", [1, 2, 3, 4], default=1, key="surge_fcnt",
                                     format_func=lambda v: "전체" if v == 1 else f"{v}개 이상") or 1
        else:
            n = 1
    disable_keyboard("surge_sortkeys")
    return picks, mkt, g, d, n


def _active_text(picks, mkt, g, d, n) -> str:
    parts = []
    if picks:
        parts.append("정렬 " + " → ".join(picks))
    if mkt != "전체":
        parts.append(f"{mkt}만")
    if g != "전체":
        parts.append(f"등급 {g}")
    if d != "전체":
        parts.append(f"{d}만")
    if n > 1:
        parts.append(f"{n}개 시각 이상")
    return " · ".join(parts)


# ── 수급 (투신 | 개인 | 외국인) ──────────────────────────────────────────────
# 투신은 원본 화면(kosdaq-surge docs/app.js renderFlow)과 같은 열·같은 기본 순서(시총 대비 큰 순).
# 개인·외국인은 파는 쪽도 봐야 쓸모가 있어 목록이 넷이다(sell = 파는 쪽 목록).
_FTABS2 = {"b": "많이 산", "s": "많이 판", "kb": "연속 순매수", "ks": "연속 순매도"}
_FLOW = {
    "inv": dict(name="투신", tabs={"t": "오늘 많이 산", "k": "연속 순매수"}),
    "ind": dict(name="개인", tabs=_FTABS2),
    "for": dict(name="외국인", tabs=_FTABS2),
}
_SELL_TABS = {"s", "ks"}


def _in_tab(x: dict, tab: str) -> bool:
    """투신은 t·k 칸이 1인지, 개인·외국인은 l 목록에 들었는지."""
    return tab in x["l"] if "l" in x else bool(x.get(tab))


# 시총 대비 단계 — box_pct(설정, 0.3%) 이상 연하게, 0.5% 중간, 1% 진하게. 원본 app.js PILL과 같은 값.
_PILL = (0.5, 1.0)
_PILL_STYLE = {1: "background-color:rgba(239,83,80,0.14);color:#c62828;font-weight:600",
               2: "background-color:rgba(239,83,80,0.7);color:#fff;font-weight:600",
               3: f"background-color:{_UP};color:#fff;font-weight:700"}
_PILL_SELL = {1: "background-color:rgba(21,101,192,0.12);color:#1565C0;font-weight:600",
              2: "background-color:rgba(21,101,192,0.65);color:#fff;font-weight:600",
              3: f"background-color:{_DOWN};color:#fff;font-weight:700"}
_FLOW_SORT = {"시총 대비": "pct", "순매수": "net", "매수일": "bd", "연속": "st",
              "누적": "sum", "등락률": "c", "시총": "cap"}
_FLOW_SORT_OPTS = [f"{name} {d}" for name in _FLOW_SORT for d in ("높은순", "낮은순")]


_MKT_NAME = {"K": "코스피", "Q": "코스닥"}


def _won(w: float) -> str:
    """원 단위 금액 -> '3조' / '5,000억'. 상한이 조 단위라 억으로만 적으면 자릿수가 길다."""
    if abs(w) >= 1e12:
        v = w / 1e12
        return f"{v:,.0f}조" if abs(v - round(v)) < 0.05 else f"{v:,.1f}조"
    return f"{w / 1e8:,.0f}억"


def _flow_scope_text(c: dict) -> str:
    """
    대상 종목 범위 한 줄.

    ⚠️ **원본 리포가 criteria 모양을 바꾼다.** ver 4(2026-11-11)에서 하한
    `min_mcap`이 사라지고 상한 `max_mcap`이 숫자에서 **시장별 dict**가 됐다
    ({"K": 3e12, "Q": null} — 코스피만 3조 이하, 코스닥은 제한 없음).
    예전 모양(숫자 둘)으로 돌아가도 읽히게 둘 다 받는다. 값은 원 단위다
    (종목의 `cap`은 억원이라 단위가 서로 다르니 섞지 말 것).
    """
    lo, hi = c.get("min_mcap"), c.get("max_mcap")
    if isinstance(hi, dict):
        body = " · ".join(
            f"{nm} {('시총 ' + _won(hi[m]) + ' 이하') if hi.get(m) else '전 종목'}"
            for m, nm in _MKT_NAME.items() if m in hi)
    else:
        rng = [s for s in (f"{_won(lo)} 이상" if lo else "",
                           f"{_won(hi)} 이하" if hi else "") if s]
        body = ("시총 " + " · ".join(rng)) if rng else ""
    return f'대상은 <b>{body}</b>. ' if body else ""


def _flow_rules_html(c: dict) -> str:
    pill = lambda t, txt: (f"<span style='{_PILL_STYLE[t]};padding:1px 7px;border-radius:999px;'>"
                           f"{txt}</span>")
    box = c.get("box_pct", 0.3)
    return (
        f'<div style="font-size:12.5px;color:#555;line-height:1.6;">'
        f'{_flow_scope_text(c)}투신 순매수는 KRX '
        f'투자자별 순매수(기관 중 투자신탁)의 장 마감 뒤 확정치다.'
        f'<div style="margin-top:4px;"><b>오늘 많이 산</b> — 기준일 투신 순매수가 시가총액의 '
        f'<b>{c["min_pct"]:g}%</b> 이상.</div>'
        f'<div><b>연속 순매수</b> — 기준일까지 <b>{c["streak"]}일</b> 이상 연속 순매수, 또는 최근 '
        f'<b>{c["days"]}거래일</b> 중 <b>{c["buy_days"]}일</b> 이상 순매수(그 기간 누적도 순매수).</div>'
        f'<div style="margin-top:4px;">막대는 최근 {c["days"]}거래일 투신 순매수 — 위로 빨강은 순매수, '
        f'아래로 파랑은 순매도. 시총 대비는 {pill(1, f"{box:g}%")} '
        f'{pill(2, f"{_PILL[0]:g}%")} {pill(3, f"{_PILL[1]:g}%")} 이상으로 나눠 진하게.</div></div>'
    )


def _flow_rules2_html(c: dict, who: str) -> str:
    """개인·외국인 기준 설명 — 숫자는 결과 파일의 criteria를 따른다."""
    scope = "외국인은 KRX의 외국인과 기타외국인을 더한 값이다. " if who == "외국인" else ""
    return (
        f'<div style="font-size:12.5px;color:#555;line-height:1.6;">'
        f'대상은 <b>코스피·코스닥 시총 {_won(c["min_cap"])} 이상</b>. {scope}KRX 투자자별 순매수로, 평일 18:30에 1차로 받고 '
        f'23:30에 다시 받아 확정한다.'
        f'<div style="margin-top:4px;"><b>많이 산 · 많이 판</b> — 기준일 순매수(순매도)가 시가총액의 '
        f'<b>{c["min_pct"]:g}%</b> 이상이거나 <b>{c["big_net"]:,}억</b> 이상.</div>'
        f'<div><b>연속 순매수 · 연속 순매도</b> — <b>{c["streak"]}일</b> 이상 이어졌거나 최근 '
        f'<b>{c["days"]}거래일</b> 중 <b>{c["buy_days"]}일</b> 이상이면서, 그 기간 누적이 시가총액의 '
        f'<b>{c["sum_pct"]:g}%</b> 또는 <b>{c["big_sum"]:,}억</b> 이상.</div>'
        f'<div style="margin-top:4px;">막대는 최근 {c["days"]}거래일 {who} 순매수 — 위로 빨강은 순매수, '
        f'아래로 파랑은 순매도.</div></div>'
    )


def _flow_bars_uri(s: list):
    """최근 N거래일 순매수 막대(위 빨강·아래 파랑) SVG — 원본 flowBars와 같은 모양.
    st.dataframe은 셀에 HTML을 못 넣고 BarChartColumn은 한 색이라, 이미지(data URI)로 넣는다."""
    if not s:
        return None
    W, H = 90, 26
    step = W / len(s)
    bw = max(2, step * 0.66)
    m = max(abs(v) for v in s) or 1
    mid = H / 2
    rects = []
    for i, v in enumerate(s):
        h = max(1 if v else 0, abs(v) / m * (mid - 1))
        x = i * step + (step - bw) / 2
        rects.append(f'<rect x="{x:.1f}" y="{(mid - h if v > 0 else mid):.1f}" width="{bw:.1f}" '
                     f'height="{h:.1f}" fill="{_UP if v > 0 else _DOWN}"/>')
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">'
           f'<line x1="0" x2="{W}" y1="{mid}" y2="{mid}" stroke="#d9dde3" stroke-width="1"/>'
           + "".join(rects) + "</svg>")
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def _pill_tier(p: float, box: float) -> int:
    p = round(p, 2)          # 보이는 숫자(소수 둘째)로 단계를 정한다 — 원본과 같게
    return 3 if p >= _PILL[1] else 2 if p >= _PILL[0] else 1 if p >= box else 0


def _render_flow_table(rows: list, nd: int, box: float, who: str = "투신", sell: bool = False) -> None:
    """sell이면 파는 쪽 목록 — 매수일·연속 칸이 '판 날'을 센다."""
    act = "순매도" if sell else "순매수"
    streak = (lambda v: -v if v < 0 else None) if sell else (lambda v: v if v > 0 else None)
    df = pd.DataFrame([{
        "종목": naver_link(r["code"], r.get("n")),
        "노션": str(r.get("n") or ""),        # 아래에서 링크로 바꾼다
        "추이": _flow_bars_uri(r.get("s")),
        "3개월": (r.get("px") or [k[3] for k in (r.get("ohlc") or [])]) or None,
        "순매수(억)": float(r.get("net") or 0),
        "시총 대비": float(r.get("pct") or 0),
        "매수일": int(r.get("sd" if sell else "bd") or 0),
        "연속": streak(float(r.get("st") or 0)),              # 0일은 빈칸(원본은 '–')
        "누적(억)": float(r.get("sum") or 0),
        "종가": float(r.get("p") or 0),
        "등락률": float(r.get("c") or 0),
        "시총(억)": float(r.get("cap") or 0),
    } for r in rows])
    df["노션"] = notion_grade_links(df["노션"])
    cc = st.column_config
    cfg = {
        "종목": naver_name_column("종목", width=110,
                                  help="누르면 네이버 금융 종목 페이지가 열립니다"),
        "노션": notion_grade_column(),
        "추이": cc.ImageColumn(f"{who} 순매수 추이", width=100,
                              help=f"최근 {nd}거래일 — 위 빨강 순매수, 아래 파랑 순매도"),
        "3개월": cc.LineChartColumn("3개월 종가"),
        "순매수(억)": cc.NumberColumn("순매수(억)", format="%+,.1f", width="small"),
        "시총 대비": cc.NumberColumn("시총 대비", format="%.2f%%", width="small"),
        "매수일": cc.NumberColumn("매도일" if sell else "매수일", format=f"%d/{nd}", width="small",
                                help=f"최근 {nd}거래일 중 {who}이 {act}한 날"),
        "연속": cc.NumberColumn("연속", format="%d일", width="small"),
        "누적(억)": cc.NumberColumn("누적(억)", format="%+,.1f", width="small"),
        "종가": cc.NumberColumn("종가", format="%,d", width="small"),
        "등락률": cc.NumberColumn("등락률", format="%+.2f%%", width="small"),
        "시총(억)": cc.NumberColumn("시총(억)", format="%,d", width="small"),
    }

    def pct_style(v):
        t = _pill_tier(-v if sell else v, box)
        return (_PILL_SELL if sell else _PILL_STYLE)[t] if t else f"color:{_clr(v)}"

    styled = (df.style
              .map(lambda v: f"color:{_clr(v)};font-weight:700", subset=["순매수(억)"])
              .map(lambda v: f"color:{_clr(v)}", subset=["누적(억)"])
              .map(lambda v: f"color:{_clr(v)};font-weight:600", subset=["등락률"])
              .map(pct_style, subset=["시총 대비"])
              .map(lambda v: "font-weight:700" if v == v and v else "", subset=["연속"]))
    st.dataframe(styled, column_config=cfg, hide_index=True, use_container_width=True,
                 height=min(len(df) * 35 + 38, 760))


def _render_flow(kind: str = "inv") -> None:
    who, tabs = _FLOW[kind]["name"], _FLOW[kind]["tabs"]
    try:
        fidx = _get_flow_index(kind)
    except Exception as e:
        st.error(f"❌ {who} 수급 데이터를 가져오지 못했습니다: {type(e).__name__}")
        return
    fdays = fidx.get("days") or []
    if not fdays:
        st.info(f"아직 모인 {who} 수급 데이터가 없습니다.")
        return
    st.caption(f"KRX 투자자별 순매수({who}) · 장 마감 뒤 하루치 · 갱신 {fidx.get('updated', '-')}")

    from datetime import date
    by_day = {d["d"]: d for d in fdays}

    # 건수는 옆 목록 버튼에 있다 — 여기 넣으면 목록을 바꿔도 선택 상자 글자가 바로 안 바뀌었다
    def _day_label(d):
        return f"{d[5:]} ({_WD[date.fromisoformat(d).weekday()]})"

    # 투신·개인·외국인을 오가도 보던 기준일이 유지되게 한다(그 화면에 그날이 없으면 최신일).
    kday, ktab = ("flow_day", "flow_tab") if kind == "inv" else (f"flow_day_{kind}", f"flow_tab_{kind}")
    if st.session_state.get("flow_kind_prev") != kind:
        prev = st.session_state.get("flow_day_last")
        st.session_state[kday] = prev if prev in by_day else fdays[0]["d"]
        st.session_state["flow_kind_prev"] = kind

    # 일자 선택 + 목록 버튼 한 줄 — 거래대금 급증 화면의 surge_bar와 같은 모양(app.py CSS 3-2)
    with st.container(key="flow_bar", horizontal=True, vertical_alignment="center", gap="small"):
        day = st.selectbox("기준일", list(by_day), format_func=_day_label, key=kday,
                           label_visibility="collapsed", width=130)
        try:
            f = _get_flow_day(day, fidx.get("updated", ""), kind)
        except Exception as e:
            st.error(f"❌ {day} 데이터를 가져오지 못했습니다: {type(e).__name__}")
            return
        stocks = f.get("stocks", {})
        counts = {k: sum(1 for x in stocks.values() if _in_tab(x, k)) for k in tabs}
        first = next(iter(tabs))
        tab = st.segmented_control("목록", list(tabs), default=first, key=ktab,
                                   format_func=lambda k: f"{tabs[k]} ({counts[k]})",
                                   label_visibility="collapsed") or first
    st.session_state["flow_day_last"] = day
    disable_keyboard(kday)
    sell = tab in _SELL_TABS

    c = f.get("criteria", {})
    if c:
        with st.expander(f"{who} 수급 기준", expanded=False):
            try:
                st.markdown(_flow_rules_html(c) if kind == "inv" else _flow_rules2_html(c, who),
                            unsafe_allow_html=True)
            except Exception as e:
                # 💡 이 펼침은 '설명'일 뿐인데 KeyError 하나로 탭 전체가 빨간 트레이스백이
                # 됐다(2026-11-11, 원본이 criteria를 ver 4로 바꿔 min_mcap이 사라짐).
                # 원본 리포는 예고 없이 모양을 바꾸므로, 여기서만 접고 표는 그린다.
                st.caption(f"기준 표기를 읽지 못했습니다 ({type(e).__name__}) — 아래 표는 정상입니다.")
                print(f"[ui_surge] {who} 기준 표기 실패: {type(e).__name__}: {e} / criteria={c}")

    # 제목 고정 — 이유는 _sort_filter_controls 참고
    with st.expander("정렬 · 필터", expanded=False, key="flow_sf"):
        picks = st.multiselect("정렬 기준 (고른 순서가 우선순위)", _FLOW_SORT_OPTS, key="flow_sortkeys",
                               placeholder=f"기본: 시총 대비 {'순매도' if sell else '순매수'} 큰 순")
        mkt = st.segmented_control("시장", ["전체", "코스피", "코스닥"], default="전체",
                                   key="flow_mkt") or "전체"
    disable_keyboard("flow_sortkeys")

    rows = [{"code": code, **x} for code, x in stocks.items() if _in_tab(x, tab)]
    total = len(rows)
    if mkt != "전체":
        rows = [r for r in rows if r.get("m") == ("K" if mkt == "코스피" else "Q")]
    rows.sort(key=lambda r: (r.get("pct") or 0) * (1 if sell else -1))
    seen, keys = set(), []
    for p in picks:
        name, d = p.rsplit(" ", 1)
        if name not in seen:
            seen.add(name)
            keys.append((_FLOW_SORT[name], d == "높은순"))
    for field, desc in reversed(keys):
        rows.sort(key=lambda r: r.get(field) or 0, reverse=desc)

    nd = len(f.get("days") or [])
    base = f.get("d", day)
    wd = _WD[date.fromisoformat(base).weekday()]
    active = " · ".join((["정렬 " + " → ".join(picks)] if picks else [])
                        + ([f"{mkt}만"] if mkt != "전체" else []))
    st.markdown(
        f"<div style='font-size:12.5px;color:#666;margin:2px 0 6px;'>"
        f"{tabs[tab]} <b>{len(rows)}</b>종목"
        + (f" (필터 전 {total})" if len(rows) != total else "")
        + f" · 기준일 {base[5:]} ({wd}) "
        + ("장 마감 뒤 확정치" if f.get("final", True) else "1차 집계 (23:30에 확정)")
        + (f"<div style='color:#c98a00;margin-top:2px;'>아직 {nd}거래일치만 모였다 — "
           f"매수일·연속일은 {nd}일 안에서 센 값이다.</div>" if nd < c.get("days", nd) else "")
        + (f"<div style='color:#555;margin-top:2px;'>적용 중: {html.escape(active)}</div>" if active else "")
        + "</div>",
        unsafe_allow_html=True,
    )
    if not rows:
        st.info("이 조건에 해당하는 종목이 없습니다.")
        return
    _render_flow_table(rows, nd, c.get("box_pct", 0.3), who, sell)
    st.caption(f"정렬 · 필터 순서로 표시 · 열 머리글을 누르면 그 열로 다시 정렬 · "
               f"{who} 순매수는 KRX 정보데이터시스템"
               + (f" 확정치 · 수집 리포 [kosdaq-surge]({_SITE})" if kind == "inv" else ""))


def render_surge():
    if page_header("거래대금 급증 스크리너", "surge"):
        _get_index.clear()
        _get_day.clear()
        _get_flow_index.clear()
        _get_flow_day.clear()
        clear_notion_cache()          # 노션에서 등급을 고쳤을 때 바로 반영되게
        st.rerun()

    # 두 화면 — 거래대금 급증(장중 4번) / 수급(장 마감 뒤). 수급은 투신 | 개인 | 외국인으로 나뉜다.
    view = st.segmented_control("화면", ["거래대금 급증", "수급"], default="거래대금 급증",
                                key="surge_view", label_visibility="collapsed") or "거래대금 급증"
    if view == "수급":
        kind = st.segmented_control("투자자", list(_FLOW), default="inv", key="flow_kind",
                                    format_func=lambda k: _FLOW[k]["name"],
                                    label_visibility="collapsed") or "inv"
        _render_flow(kind)
        return

    try:
        idx = _get_index()
    except Exception as e:
        st.error(f"❌ 스크리너 데이터를 가져오지 못했습니다: {type(e).__name__}")
        return
    days = idx.get("days") or []
    if not days:
        st.info("아직 수집된 날이 없습니다.")
        return

    c = idx.get("criteria", {})
    st.caption(f"같은 시각 최근 {c.get('base_days', 20)}거래일 누적거래대금 중앙값의 "
               f"{c.get('multiple', 3):g}배 이상 · 하루 4번 수집 · 갱신 {idx.get('updated', '-')}")
    if c:
        with st.expander("포착 기준과 등급", expanded=False):
            st.markdown(_rules_html(c), unsafe_allow_html=True)

    def _day_label(d):
        from datetime import date
        dd = date.fromisoformat(d["d"])
        return f"{d['d'][5:]} ({_WD[dd.weekday()]}) · {d['n'].get('all', 0)}종목"

    by_day = {d["d"]: d for d in days}
    # 일자 선택 바로 옆에 시각 버튼 — 표/카드 전환을 없앤 자리. 가로 컨테이너라 화면이 좁으면
    # 시각 버튼이 다음 줄로 내려간다(휴대폰 375px에서 한 줄에 다 들어가지 않는다).
    # 버튼 글자·여백 축소는 app.py 전역 CSS(st-key-surge_bar).
    with st.container(key="surge_bar", horizontal=True, vertical_alignment="center", gap="small"):
        day = st.selectbox("일자", list(by_day), format_func=lambda d: _day_label(by_day[d]),
                           key="surge_day", label_visibility="collapsed", width=190)
        try:
            doc = _get_day(day, idx.get("updated", ""))
        except Exception as e:
            st.error(f"❌ {day} 데이터를 가져오지 못했습니다: {type(e).__name__}")
            return
        counts = {s: len(doc.get("slots", {}).get(s, {}).get("hits", {})) for s in SLOTS}
        counts["all"] = len(doc.get("stocks", {}))
        avail = ["all"] + [s for s in SLOTS if s in doc.get("slots", {})]
        slot = st.segmented_control("시각", avail, default="all", key=f"surge_slot_{day}",
                                    format_func=lambda s: f"{LABEL[s]} ({counts[s]})",
                                    label_visibility="collapsed") or "all"
    disable_keyboard("surge_day")

    rows = _rows(doc, slot)
    picks, mkt, glabel, chg_dir, cnt_min = _sort_filter_controls(slot)
    gmin = _GRADE_MIN[glabel]
    active = _active_text(picks, mkt, glabel, chg_dir, cnt_min)
    total = len(rows)
    rows = [r for r in rows
            if (mkt == "전체" or r["st"].get("m") == ("K" if mkt == "코스피" else "Q"))
            and (r["grade"] or 0) >= gmin
            and (chg_dir == "전체" or ((r["chg"] or 0) > 0 if chg_dir == "상승" else (r["chg"] or 0) < 0))
            and r["cnt"] >= cnt_min]
    _apply_sort(rows, slot, picks)

    all4 = sum(1 for r in rows if r["cnt"] == len(SLOTS))
    taken = doc.get("slots", {}).get(slot, {}).get("t", "") if slot != "all" else ""
    note = doc.get("note")
    badge = (f"<span style='display:inline-block;white-space:nowrap;background:#6b7a8c;color:#fff;font-size:10.5px;font-weight:700;"
             f"padding:1px 6px;border-radius:3px;margin-left:6px;'>{html.escape(note)}</span>") if note else ""
    st.markdown(
        f"<div style='font-size:12.5px;color:#666;margin:2px 0 6px;'>"
        f"{LABEL[slot]} 포착 <b>{len(rows)}</b>종목"
        + (f" (필터 전 {total})" if len(rows) != total else "")
        + (f" · 네 시각 모두 <b>{all4}</b>" if slot == "all" else "")
        + (f" · 수집 {html.escape(taken[11:16])}" if taken else "")
        + f"{badge}"
        + (f"<div style='color:#555;margin-top:2px;'>적용 중: {html.escape(active)}</div>" if active else "")
        + "</div>",
        unsafe_allow_html=True,
    )

    if not rows:
        st.info("이 조건에 잡힌 종목이 없습니다.")
        return

    _render_table(rows)
    st.caption(f"정렬 · 필터 순서로 표시 · 열 머리글을 누르면 그 열로 다시 정렬 · "
               f"시세는 네이버 금융 공개 데이터 · 수집 리포 [kosdaq-surge]({_SITE})")
