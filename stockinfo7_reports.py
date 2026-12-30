"""
stockinfo7_reports.py — 텔레그램 @companyreport(stockinfo7.com)가 모아 주는 증권사 리포트를
증권사 원문 PDF로 받아 batch_report의 PDF 파이프라인에 넘긴다. (2026-11-18)

━━ 구조 (실측) ━━
채널의 `🔗 원문보기`는 https://stockinfo7.com/stock/report/url/{id} 이고, 그 페이지의
**`og:url` 메타태그에 증권사 원문 주소가 그대로** 들어 있다. 대부분 PDF 직링크다.

    하나증권      www.hanaw.com/.../download.cmd?bbsSeq=…&bbsCd=2224   그대로 GET
    신한투자증권  bbs2.shinhansec.com/board/message/file.pdf.do?…    그대로
    현대차증권    www.hmsec.com/documents/research/…_ko.pdf          그대로
    유안타증권    file.myasset.com/sitemanager/upload/….pdf          그대로
    BNK투자증권   www.bnkfn.co.kr:43674/uploads/….pdf                그대로
    DS투자증권    www.ds-sec.co.kr/bbs/board.php?…  ← 게시판 페이지. 안의
                  download.php?…&no=0 을 **게시판 주소를 Referer로** 받아야 PDF가 온다

97건(139470~139566) 중 하나 39 · 신한 24 · DS 11 · 현대차 10 · 유안타 8 · BNK 5.
증권사는 이 여섯 곳뿐이다(넓은 수집처가 아니다). 그런데 그 여섯 곳의 리포트를 기존
텔레그램 채널들이 다 받아오지는 못해서, 97건 중 종목 리포트 27건이 새것이었다
(32건은 이미 있었고 38건은 종목 없는 산업·전략 노트).

⚠️ 하나증권 주소는 `bbsCd=2224`까지 **전체를 그대로** 써야 한다 — 그걸 빼면 200 + 1.6KB짜리
   "요청하신 페이지는 연결이 잠시 중단되었습니다" HTML이 온다(상태코드로는 못 거른다).
   그래서 받은 바이트가 `%PDF`로 시작하는지로 판정한다.

━━ 어디까지 읽었나 — id가 순번이다 ━━
로그인 없이 보이는 목록은 최신 10건뿐이다(`?page=1`부터는 빈 목록). 대신 id가 순번이고
(138000=09/18 → 139566=11/18, 하루 약 26건) 없는 id는 302를 준다. 그래서 목록 첫 페이지로
최신 id만 알아내고, 지난번 마지막 id 다음부터 거기까지를 걷는다.
상태는 `data/broker_report/.stockinfo7_state.json` — 레포트 배치가 어차피 매번 main에
커밋하는 폴더라 커밋(=앱 재시작)이 늘지 않고, 이름이 점으로 시작해 화면의
`glob('*.json')`에는 안 잡힌다.

━━ 안 되는 걸 어떻게 아나 ━━
GitHub 러너는 미국이라 국내 증권사가 해외 IP를 막으면 PDF가 하나도 안 온다(로컬은 한국 IP라
여기서 미리 확인할 수 없었다). 그 상황이 **조용히 0건**으로 끝나지 않게:
  · 실행마다 `::notice::`로 요약(새 id · PDF · 분석대상 · 실패) — 공개 API로 읽힌다
  · 증권사별 실패는 `::warning::`
  · **받을 게 있었는데 PDF가 한 건도 안 왔거나, 목록 자체를 못 읽으면** 상태 파일의
    `problem`에 적고, 워크플로우의 마지막 점검 단계가 그걸 보고 **빨간불** → 리포 주인에게 메일
    (매크로 배치의 `.fetch_fail.json`과 같은 수법 — 경고는 메일이 안 간다)
"""
import html as html_mod
import json
import os
import re
from urllib.parse import urljoin, urlparse

import requests

BASE = "https://stockinfo7.com"
LIST_URL = BASE + "/stock/report/list?page=0&search="
SHIM_URL = BASE + "/stock/report/url/{}"

# 💡 2026-12-10경부터 '원문보기' 페이지가 회원 전용이 됐다(비회원은 302 → /member/page/login).
#    로그인은 구글 계정(+2단계 인증)뿐이라 배치가 직접 로그인할 수 없다. 대신 리포 주인이
#    브라우저에서 로그인한 뒤 받은 세션 쿠키 두 개(Express cookie-session)를 GitHub Secrets에
#    넣고, 배치는 그걸 붙여 요청한다. 쿠키 값은 코드·상태 파일·로그에 절대 남기지 않는다.
#    얼마나 유지되는지는 모른다 — 만료되면 빨간불로 '다시 넣어 달라'고 알린다.
COOKIE_ENVS = (("express:sess", "STOCKINFO7_SESS"),
               ("express:sess.sig", "STOCKINFO7_SESS_SIG"))
COOKIE_HELP = ("브라우저에서 stockinfo7에 로그인 → F12 → Application(애플리케이션) → Cookies → "
               "stockinfo7.com 의 express:sess / express:sess.sig 값을 GitHub Secrets "
               "STOCKINFO7_SESS / STOCKINFO7_SESS_SIG 에 다시 넣어 주세요.")
# 빠진 id를 한 번에 다시 걸을 때의 상한(평소 상한 MAX_PER_RUN보다 넉넉하게, 약 11일치).
BACKFILL_MAX = 300
# 로그인 전에 빠지기 시작한 첫 id(12/9 16시 실행의 last_id 140004 다음). 상태 파일에
# missed_from이 없을 때 한 번만 쓴다.
MISSED_SINCE_LOGIN_WALL = 140005

_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(_DIR, "data", "broker_report", ".stockinfo7_state.json")

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}

# 호스트 → 증권사. 이미 받은 리포트인지 대조하는 데 쓴다
# (카드에 찍히는 증권사는 Gemini가 PDF에서 읽은 값이다).
BROKERS = {
    "www.hanaw.com": "하나증권",
    "bbs2.shinhansec.com": "신한투자증권",
    "www.ds-sec.co.kr": "DS투자증권",
    "www.hmsec.com": "현대차증권",
    "file.myasset.com": "유안타증권",
    "www.bnkfn.co.kr": "BNK투자증권",
}

FIRST_RUN_BACK = 40     # 상태가 없을 때 최신 id에서 몇 건 전부터 (약 1.5일)
MAX_PER_RUN = 150       # 한 번에 걷는 상한 (며칠 밀려도 폭주하지 않게)
MAX_RETRY = 6       # 받기 실패한 id를 몇 번까지 시도하나(다음 실행들에서) — 보기 화면 대응 중이라 넉넉히

_OG_TITLE = re.compile(r'<meta property="og:title" content="([^"]*)"')
_OG_URL = re.compile(r'<meta property="og:url" content="([^"]*)"')


def _notice(msg):
    print(f"::notice title=레포트 stockinfo7::{msg}")


def _warn(msg):
    print(f"::warning title=레포트 stockinfo7::{msg}")


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def latest_id(sess) -> int:
    """목록 첫 페이지의 가장 큰 id. 못 읽으면 예외."""
    import time
    # 💡 12/18·12/29·12/30 목록이 403으로 왔다(12/29엔 같은 실행에서 KRX도 IP 제한).
    #    몇 번 쉬었다 다시 묻는다.
    for wait in (0, 20, 60):
        if wait:
            time.sleep(wait)
        r = sess.get(LIST_URL, timeout=25)
        if r.status_code not in (403, 429, 502, 503):
            break
    if r.status_code != 200:
        # 다음 수정에 쓸 단서: 누가 막았는지(서버·차단 화면 제목). 쿠키는 남기지 않는다.
        t = re.search(r"<title>([^<]{0,80})", r.text or "", re.I)
        srv = r.headers.get("Server", "?") if hasattr(r, "headers") else "?"
        cf = "cf-ray" in {k.lower() for k in (r.headers or {})} if hasattr(r, "headers") else False
        raise RuntimeError(f"목록 HTTP {r.status_code} (3번 시도, server={srv}"
                           f"{', Cloudflare' if cf else ''}, 제목='{t.group(1).strip() if t else ''}')")
    ids = [int(x) for x in re.findall(r"/stock/report/(?:url|view)/(\d+)", r.text)]
    if not ids:
        raise RuntimeError("목록 페이지에서 id를 하나도 못 찾았습니다(페이지 모양이 바뀌었을 수 있음)")
    return max(ids)


class CookieProblem(RuntimeError):
    pass


def _cookie_values():
    """Secrets에서 쿠키 값 두 개. 이름째(express:sess=…) 붙여 넣어도, 따옴표·공백이 있어도 받는다."""
    out = {}
    for name, env in COOKIE_ENVS:
        v = (os.environ.get(env) or "").strip().strip('"').strip("'").strip()
        if v.startswith(name + "="):
            v = v[len(name) + 1:]
        out[name] = v
    return out


def _attach_cookies(sess) -> bool:
    """있으면 세션 쿠키를 붙인다. 도메인을 stockinfo7.com으로 묶어 증권사 PDF 요청에는 안 붙는다."""
    vals = _cookie_values()
    if not all(vals.values()):
        return False
    for name, v in vals.items():
        sess.cookies.set(name, v, domain="stockinfo7.com", path="/")
    return True


def use_cookies(sess, probe_id: int) -> None:
    """세션 쿠키를 붙이고, 원문 페이지 하나를 열어 로그인된 상태인지 확인한다. 아니면 CookieProblem."""
    vals = _cookie_values()
    missing = [env for (name, env) in COOKIE_ENVS if not vals[name]]
    if missing:
        raise CookieProblem(f"로그인 쿠키가 없습니다({', '.join(missing)}). " + COOKIE_HELP)
    _attach_cookies(sess)
    r = sess.get(SHIM_URL.format(probe_id), timeout=25, allow_redirects=False)
    loc = r.headers.get("Location", "") if hasattr(r, "headers") else ""
    if r.status_code in (301, 302, 303, 307) and "login" in loc:
        raise CookieProblem("로그인 쿠키가 만료됐거나 맞지 않습니다(원문 페이지가 로그인 화면으로 "
                            "넘어감). " + COOKIE_HELP)


def resolve(sess, rid: int):
    """(제목, 원문 주소) 또는 문자열(없는 id로 본 이유 — 기록용)."""
    r = sess.get(SHIM_URL.format(rid), timeout=25, allow_redirects=False)
    if r.status_code in (301, 302, 404):
        # 정말 없는 id일 수도, 사이트 주소 체계가 바뀐 것일 수도 있다 — 어디로 넘기는지 남긴다.
        loc = r.headers.get("Location", "") if hasattr(r, "headers") else ""
        return f"HTTP {r.status_code}" + (f" → {loc}" if loc else "")
    if r.status_code != 200:
        # 💡 예전엔 403(차단)도 '없는 id'로 보고 조용히 넘겼다 → 12/10부터 0건이 빨간불 없이 이어졌다.
        raise RuntimeError(f"HTTP {r.status_code}")
    t, u = _OG_TITLE.search(r.text), _OG_URL.search(r.text)
    if not u:
        return f"HTTP 200인데 og:url 없음({len(r.text):,}자)"
    return (html_mod.unescape(t.group(1)).strip() if t else "",
            html_mod.unescape(u.group(1)).strip())


def split_title(title: str):
    """'[조선] 동성화인텍-겨울이라…[동성화인텍]' → ('동성화인텍', '[조선] 동성화인텍-겨울이라…').
    끝의 [종목명]은 stockinfo7이 붙인 것이고, 산업·전략 노트에는 없다."""
    m = re.search(r"\[([^\[\]]+)\]\s*$", title or "")
    if not m:
        return None, (title or "").strip()
    return m.group(1).strip(), title[:m.start()].strip()


_SKIP_EXT = (".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff", ".woff2", ".webp")
_SKIP_HOSTS = ("google", "gstatic", "doubleclick", "facebook", "kakao", "naver", "cloudflare",
               "jsdelivr", "googletagmanager", "onetrust", "cookielaw", "marketo")


def _is_si7(host: str) -> bool:
    return host == "stockinfo7.com" or host.endswith(".stockinfo7.com")


def find_pdf_url(sess, page_url: str):
    """
    stockinfo7 '보기' 화면에서 원문 PDF를 찾는다 → (주소, PDF 바이트 또는 None).

    💡 2026-12-22 실측: 회원 로그인 후 원문 페이지의 og:url이 증권사 PDF가 아니라
       stockinfo7 자신의 화면(HTML 약 46KB)을 가리킨다. 화면 구조를 미리 볼 수 없어
       iframe/embed/링크/스크립트 안의 주소를 모아 PDF로 보이는 것부터 시도한다.
       증권사 주소면 받지 않고 넘긴다(DS 게시판 처리 등은 download_pdf가 한다).
       못 찾으면 다음 수정에 쓸 단서(쿼리 뺀 경로만)를 담아 예외.
    """
    from bs4 import BeautifulSoup
    from urllib.parse import parse_qs, unquote
    r = sess.get(page_url, timeout=30)
    r.raise_for_status()
    if r.content.startswith(b"%PDF"):
        return r.url, r.content
    html_text = r.text
    soup = BeautifulSoup(html_text, "html.parser")
    raw = []
    for tag, attr in (("iframe", "src"), ("embed", "src"), ("object", "data"),
                      ("source", "src"), ("a", "href"), ("meta", "content")):
        for t in soup.find_all(tag):
            v = t.get(attr)
            if v and ("/" in v or "." in v):
                raw.append(v)
    raw += re.findall(r"""https?://[^\s"'<>\\)]+""", html_text)
    raw += re.findall(r"""["'](/[^"'\s<>]*(?:\.pdf|download|/pdf|/file)[^"'\s<>]*)["']""", html_text, re.I)

    seen, cands = set(), []
    for v in raw:
        u = urljoin(r.url, html_mod.unescape(v.strip()))
        q = parse_qs(urlparse(u).query)
        for key in ("file", "url", "src"):       # pdf.js 뷰어 등: viewer.html?file=<원문>
            if q.get(key):
                u = urljoin(r.url, unquote(q[key][0]))
                break
        pu = urlparse(u)
        host, path = (pu.hostname or ""), pu.path.lower()
        if pu.scheme not in ("http", "https") or u in seen or u.split("#")[0] == page_url:
            continue
        seen.add(u)
        if path.endswith(_SKIP_EXT) or any(h in host for h in _SKIP_HOSTS):
            continue
        score = (3 if host in BROKERS else 0) + (2 if ".pdf" in path else 0) + \
                (1 if re.search(r"download|/pdf|/file|attach", path) else 0)
        if score:
            cands.append((score, u))
    cands.sort(key=lambda x: -x[0])

    for _, u in cands[:5]:
        host = urlparse(u).hostname or ""
        if host in BROKERS:
            return u, None
        try:
            g = sess.get(u, timeout=40, headers={"Referer": r.url})
        except Exception:
            continue
        if g.status_code == 200 and g.content.startswith(b"%PDF"):
            return g.url, g.content

    def _p(u):
        pu = urlparse(u)
        return f"{pu.hostname or ''}{pu.path}"
    title = (soup.title.string or "").strip()[:60] if soup.title else ""
    frames = [_p(urljoin(r.url, t.get("src") or t.get("data") or ""))
              for t in soup.find_all(["iframe", "embed", "object"])][:4]
    scripts = [_p(urljoin(r.url, t["src"])) for t in soup.find_all("script", src=True)][:6]
    apis = sorted(set(re.findall(r"""["'](/api/[^"'\s?<>]{1,80})""", html_text)))[:6]
    raise RuntimeError(
        f"보기 화면에서 PDF를 못 찾았습니다 — 화면 {_p(r.url)} 제목 '{title}' · "
        f"후보 {[_p(u) for _, u in cands[:5]]} · 프레임 {frames} · 스크립트 {scripts} · api {apis}")


def download_pdf(sess, url: str) -> bytes:
    """원문 PDF 바이트. PDF가 아니면 예외(이유를 담아서)."""
    host = urlparse(url).hostname or ""
    headers = {}
    if host.endswith("ds-sec.co.kr") and "board.php" in url:
        # DS투자증권은 게시판 페이지 → 첨부 download.php. 게시판 주소가 Referer여야 PDF가 온다.
        page = sess.get(url, timeout=30)
        page.raise_for_status()
        m = re.search(r'href="([^"]*bbs/download\.php[^"]*)"', page.text)
        if not m:
            raise RuntimeError("DS 게시판에 첨부 링크가 없습니다")
        headers["Referer"] = url
        url = urljoin(url, html_mod.unescape(m.group(1)))
    r = sess.get(url, timeout=40, headers=headers)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    if not r.content.startswith(b"%PDF"):
        # 하나증권은 주소가 틀리면 200으로 오류 안내 HTML을 준다 — 상태코드로는 못 거른다
        raise RuntimeError(f"PDF가 아닙니다({r.headers.get('Content-Type', '?')}, {len(r.content):,}B)")
    return r.content


def collect(extract_text, is_wanted, already_have, tmp_dir="temp_pdfs"):
    """
    새 리포트를 받아 batch_report 문서 형식({"source", "text"})의 목록으로 돌려준다.

    extract_text(pdf_path) -> str               batch_report._extract_report_text
    is_wanted(title, text) -> (bool, 사유)      PDF 채널과 같은 블랙/화이트리스트
                                                 (text가 ""이면 제목만 본다 — 받기 전에 거른다)
    already_have(stock, broker, title) -> bool  최근 파일에 이미 있는지(받기 전에 거른다)

    상태 파일은 이 함수가 갱신한다. 실패해도 예외를 올리지 않는다 — 텔레그램 쪽 수집을
    막으면 안 된다. 대신 문제를 state["problem"]에 남겨 워크플로우 점검이 빨간불을 낸다.
    """
    state = load_state()
    sess = requests.Session()
    sess.headers.update(_UA)
    docs = []
    stats = {"new": 0, "have": 0, "skip": 0, "pdf": 0, "docs": 0, "fail": 0, "resolve_fail": 0, "missing": 0}
    resolve_errs = []
    missing_why = []    # '없는 id'로 넘긴 id와 그 이유(상태코드·넘어간 주소)
    # 점검 단계가 '이번 실행이 남긴 문제'만 보게 실행 번호를 적는다(휴장일엔 수집을 안 하므로).
    state["run_id"] = os.environ.get("GITHUB_RUN_ID", "")
    fails = {}          # 증권사 → [사유, ...]

    # 💡 12/29·12/30 비로그인 목록 요청이 연달아 403 — 목록도 로그인 상태로 읽는다.
    _attach_cookies(sess)
    try:
        top = latest_id(sess)
        state.pop("list_fail_streak", None)
    except Exception as e:
        # 한 번 못 읽는 건 last_id가 그대로라 다음 실행이 이어 받는다 — 경고만.
        # 두 번 연속이면 빨간불(→ 메일).
        streak = int(state.get("list_fail_streak") or 0) + 1
        state["list_fail_streak"] = streak
        msg = f"목록을 못 읽었습니다({streak}회 연속): {type(e).__name__}: {e}"
        _warn(msg)
        if streak >= 2:
            state["problem"] = msg
        else:
            state.pop("problem", None)
        save_state(state)
        return []

    try:
        use_cookies(sess, top)
    except Exception as e:
        # 빨간불(→ 메일)로 알리되 last_id는 올리지 않는다 — 쿠키를 다시 넣으면 이 구간을
        # 그대로 다시 걷는다(BACKFILL_MAX 안에서).
        state["problem"] = (str(e) if isinstance(e, CookieProblem)
                            else f"로그인 확인 중 오류: {type(e).__name__}: {e}")[:600]
        _warn(state["problem"])
        save_state(state)
        return []

    last = int(state.get("last_id") or 0) or (top - FIRST_RUN_BACK)
    # 쿠키가 끊겼던 동안 last_id가 멈춰 있으므로 밀린 구간이 길 수 있다 — 상한을 넉넉히.
    start = max(last + 1, top - BACKFILL_MAX + 1)
    missed_from = state.get("missed_from")
    if missed_from is None and not state.get("backfill_done"):
        missed_from = MISSED_SINCE_LOGIN_WALL
    backfilling = bool(missed_from)
    if backfilling:
        # 로그인 전에 '없음'으로 지나간 구간을 한 번 다시 걷는다.
        start = max(min(start, int(missed_from)), top - BACKFILL_MAX + 1)
        _notice(f"로그인 전에 빠진 id를 다시 받습니다: {start}~{last}")
    if last + 1 < start:
        _warn(f"밀린 id가 {top - last}건이라 최근 {BACKFILL_MAX}건만 받습니다"
              f"({last + 1}~{start - 1} 건너뜀)")
    retry = {int(k): int(v) for k, v in (state.get("retry") or {}).items()}

    def _failed(rid):
        n = retry.get(rid, 0) + 1
        if n < MAX_RETRY:
            retry[rid] = n
        else:
            retry.pop(rid, None)

    os.makedirs(tmp_dir, exist_ok=True)
    for rid in sorted(set(range(start, top + 1)) | set(retry)):
        try:
            got = resolve(sess, rid)
        except Exception as e:
            stats["resolve_fail"] += 1
            resolve_errs.append(f"#{rid} {type(e).__name__}: {e}"[:160])
            _failed(rid)
            continue
        if isinstance(got, str):
            stats["missing"] += 1
            missing_why.append(f"#{rid} {got}"[:200])
            retry.pop(rid, None)
            continue
        stats["new"] += 1
        title, url = got
        host = urlparse(url).hostname or "?"
        broker = BROKERS.get(host, host)
        stock, core = split_title(title)

        if not stock:
            # 끝에 [종목명]이 없으면 산업·전략 노트다(97건 중 38건). 지금 레포트 화면은
            # 종목·목표주가 카드라 넣을 자리가 없다 — 받지도 않는다.
            stats["skip"] += 1
            retry.pop(rid, None)
            continue
        ok, _ = is_wanted(core, "")
        if not ok:
            stats["skip"] += 1
            retry.pop(rid, None)
            continue

        pdf = None
        if _is_si7(host):
            # 로그인 후엔 og:url이 stockinfo7 보기 화면이다 — 거기서 원문 PDF를 찾는다.
            try:
                url, pdf = find_pdf_url(sess, url)
            except Exception as e:
                stats["fail"] += 1
                fails.setdefault("stockinfo7 보기 화면", []).append(f"#{rid} {type(e).__name__}: {e}"[:700])
                _failed(rid)
                continue
            host = urlparse(url).hostname or "?"
            broker = BROKERS.get(host, host)
        # 증권사를 모르면(stockinfo7이 PDF를 직접 줄 때) 아는 증권사 전부와 견준다.
        brokers = [broker] if broker in BROKERS.values() else sorted(set(BROKERS.values()))
        if any(already_have(stock, b, core) for b in brokers):
            stats["have"] += 1
            retry.pop(rid, None)
            continue

        try:
            if pdf is None:
                pdf = download_pdf(sess, url)
        except Exception as e:
            stats["fail"] += 1
            fails.setdefault(broker, []).append(f"#{rid} {type(e).__name__}: {e}"[:160])
            _failed(rid)
            continue
        retry.pop(rid, None)
        stats["pdf"] += 1

        path = os.path.join(tmp_dir, f"stockinfo7_{rid}.pdf")
        try:
            with open(path, "wb") as f:
                f.write(pdf)
            text = extract_text(path)
        finally:
            if os.path.exists(path):
                os.remove(path)
        ok, _ = is_wanted(core, text) if text else (False, "텍스트 없음")
        if not ok:
            stats["skip"] += 1
            continue
        stats["docs"] += 1
        docs.append({
            "source": f"stockinfo7:{rid}",
            "text": f"--- [stockinfo7 #{rid} · {broker} · {title}] ---\n{text}",
        })

    for broker, why in fails.items():
        _warn(f"{broker} PDF {len(why)}건 실패 — 예: {why[0]}")
    # 보기 화면 단서는 빨간불 메시지(상태 파일)에도 온전히 남긴다.

    # ⚠️ 빨간불 기준: 받으러 갔는데 **한 건도** 못 받은 것. 한두 건 실패는 경고로 충분하다
    #    (링크가 죽은 리포트가 섞일 수 있다). 이미 있거나 산업 노트라 받기 전에 거른 건
    #    '받으러 간 것'에서 빠진다 — 그게 0이면 그냥 조용한 날이다.
    if stats["resolve_fail"] and not stats["new"]:
        state["problem"] = (f"리포트 id {stats['resolve_fail']}건을 하나도 못 열었습니다 — "
                            f"사이트가 러너를 막았을 수 있습니다. 예: {resolve_errs[0]}")
    elif stats["missing"] >= 3 and not stats["new"] and not stats["resolve_fail"]:
        # 💡 12/10부터 매 실행 id가 전부 '없음'(301/302/404)이었는데 빨간불이 없었다.
        #    평소엔 거의 모든 id가 열린다 — 3건 이상이 전부 없으면 사이트 쪽이 바뀐 것이다.
        #    로그인했는데도 이렇다면 로그인 세션이 원문 페이지에 안 먹힌 것이다.
        state["problem"] = (f"리포트 id {stats['missing']}건이 모두 '없음'으로 왔습니다 — "
                            f"사이트 주소 체계가 바뀌었거나 쿠키가 중간에 끊겼을 수 있습니다. "
                            f"예: {missing_why[0]}. " + COOKIE_HELP)
    elif stats["fail"] >= 2 and not stats["pdf"]:
        # 💡 1건 실패(BNK 한 곳 등)는 경고로 충분하다 — 12/2·12/4 빨간불이 BNK 1건 때문이었다.
        state["problem"] = (f"PDF를 {stats['fail']}건 시도해 한 건도 못 받았습니다 — "
                            + ("stockinfo7 보기 화면에서 원문을 못 찾았습니다. "
                               if "stockinfo7 보기 화면" in fails else "") +
                            "증권사가 러너(해외 IP)를 막았을 수 있습니다. "
                            + "; ".join(f"{b}: {w[0]}" for b, w in fails.items()))
    else:
        state.pop("problem", None)

    if backfilling and stats["new"]:
        state.pop("missed_from", None)
        state["backfill_done"] = True
    state["last_id"] = max(top, int(state.get("last_id") or 0))
    state["retry"] = {str(k): v for k, v in sorted(retry.items())}
    state["last_run"] = stats
    save_state(state)
    if missing_why:
        _warn(f"'없음'으로 넘긴 id {stats['missing']}건 — 예: " + " / ".join(missing_why[:3]))
    _notice(f"새 id {stats['new']}건 → 이미 있음 {stats['have']} · 거름 {stats['skip']} · "
            f"PDF {stats['pdf']} · 분석 대상 {stats['docs']} · 실패 {stats['fail']} "
            f"(최신 id {top})")
    return docs


def audit() -> int:
    """워크플로우 마지막 단계용: 문제가 남아 있으면 ::error:: + 종료코드 1."""
    st = load_state()
    run = os.environ.get("GITHUB_RUN_ID", "")
    if run and st.get("run_id") != run:
        # 휴장일이라 이번 실행은 수집을 안 했다 — 지난 실행의 문제를 또 빨간불로 띄우지 않는다.
        print("::notice title=레포트 stockinfo7::이번 실행은 수집을 건너뜀(휴장일) — 점검 생략")
        return 0
    p = st.get("problem")
    if p:
        print(f"::error title=레포트 stockinfo7::{p}")
        return 1
    print("::notice title=레포트 stockinfo7::정상")
    return 0


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if "--audit" in sys.argv:
        sys.exit(audit())
