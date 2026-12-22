"""
auth_gate.py — 허용한 구글 계정만 앱을 보게 하는 문.

app.py가 st.set_page_config 바로 다음에 require_login()을 부른다. 통과하지 못하면
st.stop()으로 끝나므로 그 아래(메뉴·데이터)는 실행조차 되지 않는다.

왜 Streamlit의 '비공개 앱' 대신 이걸 쓰나 (2026-12-22):
  비공개 앱은 로그인 없는 접속을 앱 앞에서 막는다. 그래서 keep_alive 봇이 앱을 깨우지 못해
  12시간마다 절전 화면("get this app back up")이 떴다. 공유 설정은 공개로 두고 문을 앱
  안에 두면, 봇은 로그인 화면까지만 열어 앱을 깨우고 내용은 허용한 계정만 본다.

⚠️ 설정이 없거나 잘못되면 **열지 말고 막는다**(fail closed). 예외를 삼켜 통과시키지 말 것.

Secrets (Streamlit Cloud 앱 설정 > Secrets. 리포에 넣지 않는다):
  [auth]
  redirect_uri = "https://stockapp-sky.streamlit.app/oauth2callback"
  cookie_secret = "<무작위 긴 문자열>"
  client_id = "..."
  client_secret = "..."
  server_metadata_url = "https://accounts.google.com/.well-known/openid-configuration"

  [access]
  emails = ["허용할 구글 계정", ...]

로컬 개발은 .streamlit/secrets.toml에 아래를 넣으면 문을 건너뛴다. localhost로 열었을 때만 먹는다.
  [access]
  local_open = true
"""
import streamlit as st

# keep_alive.yml이 이 문구로 '로그인 화면까지 떴다'를 확인한다 — 바꾸면 거기도 같이 고칠 것.
LOGIN_MARKER = "허용된 구글 계정으로 로그인하세요"

_AUTH_KEYS = ("redirect_uri", "cookie_secret", "client_id", "client_secret", "server_metadata_url")


def _section(name: str) -> dict:
    try:
        return dict(st.secrets.get(name) or {})
    except Exception:            # secrets 파일이 없거나 형식이 틀림 → 설정 없음 = 막힘
        return {}


def allowed_emails(access: dict) -> set[str]:
    raw = access.get("emails") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    # '@'가 없는 값(예: 안내문을 그대로 붙인 것)은 계정이 아니다 — 버려서 '설정 없음'으로 드러나게 한다
    return {str(e).strip().lower() for e in raw if "@" in str(e)}


def is_allowed(user: dict, emails: set[str]) -> bool:
    """구글이 '확인된 주소'라고 한 이메일이 허용 목록에 있을 때만 True."""
    email = str(user.get("email") or "").strip().lower()
    return bool(email) and user.get("email_verified") is True and email in emails


def _is_localhost() -> bool:
    host = (st.context.headers.get("Host") or "").rsplit(":", 1)[0]
    return host in ("localhost", "127.0.0.1")


def _screen(message: str, note: str = "", button: tuple | None = None) -> None:
    """화면 한가운데에 안내 한 덩어리. button = (글자, 콜백, 종류)."""
    st.markdown("""<style>
        .st-key-gate { min-height:70vh; justify-content:center; align-items:center; text-align:center; }
        .st-key-gate [data-testid="stElementContainer"] { width:auto; max-width:100%; }
    </style>""", unsafe_allow_html=True)
    with st.container(key="gate"):
        st.markdown("<div style='font-size:1.4rem;font-weight:700'>StkPro</div>", unsafe_allow_html=True)
        st.text(message)
        if note:
            st.text(note)        # 마크다운이 아니라 글자 그대로 — 계정 주소가 링크로 바뀌지 않게
        if button:
            label, on_click, kind = button
            st.button(label, on_click=on_click, type=kind)


def require_login() -> None:
    access = _section("access")
    if access.get("local_open") is True and _is_localhost():
        return

    auth, emails = _section("auth"), allowed_emails(access)
    missing = [f"auth.{k}" for k in _AUTH_KEYS if not auth.get(k)]
    if not emails:
        missing.append("access.emails")
    if missing:
        _screen("로그인 설정이 끝나지 않아 앱을 열 수 없습니다.",
                "Secrets에 없는 항목: " + ", ".join(missing))
        st.stop()

    if not st.user.is_logged_in:
        _screen(LOGIN_MARKER, button=("구글로 로그인", st.login, "primary"))
        st.stop()

    user = st.user.to_dict()
    if not is_allowed(user, emails):
        # 본인 계정만 보여 준다. 허용 목록은 몇 개인지도 적지 않는다.
        _screen("이 계정은 볼 수 있는 권한이 없습니다.",
                f"로그인한 계정: {user.get('email') or '확인할 수 없음'}",
                ("다른 계정으로 로그인", st.logout, "secondary"))
        st.stop()
