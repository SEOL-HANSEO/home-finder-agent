import os
import secrets

from flask import Flask, redirect, render_template, request, url_for

from parking_demo import parking_demo
from server_session import SQLiteSessionInterface
from supabase_store import setting

app = Flask(__name__, static_folder=None)
app.secret_key = secrets.token_bytes(32)
app.session_interface = SQLiteSessionInterface()
on_render = os.getenv("RENDER", "").lower() == "true"
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=on_render or setting("SESSION_COOKIE_SECURE").lower() == "true",
                  MAX_CONTENT_LENGTH=16 * 1024)
app.register_blueprint(parking_demo)


ERROR_MESSAGES = {
    400: ("요청 내용을 확인해 주세요", "홈에서 입력 내용을 확인한 뒤 다시 시도해 주세요."),
    401: ("로그인 후 이용할 수 있어요", "계정에 로그인한 뒤 다시 열어 주세요."),
    403: ("이 요청을 처리할 수 없어요", "화면이 만료됐을 수 있어요. 홈을 새로 열어 다시 시도해 주세요."),
    404: ("페이지를 찾을 수 없어요", "주소를 확인하거나 홈으로 돌아가 주세요."),
    405: ("허용되지 않은 요청 방식이에요", "홈에서 버튼을 눌러 다시 이용해 주세요."),
    413: ("요청 내용이 너무 커요", "입력 길이나 선택 항목 수를 줄인 뒤 다시 시도해 주세요."),
    429: ("요청이 너무 많아요", "잠시 후 다시 시도해 주세요."),
    500: ("서비스에 문제가 생겼어요", "잠시 후 홈에서 다시 시도해 주세요."),
    503: ("지금은 서비스를 이용하기 어려워요", "잠시 후 홈에서 다시 시도해 주세요."),
}


def show_error(error):
    title, message = ERROR_MESSAGES[error.code]
    if error.code != 500 and error.description != type(error).description:
        message = error.description
    response = error.get_response()
    response.headers["Cache-Control"] = "no-store"
    response.vary.add("Accept")
    json_path = request.path in {"/favorites", "/assistant", "/admin/chat-confirm", "/admin/presentation", "/presentation/status"} or request.path.startswith("/favorites/")
    if json_path or request.accept_mimetypes.best_match(("text/html", "application/json")) == "application/json":
        response.set_data(app.json.dumps({"message": message}))
        response.mimetype = "application/json"
    else:
        response.set_data(render_template("error.html", status=error.code, title=title, message=message))
    return response


for error_status in ERROR_MESSAGES:
    app.register_error_handler(error_status, show_error)


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    if on_render:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


@app.get("/test/parking")
def old_parking_url():
    return redirect(url_for("parking_demo.parking"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
