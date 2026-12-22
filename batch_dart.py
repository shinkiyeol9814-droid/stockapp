"""DART 재고자산·수주잔고·가동률을 data/dart/{종목코드}.json으로 모은다 (GitHub Actions 전용).

Streamlit Cloud에서는 DART 연결이 막혀 있어 앱(ui_dart_panel)은 이 파일만 읽는다.
사용: python batch_dart.py 005930 ... | --watchlist [--max-minutes N] | 환경변수 CODES(JSON 배열 또는 공백 구분)
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import dart_fin

_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(_DIR, "data", "dart")
WATCHLIST = os.path.join(_DIR, "data", "watchlist", "watchlist.json")
KST = timezone(timedelta(hours=9))
_CODE_RE = re.compile(r"^[0-9A-Z]{6}$")
# 내용이 그대로여도 이 기간이 지나면 updated_at을 다시 써 앱의 신선도 기준(7일) 안에 둔다.
REWRITE_AFTER = timedelta(days=3)
# 워치리스트 실행은 이보다 최근 파일을 건너뛴다 — 시간 예산으로 끊긴 실행을 다음 실행이 이어받는다.
WATCHLIST_FRESH = timedelta(hours=20)
# 종목 하나의 상한(초). 스레드만 버리면 백그라운드에서 계속 돌아 뒤 종목까지 느려지므로 프로세스째 끊는다.
# ⚠️ dart_fin의 단계별 예산 합보다 넉넉해야 한다 — 넘기면 마지막 단계(정기보고서 원문)가
#    끝나기 전에 프로세스가 죽고, 저장이 collect() 뒤라 그 종목 결과를 통째로 잃는다.
#    corpmap 30 + 분기재고 30 + 연간재고 30 + 연간재무 30 + 원문 150 = 270 (2026-11-26 기준).
STOCK_TIMEOUT = 300
MAX_CONSECUTIVE_FAIL = 3
# 💡 한 종목도 못 받은 실행은 빨간불인데, DART가 1~2분 접속을 안 받는 일이 가끔 있다
# (2026-12-22 04:42 KST: 남은 2종목이 둘 다 접속 시간 초과로 끝나 빨간불). 그래서 그런
# 실행에 한해 잠깐 쉬었다가 실패 종목을 한 번만 더 돌린다. 종목이 많으면(진짜 장애)
# 시간만 쓰므로 적을 때만 한다.
RETRY_WAIT = 60
RETRY_MAX_CODES = 5
EXIT_SAVED, EXIT_FAILED, EXIT_UNCHANGED = 0, 2, 3

# 칸이 늘어난 섹션은 '있다'는 것만으로 최신이 아니다 — 판이 낮으면 다시 받는다.
SECTION_VER = {"financials_y": dart_fin.FINANCIALS_VER}

SECTIONS = {
    "inventory_q": lambda code, prev: dart_fin.get_inventory_quarterly(code, quarters=12),
    "inventory_y": lambda code, prev: dart_fin.get_inventory_series(code),
    # 가치평가 탭의 '연도별 재무 상세' 10년치. 재고자산과 같은 응답을 나눠 쓰므로(_ACNT_MEMO)
    # 겹치는 5개 연도는 요청이 늘지 않는다.
    "financials_y": lambda code, prev: dart_fin.get_annual_financials(code, years=10),
    # 직전 파싱 결과를 넘겨 이미 읽은 원문은 다시 받지 않는다.
    "reports": lambda code, prev: dart_fin.get_report_series(
        code, limit=12, parsed=((prev or {}).get("reports") or {}).get("parsed")),
}


def parse_args(argv, env_codes):
    ap = argparse.ArgumentParser()
    ap.add_argument("codes", nargs="*")
    ap.add_argument("--watchlist", action="store_true")
    ap.add_argument("--max-minutes", type=float, default=45.0)
    ap.add_argument("--one", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    raw = list(args.codes)
    env_codes = (env_codes or "").strip()
    if env_codes and env_codes != "null" and not args.one:
        try:
            parsed = json.loads(env_codes)
        except ValueError:
            parsed = None
        raw += parsed if isinstance(parsed, list) else env_codes.replace(",", " ").split()
    if args.watchlist:
        with open(WATCHLIST, encoding="utf-8") as f:
            raw += list(json.load(f))

    codes = []
    for c in raw:
        c = str(c).strip().upper()
        if not _CODE_RE.match(c):
            print(f"::warning::잘못된 종목코드 무시: {c[:20]!r}")
            continue
        if c not in codes:
            codes.append(c)
    return args, codes


def _path(code):
    return os.path.join(OUT_DIR, f"{code}.json")


def _load(code):
    try:
        with open(_path(code), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _permanent(exc):
    # corp_code 없음 같은 결정적 실패는 저장해서 앱이 같은 요청을 반복하지 않게 한다.
    return isinstance(exc, dart_fin.DartError) and not isinstance(exc, dart_fin.DartTimeout)


def collect(code, prev):
    payload = {"code": code, "corp_name": None, "errors": {}}
    failures = []
    for key, fetch in SECTIONS.items():
        try:
            payload[key] = fetch(code, prev)
            payload["corp_name"] = payload["corp_name"] or payload[key].get("corp_name")
        except Exception as e:
            failures.append(e)
            # 메모리 주소(at 0x…)는 실행마다 달라 내용 비교를 깨뜨리므로 지운다.
            msg = f"{type(e).__name__}: {dart_fin._redact(e)}"
            payload["errors"][key] = re.sub(r" at 0x[0-9a-fA-F]+", "", msg)[:300]
            if prev and key in prev:
                payload[key] = prev[key]
    if prev and not payload["corp_name"]:
        payload["corp_name"] = prev.get("corp_name")
    return payload, failures


def _unchanged(prev, payload):
    def body(d):
        return json.dumps({k: v for k, v in d.items() if k != "updated_at"},
                          sort_keys=True, ensure_ascii=False)
    return body(prev) == body(payload)


def _pending_docs(data):
    return ((data or {}).get("reports") or {}).get("pending") or 0


def _needs_retry(data):
    """원문이 남았거나 일시적 오류로 빠진 항목이 있으면 참. DartError(DART에 없는 종목 등)는 재시도해도 같다.

    💡 SECTIONS에 항목이 새로 붙으면 그 전에 만든 파일에는 그 칸이 아예 없다. 최근 파일
    건너뛰기(20시간)에 걸려 하루가 더 밀리므로 **없는 칸도 재시도 사유로 친다**
    (2026-11-26 financials_y를 붙이며 넣었다). 앱 쪽 판정은 ui_dart_panel._missing_sections.

    💡 **칸 안의 내용이 늘어난 것도 같은 문제다** — 이름이 그대로라 '있다'로 보인다. 그래서
    SECTION_VER로 판을 매기고 낮은 판은 다시 받는다(같은 날 EV/EBITDA용 금액을 붙이며 넣었다).
    """
    errors = (data or {}).get("errors") or {}
    if data and any(k not in data and k not in errors for k in SECTIONS):
        return True
    if data and any((data.get(k) or {}).get("ver", 1) < v
                    for k, v in SECTION_VER.items() if k in data):
        return True
    return bool(_pending_docs(data)) or any(not str(v).startswith("DartError:") for v in errors.values())


def _recent(data, now, window):
    try:
        return now - datetime.fromisoformat(data["updated_at"]) < window
    except (KeyError, TypeError, ValueError):
        return False


def run_one(code):
    """종목 하나를 수집해 저장한다. 부모 프로세스가 시간 상한과 함께 호출한다."""
    prev = _load(code)
    payload, failures = collect(code, prev)
    if len(failures) == len(SECTIONS) and not all(_permanent(e) for e in failures):
        print(f"::warning::{code} 수집 실패, 기존 파일 유지: {payload['errors']}")
        return EXIT_FAILED
    now = datetime.now(KST)
    # 오류가 남은 결과는 같아도 새로 써 updated_at을 올린다 — 앱이 재요청 결과가 반영됐는지 알 수 있게.
    if prev and _unchanged(prev, payload) and _recent(prev, now, REWRITE_AFTER) and not payload["errors"]:
        print(f"{code} {payload['corp_name']} 변경 없음")
        return EXIT_UNCHANGED
    payload["updated_at"] = now.isoformat(timespec="seconds")
    # 임시 파일에 쓴 뒤 교체한다 — 쓰는 도중 종료돼도 반쯤 쓴 JSON이 커밋되지 않게.
    tmp = _path(code) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _path(code))
    print(f"{code} {payload['corp_name']} 저장 (실패 항목: {', '.join(payload['errors']) or '없음'})")
    return EXIT_SAVED


def main(argv=None):
    args, codes = parse_args(sys.argv[1:] if argv is None else argv, os.environ.get("CODES"))
    if args.one:
        return run_one(args.one) if _CODE_RE.match(args.one) else 1
    if args.watchlist:
        # 정기 실행만 거른다 — 앱이 요청한 종목은 사용자가 지금 보는 것이라 휴장일에도 돌린다.
        # 휴장일엔 정기보고서가 접수되지 않아 워치리스트 전체를 다시 볼 이유가 없다.
        from market_calendar import skip_if_closed
        skip_if_closed("DART 워치리스트")
    if not codes:
        print("[batch_dart] 대상 종목 없음")
        return 0
    if not dart_fin._api_key():
        print("::error::DART_API_KEY 가 설정되지 않았습니다")
        return 1
    os.makedirs(OUT_DIR, exist_ok=True)
    try:
        dart_fin.get_corp_map()
    except Exception as e:
        print(f"::error::corp_map 조회 실패: {type(e).__name__}: {dart_fin._redact(e)}")
        return 1

    now = datetime.now(KST)
    existing = {c: _load(c) for c in codes}
    todo = [c for c in codes
            if not (args.watchlist and _recent(existing[c], now, WATCHLIST_FRESH)
                    and not _needs_retry(existing[c]))]
    if args.watchlist:
        # 예산에 걸려도 빈 종목부터 채우도록: 미수집 → 재시도 필요(원문 미완료·일시 오류) → 나머지 (안정 정렬)
        todo.sort(key=lambda c: 0 if existing[c] is None else (1 if _needs_retry(existing[c]) else 2))
    counts = {"저장": 0, "변경없음": 0, "실패": 0, "건너뜀(최근)": len(codes) - len(todo), "미처리": 0}
    timings = []
    started = time.time()
    consecutive = 0
    failed_codes = []
    for i, code in enumerate(todo, 1):
        if time.time() - started > args.max_minutes * 60:
            counts["미처리"] = len(todo) - i + 1
            print(f"::warning::시간 예산 {args.max_minutes:.0f}분 초과, 남은 {counts['미처리']}종목은 다음 실행에서 이어서 수집")
            break
        t = time.time()
        try:
            rc = subprocess.run([sys.executable, os.path.abspath(__file__), "--one", code],
                                timeout=STOCK_TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            rc = None
        elapsed = time.time() - t
        timings.append((elapsed, code))
        if rc in (EXIT_SAVED, EXIT_UNCHANGED):
            counts["저장" if rc == EXIT_SAVED else "변경없음"] += 1
            consecutive = 0
        else:
            counts["실패"] += 1
            consecutive += 1
            if rc == EXIT_FAILED:
                failed_codes.append(code)
            if rc != EXIT_FAILED:  # EXIT_FAILED는 자식이 이미 사유를 경고로 남겼다
                reason = f"{STOCK_TIMEOUT}초 초과로 종료" if rc is None else f"비정상 종료(코드 {rc})"
                print(f"::warning::{code} {reason}")
        print(f"[{i}/{len(todo)}] {code} rc={rc} {elapsed:.0f}s", flush=True)
        if consecutive >= MAX_CONSECUTIVE_FAIL:
            counts["미처리"] = len(todo) - i
            print(f"::error::{MAX_CONSECUTIVE_FAIL}종목 연속 실패, DART 장애나 요청 제한으로 보고 중단")
            break

    # 한 종목도 못 받았고 자식이 사유를 남긴 실패(EXIT_FAILED)만 있을 때 — 위 RETRY_WAIT 머리말.
    # 300초 초과(rc None)는 다시 돌려도 또 5분을 쓰므로 넣지 않는다.
    if (counts["실패"] and not (counts["저장"] or counts["변경없음"])
            and len(failed_codes) <= RETRY_MAX_CODES
            and consecutive < MAX_CONSECUTIVE_FAIL      # 연속 실패로 멈춘 건 장애 신호 — 빨간불 유지
            and time.time() - started + RETRY_WAIT < args.max_minutes * 60):
        print(f"::notice::{len(failed_codes)}종목 모두 실패 — {RETRY_WAIT}초 뒤 한 번 더 시도합니다")
        time.sleep(RETRY_WAIT)
        for code in list(failed_codes):
            try:
                rc = subprocess.run([sys.executable, os.path.abspath(__file__), "--one", code],
                                    timeout=STOCK_TIMEOUT).returncode
            except subprocess.TimeoutExpired:
                rc = None
            print(f"[재시도] {code} rc={rc}", flush=True)
            if rc in (EXIT_SAVED, EXIT_UNCHANGED):
                counts["실패"] -= 1
                counts["저장" if rc == EXIT_SAVED else "변경없음"] += 1

    slow = ", ".join(f"{c} {s:.0f}s" for s, c in sorted(timings, reverse=True)[:5]) or "-"
    summary = " / ".join(f"{k} {v}" for k, v in counts.items())
    waiting = sum(1 for c in codes if _pending_docs(_load(c)))
    print(f"::notice title=DART batch::{summary} · 원문 미완료 {waiting}종목 · "
          f"소요 {time.time() - started:.0f}s · 느린 종목: {slow}")
    return 1 if counts["실패"] and not (counts["저장"] or counts["변경없음"]) else 0


if __name__ == "__main__":
    sys.exit(main())
