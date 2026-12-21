import os
import io
import re
import json
import glob
import asyncio
import time
import requests
from datetime import datetime, timedelta
import pandas as pd
import fitz  # PyMuPDF
from telethon import TelegramClient
from telethon.sessions import StringSession
from google import genai
import FinanceDataReader as fdr

from krx_listing import fetch_krx_listing, fetch_krx_marcap
from report_dedupe import dedupe

# 환경 변수 설정
API_ID = int(os.environ.get("TELEGRAM_API_ID", 0))
API_HASH = os.environ.get("TELEGRAM_API_HASH", "")
SESSION_STR = os.environ.get("TELEGRAM_SESSION_BATCH") or os.environ.get("TELEGRAM_SESSION", "")
# 💡 A계정 결제했음. Tier1이므로 통합하여 사용
GEMINI_KEY = os.environ.get("GEMINI_API_KEY_A", "") 

client_ai = genai.Client(api_key=GEMINI_KEY)

# 💡 텔레그램 채널 목록은 시크릿으로 받는다 (쉼표 구분).
#   REPORT_CHANNELS_TEXT — 버틀러 요약 텍스트 채널
#   REPORT_CHANNELS_PDF  — 증권사 PDF 채널 (비공개 채널 ID -100... 포함)
# 비공개 채널 ID/초대 링크는 사실상 접근 정보라 공개 리포지토리에 두면 안 된다.
def _parse_channels(env_name: str) -> list:
    """쉼표 구분 문자열을 채널 리스트로. 숫자면 int(채널 ID)로 변환."""
    raw = os.environ.get(env_name, "")
    out = []
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        # -100xxxxxxxxxx 형태의 채널 ID는 int여야 telethon이 받아준다
        out.append(int(tok) if re.fullmatch(r"-?\d+", tok) else tok)
    return out


TARGET_CHANNELS_TEXT = _parse_channels("REPORT_CHANNELS_TEXT")
TARGET_CHANNELS_PDF = _parse_channels("REPORT_CHANNELS_PDF")

# 💡 API 일일 사용량 관리 함수
USAGE_LOG_FILE = "data/api_usage_log.json"

def get_today_api_usage():
    today_str = datetime.now().strftime("%Y-%m-%d")
    os.makedirs(os.path.dirname(USAGE_LOG_FILE), exist_ok=True)
    
    if os.path.exists(USAGE_LOG_FILE):
        with open(USAGE_LOG_FILE, "r") as f:
            try:
                data = json.load(f)
                if data.get("date") == today_str:
                    return data.get("count", 0)
            except Exception:
                pass
    return 0

def increment_api_usage():
    today_str = datetime.now().strftime("%Y-%m-%d")
    current_count = get_today_api_usage() + 1
    
    data = {
        "date": today_str,
        "count": current_count
    }
    
    with open(USAGE_LOG_FILE, "w") as f:
        json.dump(data, f)
        
    return current_count

# 💡 밸류에이션 근거가 실린 페이지를 찾아내기 위한 신호어.
# "2026년 EPS 2,988원에 Target Multiple 17.1배 적용" 같은 문장이 있는 쪽을 고른다.
_VAL_KW = re.compile(
    r"목표주가\s*산출|산출\s*근거|밸류에이션|Valuation|적용\s*배수|"
    r"Target\s*(?:Multiple|P/?E\s*R?|Price)|목표\s*P\s*E\s*R|목표\s*PER|"
    r"PER\s*\d|P/E\s*\d|EV/EBITDA|EV/EBIT|P/B\s*\d|PBR\s*\d|"
    r"SOTP|DCF|DDM|RIM|WACC|배당할인|잔여이익|"
    r"배를?\s*적용|배\s*적용|할증|할인\s*적용|Peer\s*그룹|피어\s*그룹",
    re.I)


_REPORT_DIR = "data/broker_report"
# 실행이 며칠 걸러졌을 때 한 번에 너무 멀리 거슬러 올라가지 않도록 하는 상한.
_MAX_BACKFILL_DAYS = 4


def _backfill_floor(anchor):
    """
    되짚기 하한. 기본은 anchor로부터 _MAX_BACKFILL_DAYS일 전이지만, 연휴로 그보다
    오래 쉬었으면 직전 개장일 07:00까지는 내려간다.

    💡 휴장일엔 이 배치를 건너뛰므로(market_calendar), 설 연휴처럼 금요일 이후
    5.5일을 쉬면(2026-02-13 금 → 02-19 목) 4일 상한이 금요일 저녁 레포트를 잘라 먹는다.
    """
    from market_calendar import previous_open_day
    prev = previous_open_day(anchor.date())
    prev_07 = anchor.replace(year=prev.year, month=prev.month, day=prev.day,
                             hour=7, minute=0, second=0, microsecond=0)
    return min(anchor - timedelta(days=_MAX_BACKFILL_DAYS), prev_07)


def _last_collected_end(now):
    """
    직전 수집이 '어디까지 읽고 끝났는지'. 기록이 없으면 None.

    💡 왜 요일 규칙을 안 쓰나 — 토·일을 건너뛰어 '직전 영업일 20:00'부터
    읽게 했더니 일요일 실행과 월요일 실행이 **둘 다 금요일 저녁부터** 시작해,
    월요일이 일요일치를 통째로 다시 읽었다(09-27 21건 중 15건이 09-28에
    재수집 — 같은 PDF를 Gemini로 두 번 분석한 셈이다).

    대신 이미 남아 있는 결과 파일에서 직전 구간의 끝을 읽는다. 파일 자체가
    기록이라 따로 상태를 둘 필요가 없고, 실행이 걸러지거나 휴일이 끼어도
    빈틈과 겹침이 함께 사라진다. 수집 결과가 없으면 파일도 안 생기므로
    다음 실행이 자연히 그 구간까지 이어서 읽는다.

        previous_day_report_YYYYMMDD -> 그날 07:00까지 읽음
        regular_report_YYYYMMDD      -> 그날 20:00까지 읽음
    """
    ends = []
    for path in glob.glob(os.path.join(_REPORT_DIR, "*report_*.json")):
        m = re.search(r"(previous_day|regular)_report_(\d{8})\.json$",
                      path.replace("\\", "/"))
        if not m:
            continue
        try:
            day = datetime.strptime(m.group(2), "%Y%m%d")
        except ValueError:
            continue
        ends.append(day.replace(hour=7 if m.group(1) == "previous_day" else 20))
    past = [e for e in ends if e < now]
    return max(past) if past else None


def _extract_report_text(pdf_path, max_pages=8, budget=6000):
    """
    레포트 PDF에서 AI에 넘길 텍스트를 고른다: 1페이지(요약) + 밸류에이션 근거 페이지.

    💡 왜 '앞 N페이지'가 아닌가 — 1페이지에는 목표주가와 요약 코멘트만 있고
    근거는 뒤쪽 Valuation 절에 있는 레포트가 많다. 앞에서부터 기계적으로
    자르면 그 절을 못 보고, 실제로 평가방식이 366건 중 319건(87%) 비었다.
    그렇다고 PDF 전체를 넘기면 토큰이 감당이 안 된다.
    그래서 페이지마다 밸류에이션 신호어 개수를 세어 높은 쪽을 우선 담는다.

    1페이지는 종목명·증권사·목표주가가 있어 무조건 포함한다.
    """
    try:
        doc = fitz.open(pdf_path)
        pages = []
        for i in range(min(max_pages, doc.page_count)):
            t = doc[i].get_text()
            if len(t) > 200:
                pages.append((i, t))
        doc.close()
    except Exception as e:
        print(f"  ⚠️ PDF 열기 실패: {type(e).__name__}: {e}")
        return ""
    if not pages:
        return ""

    chosen = [pages[0]]
    rest = [p for p in pages[1:] if _VAL_KW.search(p[1])]
    rest.sort(key=lambda p: -len(_VAL_KW.findall(p[1])))
    chosen += rest[:2]
    chosen.sort(key=lambda p: p[0])          # 원래 페이지 순서로 되돌린다

    out, used = [], 0
    for idx, text in chosen:
        room = budget - used
        if room <= 0:
            break
        out.append(f"[p.{idx + 1}]\n{text[:room]}")
        used += min(len(text), room)
    return "\n".join(out)


# 💡 기업 리포트만 남기는 거름망 — 텔레그램 PDF 채널과 stockinfo7이 같이 쓴다.
#    이름(파일명·제목)에 블랙리스트 낱말이 있으면 산업·시황 노트로 보고 버리고,
#    본문에 투자의견·목표가 낱말이 하나도 없으면 버린다.
_BLACKLIST = [
    '산업', '시황', 'weekly', '위클리', 'daily', '데일리',
    'morning', '모닝', 'macro', '매크로', '전략', 'strategy',
    'etf', '채권', 'spot',
    '섹터', '마켓', '클로징', '증시', '부동산', '포트폴리오', '시장_전망'
]
_WHITELIST = ['목표주가', '목표가', '투자의견', 'target price', '매수', 'buy', 'not rated', 'n/r']


def _is_wanted(name, text):
    """(남길지, 버린 사유). text가 비어 있으면 이름만 본다 — stockinfo7이 PDF를 받기 전에
    한 번 거르는 데 쓴다(받아 봐야 버릴 걸 안 받으려고)."""
    low = str(name or "").lower()
    black = [w for w in _BLACKLIST if w in low]
    if black:
        return False, f"블랙리스트 키워드 '{black[0]}' 포함"
    if text and not any(w in text.lower() for w in _WHITELIST):
        return False, "투자의견/목표가 등 핵심 키워드 없음"
    return True, ""


def _recent_results(days=14):
    """최근 며칠 결과 파일의 리포트들 — stockinfo7이 이미 받은 걸 다시 받지 않게."""
    cutoff = (datetime.utcnow() + timedelta(hours=9) - timedelta(days=days)).strftime("%Y%m%d")
    out = []
    for path in glob.glob(os.path.join(_REPORT_DIR, "*report_*.json")):
        m = re.search(r"_(\d{8})\.json$", path)
        if not m or m.group(1) < cutoff:
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            out.extend(r for r in (d.get("results") or []) if isinstance(r, dict))
        except Exception:
            continue
    return out


def collect_stockinfo7(first_id):
    """stockinfo7(텔레그램 @companyreport) 리포트 → 문서 목록. 사정은 stockinfo7_reports 머리말.
    여기서 실패해도 텔레그램 수집분은 그대로 분석한다(모듈이 예외를 삼키고 상태에 남긴다)."""
    import stockinfo7_reports as si7
    from report_dedupe import is_same_report

    print("\n📥 stockinfo7(@companyreport) 리포트 수집 시작")
    have = _recent_results()

    def already_have(stock, broker, title):
        probe = {"종목명": stock, "증권사": broker, "레포트 제목": title}
        return any(is_same_report(probe, r) for r in have)

    try:
        docs = si7.collect(_extract_report_text, _is_wanted, already_have)
    except Exception as e:
        # 모듈 안에서 못 잡은 버그 — 그래도 텔레그램 쪽은 살린다. 점검이 잡도록 남긴다.
        state = si7.load_state()
        state["problem"] = f"수집 중 예외: {type(e).__name__}: {e}"
        si7.save_state(state)
        print(f"::warning title=레포트 stockinfo7::{state['problem']}")
        return []
    for i, d in enumerate(docs):
        d["id"] = str(first_id + i)
        print(f"  📄 [성공] {d['source']} (ID: {d['id']})")
    return docs


# 💡 데이터 수집 함수 (Fix된 시간 구간 적용)
async def get_all_reports_from_telegram(client, start_time, end_time):
    print(f"\n📥 텔레그램 레포트 수집 시작")
    print(f"  ⏱️ 수집 타겟 구간: {start_time.strftime('%Y-%m-%d %H:%M')} ~ {end_time.strftime('%Y-%m-%d %H:%M')}")
    # 💡 조회 개수를 100으로 고정하면 주말처럼 구간이 길어졌을 때 start_time에
    # 닿기 전에 목록이 끝나 앞부분이 조용히 잘린다. 구간 하루당 100건으로 잡는다.
    span_days = max(1.0, (end_time - start_time).total_seconds() / 86400)
    scan_limit = min(500, int(100 * span_days))
    print(f"  🔎 채널당 최근 {scan_limit}건까지 훑습니다 (구간 {span_days:.1f}일)")
    
    docs_to_process = []
    doc_id_counter = 1
    seen_files = set()
    
    # [A] 버틀러 요약 텍스트
    for channel in TARGET_CHANNELS_TEXT:
        try:
            async for message in client.iter_messages(channel, limit=scan_limit):
                # 💡 텔레그램의 UTC 시간을 한국 시간(KST)으로 변환
                msg_time_kst = message.date.replace(tzinfo=None) + timedelta(hours=9)
                
                # 수집 시작 시간보다 과거 메시지면 반복문 중단
                if msg_time_kst < start_time: break 
                # 수집 종료 시간보다 미래 메시지면 스킵 (안전장치)
                if msg_time_kst > end_time: continue 
                
                if message.text and len(message.text) > 50:
                    docs_to_process.append({
                        "id": str(doc_id_counter),
                        "source": "butler_works",
                        "text": f"--- [버틀러 요약 텍스트] ---\n{message.text}"
                    })
                    print(f"  📝 [성공] 버틀러 요약본 (ID: {doc_id_counter})")
                    doc_id_counter += 1
        except Exception as e:
            print(f"  ⚠️ 텍스트 채널 에러: {e}")

    # [B] PDF 파일 분석
    os.makedirs('temp_pdfs', exist_ok=True)
    for channel in TARGET_CHANNELS_PDF:
        try:
            async for message in client.iter_messages(channel, limit=scan_limit):
                msg_time_kst = message.date.replace(tzinfo=None) + timedelta(hours=9)
                
                if msg_time_kst < start_time: break 
                if msg_time_kst > end_time: continue
                    
                if message.document and message.document.mime_type == 'application/pdf':
                    file_name = message.document.attributes[0].file_name
                    
                    if file_name in seen_files:
                        print(f"  ⏩ [제외] {file_name} (사유: 중복 수집됨)")
                        continue
                    seen_files.add(file_name)
                    
                    pdf_path = await client.download_media(message.document, file=f"temp_pdfs/{file_name}")
                    
                    try:
                        valid_text = _extract_report_text(pdf_path)

                        if not valid_text:
                            print(f"  ⏩ [제외] {file_name} (사유: 유효 텍스트 없음/통이미지)")
                        else:
                            wanted, why = _is_wanted(file_name, valid_text)
                            if not wanted:
                                print(f"  ⏩ [제외] {file_name} (사유: {why})")
                            else:
                                docs_to_process.append({
                                    "id": str(doc_id_counter),
                                    "source": file_name,
                                    "text": f"--- [파일명: {file_name}] ---\n{valid_text}"
                                })
                                print(f"  📄 [성공] {file_name} (ID: {doc_id_counter})")
                                doc_id_counter += 1
                                
                    except Exception as pdf_e:
                        print(f"  ⚠️ [실패] {file_name} (사유: PDF 파싱 에러 - {pdf_e})")
                    
                    if os.path.exists(pdf_path): os.remove(pdf_path)
        except Exception as e:
            print(f"  ⚠️ PDF 채널 에러: {e}")
            
    return docs_to_process

# 💡 3. AI 분석 (503 재시도 로직 탑재)
def analyze_chunk_with_gemini(chunk_docs):
    if not chunk_docs: return []
    prompt_text = ""
    for d in chunk_docs:
        # 2,500자로 자르면 Valuation 절이 그대로 잘려나간다(위 PDF 추출 주석 참고).
        # 3페이지분을 담을 수 있게 늘린다.
        safe_text = d['text'][:6000]
        prompt_text += f"\n\n[문서 ID: {d['id']}]\n{safe_text}"
        
    prompt = f"""너는 증권사 레포트 전문 분석가야.
    아래 텍스트에서 정보를 추출해서 반드시 JSON 배열 포맷으로만 응답해.
    기업 분석 레포트가 아니면 제외해.
    [응답 포맷]
    [
        {{
            "doc_id": "문서 ID",
            "종목명": "종목이름",
            "증권사": "증권사명",
            "레포트 제목": "제목",
            "발행일자": "YYYY-MM-DD",
            "현재주가": "레포트에 명시된 현재 주가 (숫자만, 원 단위. 없으면 null)",
            "목표주가": "목표주가 (숫자만, 원 단위)",
            "상승여력": "레포트에 명시된 상승여력 또는 Upside % (숫자만. 없으면 null)",
            "평가방식": "밸류에이션 방법론을 구체적으로 서술. 예) '2026년 EPS 4,200원에 PER 12배 적용', '12개월 선행 EV/EBITDA 8배', 'DCF 기반 WACC 9% 적용', 'SOTP: 핵심사업 PER 15배 + 자회사 지분가치 3,000억'. 적용 배수의 근거(역사적 평균, 피어그룹 평균, 할인 적용 등)도 포함. 없으면 null",
            "투자포인트": ["핵심 포인트1", "핵심 포인트2"]
        }}
    ]
    [분석할 문서들]
    {prompt_text}
    """
    
    current_usage = increment_api_usage()
    # 💡 2.5 Flash는 2026-09부터 접근이 제한됐고 10월 종료가 예고돼 옮겼다.
    # 3.5 Flash-Lite는 2.5 Flash와 같은 가격($0.30/$2.50)이고 생각 수준 기본값이
    # minimal이라 출력(생각) 토큰도 크게 늘지 않는다. 평가방식 추출이 약해지면
    # config=types.GenerateContentConfig(thinking_config=types.ThinkingConfig(
    # thinking_level="low"))로 한 단계 올리면 된다.
    current_model = 'gemini-3.5-flash-lite'
    max_retries = 3
    
    for attempt in range(max_retries):
        try:
            start_time = time.time()
            response = client_ai.models.generate_content(model=current_model, contents=prompt)
            elapsed = time.time() - start_time
            print(f"      ✅ AI 응답 성공 ({elapsed:.1f}초) 📊 [누적 요청: {current_usage}회]")
            res_text = response.text.strip().replace("```json", "").replace("```", "")
            return json.loads(res_text)
        except Exception as e:
            error_msg = str(e)
            if "503" in error_msg:
                if attempt < max_retries - 1:
                    print(f"      ⚠️ 서버 과부하(503). 3초 후 재시도합니다... (시도 {attempt+1}/{max_retries})")
                    time.sleep(3)
                    continue
                else:
                    print(f"      ❌ 503 에러 3회 연속 발생. 패자부활전으로 넘깁니다.")
                    return None
            elif "404" in error_msg:
                print(f"      🚨 [치명적 에러] 모델을 찾을 수 없습니다(404).")
                return "FATAL_404"
            elif "429" in error_msg:
                print(f"      🚨 [한도 초과] 429 에러 발생. 📊 [현재 누적 요청: {current_usage}회]")
                return "FATAL_429"
                
            print(f"      ⚠️ AI 처리 실패. 즉시 패자부활전으로 넘깁니다. (사유: {error_msg[:50]})")
            return None

# 💡 4-0. 벌크 조회에 주가가 없을 때 fdr 개별 조회 fallback (캐시로 중복 호출 방지)
_price_cache = {}

def get_price_fallback(code):
    """벌크 목록에 Close가 없을 때 fdr로 종목별 현재가를 개별 조회"""
    if code in _price_cache:
        return _price_cache[code]
    try:
        end = datetime.today().strftime('%Y-%m-%d')
        start = (datetime.today() - timedelta(days=10)).strftime('%Y-%m-%d')
        df = fdr.DataReader(code, start, end)
        if not df.empty and 'Close' in df.columns:
            price = float(df['Close'].iloc[-1])
            _price_cache[code] = price
            return price
    except Exception:
        pass
    _price_cache[code] = None
    return None


# 💡 4. JSON 파일 누적 저장 & 중복 제거 (종목명+제목)
def save_and_match_to_json(analyzed_data, df_listing, file_name, report_type_name, analysis_time):
    # [1] 기존 데이터 로드
    existing_results = []
    if os.path.exists(file_name):
        try:
            with open(file_name, "r", encoding="utf-8") as f:
                old_data = json.load(f)
                existing_results = old_data.get("results", [])
        except Exception as e:
            print(f"      ⚠️ 기존 파일 로드 에러 (무시하고 새로 생성): {e}")

    # [2] 💡 핵심 수정: 중복 판별용 딕셔너리 (증권사 제외, 종목명+제목만 사용)
    unique_results = {}
    for item in existing_results:
        raw_name = item.get('종목명') or ''
        clean_name = str(raw_name).split('(')[0].strip()
        
        raw_title = item.get('레포트 제목') or '제목없음'
        # 띄어쓰기가 달라서 중복 처리되는 것을 막기 위해 모든 공백 제거
        title_nospace = str(raw_title).replace(" ", "").strip()
        
        # 증권사를 키에서 완전히 배제합니다.
        dup_key = f"{clean_name}_{title_nospace}"
        unique_results[dup_key] = item

    # [3] 신규 데이터 저장 (KIND 매칭 여부와 무관하게 전체 저장)
    new_matched_count = 0
    for item in analyzed_data:
        raw_name = item.get('종목명') or ''
        clean_name = str(raw_name).split('(')[0].strip()

        raw_title = item.get('레포트 제목') or '제목없음'
        title_nospace = str(raw_title).replace(" ", "").strip()
        dup_key = f"{clean_name}_{title_nospace}"

        # --- 현재가 결정: ① 벌크 목록/fdr 개별 조회 → ② AI 추출값 순서 ---
        curr_price = None
        curr_marcap = 0

        matched = df_listing[df_listing['Name'] == clean_name]
        if not matched.empty:
            try:
                v = matched.iloc[0].get('Close')
                curr_price = float(v) if v is not None and not pd.isna(v) else None
            except (TypeError, ValueError):
                curr_price = None
            try:
                v = matched.iloc[0].get('Marcap')
                curr_marcap = float(v) if v is not None and not pd.isna(v) else 0
            except (TypeError, ValueError):
                curr_marcap = 0

            # 벌크 목록에 주가가 비어 있으면 fdr 개별 조회로 보완
            if curr_price is None:
                code = str(matched.iloc[0].get('Code', ''))
                if code:
                    curr_price = get_price_fallback(code)
                    if curr_price:
                        print(f"      📈 fdr fallback: {clean_name}({code}) = {curr_price:,.0f}원")

        # 벌크/개별 조회 모두 실패 시 AI가 레포트에서 추출한 현재주가 사용
        if curr_price is None:
            ai_price_raw = item.get("현재주가")
            if ai_price_raw:
                try:
                    digits = ''.join(filter(str.isdigit, str(ai_price_raw)))
                    curr_price = float(digits) if digits else None
                except (TypeError, ValueError):
                    curr_price = None

        # --- 목표주가 파싱 ---
        target_price_str = item.get("목표주가", "0")
        try:
            target_price = int(''.join(filter(str.isdigit, str(target_price_str))))
        except (TypeError, ValueError):
            target_price = 0

        # --- Upside 결정: ① AI 명시값 → ② 현재가·목표주가로 계산 ---
        ai_upside_raw = item.get("상승여력")
        if ai_upside_raw is not None:
            try:
                item['Upside'] = round(float(str(ai_upside_raw).replace('%', '').strip()), 1)
            except (TypeError, ValueError):
                pass
        elif curr_price and curr_price > 0 and target_price > 0:
            item['Upside'] = round((target_price / curr_price - 1) * 100, 1)

        # --- 표시용 필드 포맷 ---
        if curr_price:
            item['현재가'] = f"{int(curr_price):,}원"
            item['현재시총'] = f"{int(curr_marcap // 100_000_000):,}억" if curr_marcap else 'N/A'
        if target_price > 0:
            item['목표주가'] = f"{target_price:,}원"
            if curr_marcap and item.get('Upside') is not None:
                item['목표시총'] = f"{int(curr_marcap * (1 + item['Upside'] / 100) // 100_000_000):,}억"

        # AI에서 추출한 임시 필드 정리
        item.pop('현재주가', None)
        item.pop('상승여력', None)

        # --- 버틀러 우선순위 덮어쓰기 로직 ---
        is_butler = (item.get('source') == 'butler_works')
        if dup_key in unique_results:
            if is_butler and unique_results[dup_key].get('source_type') != 'butler_works':
                item['source_type'] = 'butler_works'
                unique_results[dup_key] = item
        else:
            src = str(item.get('source') or '')
            item['source_type'] = ('butler_works' if is_butler
                                   else 'stockinfo7' if src.startswith('stockinfo7:') else 'pdf')
            unique_results[dup_key] = item
            new_matched_count += 1
            
    # [4] 최종 결과 정리 및 저장
    final_list = []
    for val in unique_results.values():
        val.pop('doc_id', None)
        val.pop('source', None)
        final_list.append(val)
    
    report = {
        "analysis_time": analysis_time,
        "report_type": report_type_name,
        # 같은 레포트가 여러 채널에서 들어온 건 저장 단계에서도 합친다
        # (화면에서도 한 번 더 거르지만, 파일 자체를 깨끗하게 남긴다).
        "results": dedupe(final_list)
    }
    
    with open(file_name, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=4, ensure_ascii=False)
        
    print(f"💾 [{report_type_name}] 누적 업데이트 완료! (기존 {len(existing_results)}건 + 신규 {new_matched_count}건 = 총 {len(final_list)}건)")

# 💡 5. 메인 루프 (시간 Fix 기준 적용)
async def main():
    if not TARGET_CHANNELS_TEXT and not TARGET_CHANNELS_PDF:
        raise RuntimeError(
            "REPORT_CHANNELS_TEXT / REPORT_CHANNELS_PDF 환경변수가 둘 다 비어 있습니다. "
            "GitHub Actions Secrets에 쉼표로 구분한 채널 목록을 등록하세요."
        )

    today_usage = get_today_api_usage()
    print("=== 증권사 레포트 배치 시작 (구간 픽스 & 누적 업데이트 모드) ===")
    print(f"📊 [현재 상태] 오늘 {today_usage}회의 API를 이미 사용했습니다.")

    now = datetime.utcnow() + timedelta(hours=9)
    hour = now.hour
    today_str = now.strftime("%Y%m%d")
    
    # 오늘의 07시와 20시 기준 객체 생성
    today_07 = now.replace(hour=7, minute=0, second=0, microsecond=0)
    today_20 = now.replace(hour=20, minute=0, second=0, microsecond=0)
    
    # 💡 [정밀 구간 픽스] 
    if 8 < hour <= 21: 
        # 낮/저녁에 도는 정규 레포트 (당일 07:00 ~ 당일 20:00)
        report_type_name = "Regular Report"
        file_name = f"data/broker_report/regular_report_{today_str}.json"
        # 아침 실행이 걸러졌으면 그 구간까지 이어서 읽는다.
        resume = _last_collected_end(now)
        floor = _backfill_floor(today_20)
        fetch_start = max(resume, floor) if resume else today_07
        fetch_end = today_20
    else: 
        # 아침/밤에 도는 전일 레포트
        report_type_name = "Previous Day Report"
        file_name = f"data/broker_report/previous_day_report_{today_str}.json"
        
        if hour <= 8:
            # 아침에 도는 경우 (직전 영업일 20:00 ~ 오늘 07:00)
            #
            # 💡 예전엔 무조건 '어제 20:00'이었다. 그러면 월요일 아침이 일요일
            # 밤 11시간만 보게 되어, 금요일 저녁부터 일요일까지 올라온 레포트가
            # 통째로 빠진다. 실제로 2026-09-07(월)은 수집 결과가 없어
            # previous_day_report 파일 자체가 만들어지지 않았다.
            # 직전 수집이 끝난 지점부터 이어 읽는다(_last_collected_end 주석 참고).
            resume = _last_collected_end(now)
            floor = _backfill_floor(today_07)
            fetch_start = max(resume, floor) if resume else today_20 - timedelta(days=1)
            fetch_end = today_07
        else:
            # 밤(22, 23시)에 도는 경우 (오늘 20:00 ~ 내일 07:00)
            tomorrow_07 = today_07 + timedelta(days=1)
            fetch_start = today_20
            fetch_end = tomorrow_07
            
    analysis_time = now.strftime("%Y-%m-%d %H:%M")
    os.makedirs('data/broker_report', exist_ok=True)
    
    client_tg = TelegramClient(StringSession(SESSION_STR), API_ID, API_HASH)
    await client_tg.start()
    
    docs_to_process = await get_all_reports_from_telegram(client_tg, fetch_start, fetch_end)
    await client_tg.disconnect()

    # stockinfo7은 시간 구간이 아니라 id 순번으로 이어 읽는다(지난번 마지막 id 다음부터).
    docs_to_process += collect_stockinfo7(len(docs_to_process) + 1)
    
    if not docs_to_process:
        print("조건에 맞는 새로운 레포트/텍스트가 없습니다.")
        return

    doc_source_map = {str(d['id']): d['source'] for d in docs_to_process}

    print(f"\n🔍 총 {len(docs_to_process)}개의 문서를 분석합니다.")
    print("📌 KRX 종목 데이터 수집 중...")

    # 💡 예전엔 종목명은 KIND, 주가는 pykrx로 따로 받아 병합했다.
    # 그런데 pykrx는 이제 KRX_ID/KRX_PW 환경변수(KRX 계정)를 요구해서
    # 자격증명 없이는 get_market_ohlcv_by_ticker가 항상 실패한다 —
    # 즉 이 배치는 계속 "주가 수집 실패"로 떨어져 종목마다 fdr 개별 조회
    # (get_price_fallback)를 하거나 AI가 레포트에서 읽은 값에 의존하고 있었다.
    #
    # fdr.StockListing('KRX') 한 번이면 Code/Name/Close/Marcap이 전부 나오므로
    # 그걸 1차로 쓰고, 실패 시 krx_listing의 폴백 체인으로 종목명만이라도
    # 확보한다(주가는 기존 get_price_fallback이 종목별로 메운다).
    #
    # 💡 fdr.StockListing을 직접 부르면 서드파티 marcap 캐시가 404일 때
    # (2026-09월 실제로 며칠 그랬다) 주가를 통째로 잃고 종목별 개별 조회라는
    # 느린 경로로 떨어진다. fetch_krx_marcap()은 그 캐시를 날짜를 되짚어
    # 직접 읽으므로 대부분의 404 구간을 그냥 넘긴다. 둘 다 실패하면
    # RuntimeError가 나고 아래 except가 기존 폴백으로 받는다.
    df_listing = None
    try:
        df_all = fetch_krx_marcap()
        cols = [c for c in ['Code', 'Name', 'Close', 'Marcap'] if c in df_all.columns]
        if 'Code' in cols and 'Name' in cols and not df_all.empty:
            df_listing = df_all[cols].copy()
            df_listing['Code'] = df_listing['Code'].astype(str).str.zfill(6)
            for c in ('Close', 'Marcap'):
                if c not in df_listing.columns:
                    df_listing[c] = None
            print(f"  ✅ fdr 종목/주가 수집 완료 ({len(df_listing)}개)")
    except Exception as e:
        print(f"  ⚠️ fdr.StockListing 실패: {type(e).__name__}: {e}")

    if df_listing is None:
        print("  📌 폴백: 종목명만 확보하고 주가는 종목별 개별 조회로 채웁니다.")
        df_listing = fetch_krx_listing()[['Code', 'Name']].copy()
        df_listing['Close'] = None
        df_listing['Marcap'] = None
        print(f"  ✅ 폴백 종목명 수집 완료 ({len(df_listing)}개)")

    chunk_size = 7
    MAX_PASSES = 4 
    
    current_queue = docs_to_process
    all_analyzed_data = []
    consecutive_failures = 0 

    for pass_num in range(1, MAX_PASSES + 1):
        if not current_queue:
            print(f"\n🎉 [완벽 성공] 누락된 문서 없이 모든 분석이 완료되었습니다!")
            break
            
        phase_name = "본게임" if pass_num == 1 else f"패자부활전 {pass_num-1}차"
        print(f"\n=============================================")
        print(f"🚀 [{pass_num}회전: {phase_name}] 총 {len(current_queue)}개 문서 진행 중...")
        print(f"=============================================")
        
        failed_queue = []
        
        for i in range(0, len(current_queue), chunk_size):
            chunk = current_queue[i : i + chunk_size]
            
            print(f"\n▶️ 진행 중... ({i+1}~{min(i+chunk_size, len(current_queue))}) / {len(current_queue)}")
            res = analyze_chunk_with_gemini(chunk)
            
            if res == "FATAL_404":
                print("\n🛑 [배치 강제 종료] 404 모델 에러가 발생하여 전체 배치를 취소합니다.")
                return  
                
            elif res == "FATAL_429":
                failed_queue.extend(chunk)
                consecutive_failures += 1
                if consecutive_failures >= 3:
                    print(f"\n🛑 [배치 셧다운] 429(한도 초과) 3회 연속 발생! 배치를 즉시 종료합니다.")
                    return 
                    
            elif res is None:
                failed_queue.extend(chunk)
                
            else:
                consecutive_failures = 0
                returned_ids = [str(r.get('doc_id', '')) for r in res]
                
                for r in res:
                    if '종목명' in r and r['종목명']:
                        r['source'] = doc_source_map.get(str(r.get('doc_id', '')), 'pdf')
                        all_analyzed_data.append(r)
                
                for d in chunk:
                    doc_id = str(d['id'])
                    if doc_id in returned_ids:
                        print(f"      ➡️ 성공: [ID {doc_id}]")
                    else:
                        print(f"      ⚠️ 누락: [ID {doc_id}] -> 패자부활전 대기열 추가")
                        failed_queue.append(d)
                        
            print("      ⏳ 다음 문서를 위해 2초 대기합니다...") 
            time.sleep(2)
            
        # 매 패스(회전)가 끝날 때마다 성공한 데이터들을 누적 저장합니다.
        if all_analyzed_data:
            save_and_match_to_json(all_analyzed_data, df_listing, file_name, report_type_name, analysis_time)
            # 저장 후에는 다음 회전에서 중복 저장되지 않도록 비워줍니다.
            all_analyzed_data = [] 
            
        current_queue = failed_queue
        
        if current_queue and pass_num < MAX_PASSES:
            print(f"\n⏳ {pass_num}회전 종료. 누락된 {len(current_queue)}개 문서 재도전을 위해 10초 대기합니다...")
            time.sleep(10)
            
    if current_queue:
        print(f"\n💀 [최종 종료] 마지막 3차 패자부활전까지 시도했으나 {len(current_queue)}개 문서는 끝내 분석하지 못했습니다.")
    
    print(f"\n✅ 최종 배치 프로세스 완전 종료!")

if __name__ == "__main__":
    from market_calendar import skip_if_closed
    # 건너뛰어도 다음 개장일 실행이 직전 수집 끝(_last_collected_end)부터 이어 읽는다.
    skip_if_closed("레포트 수집")
    asyncio.run(main())
