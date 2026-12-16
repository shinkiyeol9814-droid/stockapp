"""
ui_sector.py — 섹터(업종)별 등락률 탭.
네이버 금융 '업종별 시세'(KRX 공식 업종 분류) 기준으로 장중 어떤 산업군이
많이 오르고/내리고 있는지 한눈에 보여준다.
"""
import streamlit as st
from ui_common import section_title, naver_link, naver_name_column
from ui_company import notion_grade_links, notion_grade_column
import pandas as pd
import requests
import re
import html
import urllib.parse
import xml.etree.ElementTree as ET
import concurrent.futures
from krx_listing import fetch_krx_marcap
import sector_groups
import sector_history
import os
import json
from datetime import datetime, timezone, timedelta

from ui_mobile import disable_keyboard

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}
# 💡 네이버 레거시 페이지(finance.naver.com/sise/...)는 2026-09월 폐기됐다.
# 지금은 stock.naver.com SPA로 302 리다이렉트되고 서버가 표를 내려주지 않아
# read_html이 "No tables found"로 떨어졌다 — 섹터 탭이 통째로 빈 화면이 된
# 원인이다. (같은 계열인 item/main.naver도 함께 죽었다.)
#
# 그래서 스크래핑을 걷어내고 직접 계산한다:
#   업종 분류 ← KRX KIND corpList (종목코드 → 업종, 158개 분류)
#   시세     ← krx_listing.fetch_krx_marcap (종목별 등락률 / 시가총액)
# 둘 다 이미 앱이 쓰던 소스라 새 의존이 늘지 않고, 네이버가 또 화면을 바꿔도
# 영향을 받지 않는다.
# 업종 분류(KIND → 커밋된 디스크 캐시 data/listing/krx_industry.csv)와 업종 집계는
# sector_history.py로 옮겼다 — 날짜별로 쌓는 배치와 이 화면이 같은 계산을 써야 같은 날 숫자가
# 맞는다. KIND는 클라우드 IP에서 자주 막혀 디스크 캐시가 최후 방어선이다.
_MIN_MEMBERS = sector_history.MIN_MEMBERS
_industry_from_kind = sector_history.industry_from_kind
_industry_from_disk = sector_history.industry_from_disk
_save_industry_to_disk = sector_history.save_industry_to_disk


@st.cache_data(ttl=21600, show_spinner=False)
def _industry_map():
    """종목코드 → 업종명. KIND 우선, 실패하면 커밋된 디스크 캐시로 폴백."""
    live = _industry_from_kind()
    if live:
        _save_industry_to_disk(live)
        return live
    cached = _industry_from_disk()
    if cached:
        return cached
    raise RuntimeError("업종 분류 조회 실패 (KIND / 디스크 캐시 모두 실패)")


@st.cache_data(ttl=180, show_spinner=False)
def _merged_quotes():
    """종목별 시세 + 업종명을 붙인 표. 업종 집계와 종목 드릴다운이 함께 쓴다."""
    try:
        q = fetch_krx_marcap()
        ind = _industry_map()
    except Exception as e:
        print(f"[ui_sector] 시세/업종 조회 실패: {type(e).__name__}: {e}")
        return None
    df = q.copy()
    df.attrs["as_of"] = q.attrs.get("as_of", "")
    df["업종명"] = df["Code"].map(ind)
    df = df.dropna(subset=["업종명"])
    # 화면은 묶음(25개) 단위다 — KSIC 세분류 158개는 이름이 최대 37자이고 3종목짜리가
    # TOP5를 먹는다(2026-11-11 요청). 세부업종은 이 칼럼에 그대로 남아 있다.
    df["묶음"] = df["업종명"].map(sector_groups.group_of)
    # 스팩은 업종이 '금융 지원 서비스업'으로 묶이는데 거의 움직이지 않아
    # 그 업종 전체를 0% 쪽으로 끌어내린다. 제외한다.
    df = df[~df["Name"].astype(str).str.contains("스팩", na=False)]
    for c in ("ChagesRatio", "Marcap", "Close"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["ChagesRatio", "Marcap"])


@st.cache_data(ttl=180, show_spinner=False)
def get_sector_performance():
    """업종명 / 업종코드 / 등락률 / 상승·보합·하락 종목수. 실패하면 None."""
    try:
        q = fetch_krx_marcap()
        # ⚠️ 묶음맵을 넘겨 원시 시세에서 바로 집계한다. 세부업종으로 집계한 뒤
        # 종목수로 가중해 합치면 자동차·부품이 -0.70% ↔ +0.96%로 부호까지 뒤집힌다.
        rows = sector_history.compute_sector_table(
            q, sector_groups.group_map(_industry_map()))
        out = _rows_to_df(rows)
        if out is not None:
            out.attrs["as_of"] = q.attrs.get("as_of", "")
        return out
    except Exception as e:
        print(f"[ui_sector] 업종 집계 실패: {type(e).__name__}: {e}")
        return None


# 업종별 소속 종목 표의 열 폭(px). 휴대폰 가용 폭이 353px이라 다섯 칸을 눈으로
# 맞추면 맨 오른쪽 등락률이 잘린다 — 글자 폭(ui_common._text_px)에 셀 여백 14px을
# 더해 못박는다. 종목명 110은 ui_common.NAME_COL_PX(탭 영역) 그대로다.
# 합계 110+60+68+56+56 = 350.
# ⚠️ 폭을 줄이면 `notion_grade_links`·`naver_link`에 넘기는 width_px도 같이 줄일 것 —
#    그 공백이 곧 터치 판정 상자다(ui_common.pad_tap_target 머리말).
_PX_NOTION, _PX_PRICE, _PX_CAP, _PX_CHG = 60, 68, 56, 56


def _marcap_text(w) -> str:
    """시총(원) → '20조' / '6,440억'. 거래급증 탭 `ui_surge._won`과 같은 규칙이다.

    억으로만 적으면 대형주가 '5,000,000억'이 되어 휴대폰에서 한 줄을 먹는다.
    """
    if w is None or pd.isna(w):
        return "-"
    w = float(w)
    if abs(w) >= 1e12:
        v = w / 1e12
        return f"{v:,.0f}조" if abs(v - round(v)) < 0.05 else f"{v:,.1f}조"
    return f"{w / 1e8:,.0f}억"


def _rows_to_df(rows):
    """
    sector_history 행 → 화면용 표. 비면 None.
    행은 [업종, 등락률, 종목수, 상승, 보합, 하락] 또는 +[시총합] 7칸이다
    (시총합은 2026-11-11에 붙었다) — 자리로 꺼내 둘 다 받는다.
    """
    if not rows:
        return None
    return pd.DataFrame([{
        "업종명": r[0], "등락률": f"{r[1]:+.2f}%", "등락률_num": r[1], "전체": r[2],
        "상승": r[3], "보합": r[4], "하락": r[5],
        "업종코드": r[0],   # 드릴다운 키. 예전엔 네이버 업종번호였는데 이제 이름이 곧 키다.
    } for r in rows])


@st.cache_data(ttl=180, show_spinner=False)
def get_sector_stocks(no: str):
    """해당 묶음 소속 종목명 / 현재가 / 시총 / 등락률. 실패하면 None."""
    df = _merged_quotes()
    if df is None or df.empty:
        return None
    try:
        # 묶음 이름으로 찾되, 옛 스냅샷·옛 저장 파일이 세부업종 이름을 줄 수도 있어
        # 그때는 세부업종으로 떨어진다.
        g = df[df["묶음"] == no]
        if g.empty:
            g = df[df["업종명"] == no]
        if g.empty:
            return None
        # 💡 현재가는 숫자 그대로 돌려준다. 화면 쪽(render_sector_section)이
        # int()로 다시 포맷하므로 여기서 "2,135" 같은 문자열을 주면 거기서
        # ValueError로 죽는다.
        out = pd.DataFrame({
            # 종목명 자체가 네이버 금융 링크다(2026-11-14 요청).
            "종목명": [naver_link(c, n)
                       for c, n in zip(g["Code"].astype(str), g["Name"].astype(str))],
            # 노션 등급은 화면 쪽에서 붙인다 — 이 함수는 3분 캐시라 여기서 붙이면
            # 노션 쪽 10분 캐시와 수명이 엇갈린다. 그래서 원래 이름을 같이 둔다.
            "_이름": g["Name"].astype(str),
            "현재가": pd.to_numeric(g["Close"], errors="coerce"),
            # 시총도 숫자 그대로 둔다 — 화면 쪽에서 조/억으로 적는다(2026-12-17 요청).
            # `_merged_quotes`가 이미 Marcap을 숫자로 바꿔 두고 NaN 행을 버렸다.
            "시총": pd.to_numeric(g["Marcap"], errors="coerce"),
            "등락률": g["ChagesRatio"].map(lambda v: f"{v:+.2f}%"),
            "등락률_num": g["ChagesRatio"].astype(float),
        })
        return out.sort_values("등락률_num", ascending=False).reset_index(drop=True)
    except Exception as e:
        print(f"[ui_sector] 업종 종목 조회 실패: {type(e).__name__}: {e}")
        return None


_SNAP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "data", "sector", "last_snapshot.json")
_KST = timezone(timedelta(hours=9))


def _save_snapshot(df: pd.DataFrame) -> None:
    """장중 유효 스냅샷을 디스크에 남긴다. 실패해도 조회를 망치지 않는다."""
    try:
        os.makedirs(os.path.dirname(_SNAP_PATH), exist_ok=True)
        payload = {
            "saved_at": datetime.now(_KST).strftime("%Y-%m-%d %H:%M"),
            "rows": df.to_dict(orient="records"),
        }
        with open(_SNAP_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception as e:
        print(f"[ui_sector] 스냅샷 저장 실패(무시): {type(e).__name__}: {e}")


def _load_snapshot():
    """(DataFrame, 저장시각) 또는 (None, None)."""
    try:
        with open(_SNAP_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f)
        rows = payload.get("rows") or []
        if not rows:
            return None, None
        return pd.DataFrame(rows), payload.get("saved_at")
    except Exception:
        return None, None


def get_sector_snapshot():
    """
    화면용 업종 데이터 -> (DataFrame, 기준시각, 지연여부).

    💡 네이버 업종별 시세는 장이 열리기 전에는 모든 업종이 0.00%로 나온다
    (오늘 아직 안 움직였으니 당연하다). 그 화면은 아무 정보가 없어서,
    직전에 받아둔 유효 스냅샷(= 어제 장의 마지막 상태)을 대신 보여준다.

    ⚠️ 스냅샷은 디스크에 두는데 Streamlit Cloud 파일시스템은 재배포 때
    날아간다. 그 경우엔 스냅샷이 없으므로 0.00% 화면을 그대로 보여주되
    "장 시작 전"이라고 분명히 알린다 — 조용히 빈 화면을 주지 않는다.

    get_sector_performance()는 배치(batch_surge_alert)도 쓰므로 반환형을
    바꾸지 않고, 화면용 래퍼를 따로 둔다.
    """
    df = get_sector_performance()
    # 💡 기준일은 '조회 시각'이 아니라 시세가 실제로 찍힌 거래일이다.
    # 소스가 일별 종가 파일이라 휴장일·장중에는 직전 거래일 값을 쓰는데,
    # 조회 시각을 적으면 금요일 종가가 월요일 값처럼 보인다.
    trade_day = (df.attrs.get("as_of") if df is not None else "") or ""
    now_txt = trade_day or datetime.now(_KST).strftime("%Y-%m-%d %H:%M")

    if df is None or df.empty:
        snap, saved = _fallback()
        return (snap, saved, True) if snap is not None else (None, None, True)

    moved = int((df["등락률_num"] != 0).sum())
    if moved > 0:
        _save_snapshot(df)
        return df, now_txt, False

    # 전 업종이 보합 = 장 시작 전(또는 휴장). 직전 스냅샷으로 대체한다.
    snap, saved = _fallback()
    if snap is not None:
        return snap, saved, True
    return df, now_txt, True


def _day_rows(day: str):
    """
    저장된 날 → 묶음 행. 배치가 저장할 때 원시 시세로 같이 계산해 둔 것을 그대로 읽는다.
    세부 행을 여기서 합치지 않는 이유는 sector_history 머리말 참고(3종목 미만을 이미
    버렸고 반올림도 거쳐서 라이브 집계와 어긋난다). 묶음이 없는 옛 파일이면 세부업종
    그대로 — 화면이 비는 것보다 낫다.
    """
    return sector_history.load_day(day, "groups") or sector_history.load_day(day)


def _fallback():
    """
    (표, 기준) — 디스크 스냅샷과 배치가 쌓은 마지막 거래일(sector_history) 중 더 최근 것.
    스냅샷은 이 서버가 장중에 본 마지막 값이라 재배포·재시작 뒤엔 오래됐을 수 있다
    (실제로 10/30 아침에 10/26 값을 '직전 장'으로 보여줬다 — 기록엔 10/29가 있었다).
    """
    snap, saved = _load_snapshot()
    days = sector_history.saved_days()
    if days and (snap is None or str(saved or "")[:10] < days[0]):
        hist = _rows_to_df(_day_rows(days[0]))
        if hist is not None:
            return hist, days[0]
    return snap, saved


def _fetch_news(sector_name: str, n: int):
    """업종 관련 뉴스 헤드라인 (제목, 링크) n개. 실패하면 빈 리스트."""
    try:
        # 묶음 이름은 '반도체·전자부품'처럼 가운뎃점으로 둘을 잇는다. 그대로 넣으면
        # 한 낱말로 검색돼 결과가 거의 없다 — 띄어쓰기로 바꾼다.
        query = urllib.parse.quote(f"{sector_name.replace('·', ' ')} 업종 주가")
        url = f"https://news.google.com/rss/search?q={query}&hl=ko&gl=KR&ceid=KR:ko"
        res = requests.get(url, timeout=5)
        root = ET.fromstring(res.text)
        out = []
        for item in root.findall(".//item")[:n]:
            t, l = item.find("title"), item.find("link")
            if t is not None and l is not None and t.text and l.text:
                out.append((t.text, l.text))
        return out
    except Exception:
        return []


@st.cache_data(ttl=1800, show_spinner=False)
def get_sector_news_bulk(names: tuple, n: int = 1) -> dict:
    """
    여러 업종의 헤드라인을 한 번에 -> {업종명: [(제목, 링크), ...]}.

    💡 업종마다 따로 부르면 Top5 x 2 = 10회를 순차로 기다린다(각 ~0.3s).
    구글 뉴스 RSS는 키가 필요 없고 가벼워서 병렬로 묶으면 체감이 사라진다.
    캐시도 "이번 Top10 묶음" 단위로 하나만 잡힌다. 30분 캐시.

    금융 뉴스는 등락 사유가 제목에 그대로 들어있어(예: "전기장비주, AI
    데이터센터 전력 수요에 급등") AI 요약 없이 헤드라인만으로 충분하다.
    """
    out = {nm: [] for nm in names}
    if not names:
        return out
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(_fetch_news, nm, n): nm for nm in names}
        for f in concurrent.futures.as_completed(futs):
            out[futs[f]] = f.result()
    return out


def _spotlight_card(row, news):
    """
    업종 카드 = 업종명 + 등락률 + **사유 한 줄**.

    💡 예전엔 등락률만 있고 사유는 화면 아래 "이슈 정리" 섹션에 따로 있었다.
    숫자를 보고 이유를 찾으려면 눈이 두 번 움직여야 해서, 헤드라인을 카드
    안으로 넣고 별도 섹션은 없앴다.

    ⚠️ 마크다운은 4칸 이상 들여쓴 줄을 코드블록으로 인식해 HTML을 그대로
    텍스트로 찍는다 — 들여쓰기 없는 한 줄짜리 문자열로 조립해야 한다.
    """
    up = row["등락률_num"] > 0
    clr = "#ef5350" if up else ("#1565C0" if row["등락률_num"] < 0 else "#888")
    arrow = "▲" if up else ("▼" if row["등락률_num"] < 0 else "─")

    if news:
        title, link = news[0]
        # 뉴스 제목·링크는 외부 입력 — HTML 삽입 전 이스케이프 (XSS 방지)
        reason = (
            f'<div style="font-size:11.5px;line-height:1.35;margin-top:3px;">'
            f'<a href="{html.escape(link)}" target="_blank" rel="noopener noreferrer" '
            f'style="color:#7a8794;text-decoration:none;">📰 {html.escape(title)}</a></div>'
        )
    elif news is None:      # 지난 날짜 — 뉴스는 '지금' 기사라 붙이지 않는다
        reason = ""
    else:
        reason = ('<div style="font-size:11.5px;color:#bbb;margin-top:3px;">'
                  '관련 뉴스 없음</div>')

    return (
        f'<div style="padding:9px 12px;border-bottom:1px solid #f0f0f0;">'
        f'<div style="display:flex;justify-content:space-between;align-items:center;">'
        f'<span style="font-size:13.5px;font-weight:600;color:#333;">{html.escape(str(row["업종명"]))}</span>'
        f'<span style="font-size:13.5px;font-weight:700;color:{clr};white-space:nowrap;">'
        f'{arrow} {html.escape(str(row["등락률"]))}</span>'
        f'</div>{reason}</div>'
    )


def clear_sector_cache():
    """
    💡 get_sector_performance만 비우면 실패 상태에서 새로고침이 먹지
    않는다 — 조회가 실패하면 _merged_quotes가 None을 180초간 캐시해
    두기 때문에, 상위만 비워도 같은 None을 그대로 다시 받는다.
    체인 전체를 비워야 실제로 재조회가 일어난다.
    """
    _industry_map.clear()
    _merged_quotes.clear()
    get_sector_performance.clear()
    get_sector_stocks.clear()


def render_sector_section():
    """
    섹터별 등락률 — 2026-10-30부터 별도 탭이 아니라 신고가 탭 아래 섹션이다
    (그 메뉴 자리는 기업분석으로 바뀌었다). 새로고침은 신고가 제목 옆 버튼이
    clear_sector_cache()로 함께 처리한다.
    """
    section_title("섹터별 등락률")
    st.caption("KRX 업종분류(KIND) × 종목별 종가 등락률을 시가총액으로 가중해 "
               f"직접 집계합니다 · 구성종목 {_MIN_MEMBERS}개 이상 업종만 · 3분 캐시")

    # 지난 거래일은 macro 배치가 data/sector/daily에 쌓아 둔다(sector_history.py, 2026-03-09~).
    _WD = "월화수목금토일"

    def _dated(d: str, suffix: str = "") -> str:
        try:
            return f"{d} ({_WD[datetime.strptime(d, '%Y-%m-%d').weekday()]}){suffix}"
        except ValueError:
            return d + suffix

    # 💡 "최신"이라고만 적어 두면 그게 오늘인지 직전 장인지 알 수 없다 — 실제
    # 기준일을 라벨에 적는다. 그 날짜는 데이터가 알려주므로(as_of) 셀렉터보다
    # 먼저 받아야 한다. 3분 캐시라 과거 날짜를 고른 뒤에도 비용은 거의 없다.
    with st.spinner("업종 데이터 로딩 중..."):
        live_df, live_as_of, live_stale = get_sector_snapshot()
    live_day = str(live_as_of or "")[:10]
    live_label = _dated(live_day, " · 최신") if len(live_day) == 10 else "최신 (3분마다 갱신)"

    # 같은 날이 저장 파일에도 있으면 두 줄로 보인다 — 둘 다 그날 종가라 하나만 둔다.
    days = [d for d in sector_history.saved_days() if d != live_day]
    day = st.selectbox(
        "기준일", ["live"] + days, key="sector_day", label_visibility="collapsed", width=230,
        format_func=lambda d: live_label if d == "live" else _dated(d))
    disable_keyboard("sector_day")

    if day == "live":
        df, as_of, stale = live_df, live_as_of, live_stale
    else:
        df, as_of, stale = _rows_to_df(_day_rows(day)), day, False

    if df is None or df.empty:
        st.error("❌ 업종 데이터를 가져오지 못했습니다. 잠시 후 다시 시도해주세요.")
        return

    up_n = int((df["등락률_num"] > 0).sum())
    down_n = int((df["등락률_num"] < 0).sum())
    flat_n = len(df) - up_n - down_n

    # 기준 시각을 항상 보여준다 — 장 시작 전엔 직전 장 마감 상태를 보고 있는
    # 것이므로, 언제 값인지 모르면 오해하기 쉽다.
    if stale:
        badge = ("<span style='background:#6b7a8c;color:#fff;font-size:10.5px;"
                 "font-weight:700;padding:1px 6px;border-radius:3px;margin-left:6px;'>"
                 "장 시작 전 · 직전 장 기준</span>")
    else:
        badge = ""
    st.markdown(
        f"<div style='font-size:12.5px;color:#666;margin:2px 0 6px;'>"
        f"📊 상승 <b>{up_n}</b>개 · 보합 {flat_n}개 · 하락 <b>{down_n}</b>개 "
        f"(전체 {len(df)}개 업종) · 기준 <b>{html.escape(str(as_of or '-'))}</b>{badge}</div>",
        unsafe_allow_html=True,
    )

    top5 = df.head(5)
    bottom5 = df.tail(5).iloc[::-1]

    # Top10의 헤드라인을 한 번에 병렬로 받아 카드에 같이 싣는다(최신일 때만)
    names = tuple(list(top5["업종명"]) + list(bottom5["업종명"]))
    if day == "live":
        with st.spinner("업종 이슈 확인 중..."):
            news_map = get_sector_news_bulk(names)
    else:
        news_map = {n: None for n in names}

    c1, c2 = st.columns(2)
    with c1:
        section_title("상승 TOP 5")
        st.markdown(
            "<div style='border:1px solid #eee;border-radius:8px;overflow:hidden;'>"
            + "".join(_spotlight_card(r, news_map.get(r["업종명"], []))
                      for _, r in top5.iterrows())
            + "</div>",
            unsafe_allow_html=True,
        )
    with c2:
        section_title("하락 TOP 5")
        st.markdown(
            "<div style='border:1px solid #eee;border-radius:8px;overflow:hidden;'>"
            + "".join(_spotlight_card(r, news_map.get(r["업종명"], []))
                      for _, r in bottom5.iterrows())
            + "</div>",
            unsafe_allow_html=True,
        )

    def _color_change(val):
        try:
            v = float(str(val).replace("%", "").replace("+", ""))
            if v > 0:
                return "color:#ef5350;font-weight:700"
            if v < 0:
                return "color:#1565C0;font-weight:700"
        except Exception:
            pass
        return ""

    # 💡 접어 두지 않고 바로 보여준다(2026-11-06) — 한 번 더 눌러야 나오는 게
    # 번거롭다는 요청. 종목 시세는 최신 것만 있어 지난 날짜에서는 생략한다.
    if day != "live":
        return
    section_title("업종별 소속 종목")
    sel_name = st.selectbox("업종 선택", df["업종명"].tolist(), key="sector_pick")
    # 목록에서 고르기만 하므로 모바일 키패드를 막는다.
    disable_keyboard("sector_pick")
    sel_no = df[df["업종명"] == sel_name].iloc[0]["업종코드"]

    if not sel_no or (isinstance(sel_no, float) and pd.isna(sel_no)):
        st.warning("이 업종은 종목 상세를 가져올 수 없습니다.")
        return

    with st.spinner(f"{sel_name} 종목 로딩 중..."):
        stock_df = get_sector_stocks(sel_no)

    if stock_df is None or stock_df.empty:
        st.error("❌ 종목 데이터를 가져오지 못했습니다.")
        return

    stock_display = stock_df[["종목명", "현재가", "시총", "등락률"]].copy()
    stock_display.insert(1, "노션", notion_grade_links(stock_df["_이름"], width_px=_PX_NOTION))
    # ⚠️ '원'을 떼는 건 멋이 아니라 자리 문제다 — 시총 열이 붙으면서 다섯 칸이 됐고,
    # 휴대폰(가용 353px)에서 맨 오른쪽 등락률이 잘려 나갔다. 거래급증 표도 현재가를
    # 숫자만 적는다(머리글이 이미 '현재가'라고 말한다).
    stock_display["현재가"] = stock_display["현재가"].map(
        lambda v: f"{int(v):,}" if pd.notna(v) else "-"
    )
    stock_display["시총"] = stock_display["시총"].map(_marcap_text)
    st.dataframe(stock_display.style.map(_color_change, subset=["등락률"]),
                 column_config={"종목명": naver_name_column(
                                    "종목명", help="누르면 네이버 금융 종목 페이지가 열린다"),
                                "노션": notion_grade_column(width=_PX_NOTION),
                                "현재가": st.column_config.TextColumn(width=_PX_PRICE),
                                "시총": st.column_config.TextColumn(width=_PX_CAP),
                                "등락률": st.column_config.TextColumn(width=_PX_CHG)},
                 use_container_width=True, hide_index=True,
                 height=min(400, 40 + 35 * len(stock_display)))
