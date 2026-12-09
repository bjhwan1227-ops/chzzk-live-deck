"""치지직 '화니0507' 방송 리모컨 — 백엔드.

- 방송 자동 감지(live-detail) -> OPEN이면 채팅 토큰 발급 -> 최근 채팅 WebSocket 수집
- 일반 채팅 + 후원(10)·구독(11)·시스템/팔로우 알림까지 파싱해 SQLite(DATA_DIR/chzzk.db)에 저장
- `!신청곡 가수 - 제목` 자동 파싱, TJ/금영 노래방 번호 조회(karaoke.py) 후 캐싱
- 거절 사유 저장
- 라우트: GET /api/load, GET /api/poll, GET /api/lyrics,
          POST /api/request/status, POST /api/request/cancel, POST /api/request/lookup,
          POST /api/request/lyrics, POST /api/request/demo, POST /api/request/demo_alert,
          POST /api/clear
"""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import Flask, jsonify, request

import chzzk
import karaoke
import lyrics

CHANNEL_ID = "bede295381b98cd38a8397ca9d504d2c"
CHANNEL_NAME = "화니0507"

DATA_DIR = os.environ.get("DATA_DIR") or "."
DB_PATH = os.path.join(DATA_DIR, "chzzk.db")

STATUSES = ("pending", "accepted", "rejected", "played", "cancelled")
REJECT_REASONS = ("이건 못불러요", "이 노래 몰라요", "이 노래 불렀어요", "기타")

MAX_CHATS = 300          # DB에 남기는 채팅 수
CHAT_RETURN = 120        # /api/poll이 돌려주는 채팅 수
CHAT_WINDOW_SEC = 180    # 화면에 보이는 채팅 유지 시간 (3분)
LIVE_TTL = 2.0           # 초 — 여러 기기가 동시에 폴링할 때 중복 조회 방지
CHAT_TTL = 2.0           # 초 — 1초 폴링에서도 치지직 쪽 요청은 2초에 1번까지
DELAY_TTL = 1.0          # 초 — 방송 지연 측정 주기 (백그라운드 1초 갱신)
SONG_TTL = 60 * 60 * 24 * 30   # 노래방 번호 캐시 30일
LYRICS_TTL = 60 * 60 * 24 * 30      # 가사 캐시 30일
LYRICS_FAIL_TTL = 60 * 30           # 못 찾은 곡은 30분만 기억

KST = timezone(timedelta(hours=9))
PAUSE_KEY = "link:paused"

app = Flask(__name__)

SONGS = [
    ("방송초보", "아이유", "좋은 날"),
    ("화니팬1호", "NewJeans", "Ditto"),
    ("노래하는감자", "윤하", "사건의 지평선"),
    ("새벽감성", "잔나비", "주저하는 연인들을 위해"),
    ("치즈한조각", "이무진", "신호등"),
    ("퇴근길라디오", "김광석", "서른 즈음에"),
]

DEMO_ALERTS = {
    "donation": {
        "nickname": "치즈한조각",
        "message": "오늘 방송도 잘 보고 있어요! 좋은 곡 부탁해요 :)",
        "amount": 10000,
        "anonymous": False,
    },
    "subscription": {
        "nickname": "새벽감성",
        "message": "구독 6개월 갑니다!",
        "month": 6,
        "tier": "화니베스트",
    },
    "follow": {
        "nickname": "노래하는감자",
        "message": "님이 팔로우했습니다.",
    },
}

# 이모티콘 렌더링 확인용 일반 채팅 (치지직 기본 이모티콘 실제 주소)
DEMO_EMOJI = {
    "nickname": "앵무새팬",
    "message": "{:d_91:} 오늘도 화이팅 {:d_66:} {:d_19:}",
    "emojis": {
        "d_91": "https://ssl.pstatic.net/static/nng/glive/icon/c_19.png",
        "d_66": "https://ssl.pstatic.net/static/nng/glive/icon/b_26.gif",
        "d_19": "https://ssl.pstatic.net/static/nng/glive/icon/txt09.png",
    },
}


# ------------------------------------------------------------------ SQLite

def db():
    conn = sqlite3.connect(DB_PATH, timeout=8)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")
    return conn


def _add_columns(conn, table, columns):
    """기존 DB에 새 컬럼을 안전하게 덧붙인다 (마이그레이션)."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    for name, ddl in columns.items():
        if name not in have:
            try:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, ddl))
            except sqlite3.OperationalError:
                pass


def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS chats (
            uid TEXT PRIMARY KEY,
            nickname TEXT NOT NULL,
            message TEXT NOT NULL,
            ts INTEGER NOT NULL,
            is_request INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS chats_ts ON chats(ts);

        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT UNIQUE,
            nickname TEXT NOT NULL,
            artist TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            raw TEXT NOT NULL DEFAULT '',
            ts INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            updated_ts INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS requests_status ON requests(status, id);

        CREATE TABLE IF NOT EXISTS cache (
            key TEXT PRIMARY KEY,
            ts REAL NOT NULL,
            val TEXT NOT NULL
        );
        """
    )
    _add_columns(conn, "chats", {
        "kind": "TEXT NOT NULL DEFAULT 'chat'",
        "meta": "TEXT NOT NULL DEFAULT '{}'",
        "emojis": "TEXT NOT NULL DEFAULT '{}'",
    })
    _add_columns(conn, "requests", {
        "reject_reason": "TEXT NOT NULL DEFAULT ''",
        "tj_no": "TEXT NOT NULL DEFAULT ''",
        "ky_no": "TEXT NOT NULL DEFAULT ''",
        "tj_note": "TEXT NOT NULL DEFAULT ''",
        "ky_note": "TEXT NOT NULL DEFAULT ''",
        "karaoke_state": "TEXT NOT NULL DEFAULT 'new'",
        "karaoke_ts": "INTEGER NOT NULL DEFAULT 0",
        "canon_artist": "TEXT NOT NULL DEFAULT ''",
        "canon_title": "TEXT NOT NULL DEFAULT ''",
        "canon_note": "TEXT NOT NULL DEFAULT ''",
    })
    conn.commit()


def cache_get(conn, key, ttl):
    row = conn.execute("SELECT ts, val FROM cache WHERE key = ?", (key,)).fetchone()
    if not row:
        return None
    if time.time() - row["ts"] > ttl:
        return None
    try:
        return json.loads(row["val"])
    except Exception:
        return None


def cache_set(conn, key, value):
    conn.execute(
        "INSERT INTO cache(key, ts, val) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET ts = excluded.ts, val = excluded.val",
        (key, time.time(), json.dumps(value, ensure_ascii=False)),
    )
    conn.commit()


# ------------------------------------------------------------------ 파싱

REQUEST_PREFIX = "!신청곡"


def parse_request(message):
    """'!신청곡 가수 - 제목' -> (artist, title). 명령이 아니면 None."""
    text = (message or "").strip()
    if not text.startswith(REQUEST_PREFIX):
        return None
    body = text[len(REQUEST_PREFIX):].strip()
    body = body.lstrip("-–—:：·|").strip()
    if not body:
        return None
    parts = re.split(r"\s*[-–—]\s*", body, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        artist, title = parts[0].strip(), parts[1].strip()
    else:
        artist, title = "", body
    return artist[:80], title[:120]


def msg_uid(chat_id, user_hash, ts, message):
    seed = "%s|%s|%s|%s" % (chat_id, user_hash, ts, message)
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:20]


def store_messages(conn, chat_id, messages):
    """수집한 채팅·알림을 저장하고 새 신청곡을 큐에 넣는다. 새로 저장된 수 반환."""
    added = 0
    new_requests = []
    for m in messages:
        text = (m.get("message") or "").strip()
        kind = m.get("kind") or "chat"
        meta = m.get("meta") or {}
        emojis = m.get("emojis") or {}
        if kind == "chat" and not text:
            continue
        if kind != "chat" and not text and not meta:
            continue
        status = m.get("status")
        if status not in (None, "NORMAL"):
            continue
        ts = int(m.get("time") or 0) or int(time.time() * 1000)
        uid = msg_uid(chat_id, m.get("userIdHash") or "", ts, "%s|%s" % (kind, text))
        nickname = (m.get("nickname") or "익명")[:24]
        # 후원 메시지에 실린 신청곡도 받는다
        parsed = parse_request(text) if kind in ("chat", "donation") else None
        cur = conn.execute(
            "INSERT OR IGNORE INTO chats(uid, nickname, message, ts, is_request, kind, meta, emojis) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (uid, nickname, text[:200], ts, 1 if parsed else 0, kind,
             json.dumps(meta, ensure_ascii=False),
             json.dumps(emojis, ensure_ascii=False)),
        )
        if cur.rowcount:
            added += 1
            if parsed:
                artist, title = parsed
                rc = conn.execute(
                    "INSERT OR IGNORE INTO requests(uid, nickname, artist, title, raw, ts, "
                    "status, updated_ts) VALUES(?,?,?,?,?,?, 'pending', ?)",
                    (uid, nickname, artist, title, text[:200], ts, int(time.time() * 1000)),
                )
                if rc.rowcount:
                    new_requests.append(rc.lastrowid)
    if added:
        conn.execute(
            "DELETE FROM chats WHERE uid NOT IN "
            "(SELECT uid FROM chats ORDER BY ts DESC LIMIT ?)",
            (MAX_CHATS,),
        )
    conn.commit()
    return added, new_requests


def chat_json(row):
    try:
        meta = json.loads(row["meta"] or "{}")
    except Exception:
        meta = {}
    try:
        emojis = json.loads(row["emojis"] or "{}") if "emojis" in row.keys() else {}
    except Exception:
        emojis = {}
    return {
        "id": row["uid"],
        "nickname": row["nickname"],
        "message": row["message"],
        "ts": row["ts"],
        "is_request": bool(row["is_request"]),
        "kind": row["kind"] if "kind" in row.keys() else "chat",
        "meta": meta,
        "emojis": emojis if isinstance(emojis, dict) else {},
    }


def request_json(row):
    keys = row.keys()
    return {
        "id": row["id"],
        "nickname": row["nickname"],
        "artist": row["artist"],
        "title": row["title"],
        "raw": row["raw"],
        "ts": row["ts"],
        "status": row["status"],
        "reject_reason": row["reject_reason"] if "reject_reason" in keys else "",
        "tj_no": row["tj_no"] if "tj_no" in keys else "",
        "ky_no": row["ky_no"] if "ky_no" in keys else "",
        "tj_note": row["tj_note"] if "tj_note" in keys else "",
        "ky_note": row["ky_note"] if "ky_note" in keys else "",
        "karaoke_state": row["karaoke_state"] if "karaoke_state" in keys else "new",
        "karaoke_ts": row["karaoke_ts"] if "karaoke_ts" in keys else 0,
        "canon_artist": row["canon_artist"] if "canon_artist" in keys else "",
        "canon_title": row["canon_title"] if "canon_title" in keys else "",
        "canon_note": row["canon_note"] if "canon_note" in keys else "",
    }


def read_requests(conn):
    """대기·수락 전체 + 최근 완료/거절 20건."""
    rows = conn.execute(
        "SELECT * FROM requests WHERE status IN ('pending','accepted') "
        "ORDER BY (status = 'accepted'), "
        "CASE WHEN status = 'accepted' THEN updated_ts ELSE ts END ASC, id ASC"
    ).fetchall()
    done = conn.execute(
        "SELECT * FROM requests WHERE status IN ('played','rejected','cancelled') "
        "ORDER BY updated_ts DESC, id DESC LIMIT 20"
    ).fetchall()
    return [request_json(r) for r in rows], [request_json(r) for r in done]


def read_chats(conn, limit=CHAT_RETURN, window_sec=CHAT_WINDOW_SEC):
    """최근 window_sec(기본 3분) 안의 채팅만 오래된 순으로 돌려준다.

    화면에서도 3분이 지나면 사라지고, 서버 응답에서도 같은 기준으로 걸러 준다.
    """
    cutoff = int(time.time() * 1000) - window_sec * 1000
    rows = conn.execute(
        "SELECT * FROM chats WHERE ts >= ? ORDER BY ts DESC LIMIT ?", (cutoff, limit)
    ).fetchall()
    return [chat_json(r) for r in reversed(rows)]


def counts(pending):
    return (
        sum(1 for r in pending if r["status"] == "pending"),
        sum(1 for r in pending if r["status"] == "accepted"),
    )


# ------------------------------------------------------------------ 노래방 번호

def enrich_request(conn, rid):
    """신청곡 1건의 TJ/금영 번호를 조회해 저장한다 (캐시 우선)."""
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
    if row is None:
        return None
    key = "song:" + karaoke.lookup_cache_key(row["artist"], row["title"])
    data = cache_get(conn, key, SONG_TTL)
    if data is None:
        data = karaoke.lookup(row["artist"], row["title"])
        # 한쪽이라도 번호를 찾았을 때만 캐시한다 (전부 실패면 다음에 다시 시도)
        if data.get("tj") or data.get("ky"):
            cache_set(conn, key, data)

    tj = data.get("tj") or {}
    ky = data.get("ky") or {}

    def note(hit, error):
        if hit:
            return "동명곡 있음" if hit.get("doubt") else ""
        return "미확인" if error == "not_found" else "조회 실패"

    def hard_fail(hit, error):
        return (not hit) and error not in (None, "not_found")

    # 네트워크 오류면 'new'로 남겨 다음 폴링에서 다시 시도한다
    state = "new" if (hard_fail(tj, data.get("tj_error")) or
                      hard_fail(ky, data.get("ky_error"))) and not (tj or ky) else "done"

    canon = data.get("canon") or {}
    canon_title = (canon.get("title") or "")[:120]
    canon_artist = (canon.get("artist") or "")[:80]
    canon_note = ""
    if canon and not canon.get("same"):
        canon_note = {
            "abbrev": "줄임말",
            "swap": "가수/제목 반전",
            "split_last": "가수/제목 보정",
            "split_first": "가수/제목 보정",
            "split_last2": "가수/제목 보정",
            "canon": "곡명 보정",
            "cross": "표기 보정",
            "web": "곡명만 확인",
        }.get(canon.get("via") or "", "보정")

    conn.execute(
        "UPDATE requests SET tj_no = ?, ky_no = ?, tj_note = ?, ky_note = ?, "
        "karaoke_state = ?, karaoke_ts = ?, canon_artist = ?, canon_title = ?, "
        "canon_note = ? WHERE id = ?",
        (
            tj.get("no") or "",
            ky.get("no") or "",
            note(tj, data.get("tj_error")),
            note(ky, data.get("ky_error")),
            state,
            int(time.time() * 1000),
            canon_artist,
            canon_title,
            canon_note,
            rid,
        ),
    )
    conn.commit()
    return conn.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()


# ------------------------------------------------------------------ 치지직

def _parse_open_date(value):
    """'2026-12-07 18:04:12' (KST) -> epoch ms."""
    if not value:
        return None
    try:
        dt = datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def fetch_live_state(conn):
    """라이브 상태 + (방송 중이면) 최근 채팅·알림. 10초 제한 안에서 끝나도록 시간 배분."""
    started = time.time()

    if cache_get(conn, PAUSE_KEY, 10 ** 9) is not None:
        return {
            "is_live": False,
            "live_title": None,
            "viewers": 0,
            "category": None,
            "started_at": None,
            "chat_status": "paused",
            "chat_error": None,
            "new_chats": 0,
            "new_alerts": 0,
            "paused": True,
        }

    detail = cache_get(conn, "live:" + CHANNEL_ID, LIVE_TTL)
    if detail is None:
        detail = chzzk.live_detail(CHANNEL_ID, timeout=2.5)
        if detail is not None:
            cache_set(
                conn,
                "live:" + CHANNEL_ID,
                {
                    "status": detail.get("status"),
                    "liveTitle": detail.get("liveTitle"),
                    "concurrentUserCount": detail.get("concurrentUserCount"),
                    "chatChannelId": detail.get("chatChannelId"),
                    "liveCategoryValue": detail.get("liveCategoryValue"),
                    "chatActive": detail.get("chatActive"),
                    "openDate": detail.get("openDate"),
                    "hls": chzzk.hls_playback_path(detail),
                },
            )
        else:
            return {
                "is_live": False,
                "live_title": None,
                "viewers": 0,
                "category": None,
                "started_at": None,
                "chat_status": "unknown",
                "chat_error": "치지직 상태를 확인하지 못했어요",
                "new_chats": 0,
                "new_alerts": 0,
            }

    is_live = detail.get("status") == "OPEN"
    # 캐시본에는 'hls'가 들어 있고, 방금 받은 원본에는 livePlaybackJson이 들어 있다
    hls_path = detail.get("hls") or chzzk.hls_playback_path(detail)
    state = {
        "is_live": is_live,
        "live_title": detail.get("liveTitle") if is_live else None,
        "viewers": int(detail.get("concurrentUserCount") or 0) if is_live else 0,
        "category": detail.get("liveCategoryValue") if is_live else None,
        "started_at": _parse_open_date(detail.get("openDate")) if is_live else None,
        "hls": hls_path,
        "chat_status": "offline",
        "chat_error": None,
        "new_chats": 0,
        "new_alerts": 0,
    }
    if not is_live:
        return state

    chat_id = detail.get("chatChannelId")
    if not chat_id:
        state["chat_status"] = "unavailable"
        state["chat_error"] = "채팅 채널 정보가 없어요"
        return state
    if detail.get("chatActive") is False:
        state["chat_status"] = "unavailable"
        state["chat_error"] = "이 방송은 채팅이 꺼져 있어요"
        return state

    cached = cache_get(conn, "chat:" + chat_id, CHAT_TTL)
    if cached is not None:
        state["chat_status"] = "ok"
        return state

    if time.time() - started > 3.0:
        state["chat_status"] = "slow"
        state["chat_error"] = "응답이 늦어 채팅은 다음 갱신에 가져올게요"
        return state

    token = chzzk.access_token(chat_id, timeout=2.0)
    if not token:
        state["chat_status"] = "error"
        state["chat_error"] = "채팅 토큰을 받지 못했어요"
        return state

    messages, err = chzzk.recent_chat(chat_id, token, want=50, budget=4.0)
    if err:
        state["chat_status"] = "error"
        state["chat_error"] = "채팅 수집 실패 (%s)" % err
        return state

    added, new_requests = store_messages(conn, chat_id, messages)
    state["new_chats"] = added
    state["new_alerts"] = sum(1 for m in messages if (m.get("kind") or "chat") != "chat")
    # 새 신청곡은 다음 poll 때 조회하도록 그대로 둔다 (poll 응답 시간 보호)
    state["new_requests"] = len(new_requests)
    state["chat_status"] = "ok"
    cache_set(conn, "chat:" + chat_id, {"at": int(time.time())})
    return state


# ------------------------------------------------------------------ 라우트

DELAY_FRESH_MS = 5000        # 이보다 오래된 측정값은 화면에 쓰지 않는다

_delay_lock = threading.Lock()
_delay = {"path": None, "ok": False, "delay_ms": None, "edge_ms": None,
          "hold_ms": None, "at": 0}
_delay_thread = None


def _delay_worker():
    """방송 지연을 1초마다 재서 기억해 둔다 (폴링 응답을 기다리게 하지 않는다)."""
    while True:
        time.sleep(DELAY_TTL)
        with _delay_lock:
            path = _delay["path"]
        if not path:
            continue
        data = chzzk.stream_delay(path, timeout=1.4)
        if not data:
            continue          # 실패하면 마지막 값을 두고, 오래되면 화면에서 빠진다
        with _delay_lock:
            if _delay["path"] == path:
                _delay.update(ok=True, delay_ms=data["delay_ms"],
                              edge_ms=data["edge_lag_ms"], hold_ms=data["hold_ms"],
                              at=data["at"])


def set_delay_path(path):
    """방송이 켜져 있으면 플레이리스트 주소를 워커에 넘기고, 꺼지면 멈춘다."""
    global _delay_thread
    with _delay_lock:
        if _delay["path"] != path:
            _delay["path"] = path
        if not path:
            _delay.update(ok=False, delay_ms=None, edge_ms=None, hold_ms=None, at=0)
        need_worker = bool(path) and _delay_thread is None
    if need_worker:
        _delay_thread = threading.Thread(target=_delay_worker, name="delay-probe", daemon=True)
        _delay_thread.start()


def delay_snapshot():
    with _delay_lock:
        snap = dict(_delay)
    if not snap.get("ok"):
        return {"ok": False}
    if int(time.time() * 1000) - int(snap.get("at") or 0) > DELAY_FRESH_MS:
        return {"ok": False, "stale": True}
    return snap


@app.get("/api/load")
def load():
    """결정적 초기 데이터. 매번 달라지는 값(시각·시청자 수·업타임)은 넣지 않는다."""
    conn = db()
    try:
        init_db(conn)
        pending, done = read_requests(conn)
    finally:
        conn.close()
    return jsonify(
        channel_name=CHANNEL_NAME,
        channel_id=CHANNEL_ID,
        channel_url="https://chzzk.naver.com/%s" % CHANNEL_ID,
        command_prefix=REQUEST_PREFIX,
        reject_reasons=list(REJECT_REASONS),
        requests=pending,
        finished=done,
    )


@app.get("/api/poll")
def poll():
    conn = db()
    try:
        init_db(conn)
        state = fetch_live_state(conn)
        pending, done = read_requests(conn)
        chats = read_chats(conn)
        pending_count, accepted_count = counts(pending)
        need_lookup = sum(
            1 for r in pending if r["karaoke_state"] == "new"
        )
        delay = {"ok": False}
        if state["is_live"] and not state.get("paused"):
            set_delay_path(state.get("hls"))
            delay = delay_snapshot()
        else:
            set_delay_path(None)
    finally:
        conn.close()

    now_ms = int(time.time() * 1000)
    uptime = None
    if state["is_live"] and state.get("started_at"):
        uptime = max(0, int((now_ms - state["started_at"]) / 1000))

    return jsonify(
        is_live=state["is_live"],
        live_title=state["live_title"],
        viewers=state["viewers"],
        category=state["category"],
        started_at=state.get("started_at"),
        uptime_sec=uptime,
        link_paused=bool(state.get("paused")),
        chat_status=state["chat_status"],
        chat_error=state["chat_error"],
        new_chats=state["new_chats"],
        new_alerts=state.get("new_alerts", 0),
        requests=pending,
        finished=done,
        chats=chats,
        pending_count=pending_count,
        accepted_count=accepted_count,
        lookup_pending=need_lookup,
        server_ts=now_ms,
        # 1초 폴링 + 방송 지연(치지직 LL-HLS) — 화면이 지금 몇 초 뒤처져 있는지
        poll_ms=1000,
        stream_delay_ms=delay.get("delay_ms") if delay.get("ok") else None,
        stream_edge_ms=delay.get("edge_ms") if delay.get("ok") else None,
        stream_hold_ms=delay.get("hold_ms") if delay.get("ok") else None,
        stream_delay_at=delay.get("at") if delay.get("ok") else None,
    )


@app.post("/api/request/status")
def request_status():
    body = request.get_json(silent=True) or {}
    try:
        rid = int(body.get("id"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="id가 필요해요"), 400
    status = str(body.get("status") or "")
    if status not in STATUSES:
        return jsonify(ok=False, error="status는 %s 중 하나여야 해요" % ", ".join(STATUSES)), 400

    reason = str(body.get("reason") or "").strip()[:40]
    if status == "rejected":
        if not reason:
            return jsonify(ok=False, error="거절 사유를 골라 주세요",
                           reasons=list(REJECT_REASONS)), 400
        if reason not in REJECT_REASONS:
            return jsonify(ok=False, error="알 수 없는 거절 사유예요",
                           reasons=list(REJECT_REASONS)), 400
    else:
        reason = ""

    conn = db()
    try:
        init_db(conn)
        conn.execute(
            "UPDATE requests SET status = ?, reject_reason = ?, updated_ts = ? WHERE id = ?",
            (status, reason, int(time.time() * 1000), rid),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="그 신청곡을 찾지 못했어요"), 404
        pending, done = read_requests(conn)
        pending_count, accepted_count = counts(pending)
    finally:
        conn.close()
    return jsonify(
        ok=True,
        item=request_json(row),
        requests=pending,
        finished=done,
        pending_count=pending_count,
        accepted_count=accepted_count,
    )


@app.post("/api/request/cancel")
def request_cancel():
    """예약 대기열에서 곡 1건을 뺀다 (수락한 곡만).

    상태를 'cancelled'로 바꿔 대기열에서 빠지고 최근 기록에 '취소'로 남는다.
    무대는 수락한 곡의 순서로 정해지므로 곡이 빠지면 다음 곡이 바로 무대/NEXT가 된다.
    """
    body = request.get_json(silent=True) or {}
    try:
        rid = int(body.get("id"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="id가 필요해요"), 400

    conn = db()
    try:
        init_db(conn)
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="그 신청곡을 찾지 못했어요"), 404
        if row["status"] != "accepted":
            return jsonify(ok=False, error="이미 예약 대기열에 없는 곡이에요"), 400
        conn.execute(
            "UPDATE requests SET status = 'cancelled', reject_reason = '', updated_ts = ? WHERE id = ?",
            (int(time.time() * 1000), rid),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
        pending, done = read_requests(conn)
        pending_count, accepted_count = counts(pending)
    finally:
        conn.close()
    return jsonify(
        ok=True,
        item=request_json(row),
        requests=pending,
        finished=done,
        pending_count=pending_count,
        accepted_count=accepted_count,
    )


@app.post("/api/request/lookup")
def request_lookup():
    """신청곡 1건의 TJ/금영 번호를 지금 조회한다 (페이지가 곡별로 한 번씩 호출)."""
    body = request.get_json(silent=True) or {}
    try:
        rid = int(body.get("id"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="id가 필요해요"), 400

    conn = db()
    try:
        init_db(conn)
        row = enrich_request(conn, rid)
        if row is None:
            return jsonify(ok=False, error="그 신청곡을 찾지 못했어요"), 404
        pending, done = read_requests(conn)
        pending_count, accepted_count = counts(pending)
        need_lookup = sum(1 for r in pending if r["karaoke_state"] == "new")
    finally:
        conn.close()
    return jsonify(
        ok=True,
        item=request_json(row),
        requests=pending,
        finished=done,
        pending_count=pending_count,
        accepted_count=accepted_count,
        lookup_pending=need_lookup,
    )


# ------------------------------------------------------------------ 가사

def _lyrics_for(conn, artist, title, canon_artist="", canon_title=""):
    """가사 조회(캐시 우선). lrclib.net·멜론 실호출은 lyrics.lookup이 담당한다."""
    key = "lyrics2:" + lyrics.cache_key(canon_artist or artist,
                                       canon_title or title)
    hit = cache_get(conn, key, LYRICS_TTL)
    if hit is not None:
        return hit
    fail = cache_get(conn, key + ":fail", LYRICS_FAIL_TTL)
    if fail is not None:
        return fail
    data = lyrics.lookup(artist, title, canon_artist, canon_title)
    cache_set(conn, key if data.get("ok") else key + ":fail", data)
    return data


@app.post("/api/request/lyrics")
def request_lyrics():
    """신청곡 1건의 가사(싱크 가사 우선)를 돌려준다. 곡을 수락하면 페이지가 곧바로 부른다."""
    body = request.get_json(silent=True) or {}
    try:
        rid = int(body.get("id"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="id가 필요해요"), 400

    conn = db()
    try:
        init_db(conn)
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="그 신청곡을 찾지 못했어요"), 404
        data = _lyrics_for(conn, row["artist"], row["title"],
                           row["canon_artist"] if "canon_artist" in row.keys() else "",
                           row["canon_title"] if "canon_title" in row.keys() else "")
    finally:
        conn.close()

    out = dict(data)
    out.update({
        "id": rid,
        "request_artist": row["artist"],
        "request_title": row["title"],
    })
    return jsonify(**out)


@app.get("/api/lyrics")
def lyrics_lookup():
    """곡명(+가수)으로 바로 가사를 조회한다."""
    artist = (request.args.get("artist") or "").strip()
    title = (request.args.get("title") or request.args.get("q") or "").strip()
    canon_artist = (request.args.get("canon_artist") or "").strip()
    canon_title = (request.args.get("canon_title") or "").strip()
    if not title:
        return jsonify(ok=False, error="title이 필요해요"), 400
    conn = db()
    try:
        init_db(conn)
        data = _lyrics_for(conn, artist, title, canon_artist, canon_title)
    finally:
        conn.close()
    out = dict(data)
    out.update({"request_artist": artist, "request_title": title})
    return jsonify(**out)


@app.post("/api/request/demo")
def request_demo():
    """방송이 꺼져 있어도 번호 조회·수락·거절 흐름을 바로 써 볼 수 있게 샘플 1건 추가."""
    body = request.get_json(silent=True) or {}
    conn = db()
    try:
        init_db(conn)
        count = conn.execute("SELECT COUNT(*) AS c FROM requests").fetchone()["c"]
        if str(body.get("title") or "").strip():
            artist = str(body.get("artist") or "")[:80]
            title = str(body["title"])[:120]
            nickname = str(body.get("nickname") or "테스트 시청자")[:24]
        else:
            nickname, artist, title = SONGS[count % len(SONGS)]
        now = int(time.time() * 1000)
        raw = "%s %s - %s" % (REQUEST_PREFIX, artist, title) if artist else "%s %s" % (REQUEST_PREFIX, title)
        uid = "demo-%d-%d" % (now, count)
        conn.execute(
            "INSERT OR IGNORE INTO chats(uid, nickname, message, ts, is_request, kind, meta) "
            "VALUES(?,?,?,?,1,'chat','{}')",
            (uid, nickname, raw, now),
        )
        cur = conn.execute(
            "INSERT OR IGNORE INTO requests(uid, nickname, artist, title, raw, ts, status, "
            "updated_ts) VALUES(?,?,?,?,?,?, 'pending', ?)",
            (uid, nickname, artist, title, raw, now, now),
        )
        conn.commit()
        new_id = cur.lastrowid
        if new_id:
            enrich_request(conn, new_id)     # 데모는 그 자리에서 번호까지 조회
        pending, done = read_requests(conn)
        chats = read_chats(conn)
        pending_count, accepted_count = counts(pending)
    finally:
        conn.close()
    return jsonify(
        ok=True,
        id=new_id,
        item={"nickname": nickname, "artist": artist, "title": title},
        requests=pending,
        finished=done,
        chats=chats,
        pending_count=pending_count,
        accepted_count=accepted_count,
        lookup_pending=sum(1 for r in pending if r["karaoke_state"] == "new"),
    )


@app.post("/api/request/demo_alert")
def demo_alert():
    """3초 감사 이펙트를 지금 확인할 수 있게 후원/구독/팔로우 알림 1건을 넣는다.

    kind='emoji'면 이모티콘 토큰({:id:})이 든 일반 채팅 1건을 넣어 화면 표시를 확인한다.
    """
    body = request.get_json(silent=True) or {}
    kind = str(body.get("kind") or "donation")
    if kind == "emoji":
        return _demo_emoji()
    if kind not in DEMO_ALERTS:
        return jsonify(ok=False, error="kind는 donation/subscription/follow/emoji 중 하나"), 400
    sample = DEMO_ALERTS[kind]
    now = int(time.time() * 1000)
    meta = {}
    if kind == "donation":
        meta = {"amount": sample["amount"], "anonymous": sample["anonymous"],
                "donation_type": "CHAT", "demo": True}
    elif kind == "subscription":
        meta = {"month": sample["month"], "tier": sample["tier"], "demo": True}
    else:
        meta = {"demo": True}

    conn = db()
    try:
        init_db(conn)
        uid = "demo-alert-%s-%d" % (kind, now)
        conn.execute(
            "INSERT OR IGNORE INTO chats(uid, nickname, message, ts, is_request, kind, meta) "
            "VALUES(?,?,?,?,0,?,?)",
            (uid, sample["nickname"], sample["message"], now, kind,
             json.dumps(meta, ensure_ascii=False)),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM chats WHERE uid = ?", (uid,)).fetchone()
        chats = read_chats(conn)
    finally:
        conn.close()
    return jsonify(ok=True, alert=chat_json(row) if row else None, chats=chats)


def _demo_emoji():
    """이모티콘 토큰이 든 채팅 1건 — 화면 치환(/XSS 검증)을 바로 확인한다."""
    now = int(time.time() * 1000)
    conn = db()
    try:
        init_db(conn)
        uid = "demo-emoji-%d" % now
        conn.execute(
            "INSERT OR IGNORE INTO chats(uid, nickname, message, ts, is_request, kind, meta, emojis) "
            "VALUES(?,?,?,?,0,'chat','{}',?)",
            (uid, DEMO_EMOJI["nickname"], DEMO_EMOJI["message"], now,
             json.dumps(DEMO_EMOJI["emojis"], ensure_ascii=False)),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM chats WHERE uid = ?", (uid,)).fetchone()
        chats = read_chats(conn)
    finally:
        conn.close()
    return jsonify(ok=True, chat=chat_json(row) if row else None, chats=chats)


@app.post("/api/chat/send")
def chat_send():
    """채팅 전송 — 치지직 인증 연동 전까지는 전송하지 않는다.

    라우트 티만 마련해 둔다. 인증이 연결되면 이 안에서 실제 전송을 붙인다.
    지금은 받은 내용을 그대로 돌려주어 화면에 로컬 표시할 수 있게 한다.
    """
    body = request.get_json(silent=True) or {}
    message = str(body.get("message") or "").strip()
    if not message:
        return jsonify(ok=False, sent=False, error="보낼 내용을 입력해 주세요"), 400
    if len(message) > 200:
        return jsonify(ok=False, sent=False, error="채팅은 200자까지 보낼 수 있어요"), 400
    return jsonify(
        ok=False,
        sent=False,
        connected=False,
        reason="not_connected",
        message="치지직 인증 연동 전이라 실제 채팅은 전송되지 않아요. 이 화면에만 표시됩니다.",
        echo={
            "nickname": "나",
            "message": message[:200],
            "ts": int(time.time() * 1000),
        },
    )


@app.post("/api/session/end")
def session_end():
    """세션 마무리.

    mode='unlink': 방송 감지를 멈춘다(앱은 방송을 끄지 못한다). 캐시를 비우고 플래그를 세운다.
    mode='cleanup': 완료·거절 목록과 채팅 기록을 비운다 (미처리 신청곡은 남긴다).
    """
    body = request.get_json(silent=True) or {}
    mode = str(body.get("mode") or "unlink")
    if mode not in ("unlink", "cleanup", "resume"):
        return jsonify(ok=False, error="mode는 unlink/cleanup/resume 중 하나"), 400

    conn = db()
    try:
        init_db(conn)
        if mode == "unlink":
            cache_set(conn, PAUSE_KEY, {"at": int(time.time() * 1000)})
            conn.execute("DELETE FROM cache WHERE key LIKE 'live:%' OR key LIKE 'chat:%'")
        elif mode == "resume":
            conn.execute("DELETE FROM cache WHERE key = ?", (PAUSE_KEY,))
        else:
            conn.execute("DELETE FROM requests WHERE status IN ('played','rejected','cancelled')")
            conn.execute("DELETE FROM chats")
        conn.commit()
        pending, done = read_requests(conn)
        chats = read_chats(conn)
        paused = cache_get(conn, PAUSE_KEY, 10 ** 9) is not None
    finally:
        conn.close()
    pending_count, accepted_count = counts(pending)
    return jsonify(
        ok=True,
        mode=mode,
        link_paused=paused,
        requests=pending,
        finished=done,
        chats=chats,
        pending_count=pending_count,
        accepted_count=accepted_count,
    )


@app.post("/api/clear")
def clear():
    """scope: done(완료·거절 정리) | chats(채팅 비우기) | all(둘 다)."""
    body = request.get_json(silent=True) or {}
    scope = str(body.get("scope") or "done")
    conn = db()
    try:
        init_db(conn)
        if scope in ("done", "all"):
            conn.execute("DELETE FROM requests WHERE status IN ('played','rejected','cancelled')")
        if scope in ("chats", "all"):
            conn.execute("DELETE FROM chats")
        conn.commit()
        pending, done = read_requests(conn)
        chats = read_chats(conn)
        pending_count, accepted_count = counts(pending)
    finally:
        conn.close()
    return jsonify(
        ok=True,
        scope=scope,
        requests=pending,
        finished=done,
        chats=chats,
        pending_count=pending_count,
        accepted_count=accepted_count,
    )
