"""치지직 '화니0507' 방송 리모컨 — 독립 웹 서버 진입점.

피클 미니앱 런타임 없이 단독으로 돌아가게 해 주는 얇은 껍데기다.
`app.py`의 Flask 앱(라우트 `/api/...`)을 그대로 쓰고, 화면(index.html)을
`/`에서 서빙하는 라우트만 덧붙인다. `app.py`는 손대지 않는다.

실행:
    python server.py                       # 개발용 (PORT 기본 8000)
    gunicorn server:app -w 1 --threads 8    # 운영용

환경변수:
    PORT      수신 포트 (기본 8000)
    DATA_DIR  SQLite(chzzk.db) 저장 위치 (기본 ./data)
"""

import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# app.py는 import 시점에 DATA_DIR를 읽는다. 단독 실행에서는 ./data를 기본으로 준다.
os.environ.setdefault("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(os.environ["DATA_DIR"], exist_ok=True)

from flask import jsonify, send_from_directory  # noqa: E402

import app as deck  # noqa: E402  (app.py — /api/... 라우트가 정의된 모듈)

app = deck.app


@app.get("/")
def index():
    """리모컨 화면. index.html은 'api/poll' 같은 상대 경로로 API를 부른다."""
    resp = send_from_directory(BASE_DIR, "index.html")
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.get("/healthz")
def healthz():
    """호스팅 서비스의 상태 확인용."""
    return jsonify(ok=True, service="chzzk-live-deck")


@app.get("/favicon.ico")
def favicon():
    return ("", 204)


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        debug=False,
        threaded=True,
    )
