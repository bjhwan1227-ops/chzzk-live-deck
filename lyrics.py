"""가사 조회 — lrclib.net(싱크 가사) → 멜론(일반 가사) 순서.

- `app.py`의 `POST /api/request/lyrics` / `GET /api/lyrics` 가 부른다.
- 1차: lrclib.net — 신청곡이 보정된 정식 곡명·가수(karaoke.resolve)와 한글/영문
  가수 표기 변형, 제목 앞부분까지 여러 형태로 시도한다. `syncedLyrics`(LRC)가 있으면 그대로 쓴다.
- 2차: lrclib에 없으면 멜론(melon.com) 키워드 검색 -> 곡 상세의 가사를 긁어
  일반 가사로 줄별 배분(synced=false)한다.
- 표준 라이브러리 + requests만 사용한다(백엔드는 pip 불가).

2026-12-08 작업 환경에서 실제 HTTP 호출로 확인한 경로:
  GET https://lrclib.net/api/search?track_name=좋은 날&artist_name=IU      -> 200, synced 가사
  GET https://www.melon.com/search/keyword/index.json?query=사랑하긴 했었나요 -> 200, SONGCONTENTS
  GET https://m2.melon.com/song/detail.htm?songId=4848555                   -> 200, <div class="lyrics-detail">
  (벅스 music.bugs.co.kr 는 이 서버에서 연결이 리셋되어 쓰지 않는다)
"""

import html
import re
import time

import requests

UA = "chzzk-live-deck/1.0 (personal karaoke deck)"
UA_BROWSER = (
    "Mozilla/5.0 (Linux; Android 14; SM-S918N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
UA_PC = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SEARCH_URL = "https://lrclib.net/api/search"
MELON_SEARCH_URL = "https://www.melon.com/search/keyword/index.json"
MELON_SONG_URL = "https://m2.melon.com/song/detail.htm"

TIMEOUT = 2.2          # 요청 1회 제한
BUDGET_SEARCH = 3.0    # lrclib에 쓰는 시간 (넘으면 멜론으로)
BUDGET = 7.0           # 한 곡 전체 시간
PLAIN_PER_LINE = 4.5   # 싱크 가사가 없을 때 줄 간격(초)
PLAIN_START = 5.0      # 첫 줄 시작(초)
MAX_LINES = 400

_TS = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")

# 실제 확인된 표기 차이만 넣는다 (iTunes/멜론 검색 결과에서 그대로 확인)
ARTIST_ALIASES = {
    "아이유": "IU",
    "잔나비": "JANNABI",
    "윤하": "Younha",
    "버스커버스커": "Busker Busker",
}


# ------------------------------------------------------------------ 문자열

def norm(s):
    """비교용: 소문자, 한글/영숫자만 남긴다."""
    return re.sub(r"[^0-9a-z가-힣]", "", (s or "").lower())


def norm_flat(s):
    """괄호 표기를 뺀 정규화 ('Traffic light (신호등)' -> 'trafficlight')."""
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}", " ", (s or "").lower())
    return norm(s)


def plain_title(s):
    """괄호 안 약칭·OST 표기를 뗀 제목 ('그댈 마주하는건 힘들어 (그마힘)')."""
    s = re.sub(r"<[^>]+>", "", s or "")
    s = html.unescape(s).replace("\u200b", "").strip()
    out = re.sub(r"\s*[\(\[]([^\)\]]*)[\)\]]\s*", " ", s).strip()
    return out if len(norm(out)) >= 4 else s


def artist_variants(artist):
    """가수 표기 변형: 원문, 괄호 안 표기, 한글<->영문 별칭."""
    out = []
    for v in [artist or ""]:
        v = (v or "").strip()
        if v and v not in out:
            out.append(v)
    a = (artist or "").strip()
    for g in re.findall(r"[\(\[]([^\)\]]*)[\)\]]", a):
        g = g.strip()
        if g and g not in out:
            out.append(g)
    base = re.sub(r"\s*[\(\[]([^\)\]]*)[\)\]]\s*", " ", a).strip()
    if base and base not in out:
        out.append(base)
    for k, v in ARTIST_ALIASES.items():
        if base and norm(base) == norm(k) and v not in out:
            out.append(v)
        if base and norm(base) == norm(v) and k not in out:
            out.append(k)
    return out[:5]


def _like(a, b):
    """0=다름, 1=부분 일치, 2=같음."""
    if not a or not b:
        return 0
    na, nb = norm(a), norm(b)
    if na and nb:
        if na == nb:
            return 2
        if na in nb or nb in na:
            return 1
    fa, fb = norm_flat(a), norm_flat(b)
    if fa and fb:
        if fa == fb:
            return 2
        if fa in fb or fb in fa:
            return 1
    return 0


def cache_key(artist, title):
    return "%s|%s" % (norm(artist), norm(title))


# ------------------------------------------------------------------ LRC

def parse_lrc(text):
    """'[00:24.41] 가사' -> [{'t': 24410, 'text': '가사'}]. 빈 줄도 시간 정보로 남긴다."""
    out = []
    for raw in (text or "").splitlines():
        stamps = _TS.findall(raw)
        if not stamps:
            continue
        body = _TS.sub("", raw).strip()
        for mm, ss in stamps:
            try:
                sec = int(mm) * 60 + float(ss.replace(":", "."))
            except ValueError:
                continue
            out.append({"t": int(round(sec * 1000)), "text": body})
    out.sort(key=lambda x: x["t"])
    return out[:MAX_LINES]


def plain_timeline(plain):
    """싱크 가사가 없을 때: 일반 가사를 4.5초 간격으로 배분."""
    rows = [re.sub(r"\s+", " ", ln).strip() for ln in (plain or "").splitlines()]
    rows = [r for r in rows if r]
    out = []
    t = PLAIN_START * 1000.0
    for r in rows:
        out.append({"t": int(t), "text": r})
        t += PLAIN_PER_LINE * 1000
    return out[:MAX_LINES]


# ------------------------------------------------------------------ 검색

def _get(params, timeout=TIMEOUT):
    r = requests.get(
        SEARCH_URL,
        params=params,
        headers={"User-Agent": UA, "Accept": "application/json"},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise IOError("http %s" % r.status_code)
    data = r.json()
    return data if isinstance(data, list) else []


def _duration(x):
    try:
        return float(x.get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0


def _title_score(query, cand):
    """0=다름, 1=부분 일치, 2=제목 같음, 3=괄호 안 번역 제목과 같음.

    lrclib에는 'Good day (좋은 날)'처럼 영어 제목 뒤 괄호에 한글 제목을 단 항목이 많다.
    """
    nq = norm(query)
    if not nq or not cand:
        return 0
    if nq == norm(cand):
        return 2
    for g in re.findall(r"\(([^)]*)\)", cand or ""):
        ng = norm(g)
        if ng and (ng == nq or nq in ng or ng in nq):
            return 3
    return 1 if _like(query, cand) else 0


def pick(rows, artist, title):
    """검색 결과에서 부를 곡을 고른다.

    - 제목이 맞고 아티스트도 맞는 항목을 우선 (아티스트 표기 차이는 부분 일치로 허용)
    - 같은 점수면 검색 결과 순서(관련도)가 앞선 항목을 고른다 — 미리보기·짧은 편집본은 거른다
    """
    scored, weak = [], []
    for x in rows:
        if not isinstance(x, dict) or x.get("instrumental"):
            continue
        track = x.get("trackName") or x.get("name") or ""
        tm = _title_score(title, track)
        if not tm:
            continue
        dur = _duration(x)
        if dur and dur < 90:          # 1초·미리보기·짧은 편집본 제외
            continue
        am = _like(artist, x.get("artistName") or "") if artist else 0
        if artist and am == 0:
            if tm == 3:
                weak.append(x)
            continue
        score = tm * 10 + am * 6 + (2 if x.get("syncedLyrics") else 0) + (1 if dur >= 90 else 0)
        scored.append((score, x))

    if not scored:
        if not weak:
            return None
        return weak[0]

    top_score = max(s for s, _ in scored)
    for score, x in scored:
        if score == top_score:
            return x
    return scored[0][1]


def _title_forms(title):
    """제목 검색 형태: 원문, 괄호 제거, 앞부분(잘린 제목 대비)."""
    out = []
    t = (title or "").strip()
    if t:
        out.append(t)
    pt = plain_title(t)
    if pt and pt not in out:
        out.append(pt)
    nt = re.sub(r"\s+", "", t)
    for n in (8, 12, 18):
        if len(nt) > n:
            q = nt[:n]
            if q not in out:
                out.append(q)
    return out[:5]


def _search(artist, title, started):
    """lrclib 검색. 아티스트 표기 변형과 제목 앞부분까지 시도한다."""
    titles = _title_forms(title)
    artists = artist_variants(artist) if artist else [""]
    queries = []
    for t in titles[:3]:
        for a in artists[:3]:
            q = {"track_name": t, "artist_name": a} if a else {"q": t}
            queries.append(q)
        if len(queries) < 12:
            queries.append({"q": t})
    for t in titles[3:]:
        queries.append({"q": t})

    rows, seen, errors = [], set(), []
    for q in queries:
        if time.time() - started > BUDGET_SEARCH:
            break
        try:
            data = _get(q)
        except Exception as e:  # noqa: BLE001
            errors.append("%s: %s" % (type(e).__name__, e))
            continue
        for x in data:
            if not isinstance(x, dict):
                continue
            key = x.get("id")
            if key is None:
                key = "%s|%s" % (x.get("trackName"), x.get("artistName"))
            if key in seen:
                continue
            seen.add(key)
            rows.append(x)
        if pick(rows, artist, title) is not None:
            break
    return rows, errors


# ------------------------------------------------------------------ 멜론

def melon_search(query, timeout=TIMEOUT):
    """멜론 키워드 검색 — [{'title','artist','id'}] (PC UA 필요)."""
    r = requests.get(
        MELON_SEARCH_URL,
        params={"query": query},
        headers={"User-Agent": UA_PC, "Referer": "https://www.melon.com/"},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise IOError("melon http %s" % r.status_code)
    data = r.json()
    rows = []
    for s in data.get("SONGCONTENTS") or []:
        title = re.sub(r"<[^>]+>", "", str(s.get("SONGNAME") or "")).strip()
        if not title:
            continue
        rows.append(
            {
                "title": html.unescape(title),
                "artist": html.unescape(re.sub(r"<[^>]+>", "", str(s.get("ARTISTNAME") or ""))).strip(),
                "id": str(s.get("SONGID") or ""),
            }
        )
    return rows


def melon_lyrics(song_id, timeout=TIMEOUT):
    """멜론 곡 상세의 가사 (일반 텍스트). 없으면 None."""
    r = requests.get(
        MELON_SONG_URL,
        params={"songId": song_id},
        headers={"User-Agent": UA_BROWSER, "Referer": "https://m2.melon.com/"},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise IOError("melon song http %s" % r.status_code)
    m = re.search(r'<div class="txt-lyrics">(.*?)</div>', r.text, re.S)
    if not m:
        m = re.search(r'<div class="lyrics-detail[^"]*">(.*?)</div>', r.text, re.S)
    if not m:
        return None, None
    body = re.sub(r"<br\s*/?>", "\n", m.group(1), flags=re.I)   # 멜론은 <BR> 대문자
    body = html.unescape(re.sub(r"<[^>]+>", "", body))
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in body.splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return None, None
    title = r2 = re.search(r'<p class="song-name">(.*?)</p>', r.text, re.S)
    return "\n".join(lines), (html.unescape(re.sub(r"<[^>]+>", "", r2.group(1))).strip() if r2 else None)


def melon_lookup(artist, title, started):
    """멜론에서 가사 찾기. 반환: {"plain","track","artist","song_id"} | None."""
    queries = _title_forms(title)[:3]
    best = None
    for q in queries:
        if time.time() - started > BUDGET - 1.5:
            break
        try:
            rows = melon_search(q)
        except Exception:  # noqa: BLE001
            continue
        for r in rows:
            ts = _title_score(title, r["title"])
            if not ts:
                continue
            am = _like(artist, r["artist"]) if artist else 1
            if artist and not am:
                continue
            score = ts * 10 + am * 6
            if best is None or score > best[0]:
                best = (score, r)
        if best and best[0] >= 26:
            break
    if not best or not best[1].get("id"):
        return None
    r = best[1]
    try:
        plain, _ = melon_lyrics(r["id"])
    except Exception:  # noqa: BLE001
        return None
    if not plain:
        return None
    return {"plain": plain, "track": plain_title(r["title"]), "artist": r["artist"],
            "song_id": r["id"]}


# ------------------------------------------------------------------ 조회

def lookup(artist, title, canon_artist="", canon_title=""):
    """곡 1개의 가사를 찾는다.

    canon_artist/canon_title: karaoke.resolve가 찾은 정식 곡명·가수 (있으면 우선 사용)

    반환: {
      "ok": True, "synced": bool, "lines": [{"t":ms,"text":str}],
      "track", "artist", "duration", "lrclib_id", "source", "ms"
    } 또는 {"ok": False, "error": ...}
    """
    started = time.time()
    artist = (artist or "").strip()
    title = (title or "").strip()
    canon_artist = (canon_artist or "").strip()
    canon_title = (canon_title or "").strip()
    if not title and not canon_title:
        return {"ok": False, "error": "no_title"}

    rows, errors = [], []
    attempts = []
    if canon_title:
        attempts.append((canon_artist or artist, canon_title))
    attempts.append((artist, title))
    seen_attempts = set()
    for a, t in attempts:
        key = (norm(a), norm(t))
        if key in seen_attempts or not t:
            continue
        if time.time() - started > 2.6:      # lrclib가 느리면 곧바로 멜론으로 넘어간다
            break
        seen_attempts.add(key)
        r, e = _search(a, t, started)
        rows += [x for x in r if x not in rows]
        errors += e
        hit = pick(rows, a or artist, t)
        if hit is not None:
            break

    hit_artist = canon_artist or artist
    hit_title = canon_title or title
    hit = pick(rows, hit_artist, hit_title) or (pick(rows, artist, title) if not canon_title else None)
    if hit is not None:
        synced_lines = parse_lrc(hit.get("syncedLyrics") or "")
        synced = bool(synced_lines)
        lines = synced_lines if synced else plain_timeline(hit.get("plainLyrics") or "")
        if lines:
            return {
                "ok": True,
                "synced": synced,
                "lines": lines,
                "track": hit.get("trackName") or hit.get("name") or hit_title,
                "artist": hit.get("artistName") or hit_artist,
                "duration": hit.get("duration") or 0,
                "lrclib_id": hit.get("id"),
                "source": "lrclib",
                "ms": int((time.time() - started) * 1000),
            }

    # 2차: 멜론 (국내 음원 — lrclib에 없는 곡 보완)
    mel = melon_lookup(hit_artist, canon_title or title, started)
    if mel is None and canon_title:
        mel = melon_lookup(artist, title, started)
    if mel:
        lines = plain_timeline(mel["plain"])
        if lines:
            return {
                "ok": True,
                "synced": False,
                "lines": lines,
                "track": mel["track"],
                "artist": mel["artist"],
                "duration": 0,
                "lrclib_id": None,
                "melOn_id": mel["song_id"],
                "source": "melon",
                "ms": int((time.time() - started) * 1000),
            }

    if not rows:
        return {"ok": False, "error": "not_found" if not errors else "error",
                "detail": errors[:2], "ms": int((time.time() - started) * 1000)}
    return {"ok": False, "error": "no_match", "candidates": len(rows),
            "ms": int((time.time() - started) * 1000)}


if __name__ == "__main__":  # 수동 확인용
    import json
    import sys

    for arg in sys.argv[1:]:
        if " - " in arg:
            a, t = arg.split(" - ", 1)
        else:
            a, t = "", arg
        res = lookup(a.strip(), t.strip())
        brief = dict(res)
        if brief.get("lines"):
            brief["lines"] = brief["lines"][:4] + [{"…": len(res["lines"])}]
        print(json.dumps({"q": arg, **brief}, ensure_ascii=False, indent=1))
