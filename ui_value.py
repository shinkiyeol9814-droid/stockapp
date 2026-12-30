"""
ui_value.py — 거래급증 탭의 '저평가' 화면. 상장 종목을 네 단계로 걸러 점수 순으로 보여 준다.

재료는 value_screen.py 배치가 아침 7시 반에 batch-state의 data/value/latest.json으로 만들고, 거르기와 점수는
여기서 value_screen.screen()으로 그 자리에서 계산한다 — '기준 바꾸기'가 바로 먹는 이유다.
기준을 고치려면 화면이 아니라 value_screen.DEFAULTS를 고칠 것(배치의 picks.json도 같은 값을 쓴다).
"""
import html

import pandas as pd
import streamlit as st

import value_screen as vs
from ui_common import NAVER_ITEM, fetch_state, naver_link, naver_name_column, section_title
from ui_company import notion_grade_column, notion_grade_links, notion_grade_map, notion_match_keys

_UP, _DOWN = "#ef5350", "#1565C0"


@st.cache_data(ttl=600, show_spinner=False)
def _get_latest():
    return fetch_state("value/latest.json")


def clear_value_cache():
    _get_latest.clear()


def _clr(v):
    return _UP if v > 0 else _DOWN if v < 0 else "#888"


def _controls() -> tuple:
    """(시장, 바꾼 기준)."""
    d = vs.DEFAULTS
    with st.expander("기준 바꾸기", expanded=False, key="value_params"):
        mkt = st.segmented_control("시장", ["전체", "코스피", "코스닥"], default="전체", key="value_mkt") or "전체"
        p = {
            "disc": st.slider("업종보다 얼마나 싸야 하나 (%)", 0, 60, d["disc"], 5, key="value_disc"),
            "spike": st.slider("반짝 이익으로 볼 배수 (1년 영업이익 ÷ 지난 3년 평균)", 1.5, 15.0, d["spike"], 0.5,
                               key="value_spike",
                               help="삼성전자·SK하이닉스처럼 업황으로 이익이 크게 뛴 곳도 보려면 올린다"),
            "max_debt": st.slider("부채비율 상한 (%)", 50, 400, d["max_debt"], 25, key="value_debt"),
            "min_cap": st.select_slider("시가총액 하한 (억)", [300, 500, 1000, 2000, 3000, 5000, 10000], d["min_cap"],
                                        key="value_cap"),
            "min_amt": float(st.select_slider("하루 거래대금 하한 (억, 20일 평균)", [1, 3, 5, 10, 20, 50],
                                              int(d["min_amt"]), key="value_amt")),
            "hold": st.toggle("지주사도 넣기", d["hold"], key="value_hold"),
        }
    return mkt, p


def _funnel_html(res) -> str:
    cells = "".join(
        f"<div style='flex:1 1 90px;border:1px solid #e9e9f0;border-radius:8px;padding:5px 8px;'>"
        f"<div style='font-size:11px;color:#777;'>{i}. {s}</div>"
        f"<div style='font-size:15px;font-weight:700;'>{n:,}</div></div>"
        for i, (s, n) in enumerate(zip(vs.STAGES, res["n"])))
    return f"<div style='display:flex;flex-wrap:wrap;gap:6px;margin:2px 0 6px;'>{cells}</div>"


def _card_html(i, r, notion) -> str:
    esc = html.escape
    hit = next((notion[k] for k in notion_match_keys(r["name"]) if k in notion), None)
    grade = (f"<a href='{esc(hit[0])}' target='_blank' style='font-size:11.5px;color:#555;'>노션 {esc(hit[1] or '보기')}</a>"
             if hit else "<span style='font-size:11.5px;color:#aaa;'>노션에 없음</span>")
    risk = (f"<div style='color:#a35b00;'>확인할 점: {esc(' · '.join(r['risk']))}</div>" if r["risk"] else "")
    return (
        f"<div style='border:1px solid #e9e9f0;border-radius:9px;padding:8px 11px;margin-bottom:6px;font-size:12.5px;line-height:1.55;'>"
        f"<div style='display:flex;flex-wrap:wrap;gap:3px 9px;align-items:baseline;'>"
        f"<a href='{NAVER_ITEM.format(code=r['code'])}' target='_blank' "
        f"style='font-size:15px;font-weight:700;color:#222;text-decoration:none;'>{i}. {esc(r['name'])}</a>"
        f"<b style='font-size:14px;color:#5b63d6;'>{r['score']:.0f}점</b>"
        f"<span style='color:#777;'>{esc(r['ind'])} · 시총 {r['cap']:,.0f}억 · {r['price']:,.0f}원 "
        f"<span style='color:{_clr(r['chg'] or 0)};'>{r['chg'] or 0:+.2f}%</span></span>{grade}</div>"
        f"<div style='color:#333;'>{esc(r['why'])}</div>{risk}</div>")


def _rules_html(res, p) -> str:
    drop = lambda i: " · ".join(f"{html.escape(k)} {v:,}" for k, v in sorted(res["drop"][i].items(), key=lambda x: -x[1])) or "없음"
    li = lambda i, body: (f"<div style='margin-top:6px;'><b>{i}. {vs.STAGES[i]}</b> — {body}"
                          f"<div style='color:#888;'>빠진 곳: {drop(i - 1)}</div></div>")
    return (
        "<div style='font-size:12.5px;color:#555;line-height:1.6;'>"
        + li(1, f"거래정지·코스닥 관리종목·투자주의환기·스팩·리츠, 20일 평균 거래대금 {p['min_amt0']:g}억 미만, 최근 분기 재무가 없는 곳을 뺀다.")
        + li(2, f"PER(이익)이 같은 업종 흑자 기업 중앙값보다 {p['disc']}% 넘게 싸고, PCR(영업현금흐름)이나 PBR(재산) 중 하나도 그만큼 싸야 한다. "
                "재산만 싼 곳은 오래 싼 채로 남기 쉬워 이익을 꼭 보게 했다. 은행·증권·보험은 현금흐름이 뜻이 없어 PER과 PBR을 둘 다 본다.")
        + li(3, f"1년 영업이익이 {p['op_drop']}% 넘게 줄었거나 최근 분기가 1년 전보다 {p['q_drop']}% 넘게 준 곳, 지난 3년 평균의 {p['spike']:g}배를 넘거나 "
                f"한 분기에 {p['one_q']}% 넘게 몰린 반짝 이익, 순이익이 영업이익의 {p['np_op']:g}배를 넘는 곳, 영업현금흐름이 적자인 곳, "
                f"부채비율 {p['max_debt']}% 초과, 지주사를 뺀다.")
        + li(4, f"최근 3년 중 2년 이상(마지막 해 포함) 영업흑자, 시가총액 {p['min_cap']:,}억 이상, 하루 거래대금 {p['min_amt']:g}억 이상.")
        + "<div style='margin-top:6px;'><b>점수 100점</b> — 싼 정도 60(이익·현금·재산 20점씩, 업종보다 60% 싸면 만점), 이익의 질 25"
          "(영업이익 증가 10 · 현금 전환 10 · 3년 흑자 5), 안정성 15(부채 10 · ROE 5). "
          f"위쪽 {vs.PICKS}곳은 점수순이되 같은 업종은 {vs.PER_IND}곳까지만 올린다.</div>"
          "<div style='margin-top:4px;'>이익·현금흐름은 최근 4개 분기 합, 업종은 네이버 79개 업종이다. 견줄 흑자 기업이 "
          f"{p['min_peers']}곳보다 적은 업종은 시장 전체 중앙값과 견준다. 이 기준은 과거 수익률로 검증한 것이 아니다.</div></div>")


def _table(rows):
    df = pd.DataFrame([{
        "종목": naver_link(r["code"], r["name"]), "노션": r["name"], "점수": r["score"], "업종": r["ind"],
        "PER": r["per"], "업종 PER": r["m_per"], "PCR": r["pcr"] if r["x_pcr"] is not None else None,
        "PBR": r["pbr"], "업종 PBR": r["m_pbr"], "영업이익": r["g"], "부채비율": r["debt"] if r["ind"] not in vs.FINANCE else None,
        "ROE": r["roe"], "6개월": r["r6"], "시총(억)": r["cap"], "거래대금(억)": r["amt"], "확인할 점": " · ".join(r["risk"]),
    } for r in rows])
    df["노션"] = notion_grade_links(df["노션"])
    num = st.column_config.NumberColumn
    cfg = {
        "종목": naver_name_column("종목", width=110, help="누르면 네이버 금융 종목 페이지가 열립니다"),
        "노션": notion_grade_column(),
        "점수": num("점수", format="%.1f", width="small"),
        "업종": st.column_config.TextColumn("업종", width=120),
        "PER": num("PER", format="%.1f", width="small", help="시총 ÷ 최근 4개 분기 지배순이익"),
        "업종 PER": num("업종 PER", format="%.1f", width="small", help="같은 업종 흑자 기업의 중앙값"),
        "PCR": num("PCR", format="%.1f", width="small", help="시총 ÷ 최근 4개 분기 영업현금흐름"),
        "PBR": num("PBR", format="%.2f", width="small"),
        "업종 PBR": num("업종 PBR", format="%.2f", width="small"),
        "영업이익": num("영업이익", format="%+.0f%%", width="small", help="최근 4개 분기 합, 그 전 4개 분기와 견준 증감"),
        "부채비율": num("부채비율", format="%.0f%%", width="small"),
        "ROE": num("ROE", format="%.1f%%", width="small"),
        "6개월": num("6개월", format="%+.0f%%", width="small", help="6개월 주가 등락률"),
        "시총(억)": num("시총(억)", format="%,d", width="small"),
        "거래대금(억)": num("거래대금(억)", format="%,.0f", width="small", help="20일 평균"),
        "확인할 점": st.column_config.TextColumn("확인할 점", width="large"),
    }
    color = lambda v: f"color:{_clr(v)};font-weight:600" if v == v and v is not None else ""
    st.dataframe(df.style.map(color, subset=["영업이익", "6개월"]), column_config=cfg, hide_index=True,
                 use_container_width=True, height=min(len(df) * 35 + 38, 760))


def render_value():
    try:
        doc = _get_latest()
    except Exception as e:
        st.error(f"❌ 저평가 데이터를 가져오지 못했습니다: {type(e).__name__}")
        return
    st.caption(f"{doc['asof'][5:]} 종가와 최근 분기 재무 기준 · 화 ~ 토 아침 7시 반 갱신 · 매수 권유가 아니라 살펴볼 후보"
               + (f" · {doc['note']}" if doc.get("note") else ""))
    mkt, ch = _controls()
    p = {**vs.DEFAULTS, **ch}
    res = vs.screen(vs.rows_of(doc), p)
    st.markdown(_funnel_html(res), unsafe_allow_html=True)
    with st.expander("거르는 기준과 점수", expanded=False):
        st.markdown(_rules_html(res, p), unsafe_allow_html=True)

    changed = [k for k in ch if ch[k] != vs.DEFAULTS[k]]
    rows = [r for r in res["out"] if mkt == "전체" or r["mkt"] == ("K" if mkt == "코스피" else "Q")]
    if changed or mkt != "전체":
        st.caption("바꾼 기준으로 다시 계산한 결과" + (f" · {mkt}만" if mkt != "전체" else ""))
    if not rows:
        st.info("이 기준을 모두 지난 종목이 없습니다.")
        return
    best = vs.top(rows)
    section_title(f"먼저 볼 {len(best)}곳")
    notion = notion_grade_map()
    st.markdown("".join(_card_html(i, r, notion) for i, r in enumerate(best, 1)), unsafe_allow_html=True)
    section_title(f"기준을 지난 {len(rows)}곳 전체")
    _table(rows)
