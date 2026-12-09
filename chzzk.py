"""치지직(Chzzk) 공개 API + 가벼운 WebSocket 최근 채팅 수집기.

표준 라이브러리만 사용한다 (backend.md: pip 불가).
- 라이브 상태: api.chzzk.naver.com/service/v3/channels/{id}/live-detail
- 채팅 접속 토큰: comm-api.game.naver.com/nng_main/v1/chats/access-token
- 최근 채팅: wss://kr-ss{N}.chat.naver.com/chat  (cmd 100 CONNECT -> 10100, cmd 5101 -> 15101)

15101 messageList의 messageTypeCode (2026-12-08 라이브 채널 실측):
- 1   : 일반 채팅
- 10  : 후원(도네이션) — extras.donationType, payAmount, isAnonymous, payType, donationId
- 11  : 구독 — extras.month, tierName, tierNo, nickname
- 121 : 시스템 (예: 채팅방이 생성되었습니다)
그 밖의 코드는 시스템 알림으로 다룬다. extras는 JSON 문자열로 오므로 안전하게 푼다.
"""

import base64
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import time
from datetime import datetime, timezone

import requests

UA = (
    "Mozilla/5.0 (Linux; Android 14; SM-S918N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)

LIVE_DETAIL_URL = "https://api.chzzk.naver.com/service/v3/channels/{channel_id}/live-detail"
ACCESS_TOKEN_URL = (
    "https://comm-api.game.naver.com/nng_main/v1/chats/access-token"
    "?channelId={chat_channel_id}&chatType=STREAMING"
)


def _headers():
    return {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://chzzk.naver.com",
        "Referer": "https://chzzk.naver.com/",
    }


def live_detail(channel_id, timeout=4.0):
    """현재 방송 상태. 실패하면 None."""
    try:
        r = requests.get(
            LIVE_DETAIL_URL.format(channel_id=channel_id),
            headers=_headers(),
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        body = r.json()
        content = body.get("content")
        if body.get("code") != 200 or not isinstance(content, dict):
            return None
        return content
    except Exception:
        return None


def access_token(chat_channel_id, timeout=4.0):
    try:
        r = requests.get(
            ACCESS_TOKEN_URL.format(chat_channel_id=chat_channel_id),
            headers=_headers(),
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        content = (r.json() or {}).get("content") or {}
        return content.get("accessToken")
    except Exception:
        return None


def chat_ws_host(chat_channel_id):
    total = sum(ord(c) for c in chat_channel_id)
    return "kr-ss%d.chat.naver.com" % (total % 9 + 1)


# ---------------------------------------------------------------- WebSocket


class _WS:
    """RFC 6455 최소 클라이언트 (텍스트 프레임, 마스킹, 핑/퐁, 프래그먼트)."""

    def __init__(self, host, path="/chat", timeout=6.0):
        self.sock = None
        self.buf = b""
        self.timeout = timeout
        ctx = ssl.create_default_context()
        raw = socket.create_connection((host, 443), timeout=timeout)
        raw.settimeout(timeout)
        self.sock = ctx.wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Origin: https://chzzk.naver.com\r\n"
            "User-Agent: %s\r\n"
            "\r\n"
        ) % (path, host, key, UA)
        self.sock.sendall(req.encode())
        # 응답 헤더 읽기
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise IOError("handshake closed")
            head += chunk
        header, _, rest = head.partition(b"\r\n\r\n")
        status = header.split(b"\r\n", 1)[0].decode("latin-1")
        if "101" not in status:
            raise IOError("handshake failed: %s" % status)
        expect = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        if expect.encode() not in header:
            raise IOError("bad accept key")
        self.buf = rest

    # -- 프레임
    def send_text(self, text):
        payload = text.encode("utf-8")
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise IOError("socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv_frame(self):
        b1, b2 = self._recv_exact(2)
        fin = b1 & 0x80
        opcode = b1 & 0x0F
        masked = b2 & 0x80
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else None
        data = self._recv_exact(length) if length else b""
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return bool(fin), opcode, data

    def recv_text(self):
        """완성된 텍스트 메시지 1개 (None이면 close)."""
        pieces = []
        while True:
            fin, opcode, data = self.recv_frame()
            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping -> pong
                self._pong(data)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                pieces.append(data)
                if fin:
                    return b"".join(pieces).decode("utf-8", "replace")

    def _pong(self, data):
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes([0x8A, 0x80 | len(data)]) + mask + masked)

    def close(self):
        try:
            self.sock.sendall(bytes([0x88, 0x80]) + os.urandom(4))
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def _packet(msg):
    """치지직 채팅 서버 메시지를 JSON으로. 청크(프래그먼트) 조립 포함."""
    if isinstance(msg, dict):
        return msg
    return None


KIND_CHAT = "chat"
KIND_DONATION = "donation"
KIND_SUBSCRIPTION = "subscription"
KIND_FOLLOW = "follow"
KIND_SYSTEM = "system"


def _loads(value):
    """JSON 문자열/딕셔너리를 안전하게 dict로."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            out = json.loads(value)
            return out if isinstance(out, dict) else {}
        except Exception:
            return {}
    return {}


def classify(raw):
    """치지직 메시지 1건 -> (kind, extras_dict, meta_dict).

    meta: 화면에 바로 쓸 값만 (금액·개월·티어·익명 여부).
    """
    code = raw.get("messageTypeCode")
    extras = _loads(raw.get("extras"))
    content = (raw.get("content") or "").strip()
    meta = {}

    if code == 10 or (extras.get("donationType") or extras.get("payAmount") is not None):
        amount = extras.get("payAmount")
        try:
            amount = int(amount or 0)
        except (TypeError, ValueError):
            amount = 0
        meta = {
            "amount": amount,
            "anonymous": bool(extras.get("isAnonymous")),
            "donation_type": extras.get("donationType") or "CHAT",
            "days": extras.get("continuousDonationDays") or 0,
        }
        return KIND_DONATION, extras, meta

    if code == 11 or (extras.get("tierName") is not None and extras.get("month") is not None):
        try:
            month = int(extras.get("month") or 0)
        except (TypeError, ValueError):
            month = 0
        meta = {
            "month": month,
            "tier": str(extras.get("tierName") or ""),
            "tier_no": extras.get("tierNo"),
        }
        return KIND_SUBSCRIPTION, extras, meta

    if code in (None, 1):
        return KIND_CHAT, extras, meta

    if "팔로우" in content or "follow" in content.lower():
        return KIND_FOLLOW, extras, meta
    return KIND_SYSTEM, extras, meta


def recent_chat(chat_channel_id, token, want=50, budget=6.0):
    """최근 채팅·후원·구독·시스템 알림을 받아 오고 바로 연결을 닫는다.

    반환: (list of dict, error or None)
    각 dict: {nickname, message, time(ms), userIdHash, typeCode, status,
              kind, meta, emojis}
    """
    started = time.time()
    host = chat_ws_host(chat_channel_id)
    ws = None
    try:
        ws = _WS(host, timeout=max(1.5, budget))
        connect = {
            "ver": "3",
            "cmd": 100,
            "svcid": "game",
            "cid": chat_channel_id,
            "bdy": {
                "uid": None,
                "devType": 2001,
                "accTkn": token,
                "auth": "READ",
            },
            "tid": 1,
        }
        ws.send_text(json.dumps(connect))
        sid = None
        # 10100 CONNECTED
        while time.time() - started < budget:
            raw = ws.recv_text()
            if raw is None:
                return [], "closed_before_connect"
            pkt = _decode(raw)
            if not pkt:
                continue
            if pkt.get("cmd") == 10100:
                sid = pkt.get("bdy", {}).get("sid") or pkt.get("sid")
                break
            if pkt.get("cmd") in (1000, 1001, 1002) or pkt.get("cmd", 0) >= 40000:
                return [], "connect_rejected:%s" % pkt.get("cmd")
        if not sid:
            return [], "no_sid"
        req = {
            "ver": "3",
            "cmd": 5101,
            "svcid": "game",
            "cid": chat_channel_id,
            "sid": sid,
            "bdy": {"recentMessageCount": want},
            "tid": 2,
        }
        ws.send_text(json.dumps(req))
        while time.time() - started < budget:
            raw = ws.recv_text()
            if raw is None:
                return [], "closed_before_messages"
            pkt = _decode(raw)
            if not pkt:
                continue
            cmd = pkt.get("cmd")
            if cmd == 15101:
                messages = []
                for m in (pkt.get("bdy") or {}).get("messageList") or []:
                    profile = m.get("profile")
                    if isinstance(profile, str):
                        try:
                            profile = json.loads(profile)
                        except Exception:
                            profile = {}
                    profile = profile or {}
                    nickname = (
                        profile.get("nickname")
                        or m.get("nickname")
                        or "익명"
                    )
                    content = m.get("content")
                    if content is None:
                        content = m.get("msg") or ""
                    ts = (
                        m.get("messageTime")
                        or m.get("createTime")
                        or m.get("msgTime")
                        or 0
                    )
                    kind, extras, meta = classify(m)
                    if not (content or "").strip():
                        # 후원/구독은 내용 없이도 알림으로 남긴다
                        if kind in (KIND_CHAT,):
                            continue
                        content = ""
                    messages.append(
                        {
                            "nickname": nickname,
                            "message": content,
                            "time": int(ts),
                            "userIdHash": profile.get("userIdHash")
                            or m.get("userIdHash")
                            or m.get("userId")
                            or "",
                            "typeCode": m.get("messageTypeCode"),
                            "status": m.get("messageStatusType"),
                            "kind": kind,
                            "meta": meta,
                            # 본문의 {:emojiId:} 토큰에 대응하는 이미지 주소
                            "emojis": clean_emojis(extras.get("emojis")),
                        }
                    )
                return messages, None
        return [], "timeout_waiting_messages"
    except Exception as e:  # noqa: BLE001
        return [], "%s: %s" % (type(e).__name__, e)
    finally:
        if ws is not None:
            ws.close()


# ---------------------------------------------------------------- 이모티콘

EMOJI_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
# 치지직 이모티콘 이미지가 올라가는 호스트 (ssl.pstatic.net, nng-phinf.pstatic.net ...)
EMOJI_HOST_SUFFIXES = ("pstatic.net", "naver.com", "naver.net")


def clean_emojis(value):
    """채팅 extras.emojis -> {emojiId: https URL} 만 남긴다.

    extras.emojis는 `{"d_91": "https://ssl.pstatic.net/.../c_19.png"}` 형태의
    평범한 객체(없으면 빈 문자열)다. 화면에 <img>로 넣을 값이므로 https + 허용
    호스트만 통과시키고, 개수·길이를 제한한다.
    """
    data = _loads(value) if not isinstance(value, dict) else value
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, url in data.items():
        if len(out) >= 30:
            break
        if not isinstance(key, str) or not EMOJI_ID_RE.match(key):
            continue
        if not isinstance(url, str) or not url.startswith("https://") or len(url) > 512:
            continue
        rest = url[len("https://"):]
        host = re.split(r"[/?#]", rest, maxsplit=1)[0].lower()
        if "@" in host or ":" in host:
            continue
        if not any(host == h or host.endswith("." + h) for h in EMOJI_HOST_SUFFIXES):
            continue
        out[key] = url
    return out


# ---------------------------------------------------------------- 방송 지연

HOLD_BACK_DEFAULT = 3.0      # LL-HLS PART-HOLD-BACK 기본값 (초)


def hls_playback_path(detail):
    """live-detail의 livePlaybackJson에서 HLS 마스터 플레이리스트 주소를 꺼낸다."""
    if not isinstance(detail, dict):
        return None
    try:
        playback = json.loads(detail.get("livePlaybackJson") or "{}")
    except (TypeError, ValueError):
        return None
    for media in (playback.get("media") or []):
        if not isinstance(media, dict):
            continue
        if str(media.get("protocol") or "").upper().startswith("HLS") and media.get("path"):
            return media["path"]
    return None


def _iso_ms(value):
    """'2026-12-09T12:31:26.600Z' -> epoch ms."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def parse_live_edge(playlist):
    """LL-HLS chunklist -> 지금 재생 가능한 마지막 지점의 벽시계 시각.

    #EXT-X-PROGRAM-DATE-TIME 이 붙은 세그먼트 길이(EXTINF)를 더하고, 아직
    완성되지 않은 마지막 세그먼트의 파트(PART) 길이까지 더한다.
    반환: {"edge_ms", "hold_ms", "parts"} / 읽을 수 없으면 None
    """
    if not playlist:
        return None
    seg_start = None
    complete_end = None
    partial = 0.0
    hold = None
    for line in playlist.splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            ts = _iso_ms(s.split(":", 1)[1])
            if ts is not None:
                seg_start = ts
        elif s.startswith("#EXTINF:"):
            try:
                dur = float(s.split(":", 1)[1].split(",", 1)[0])
            except (ValueError, IndexError):
                continue
            if seg_start is not None and dur > 0:
                complete_end = seg_start + int(dur * 1000)
                seg_start = complete_end
                partial = 0.0
        elif s.startswith("#EXT-X-PART:"):
            m = re.search(r"DURATION=([0-9.]+)", s)
            if m:
                try:
                    partial += float(m.group(1))
                except ValueError:
                    pass
        elif s.startswith("#EXT-X-SERVER-CONTROL:"):
            m = re.search(r"PART-HOLD-BACK=([0-9.]+)", s)
            if m:
                try:
                    hold = float(m.group(1))
                except ValueError:
                    pass
    if complete_end is None:
        return None
    return {
        "edge_ms": complete_end + int(partial * 1000),
        "hold_ms": int(round((hold if hold else HOLD_BACK_DEFAULT) * 1000)),
        "parts": round(partial, 3),
    }


def _get_text(url, timeout):
    r = requests.get(url, headers=_headers(), timeout=max(0.5, timeout))
    if r.status_code != 200:
        return None
    return r.text


def stream_delay(master_url, timeout=1.6):
    """치지직 라이브가 지금 몇 초 뒤처져 있는지 잰다.

    마스터 플레이리스트 -> 가장 낮은 화질의 chunklist -> 마지막 파트 시각.
    지연 = (지금 - 라이브 엣지) + 플레이어 홀드백. 회선·기기에 따라 ±1초 정도
    차이가 나는 추정값이다. 실패하면 None.
    """
    if not master_url or not str(master_url).startswith("https://"):
        return None
    started = time.time()

    def left(minimum=0.6):
        return max(minimum, timeout - (time.time() - started))

    try:
        master = _get_text(master_url, left())
        if not master:
            return None
        variants = []
        bandwidth = 0
        for line in master.splitlines():
            s = line.strip()
            if s.startswith("#EXT-X-STREAM-INF:"):
                m = re.search(r"BANDWIDTH=(\d+)", s)
                bandwidth = int(m.group(1)) if m else 0
            elif s and not s.startswith("#"):
                variants.append((bandwidth, s))
        if not variants:
            return None
        # 화질이 낮은 쪽이 가장 가볍다 (내용·시각 정보는 같다)
        _, variant = min(variants, key=lambda v: v[0])
        base = master_url.split("?", 1)[0].rsplit("/", 1)[0]
        url = variant if variant.startswith("http") else base + "/" + variant
        chunklist = _get_text(url, left())
        edge = parse_live_edge(chunklist)
        if not edge:
            return None
        now_ms = int(time.time() * 1000)
        edge_lag = now_ms - edge["edge_ms"]
        if edge_lag < -3000 or edge_lag > 60000:
            return None
        edge_lag = max(0, edge_lag)
        return {
            "edge_lag_ms": edge_lag,
            "hold_ms": edge["hold_ms"],
            "delay_ms": edge_lag + edge["hold_ms"],
            "at": now_ms,
        }
    except Exception:
        return None


def _decode(raw):
    """서버 메시지 -> dict. 치지직은 큰 메시지를 청크로 나눠 보내기도 한다."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if isinstance(obj, dict):
        return obj
    return None
