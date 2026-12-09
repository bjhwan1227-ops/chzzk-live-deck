"""서버 쪽 파서·라우트 회귀 테스트.

실행: python -m unittest discover -s tests -v
(치지직·노래방 사이트로 나가는 요청은 하지 않는다. 순수 파싱과 DB/라우트만 본다.)
"""

import json
import os
import sys
import tempfile
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

TMP = tempfile.mkdtemp(prefix="deck-test-")
os.environ["DATA_DIR"] = TMP

import app as deck  # noqa: E402
import chzzk  # noqa: E402


PLAYLIST = """#EXTM3U
#EXT-X-VERSION:10
#EXT-X-TARGETDURATION:10
#EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES,PART-HOLD-BACK=3.008000
#EXT-X-PART-INF:PART-TARGET=1.000000
#EXT-X-MEDIA-SEQUENCE:3399
#EXT-X-PROGRAM-DATE-TIME:2026-12-09T12:31:53.000Z
#EXT-X-PART:DURATION=1.000000,URI="720p_1488_0.m4v",INDEPENDENT=YES
#EXT-X-PART:DURATION=1.000000,URI="720p_1488_1.m4v",INDEPENDENT=YES
#EXTINF:2.000000,
720p_1488_3412.m4v
#EXT-X-PROGRAM-DATE-TIME:2026-12-09T12:31:55.000Z
#EXT-X-PART:DURATION=1.000000,URI="720p_6912_0.m4v",INDEPENDENT=YES
#EXT-X-PART:DURATION=1.000000,URI="720p_6912_1.m4v",INDEPENDENT=YES
#EXTINF:2.000000,
720p_6912_3413.m4v
#EXT-X-PART:DURATION=1.000000,URI="720p_3918_0.m4v",INDEPENDENT=YES
#EXT-X-PRELOAD-HINT:TYPE=PART,URI="720p_3918_1.m4v"
"""

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=3192000,RESOLUTION=1280x720
hdntl=x/720p/chunk.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=192000,RESOLUTION=256x144
hdntl=x/144p/chunk.m3u8
"""


class PlaylistTest(unittest.TestCase):
    def test_live_edge_adds_last_complete_segment_and_part(self):
        edge = chzzk.parse_live_edge(PLAYLIST)
        self.assertIsNotNone(edge)
        # 12:31:57.000 (마지막 완성 세그먼트 끝) + 1초 파트
        self.assertEqual(edge["edge_ms"] % 1000, 0)
        self.assertEqual(edge["parts"], 1.0)
        self.assertEqual(edge["hold_ms"], 3008)
        start = chzzk._iso_ms("2026-12-09T12:31:55.000Z")
        self.assertEqual(edge["edge_ms"], start + 2000 + 1000)

    def test_live_edge_needs_program_date_time(self):
        self.assertIsNone(chzzk.parse_live_edge("#EXTM3U\n#EXTINF:2.0,\na.m4v\n"))
        self.assertIsNone(chzzk.parse_live_edge(""))

    def test_hold_back_default(self):
        text = PLAYLIST.replace("#EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES,PART-HOLD-BACK=3.008000\n", "")
        self.assertEqual(chzzk.parse_live_edge(text)["hold_ms"], 3000)

    def test_hls_playback_path(self):
        detail = {"livePlaybackJson": json.dumps(
            {"media": [{"mediaId": "HLS", "protocol": "HLS", "path": "https://cdn/chzzk/x_playlist.m3u8"}]})}
        self.assertEqual(chzzk.hls_playback_path(detail), "https://cdn/chzzk/x_playlist.m3u8")
        self.assertIsNone(chzzk.hls_playback_path({"livePlaybackJson": "{}"}))
        self.assertIsNone(chzzk.hls_playback_path(None))


class EmojiTest(unittest.TestCase):
    def test_keeps_only_https_naver_hosts(self):
        raw = {
            "d_91": "https://ssl.pstatic.net/static/nng/glive/icon/c_19.png",
            "d_66": "https://nng-phinf.pstatic.net/a/b.gif",
            "bad1": "javascript:alert(1)",
            "bad2": "http://ssl.pstatic.net/x.png",
            "bad3": "https://evil.com/x.png",
            "bad4": "https://ssl.pstatic.net.evil.com/x.png",
            "bad5": "https://user:pw@ssl.pstatic.net/x.png",
            "bad id": "https://ssl.pstatic.net/x.png",
        }
        out = chzzk.clean_emojis(json.dumps(raw))
        self.assertEqual(sorted(out), ["d_66", "d_91"])

    def test_handles_empty_string_and_none(self):
        self.assertEqual(chzzk.clean_emojis(""), {})
        self.assertEqual(chzzk.clean_emojis(None), {})
        self.assertEqual(chzzk.clean_emojis("not json"), {})

    def test_classify_keeps_emojis_on_message(self):
        raw = {
            "messageTypeCode": 1,
            "content": "{:d_91:}",
            "extras": json.dumps({"emojis": {"d_91": "https://ssl.pstatic.net/static/nng/glive/icon/c_19.png"}}),
        }
        kind, extras, meta = chzzk.classify(raw)
        self.assertEqual(kind, chzzk.KIND_CHAT)
        self.assertEqual(list(extras["emojis"]), ["d_91"])


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.client = deck.app.test_client()

    def test_poll_shape(self):
        data = self.client.get("/api/poll").get_json()
        self.assertEqual(data["poll_ms"], 1000)
        self.assertIn("stream_delay_ms", data)
        self.assertIn("server_ts", data)
        self.assertIsInstance(data["chats"], list)

    def test_emoji_demo_roundtrip(self):
        res = self.client.post("/api/request/demo_alert", json={"kind": "emoji"}).get_json()
        self.assertTrue(res["ok"])
        chat = res["chat"]
        self.assertEqual(chat["kind"], "chat")
        self.assertIn("{:d_91:}", chat["message"])
        self.assertEqual(chat["emojis"]["d_91"], "https://ssl.pstatic.net/static/nng/glive/icon/c_19.png")
        # DB에 저장된 값도 다시 읽힌다
        again = self.client.get("/api/poll").get_json()
        ids = [c["id"] for c in again["chats"]]
        self.assertIn(chat["id"], ids)
        self.client.post("/api/clear", json={"scope": "chats"})

    def test_demo_alert_rejects_unknown_kind(self):
        res = self.client.post("/api/request/demo_alert", json={"kind": "nope"})
        self.assertEqual(res.status_code, 400)

    def test_store_messages_keeps_emojis(self):
        conn = deck.db()
        try:
            deck.init_db(conn)
            msgs = [{
                "nickname": "테스터",
                "message": "{:d_19:} 안녕",
                "time": 1765300000000,
                "userIdHash": "u1",
                "typeCode": 1,
                "status": "NORMAL",
                "kind": "chat",
                "meta": {},
                "emojis": {"d_19": "https://ssl.pstatic.net/static/nng/glive/icon/txt09.png"},
            }]
            added, _ = deck.store_messages(conn, "chat-test", msgs)
            self.assertEqual(added, 1)
            row = conn.execute("SELECT * FROM chats WHERE nickname = '테스터'").fetchone()
            self.assertEqual(json.loads(row["emojis"])["d_19"],
                             "https://ssl.pstatic.net/static/nng/glive/icon/txt09.png")
            self.assertEqual(deck.chat_json(row)["emojis"]["d_19"],
                             "https://ssl.pstatic.net/static/nng/glive/icon/txt09.png")
            conn.execute("DELETE FROM chats WHERE nickname = '테스터'")
            conn.commit()
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
