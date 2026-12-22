"""Streamlit Cloud 인증 리디렉션 루프(ERR_TOO_MANY_REDIRECTS) 탐지기 (2026-12-08).

리디렉션은 Streamlit 앞단 프록시(앱 도메인 → share.streamlit.io → 앱 도메인/-/login)에서
돌아서 **우리 파이썬 코드가 실행되기도 전**이다. 그래서 앱 안에 로그를 심어서는 못 잡는다.
대신 "한참 안 보다가 다시 여는 사용자"를 흉내 낸다 — 쿠키 보관함을 간격별로 묵혀 두었다가
그 간격이 지나면 꺼내 접속하고, 리디렉션 사슬 전체를 한 줄씩 기록한다.

  간격: 30분 · 2시간 · 6시간 · 12시간 · 24시간 · 72시간
  방식: keep — 세션 쿠키를 들고 온다 (PC 크롬이 탭을 복원하는 경우)
        drop — 세션 쿠키를 버리고 온다 (휴대폰이 백그라운드 브라우저를 죽인 경우)
  그리고 매번 빈 보관함(fresh)으로 한 번 — 그 순간 플랫폼 자체가 정상인지의 기준선.

기록에는 호스트·경로·쿠키 **이름**만 남긴다. 쿠키 값과 `payload=` 같은 질의 값은
절대 남기지 않는다(기록은 공개 리포의 batch-state 브랜치에 쌓인다).

  python auth_probe.py --state .auth_probe --log path/to/log.jsonl
  python auth_probe.py --report path/to/log.jsonl     # 쌓인 기록 요약
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit

import requests

APP_URL = "https://stockapp-sky.streamlit.app/"
MAX_HOPS = 12            # 정상은 3번. 크롬은 20번에서 ERR_TOO_MANY_REDIRECTS를 낸다
KEEP_DAYS = 45           # 기록 보관 기간
KST = timezone(timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# (이름, 간격 시간) — tick이 30분마다라 30분보다 짧게는 의미가 없다
INTERVALS = [("30m", 0.5), ("2h", 2), ("6h", 6), ("12h", 12), ("24h", 24), ("72h", 72)]
MODES = ("keep", "drop")
SLACK_MIN = 10           # tick이 몇 분 일찍 와도 그 칸으로 친다


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _host(url: str) -> str:
    h = urlsplit(url).hostname or "?"
    return {"stockapp-sky.streamlit.app": "app", "share.streamlit.io": "share"}.get(h, h)


def _where(url: str) -> str:
    """'app/-/login?payload' — 질의는 키 이름만."""
    u = urlsplit(url)
    keys = ",".join(k for k, _ in parse_qsl(u.query, keep_blank_values=True))
    return f"{_host(url)}{u.path or '/'}" + (f"?{keys}" if keys else "")


def _set_cookie_names(resp: requests.Response) -> list[str]:
    """응답이 심거나(이름) 지우는(-이름) 쿠키."""
    out = []
    for c in resp.raw.headers.getlist("Set-Cookie") if hasattr(resp.raw.headers, "getlist") else []:
        name = c.split("=", 1)[0].strip()
        low = c.lower().replace(" ", "")
        out.append(f"-{name}" if "max-age=0" in low or "max-age=-" in low else name)
    return out


def probe(jar: http.cookiejar.CookieJar) -> dict:
    """APP_URL을 브라우저처럼 따라가며 사슬을 기록한다. jar는 제자리에서 갱신된다."""
    s = requests.Session()
    s.cookies = jar  # type: ignore[assignment]
    s.headers.update({"User-Agent": UA,
                      "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                      "Accept-Language": "ko-KR,ko;q=0.9"})
    url, hops, t0 = APP_URL, [], time.time()
    result = "loop"
    for _ in range(MAX_HOPS):
        sent = sorted({c.name for c in jar
                       if urlsplit(url).hostname and urlsplit(url).hostname.endswith(c.domain.lstrip("."))})
        try:
            r = s.get(url, allow_redirects=False, timeout=30)
        except requests.RequestException as e:
            hops.append({"at": _where(url), "err": type(e).__name__})
            result = "error"
            break
        hop = {"at": _where(url), "st": r.status_code}
        if sent:
            hop["sent"] = sent
        sc = _set_cookie_names(r)
        if sc:
            hop["set"] = sc
        hops.append(hop)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            url = urljoin(url, r.headers["Location"])
            continue
        result = "ok" if r.status_code == 200 else f"http{r.status_code}"
        break
    return {"result": result, "hops": len(hops), "sec": round(time.time() - t0, 2), "chain": hops}


# ── 쿠키 보관함 ──────────────────────────────────────────────────────────────
def _load_jar(path: Path, drop_session: bool) -> tuple[http.cookiejar.LWPCookieJar, list[str]]:
    jar = http.cookiejar.LWPCookieJar(str(path))
    if path.exists():
        try:
            # 만료된 쿠키는 브라우저처럼 버린다(ignore_expires=False)
            jar.load(ignore_discard=True, ignore_expires=False)
        except Exception:
            jar = http.cookiejar.LWPCookieJar(str(path))
    dropped = []
    if drop_session:
        for c in list(jar):
            if c.discard:                     # 만료시각 없는 세션 쿠키
                dropped.append(f"{_host('https://' + c.domain.lstrip('.') + '/')}:{c.name}")
                jar.clear(c.domain, c.path, c.name)
    return jar, dropped


def _jar_names(jar) -> list[str]:
    return sorted(f"{_host('https://' + c.domain.lstrip('.') + '/')}:{c.name}"
                  + ("" if not c.discard else "(세션)") for c in jar)


def run(state_dir: Path, log_path: Path | None, main_commit_at: str | None) -> int:
    state_dir.mkdir(parents=True, exist_ok=True)
    meta_path = state_dir / "meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        meta = {}

    now = _now()
    since_commit = None
    if main_commit_at:
        try:
            since_commit = round((now - datetime.fromisoformat(main_commit_at)).total_seconds() / 60)
        except ValueError:
            pass

    plans = [("fresh", None, None)]
    for name, hours in INTERVALS:
        for mode in MODES:
            key = f"{name}-{mode}"
            last = meta.get(key)
            due = (last is None or
                   now - datetime.fromisoformat(last) >= timedelta(hours=hours) - timedelta(minutes=SLACK_MIN))
            if due:
                plans.append((key, hours, mode))

    rows, bad = [], []
    for key, hours, mode in plans:
        if key == "fresh":
            jar, dropped, idle = http.cookiejar.LWPCookieJar(), [], None
        else:
            path = state_dir / f"{key}.lwp"
            first = not path.exists()
            jar, dropped = _load_jar(path, drop_session=(mode == "drop"))
            idle = None if first else round((now - datetime.fromisoformat(meta[key])).total_seconds() / 3600, 2)
        before = _jar_names(jar)
        res = probe(jar)
        row = {"ts": now.astimezone(KST).isoformat(timespec="seconds"), "case": key,
               "idle_h": idle, "since_main_commit_min": since_commit,
               "jar_before": before, "dropped": dropped, **res}
        rows.append(row)
        if key != "fresh":
            jar.save(ignore_discard=True, ignore_expires=False)
            meta[key] = now.isoformat()
        tag = "OK " if res["result"] == "ok" else "!!!"
        print(f"{tag} {key:10s} 휴지 {idle if idle is not None else '-':>6}h · {res['result']} · "
              f"{res['hops']}번 · {res['sec']}s")
        if res["result"] != "ok":
            bad.append(row)
            for h in res["chain"]:
                print("      ", json.dumps(h, ensure_ascii=False))

    meta_path.write_text(json.dumps(meta, indent=1), encoding="utf-8")

    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = (now - timedelta(days=KEEP_DAYS)).astimezone(KST).isoformat()
        old = []
        if log_path.exists():
            old = [ln for ln in log_path.read_text(encoding="utf-8").splitlines()
                   if ln.strip() and json.loads(ln).get("ts", "") >= cutoff]
        new = [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows]
        log_path.write_text("\n".join(old + new) + "\n", encoding="utf-8")

    for r in bad:
        print(f"::error title=인증 리디렉션::{r['case']} (휴지 {r['idle_h']}h, main 커밋 후 "
              f"{r['since_main_commit_min']}분) → {r['result']}, {r['hops']}번 "
              f"— 브라우저에선 ERR_TOO_MANY_REDIRECTS")
    if not bad:
        print(f"::notice title=인증 리디렉션::{len(rows)}건 모두 정상 "
              f"(main 커밋 후 {since_commit}분)")
    return 1 if bad else 0


# ── 요약 ────────────────────────────────────────────────────────────────────
def report(log_path: Path) -> None:
    rows = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not rows:
        print("기록 없음")
        return
    print(f"{rows[0]['ts']} ~ {rows[-1]['ts']} · {len(rows)}건\n")
    by = defaultdict(lambda: [0, 0])
    for r in rows:
        by[r["case"]][0] += 1
        by[r["case"]][1] += r["result"] != "ok"
    print("경우별 실패")
    for k in sorted(by, key=lambda k: (k != "fresh", k)):
        n, f = by[k]
        print(f"  {k:10s} {f:3d} / {n:4d}")
    bins = defaultdict(lambda: [0, 0])
    for r in rows:
        m = r.get("since_main_commit_min")
        b = "?" if m is None else "<10분" if m < 10 else "<60분" if m < 60 else "1시간+"
        bins[b][0] += 1
        bins[b][1] += r["result"] != "ok"
    print("\nmain 커밋(=앱 재시작) 뒤 경과별 실패")
    for b in ("<10분", "<60분", "1시간+", "?"):
        if b in bins:
            print(f"  {b:6s} {bins[b][1]:3d} / {bins[b][0]:4d}")
    fails = [r for r in rows if r["result"] != "ok"]
    if fails:
        print("\n최근 실패")
        for r in fails[-10:]:
            print(f"  {r['ts']} {r['case']} 휴지 {r['idle_h']}h · 커밋 후 {r['since_main_commit_min']}분 · "
                  f"{r['result']} {r['hops']}번 · 시작 쿠키 {r['jar_before']}")
            print("    " + " → ".join(f"{h.get('st', h.get('err'))} {h['at']}" for h in r["chain"][:6]))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default=".auth_probe")
    ap.add_argument("--log")
    ap.add_argument("--report")
    a = ap.parse_args()
    if a.report:
        report(Path(a.report))
        sys.exit(0)
    sys.exit(run(Path(a.state), Path(a.log) if a.log else None, os.environ.get("MAIN_COMMIT_AT")))
