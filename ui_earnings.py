import streamlit as st
from ui_common import page_header, section_title
import json
import os
import re
import html
from pathlib import Path
from github import Github, UnknownObjectException

import earnings_store
from earnings_store import available_quarters, load_quarter
from ui_mobile import disable_keyboard
from ui_common import naver_link as _naver_link
from ui_company import notion_grade_map, clear_notion_cache, notion_match_keys

BASE_DIR = Path(__file__).parent
FAVORITES_FILE = "data/earnings/favorites.json"
# 💡 관심종목은 배포 브랜치(main)가 아니라 batch-state 브랜치에 저장한다(2026-11-09).
# main에 커밋하면 Streamlit Cloud가 그때마다 앱을 재시작한다 — 별 하나 누를 때마다 한 번,
# 한 달에 66번이었다(급등알림·실적 배치 상태를 batch-state로 옮긴 것과 같은 이유,
# surge_batch.yml 주석 참고). main의 같은 경로 파일은 옮기기 전 마지막 값으로 남겨 두고,
# batch-state에 아직 파일이 없을 때만 읽는다(첫 저장이 batch-state에 만든다).
FAVORITES_BRANCH = "batch-state"
LOCAL_FAVORITES_FILE = BASE_DIR / "data" / "earnings" / "favorites.json"
BATCH_CONFIG_FILE = "data/earnings/batch_config.json"
# 배치 ON/OFF도 관심종목과 같이 batch-state에 둔다(2026-11-16) — main에 쓰면
# 토글 한 번이 앱 재시작 한 번이다. 워크플로우도 batch-state에서 받아 읽는다.
LOCAL_BATCH_CONFIG_FILE = BASE_DIR / "data" / "earnings" / "batch_config.json"


# ── 종목명 → 네이버 금융 링크 ────────────────────────────────────────────────
# ⚠️ 실적 데이터의 '코드'는 `A` + **5자리**로, 6자리 종목코드의 **끝 한 자리가 잘려**
#    있다(자연과환경 043910 → 'A04391', 세중 039310 → 'A03931'). 뒤에 0을 붙여
#    복원하지 말 것 — 005935처럼 끝자리가 0이 아닌 종목이 있어 다른 회사로 간다.
#    종목목록에서 **이름으로 찾고 그 5자리가 맞는지 교차 확인**한다.
#    사명이 바뀌어 이름으로 못 찾으면 5자리 후보가 **하나뿐일 때만** 그걸 쓴다
#    (한국전력공사→한국전력, 케이티앤지→KT&G, 공구우먼→나인앤컴퍼니 …).
#    2026-11-14 실측 2,270쌍: 이름 2,180건(5자리 전부 일치, 불일치 0) + 사명변경
#    67건이 연결되고, 후보가 둘인 5건과 상장폐지 18건은 링크를 달지 않는다.
@st.cache_data(ttl=86400, show_spinner=False)
def _code_index():
    """({공백 없는 종목명: [코드…]}, {코드 앞 5자리: [코드…]}). 실패하면 빈 dict 둘."""
    try:
        from krx_listing import fetch_krx_listing
        df = fetch_krx_listing()
        by_name, by_pref, names = {}, {}, {}
        for c, n in zip(df["Code"].astype(str), df["Name"].astype(str)):
            c = c.zfill(6)
            by_name.setdefault("".join(n.split()), []).append(c)
            by_pref.setdefault(c[:5], []).append(c)
            names[c] = str(n)
        return by_name, by_pref, names
    except Exception as e:
        print(f"[ui_earnings] 종목목록 조회 실패(링크 생략): {type(e).__name__}: {e}")
        return {}, {}, {}


def _resolve_code(name: str, stored: str) -> str:
    """6자리 종목코드. 확실하지 않으면 빈 문자열."""
    by_name, by_pref, _ = _code_index()
    prefix = str(stored or "").lstrip("A")[:5]
    cands = by_name.get("".join(str(name).split())) or []
    if len(prefix) != 5:
        code = cands[0] if len(cands) == 1 else ""
    elif cands:
        hit = [c for c in cands if c.startswith(prefix)]
        code = hit[0] if len(hit) == 1 else ""
    else:
        hit = by_pref.get(prefix) or []
        code = hit[0] if len(hit) == 1 else ""
    return code


def _stock_href(name: str, stored: str) -> str:
    """네이버 금융 주소. 확실하지 않으면 빈 문자열(링크 없이 이름만 찍힌다)."""
    code = _resolve_code(name, stored)
    return _naver_link(code, name).split("#")[0] if code else ""


def _listing_name(name: str, stored: str) -> str:
    """노션 조회용 **종목목록 기준 이름**. 실적 데이터의 이름은 텔레그램에서 온 표기라
    `한국전력공사`·`케이티앤지`처럼 상장 이름과 다른 경우가 있어, 그대로 노션에 물으면
    등급이 안 붙는다. 다른 화면은 애초에 KRX 이름을 쓰므로 이 보정이 필요 없다."""
    _, _, names = _code_index()
    return names.get(_resolve_code(name, stored)) or name

@st.cache_resource
def get_github_repo():
    # 다른 모듈(valuation/new_high)과 동일하게 GH_PAT을 우선 인식하고,
    # 레포명 시크릿이 없으면 하드코딩 기본값으로 폴백 — 시크릿 하나만 설정돼도
    # 실적 탭 저장이 조용히 실패하던 문제 방지.
    token = st.secrets.get("GH_PAT") or st.secrets.get("GITHUB_TOKEN", "")
    repo_name = st.secrets.get("GITHUB_REPO", "") or "shinkiyeol9814-droid/stockapp"
    if token and repo_name:
        g = Github(token)
        return g.get_repo(repo_name)
    return None

@st.cache_data(ttl=60, show_spinner=False)
def load_favorites():
    repo = get_github_repo()
    if repo:
        try:
            try:
                file_content = repo.get_contents(FAVORITES_FILE, ref=FAVORITES_BRANCH)
            except UnknownObjectException:      # 아직 옮기기 전 — main의 마지막 값
                file_content = repo.get_contents(FAVORITES_FILE)
            data = json.loads(file_content.decoded_content.decode('utf-8'))
            return set(data), True
        except Exception:
            return set(), False
    else:
        if LOCAL_FAVORITES_FILE.exists():
            with open(LOCAL_FAVORITES_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f)), True
        return set(), True

def load_batch_config():
    repo = get_github_repo()
    if repo:
        try:
            try:
                file_content = repo.get_contents(BATCH_CONFIG_FILE, ref=FAVORITES_BRANCH)
            except UnknownObjectException:      # 아직 옮기기 전 — main의 마지막 값
                file_content = repo.get_contents(BATCH_CONFIG_FILE)
            data = json.loads(file_content.decoded_content.decode('utf-8'))
            return data.get("enabled", True)
        except Exception:
            return True
    else:
        if LOCAL_BATCH_CONFIG_FILE.exists():
            with open(LOCAL_BATCH_CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f).get("enabled", True)
        return True

def save_batch_config(enabled: bool):
    repo = get_github_repo()
    content_str = json.dumps({"enabled": enabled}, ensure_ascii=False)
    if repo:
        try:
            file = repo.get_contents(BATCH_CONFIG_FILE, ref=FAVORITES_BRANCH)
            repo.update_file(BATCH_CONFIG_FILE, f"Batch {'ON' if enabled else 'OFF'}", content_str,
                             file.sha, branch=FAVORITES_BRANCH)
            return True
        except Exception:
            try:
                repo.create_file(BATCH_CONFIG_FILE, f"Batch {'ON' if enabled else 'OFF'}", content_str,
                                 branch=FAVORITES_BRANCH)
                return True
            except Exception:
                return False
    else:
        try:
            LOCAL_BATCH_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(LOCAL_BATCH_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump({"enabled": enabled}, f, ensure_ascii=False)
            return True
        except Exception:
            return False

def save_favorites(favorites_set):
    repo = get_github_repo()
    content_str = json.dumps(list(favorites_set), ensure_ascii=False)
    if repo:
        try:
            try:
                file = repo.get_contents(FAVORITES_FILE, ref=FAVORITES_BRANCH)
                repo.update_file(FAVORITES_FILE, "Update favorites", content_str, file.sha,
                                 branch=FAVORITES_BRANCH)
            except UnknownObjectException:
                repo.create_file(FAVORITES_FILE, "Move favorites off the deploy branch", content_str,
                                 branch=FAVORITES_BRANCH)
            load_favorites.clear()
            return True, ""
        except Exception as e:
            return False, str(e)
    else:
        try:
            LOCAL_FAVORITES_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(LOCAL_FAVORITES_FILE, "w", encoding="utf-8") as f:
                json.dump(list(favorites_set), f, ensure_ascii=False)
            load_favorites.clear()
            return True, ""
        except Exception as e:
            return False, str(e)

# 💡 예전엔 4MB짜리 단일 파일을 통째로 읽어 3분마다 재파싱했다.
# 이제 분기별 파일이라 선택된 분기만 읽는다 — 이력이 쌓여도 비용이 일정하다.
@st.cache_data(ttl=180, show_spinner=False)
def load_quarter_list():
    return available_quarters()


@st.cache_data(ttl=180, show_spinner=False)
def load_earnings_quarter(quarter: str):
    return load_quarter(quarter)

# 💡 [Oracle Point 4] 함수를 루프 밖으로 이동시켜 성능 최적화
def get_growth_color(val):
    if not val: return "#555555"
    if "+" in val or "흑전" in val: return "#FF0000" 
    if "-" in val or "적전" in val or "적자" in val: return "#1E90FF" 
    return "#555555" 

def render_earnings_menu():
    # 실적 데이터는 batch-state 브랜치에 있다(earnings_store 머리 주석). 토큰을 넘기면
    # raw(CDN) 대신 Contents API로 읽어 배치가 올린 직후에도 바로 보인다.
    earnings_store.set_token(st.secrets.get("GH_PAT") or st.secrets.get("GITHUB_TOKEN", ""))

    refresh_count = st.session_state.get('auto_refresh_count', 0)

    if 'favorites' not in st.session_state or refresh_count > st.session_state.get('last_refresh', -1):
        fav_set, is_safe = load_favorites()
        if not is_safe and 'favorites' in st.session_state:
            st.warning("⚠️ GitHub에서 최신 관심종목을 가져오지 못했습니다. 기존 목록을 유지합니다.")
        else:
            st.session_state.favorites = fav_set
            st.session_state.is_safe_to_save = is_safe
        st.session_state.last_refresh = refresh_count

    st.markdown("""
    <style>
    div[data-testid="stCheckbox"] {
        position: relative;
        z-index: 99;
        left: 14px;
        top: 14px;
        width: 30px;
    }
    .st-key-inline_ea_opts div[data-testid="stCheckbox"] {
        position: static !important; left: auto !important; top: auto !important;
        width: auto !important;
    }
    div[data-testid="stForm"] button[kind="secondaryFormSubmit"] {
        background-color: #FFE5E5;
        color: #CC0000;
        border: 1px solid #FFB3B3;
        font-weight: 600;
    }
    </style>
    """, unsafe_allow_html=True)

    if 'batch_enabled' not in st.session_state:
        st.session_state.batch_enabled = load_batch_config()

    if page_header("실적 스크리닝 (AWAKE)", "earnings"):
        st.session_state.pop('favorites', None)
        st.session_state.pop('batch_enabled', None)
        st.session_state.pop('ea_batch_cb', None)
        clear_notion_cache()          # 노션에서 등급을 고쳤을 때 바로 반영되게
        st.rerun()

    # 💡 수집 ON/OFF와 관심종목 필터는 원래 화면 폭을 나눠 쓰는 버튼 두 개였다(휴대폰에선
    # 각각 한 줄씩). 작은 체크박스 두 개를 한 줄에 둔다(st-key-inline_* → 전역 CSS가 nowrap).
    def _on_batch_toggle():
        new_state = bool(st.session_state.ea_batch_cb)
        save_batch_config(new_state)
        st.session_state.batch_enabled = new_state

    def _on_fav_toggle():
        st.session_state.ea_favs = bool(st.session_state.ea_fav_cb)

    if 'ea_batch_cb' not in st.session_state:
        st.session_state.ea_batch_cb = bool(st.session_state.batch_enabled)
    st.session_state.ea_fav_cb = bool(st.session_state.get('ea_favs', False))
    with st.container(key="inline_ea_opts"):
        o1, o2 = st.columns(2)
        with o1:
            st.checkbox("수집", key="ea_batch_cb", on_change=_on_batch_toggle,
                        help="실적 공시 자동 수집 켜기/끄기")
        with o2:
            st.checkbox("관심종목만", key="ea_fav_cb", on_change=_on_fav_toggle)
            
    # 💡 분기 목록만 먼저 읽고(가벼움), 실제 레코드는 선택된 분기 것만 읽는다.
    quarters = [q for q in load_quarter_list() if q and "미상" not in q]
    if not quarters:
        st.info("📂 수집된 실적 데이터가 없습니다.")
        return

    if 'ea_quarter' not in st.session_state: st.session_state.ea_quarter = quarters[0]
    if 'ea_keyword' not in st.session_state: st.session_state.ea_keyword = ""
    if 'ea_favs' not in st.session_state: st.session_state.ea_favs = False
    if 'ea_page' not in st.session_state: st.session_state.ea_page = 1

    # 보관기간이 지나 사라진 분기가 세션에 남아 있으면 최신 분기로 되돌린다
    if st.session_state.ea_quarter not in quarters:
        st.session_state.ea_quarter = quarters[0]

    with st.form("earnings_search_form", border=False):
        f_col1, f_col2, f_col3 = st.columns([2.5, 4, 1.5])
        with f_col1:
            idx = quarters.index(st.session_state.ea_quarter)
            ui_quarter = st.selectbox("📌 분기 필터", quarters, index=idx, key="ea_quarter_pick")
            # 분기는 고르기만 한다 — 옆의 종목 검색(text_input)은 건드리지 않는다.
            disable_keyboard("ea_quarter_pick")
        with f_col2:
            ui_keyword = st.text_input("🔍 종목 검색", value=st.session_state.ea_keyword, placeholder="종목명/코드")
        with f_col3:
            st.markdown("<div style='margin-top: 28px;'></div>", unsafe_allow_html=True)
            search_btn = st.form_submit_button("검색", use_container_width=True)

    if search_btn:
        st.session_state.ea_quarter = ui_quarter
        st.session_state.ea_keyword = ui_keyword.strip()
        st.session_state.ea_page = 1
        st.rerun()

    results = load_earnings_quarter(st.session_state.ea_quarter)
    if not results:
        st.warning("분석된 실적 데이터가 없습니다.")
        return
    results = sorted(results, key=lambda x: x.get('발표시간', ''), reverse=True)

    filtered_results = []
    for row in results:
        code = row.get('코드', '')
        if st.session_state.ea_keyword:
            kw = st.session_state.ea_keyword.replace(" ", "").lower()
            if kw not in row.get('종목명', '').lower() and kw not in code.lower(): continue
        if st.session_state.ea_favs and code not in st.session_state.favorites: continue
        filtered_results.append(row)

    ITEMS_PER_PAGE = 30
    total_items = len(filtered_results)
    display_results = filtered_results[:st.session_state.ea_page * ITEMS_PER_PAGE]

    st.caption(f"📊 **{st.session_state.ea_quarter}** 기준 총 **{total_items}**개 · {len(display_results)}개 표시")
    st.divider()

    # 노션 등급은 카드마다 조회하지 않고 한 번만 읽는다(10분 캐시).
    notion = notion_grade_map()

    for row in display_results:
        corp_name = row.get('종목명', '')
        code = row.get('코드', '')
        pub_time = row.get('발표시간', '')
        op = row.get('영업익', '-')
        gap = row.get('괴리율', '')
        surf_status = row.get('서프_상태', '')
        yoy = row.get('YoY', '')
        qoq = row.get('QoQ', '')
        raw_text = row.get('원문', '')

        # 💡 [Oracle Point 3] 파싱 로직 보완 및 Fallback 설정
        if "없음" in surf_status or not surf_status:
            op_match_pct = re.search(r'영업익.*?\(\s*(?:예상치|컨센서스).*?[,·]\s*([+-]?\d+\.?\d*)%\s*\)', raw_text)
            if op_match_pct:
                gap = op_match_pct.group(1)
                try:
                    gap_f = float(gap)
                    if gap_f >= 10: surf_status = "서프라이즈"
                    elif gap_f <= -10: surf_status = "쇼크"
                    elif gap_f > 0: surf_status = "상회"
                    else: surf_status = "하회"
                except Exception: pass
            else:
                op_match_txt = re.search(r'영업익.*?\(\s*(?:예상치|컨센서스).*?[,·]\s*(흑전|적전|부합)\s*\)', raw_text)
                if op_match_txt:
                    gap = op_match_txt.group(1)
                    if "흑전" in gap: surf_status = "서프라이즈"
                    elif "적전" in gap: surf_status = "쇼크"
                    elif "부합" in gap: surf_status = "부합"
            
            if not surf_status or "없음" in surf_status:
                surf_status = "컨센 없음"

        is_fav = code in st.session_state.favorites
        new_fav = st.checkbox("관심종목", value=is_fav, key=f"fav_btn_{code}", label_visibility="collapsed")
        
        if new_fav != is_fav:
            if not st.session_state.get('is_safe_to_save', False):
                st.error("❌ GitHub 통신 불안정으로 인해 저장이 차단되었습니다. 다시 시도해 주세요.")
            else:
                # 💡 [Oracle Point 2] Rerun 전 세션 즉시 업데이트로 정합성 확보
                if new_fav: st.session_state.favorites.add(code)
                else: st.session_state.favorites.discard(code)
                
                with st.spinner("저장 중..."):
                    # 💡 [Oracle Point 5] 저장 실패 시 사용자에게 알림
                    success, err_msg = save_favorites(st.session_state.favorites)
                    if success: st.rerun()
                    else: st.error(f"❌ 저장 실패: {err_msg}")

        # 💡 원문은 텔레그램에서 온 신뢰 불가 입력 — HTML 이스케이프 후 <br>/링크만 허용 (XSS 방지)
        raw_text_html = html.escape(raw_text).replace('\n', '<br>')
        url_pattern = re.compile(r'(https?://[^\s<]+)')
        raw_text_html = url_pattern.sub(r'<a href="\1" target="_blank" rel="noopener noreferrer" style="color: #1E90FF; font-weight: bold; text-decoration: underline;">\1</a>', raw_text_html)

        status_color = "#FF0000" if "서프라이즈" in surf_status or "상회" in surf_status else \
                       "#1E90FF" if "쇼크" in surf_status or "하회" in surf_status else "#555555"

        op_display = f"<b>{op}억</b>" if op != "-" else "<b>-</b>"
        if str(op).startswith('-'): op_display = f"<b style='color: #1E90FF;'>{op}억</b>"
        
        gap_text = f"<span style='color: {status_color}; font-weight: bold;'>({gap}{'%' if '%' not in str(gap) and gap not in ('흑전','적전','부합') else ''})</span>" if gap else ""
        
        yoy_colored = f"<span style='color: {get_growth_color(yoy)}; font-weight: 600;'>{yoy}</span>" if yoy else "-"
        qoq_colored = f"<span style='color: {get_growth_color(qoq)}; font-weight: 600;'>{qoq}</span>" if qoq else "-"
        growth_html = f"<span style='font-size: 12px; color: #888; margin-left: 10px;'>YoY {yoy_colored} &nbsp;|&nbsp; QoQ {qoq_colored}</span>"

        # 종목명을 네이버 금융으로(2026-11-14 요청). <summary> 안의 <a>지만 크롬이
        # 앵커 활성화를 먼저 처리해서 **카드가 같이 펼쳐지지는 않는다**(실측: 링크를
        # 클릭해도 details.open이 그대로). 원문 펼침은 이름 바깥을 눌러야 열린다.
        name_html = html.escape(corp_name)
        href = _stock_href(corp_name, code)
        if href:
            name_html = (f"<a href='{href}' target='_blank' rel='noopener noreferrer' "
                         f"style='color:inherit;text-decoration:none;"
                         f"border-bottom:1px dotted #bbb;'>{name_html}</a>")

        # 노션 기업분석 DB에 있으면 등급 알약 — 표의 '노션' 열과 같은 것(2026-11-14 요청).
        # 상장명 끝의 괄호 꼬리(인제니아테라퓨틱스(Reg.S))까지 받아 준다 — ui_company.notion_match_keys.
        hit = next((notion[k] for k in notion_match_keys(_listing_name(corp_name, code)) if k in notion), None)
        grade_html = ""
        if hit:
            grade_html = (
                f"<a href='{html.escape(hit[0], quote=True)}' target='_blank' "
                f"rel='noopener noreferrer' style='font-size:11px;font-weight:700;"
                f"color:#555;border:1px solid #d7d7e0;border-radius:4px;"
                f"padding:0 5px;text-decoration:none;white-space:nowrap;'>"
                f"{html.escape(hit[1] or '노션')}</a>")

        short_time = pub_time[5:16] if len(pub_time) >= 16 else pub_time
        card_border, card_bg = ('#FFD700', '#FFFDF0') if is_fav else ('#e0e0e0', '#ffffff')

        card_html = f"""
        <details style='margin-top: -36px; margin-bottom: 12px; border: 1px solid {card_border}; border-radius: 8px; background-color: {card_bg}; position: relative; z-index: 1;'>
            <summary style='cursor: pointer; list-style: none; outline: none; padding: 12px 12px 12px 42px; box-sizing: border-box;'>
                <div style='display: flex; flex-direction: column; gap: 6px; width: 100%;'>
                    <div style='display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; width: 100%;'>
                        <span style='font-size: 16px; font-weight: bold; color: #222;'>{name_html}</span>{grade_html}
                        <span style='color: {status_color}; font-weight: 900; font-size: 12.5px;'>{surf_status}</span>
                        <span style='font-size: 11px; color: #aaa;'>{short_time}</span>
                    </div>
                    <div style='font-size: 14px; color: #333; text-align: left; width: 100%; white-space: normal; line-height: 1.4;'>
                        <span style='color: #888; font-size: 12px;'>OP:</span> {op_display} {gap_text} {growth_html}
                    </div>
                </div>
            </summary>
            <div style='padding: 0px 12px 12px 42px; border-top: 1px dashed #eee; font-size: 13px; color: #444; line-height: 1.6;'>
                {raw_text_html}
            </div>
        </details>
        """
        st.markdown(card_html, unsafe_allow_html=True)

    remaining = total_items - len(display_results)
    if remaining > 0:
        if st.button(f"⬇️ 더보기 ({remaining}개 남음)", use_container_width=True, key="ea_more_btn"):
            st.session_state.ea_page += 1
            st.rerun()
