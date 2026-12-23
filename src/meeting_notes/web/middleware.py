"""모든 요청에 거는 검사(스프링의 Filter에 해당)."""

from urllib.parse import quote, urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from meeting_notes.auth import SESSION_COOKIE

READ_ONLY_METHODS = {"GET", "HEAD", "OPTIONS"}
# 로그인하지 않아도 열리는 경로. 화면 파일과 로그인 과정만 연다.
PUBLIC_PREFIXES = ("/auth/", "/static/")
# 업로드 키로 받는 경로: 새 회의 올리기와 마지막 회의에 이어 올리기.
UPLOAD_PATHS = ("/api/jobs", "/api/jobs/latest/recordings")
# 단축어는 응답 본문을 그대로 보여 주므로 무엇을 하면 되는지 적는다.
UPLOAD_KEY_NEEDED = "업로드 키가 없거나 맞지 않아요. 회의록 사이트의 '아이폰 단축어' 화면에서 키를 받아 단축어에 넣어 주세요."

def security_headers(frame_ancestors=()):
    """frame_ancestors에 적은 사이트(예: 서비스를 iframe으로 띄우는 사내 포털)만 이 앱을 iframe으로 띄울 수 있다."""
    ancestors = " ".join(frame_ancestors) or "'none'"
    return {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self'; media-src 'self'; "
            "style-src 'self' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
            "font-src https://fonts.gstatic.com https://cdn.jsdelivr.net; "
            f"frame-ancestors {ancestors}; base-uri 'none'; form-action 'self'"
        ),
    }


def is_public(path):
    return path.startswith(PUBLIC_PREFIXES) or path == "/sw.js"


def key_user(request, keys):
    """아이폰 단축어는 로그인 대신 사람별 업로드 키를 보낸다(auth/upload_keys.py). 녹음 올리기에만 받는다."""
    if request.method != "POST" or request.url.path not in UPLOAD_PATHS:
        return None
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    return keys.user(key.strip()) if scheme.lower() == "bearer" else None


def shortcut_mistake(request):
    """단축어 설정이 조금 틀려 올리기 경로로 오지 않은 요청이면 무엇을 고칠지 알린다. 단축어가 아니면 None.

    웹 화면은 401의 본문을 쓰지 않고 로그인 화면으로 보내므로 이 글은 단축어의 '결과 보기'에만 보인다.
    """
    path = request.url.path
    typo = path not in UPLOAD_PATHS and path.strip().rstrip("/").lower() in UPLOAD_PATHS
    if not typo and not request.headers.get("authorization"):
        return None
    if path not in UPLOAD_PATHS:
        return (
            f"단축어의 URL이 올리기 주소와 달라요. 받은 주소는 '{path}'예요. "
            "회의록 사이트의 '아이폰 단축어' 화면에서 주소를 복사해, 끝에 빈칸이나 /가 붙지 않게 넣어 주세요."
        )
    return f"단축어의 방법을 POST로 바꿔 주세요. 지금은 {request.method}로 보냈어요."


def install(app, auth, allowed_hosts, keys, frame_ancestors=()):
    """허용한 Host만 받고, 다른 사이트의 쓰기 요청과 로그인하지 않은 요청을 막고, 보안 헤더를 붙인다."""
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    headers = security_headers(frame_ancestors)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # 다른 웹사이트가 브라우저를 통해 보내는 쓰기 요청을 본문을 읽기 전에 막는다.
        origin = request.headers.get("origin")
        if request.method not in READ_ONLY_METHODS and origin and urlsplit(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "다른 사이트에서 보낸 요청은 처리하지 않아요."}, status_code=403)
        path = request.url.path
        user = (auth.user(request.cookies.get(SESSION_COOKIE)) or key_user(request, keys)) if auth else None
        if auth and user is None and not is_public(path):
            if path in UPLOAD_PATHS and request.method == "POST":
                response = JSONResponse({"detail": UPLOAD_KEY_NEEDED}, status_code=401)
            elif path.startswith("/api/"):
                response = JSONResponse({"detail": shortcut_mistake(request) or "로그인이 필요해요."}, status_code=401)
            else:
                response = RedirectResponse(f"/auth/login?next={quote(path)}", status_code=303)
        else:
            request.state.user = user
            response = await call_next(request)
        response.headers.update(headers)
        if path.startswith("/api/") or path == "/":
            response.headers["Cache-Control"] = "no-store"
        elif path.startswith("/static/") or path == "/sw.js":
            # 홈 화면 앱이 서버를 고친 뒤에도 예전 화면을 쓰지 않도록 매번 바뀌었는지 확인하게 한다.
            response.headers["Cache-Control"] = "no-cache"
        return response
