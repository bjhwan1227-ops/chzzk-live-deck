"""노래방 곡번호 조회 — TJ미디어(태진) / 금영(KY), 곡명 보정 포함.

실제 조회 경로 (2026-12-08 작업 환경에서 HTTP 요청으로 검증):
- TJ: https://www.tjmedia.com/song/accompaniment_search (TJ 공식, strType=1 곡제목 / 0 통합 / 2 가수)
- KY: https://api.manana.kr/karaoke/song/{검색어}.json (금영 수록 DB 미러, brand="kumyoung")
      실패 시 https://kysing.kr/search/?category=2&keyword=... (금영 공식, 응답이 느림)
- 보정용 외부 소스: 멜론 키워드 검색 https://www.melon.com/search/keyword/index.json (PC UA)
      + 애플 iTunes https://itunes.apple.com/search (country=US — KR 스토어는 결과가 비어 있다)

신청곡 문자열 보정 (karaoke.resolve):
  1) 가수/제목 반전          '사건의 지평선 - 윤하'  -> ('윤하','사건의 지평선')
  2) 구분자 없이 붙여 쓴 경우  '좋은 날 아이유'        -> ('아이유','좋은 날')
  3) 노래방 줄임말            '그마힘'                -> ('버스커버스커','그댈 마주하는건 힘들어')
  4) 긴 제목 오타·잘림        '사랑하긴 했었나요 스쳐가는 인연이긴 ...'
  5) 그래도 없으면 멜론/iTunes에서 정식 곡명·가수를 받아 다시 조회

표준 라이브러리 + requests만 사용한다 (backend.md: pip 불가).
"""

import html
import json
import re
import threading
import time
import urllib.parse
from difflib import SequenceMatcher

import requests

UA = (
    "Mozilla/5.0 (Linux; Android 14; SM-S918N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
UA_PC = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TJ_URL = "https://www.tjmedia.com/song/accompaniment_search"
KY_URL = "https://kysing.kr/search/"
MANANA_URL = "https://api.manana.kr/karaoke/song/%s.json"
MELON_SEARCH_URL = "https://www.melon.com/search/keyword/index.json"
ITUNES_URL = "https://itunes.apple.com/search"

TJ_TIMEOUT = 2.6
KY_TIMEOUT = 5.5
MANANA_TIMEOUT = 2.5
MELON_TIMEOUT = 2.2
ITUNES_TIMEOUT = 2.0
TOTAL_BUDGET = 8.0          # 한 곡 조회에 쓰는 전체 시간


# ------------------------------------------------------------------ 문자열

def _clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    s = html.unescape(s)
    return s.replace("\u200b", "").strip()


def norm(s):
    """비교용 정규화: 소문자, 괄호부 제거, 공백·기호 제거."""
    s = (s or "").lower()
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}", " ", s)
    return re.sub(r"[^0-9a-z가-힣]", "", s)


def norm_loose(s):
    """괄호 안 표기까지 살린 정규화 ('아이유(IU)' -> '아이유iu')."""
    return re.sub(r"[^0-9a-z가-힣]", "", (s or "").lower())


def plain_title(s):
    """부를 곡명: 괄호 안 약칭·OST 표기를 떼어낸 제목 ('그댈 마주하는건 힘들어 (그마힘)').

    괄호가 제목의 일부인 경우도 있어서, 괄호를 떼었을 때 4자 이상 남을 때만 뗀다.
    """
    s = _clean(s)
    out = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*", " ", s).strip()
    return out if len(norm(out)) >= 4 else s


def plain_artist(s):
    """가수 표기 정리: '윤하 (YOUNHA)' -> '윤하' (괄호는 항상 떼고, 남는 글자가 없으면 원문)."""
    s = _clean(s)
    out = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*", " ", s).strip()
    return out if norm(out) else s


def _paren_forms(s):
    return [norm(g) for g in re.findall(r"[\(\[]([^\)\]]*)[\)\]]", s or "")]


def _ratio(a, b):
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _coverage(nq, nc):
    """검색어 글자가 후보 제목 안에 순서대로 얼마나 들어 있는지 (0~1).

    긴 제목을 잘라 부르거나 중간을 틀린 경우를 보는 지표 — 대칭 비율(ratio)은
    제목 길이 차이에 끌려가서 쓸 수 없다.
    """
    if not nq or not nc:
        return 0.0
    if nq == nc:
        return 1.0
    sm = SequenceMatcher(None, nq, nc)
    matched = sum(b.size for b in sm.get_matching_blocks())
    return matched / float(len(nq))


# ------------------------------------------------------------ 줄임말 사전
# 모두 위 조회 경로(TJ/금영)에서 실제 번호가 확인된 곡만 넣는다 (2026-12-08 실HTTP 확인).

ABBREV_TABLE = {
    "그마힘": ("버스커버스커", "그댈 마주하는건 힘들어"),      # TJ 35516 / KY 87294
    "주연위": ("잔나비", "주저하는 연인들을 위해"),            # TJ 53651 / KY 79781
    "너모든": ("성시경", "너의 모든 순간"),                   # TJ 38028 / KY 48367
    "사지선": ("윤하", "사건의 지평선"),                      # TJ 81425 / KY 28707
    "사늘도": ("임영웅", "사랑은 늘 도망가"),                 # TJ 80548 / KY 23291
}


def expand_abbrev(text):
    """줄임말이면 (가수, 정식 곡명) — 아니면 None."""
    key = norm(text)
    if not key:
        return None
    if key in ABBREV_TABLE:
        return ABBREV_TABLE[key]
    # '그마힘 노래' 처럼 한 단어가 더 붙은 경우
    for ab, pair in ABBREV_TABLE.items():
        if key.startswith(ab) and len(key) <= len(ab) + 6:
            return pair
    return None


# ------------------------------------------------------------------ TJ

_RE_NUM = re.compile(r'class="num2">(\d+)<')
_RE_TITLE_LI = re.compile(
    r'<li class="grid-item title3">(.*?)(?=<li class="grid-item title4)', re.S
)
_RE_ARTIST_LI = re.compile(
    r'<li class="grid-item title4[^"]*"><p><span>(.*?)</span>', re.S
)
_RE_P_TITLE = re.compile(r"<p[^>]*><span>(.*?)</span>", re.S)


def tj_search(query, timeout=TJ_TIMEOUT, str_type="1"):
    """TJ 공식 검색 결과 목록. 실패하면 예외."""
    params = {
        "searchTxt": query,
        "pageNo": 1,
        "pageRowCnt": 50,
        "strType": str_type,     # 0 통합 / 1 곡제목 / 2 가수
        "nationType": "",
        "strWord": "",
        "strSotrGubun": "ASC",
        "strSortType": "",
    }
    r = requests.get(
        TJ_URL,
        params=params,
        headers={"User-Agent": UA, "Referer": TJ_URL},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise IOError("tj http %s" % r.status_code)
    rows = []
    for chunk in r.text.split("grid-container list ico")[1:]:
        chunk = chunk[:5000]
        num = _RE_NUM.search(chunk)
        tli = _RE_TITLE_LI.search(chunk)
        ali = _RE_ARTIST_LI.search(chunk)
        titles = _RE_P_TITLE.findall(tli.group(1)) if tli else []
        if not num or not titles:
            continue
        rows.append(
            {
                "no": num.group(1),
                "title": _clean(titles[-1]),
                "artist": _clean(ali.group(1)) if ali else "",
            }
        )
    return rows


# ------------------------------------------------------------------ KY

_RE_KY_NUM = re.compile(r'class="search_chart_num">(\d+)<')
_RE_KY_TITLE = re.compile(
    r'class="search_chart_tit clear">.*?<span title="([^"]*)" class="tit"', re.S
)
_RE_KY_ARTIST = re.compile(r'<span title="([^"]*)" class="tit mo-art"')


def ky_search_official(query, timeout=KY_TIMEOUT):
    """금영 공식(kysing.kr) 검색. 응답이 느려 보조 경로로만 쓴다."""
    r = requests.get(
        KY_URL,
        params={"category": 2, "keyword": query},   # 2 = 곡명
        headers={"User-Agent": UA},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise IOError("ky http %s" % r.status_code)
    rows = []
    for chunk in r.text.split("search_chart_chk")[1:]:
        chunk = chunk[:8000]
        num = _RE_KY_NUM.search(chunk)
        tit = _RE_KY_TITLE.search(chunk)
        art = _RE_KY_ARTIST.search(chunk)
        if not num or not tit:
            continue
        rows.append(
            {
                "no": num.group(1),
                "title": _clean(tit.group(1)),
                "artist": _clean(art.group(1)) if art else "",
            }
        )
    return rows


def manana_search(query, timeout=MANANA_TIMEOUT):
    """manana 열린 API — 금영/태진 수록 목록 미러."""
    url = MANANA_URL % urllib.parse.quote(query)
    r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
    if r.status_code != 200:
        raise IOError("manana http %s" % r.status_code)
    data = r.json()
    if not isinstance(data, list):
        return []
    rows = []
    for x in data:
        try:
            rows.append(
                {
                    "brand": str(x.get("brand") or ""),
                    "no": str(x.get("no") or ""),
                    "title": _clean(str(x.get("title") or "")),
                    "artist": (x.get("singer") or "").strip(),
                    "composer": _clean(str(x.get("composer") or "")),
                    "lyricist": _clean(str(x.get("lyricist") or "")),
                }
            )
        except Exception:
            continue
    return rows


# ---------------------------------------------------------- 외부 정식 곡명

def melon_keyword(query, timeout=MELON_TIMEOUT):
    """멜론 키워드 검색 원본 — {'songs': [...], 'artists': [...]} (PC UA 필요)."""
    r = requests.get(
        MELON_SEARCH_URL,
        params={"query": query},
        headers={"User-Agent": UA_PC, "Referer": "https://www.melon.com/"},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise IOError("melon http %s" % r.status_code)
    data = r.json()
    songs, artists = [], []
    for s in data.get("SONGCONTENTS") or []:
        title = _clean(str(s.get("SONGNAME") or ""))
        if not title:
            continue
        songs.append(
            {
                "title": title,
                "artist": _clean(str(s.get("ARTISTNAME") or "")),
                "id": str(s.get("SONGID") or ""),
            }
        )
    for a in data.get("ARTISTCONTENTS") or []:
        name = _clean(str(a.get("ARTISTNAME") or ""))
        if name:
            artists.append(name)
    return {"songs": songs, "artists": artists}


def melon_search(query, timeout=MELON_TIMEOUT):
    """멜론 키워드 검색 결과 곡 목록 [{'title','artist','id'}]."""
    return melon_keyword(query, timeout)["songs"]


def itunes_artists(query, timeout=ITUNES_TIMEOUT, limit=10):
    """iTunes 검색 결과의 가수 이름들 (한글 가수 -> 영문 표기 별칭용)."""
    rows = itunes_search(query, timeout=timeout, limit=limit)
    out = []
    for r in rows:
        if r["artist"] and r["artist"] not in out:
            out.append(r["artist"])
    return out


def itunes_search(query, timeout=ITUNES_TIMEOUT, limit=8):
    """iTunes 검색 — 영문 곡명·가수 표기를 얻는 용도 (country=US에서 한국곡도 나온다)."""
    r = requests.get(
        ITUNES_URL,
        params={"term": query, "country": "US", "entity": "song", "limit": limit},
        headers={"User-Agent": UA},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise IOError("itunes http %s" % r.status_code)
    data = r.json()
    rows = []
    for x in data.get("results") or []:
        title = str(x.get("trackName") or "").strip()
        artist = str(x.get("artistName") or "").strip()
        if not title or not artist:
            continue
        rows.append({"title": _clean(title), "artist": artist})
    return rows


# ------------------------------------------------------- 가수 이름 별칭
# iTunes/멜론 검색 결과에서 그대로 확인한 표기 쌍 (2026-12-08 실HTTP).
# 네트워크 조회가 실패해도 동명곡 선택이 흔들리지 않도록 먼저 본다.
ARTIST_ALIAS_TABLE = {
    "아이유": ["IU"],
    "iu": ["아이유"],
    "윤하": ["Younha"],
    "younha": ["윤하"],
    "잔나비": ["JANNABI"],
    "jannabi": ["잔나비"],
    "버스커버스커": ["Busker Busker"],
    "buskerbusker": ["버스커 버스커", "버스커버스커"],
}

_ALIAS_CACHE = {}


def artist_aliases(name):
    """가수 이름의 다른 표기 (아이유 <-> IU <-> (IU)).

    - 괄호 표기: '아이유(IU)' -> 'IU'
    - iTunes(한글 -> 영문): '아이유' -> 'IU'
    - 멜론 아티스트 검색(영문 -> 한글): 'IU' -> '아이유'
    각 소스는 실패해도 조용히 넘어간다 (보정은 있으면 좋은 것).
    """
    key = norm(name)
    if not key:
        return []
    if key in _ALIAS_CACHE:
        return _ALIAS_CACHE[key]
    out = []

    def add(v):
        v = (v or "").strip()
        if v and norm(v) and norm(v) != key and v not in out:
            out.append(v)

    for v in ARTIST_ALIAS_TABLE.get(key, ()):
        add(v)

    for g in re.findall(r"[([]([^)]]*)[)]]", name or ""):
        add(g)
        # '아이유(IU)' 안의 괄호를 뺀 본체
    add(re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*", "", name or ""))

    # 한글 가수 -> 영문 표기 (iTunes). 영문 가수는 이 방향이 필요 없다.
    if len(out) < 2 and not ARTIST_ALIAS_TABLE.get(key) and re.search(r"[가-힣]", name or ""):
        try:
            for a in itunes_artists(name):
                add(a)
                break
        except Exception:  # noqa: BLE001
            pass
    if not re.search(r"[가-힣]", name or ""):
        try:
            for a in melon_keyword(name)["artists"]:
                add(a)
                break
        except Exception:  # noqa: BLE001
            pass
    _ALIAS_CACHE[key] = out[:6]
    return _ALIAS_CACHE[key]


# ------------------------------------------------------------------ 선택

def title_sim(q, cand):
    """제목 유사도 0~1.

    완전 일치 > 괄호 속 약칭 일치 > 앞부분 일치(잘린 제목) > 부분 포함 > 편집 거리.
    """
    nq, nc = norm(q), norm(cand)
    if not nq or not nc:
        return 0.0
    if nq == nc:
        return 1.0
    for g in _paren_forms(cand):
        if g and (g == nq or (len(nq) >= 3 and (nq in g or g in nq))):
            return 0.97
    short, long_ = (nq, nc) if len(nq) <= len(nc) else (nc, nq)
    if len(short) >= 3 and (nc.startswith(nq) or nq.startswith(nc)):
        return round(0.80 + 0.14 * (len(short) / float(len(long_))), 3)
    if len(short) >= 4 and (nq in nc or nc in nq):
        return round(0.70 + 0.14 * (len(short) / float(len(long_))), 3)
    return round(_ratio(nq, nc) * 0.82, 3)


def artist_sim(q, cand):
    """가수 유사도 0~1 (표기 차이 '아이유(IU)' <-> 'IU' 포함)."""
    nq, nc = norm(q), norm(cand)
    if not nq or not nc:
        return 0.0
    if nq == nc:
        return 1.0
    if nq in nc or nc in nq:
        return 0.86
    for g in _paren_forms(cand):
        if g and (g == nq or nq in g or g in nq):
            return 0.9
    lq, lc = norm_loose(q), norm_loose(cand)
    if lq and lc and (lq == lc or lq in lc or lc in lq):
        return 0.82
    return round(_ratio(nq, nc) * 0.55, 3)


def interpretations(artist, title):
    """신청곡 문자열을 여러 해석으로 펼친다. [(artist, title, via)] — 확실한 순서."""
    out = []
    seen = set()

    def add(a, t, via):
        a = re.sub(r"\s+", " ", (a or "").strip())
        t = re.sub(r"\s+", " ", (t or "").strip())
        if not t:
            return
        key = (norm(a), norm(t))
        if key in seen:
            return
        seen.add(key)
        out.append((a, t, via))

    add(artist, title, "direct")
    if artist:
        add(title, artist, "swap")

    # 줄임말 (제목·가수 어느 쪽에 들어와도)
    for text in (title, artist):
        pair = expand_abbrev(text)
        if pair:
            add(pair[0], pair[1], "abbrev")

    # 구분자 없이 '제목 가수' / '가수 제목' 으로 붙여 쓴 경우
    toks = [t for t in re.split(r"\s+", (title or "").strip()) if t and t]
    if 2 <= len(toks) <= 4:
        # '좋은 날 아이유' -> 가수 '아이유' / 제목 '좋은 날'
        add(toks[-1], " ".join(toks[:-1]), "split_last")
        # '아이유 좋은 날' -> 가수 '아이유' / 제목 '좋은 날'
        add(toks[0], " ".join(toks[1:]), "split_first")
        if len(toks) >= 3:
            add(" ".join(toks[-2:]), " ".join(toks[:-2]), "split_last2")
    return out[:6]


def _already(hits, row):
    return any(h and str(h.get("no")) == str(row.get("no")) for h in hits)


VIA_PENALTY = {"swap": 0.10, "split_last": 0.20, "split_last2": 0.24, "split_first": 0.24}


def best_row(rows, wants, src, aliases=None, bias=None):
    """검색 결과에서 가장 그럴듯한 한 곡을 고른다.

    wants: [(artist, title, via)] — score = 0.72*제목유사도 + 0.28*가수유사도
    aliases: 요청 가수의 다른 표기 ('IU' <-> '아이유')
    반환: (row, via, score, artist_ok) | None
    """
    scored = []
    for r in rows:
        if not r.get("no") or not r.get("title"):
            continue
        best = (0.0, None, False)
        for a, t, via in wants:
            ts = title_sim(t, r["title"])
            if ts < 0.55:
                continue
            if a:
                asim = artist_sim(a, r.get("artist"))
                for al in (aliases or ()):
                    asim = max(asim, artist_sim(al, r.get("artist")))
                ok = asim >= 0.75
            else:
                asim, ok = 0.6, True          # 가수 미상이면 중립
            s = ts * 0.72 + asim * 0.28
            if ts >= 0.97:                    # 제목이 사실상 같으면 가중
                s += 0.04
            s -= VIA_PENALTY.get(via, 0.0)    # '가수/제목 반전'·'붙여쓰기 추측'은 뒤로
            if bias:                          # 다른 노래방에서 찾은 곡과 일치하면 가중
                if norm(r["title"]) == norm(bias[1]):
                    s += 0.05
                if bias[0] and artist_sim(bias[0], r.get("artist")) >= 0.8:
                    s += 0.02
            if s > best[0]:
                best = (s, via, ok)
        if best[0] > 0:
            scored.append((best[0], r, best[1], best[2]))
    if not scored:
        return None
    scored.sort(key=lambda x: (-x[0], -len(norm(x[1]["title"]))))
    top_s, top_r, top_via, top_ok = scored[0]

    # 제목이 사실상 같은(0.97 이상) 항목이 여럿이면 가장 완전한 제목을 쓴다
    same = [x for x in scored if x[0] >= top_s - 0.03 and title_sim_hit(x[1], wants)]
    if same:
        same.sort(key=lambda x: (not x[3], -len(norm(x[1]["title"])), -x[0]))
        top_s, top_r, top_via, top_ok = same[0]

    # 같은 제목에 가수만 다른 곡이 있으면, 가수가 맞는 쪽을 고른다
    if not top_ok:
        for s, r, via, ok in scored:
            if ok and title_sim_hit(r, wants):
                top_s, top_r, top_via, top_ok = s, r, via, ok
                break
    # 제목이 같은 곡이 여럿인데 어느 쪽 가수도 확인되지 않으면 고르지 않는다
    if not top_ok and any(a for a, _, _ in wants):
        rivals = set()
        for s, r, via, ok in scored:
            if title_sim_hit(r, wants):
                rivals.add(norm(r.get("artist")) or "?")
        if len(rivals) > 1:
            return None

    ts = max(title_sim(t, top_r["title"]) for _, t, _ in wants)
    asim = 0.6
    for a, _, _ in wants:
        if not a:
            continue
        v = artist_sim(a, top_r.get("artist"))
        for al in (aliases or ()):
            v = max(v, artist_sim(al, top_r.get("artist")))
        asim = max(asim, v)

    # 수락 기준: 제목이 사실상 같거나, 제목이 충분히 가깜고 가수가 맞아야 한다
    asked_artist = any(a for a, _, _ in wants)
    if asked_artist:
        if ts < 0.9 and not (ts >= 0.62 and asim >= 0.78):
            return None
        if ts < 0.9 and not top_ok:
            return None
    else:
        if ts < 0.62:
            return None

    # 다른 곡이 비등하게 높으면 번호를 단정하지 않는다
    for s, r, _, _ in scored[1:]:
        if norm(r["title"]) == norm(top_r["title"]):
            continue
        if s >= top_s - 0.02:
            return None
    return dict(top_r, src=src), top_via, round(top_s, 3), top_ok


def title_sim_hit(row, wants):
    return max(title_sim(t, row["title"]) for _, t, _ in wants) >= 0.97


def pick(rows, artist, title, hint=""):
    """(구버전 호환) 제목 완전 일치 기준 선택."""
    nt = norm(title)
    na = norm(artist)
    if not nt:
        return None
    exact = [r for r in rows if norm(r["title"]) == nt]
    if not exact:
        return None
    if na:
        for r in exact:
            ra = norm(r["artist"])
            if ra and (ra == na or na in ra or ra in na):
                return dict(r, artist_ok=True, via="artist", doubt=False)
    nh = norm_loose(hint)
    if nh:
        for r in exact:
            ra = norm(r["artist"])
            if ra and (ra in nh or norm_loose(r["artist"]) in norm_loose(hint)):
                return dict(r, artist_ok=True, via="hint", doubt=False)
    artists = {norm(r["artist"]) for r in exact if norm(r["artist"])}
    if len(artists) == 1:
        return dict(exact[0], artist_ok=False, via="unique", doubt=False)
    return None


def _credits(row):
    def parts(v):
        return {norm(p) for p in re.split(r"[,/]", v or "") if norm(p)}
    return parts(row.get("composer")), parts(row.get("lyricist"))


def bridge_by_credit(tj_rows, tj_manana, ky_hit, title):
    """아티스트 표기가 달라도 같은 곡임을 확인한다 (예: 금영 '아이유' <-> 태진 'IU')."""
    if not ky_hit or not tj_rows:
        return None
    kc, kl = _credits(ky_hit)
    if not kc and not kl:
        return None
    nt = norm(title)
    matches = []
    for r in tj_manana:
        if norm(r["title"]) != nt:
            continue
        rc, rl = _credits(r)
        if (kc and rc == kc) or (kl and rl == kl):
            matches.append(r)
    numbers = {r["no"] for r in matches}
    if len(numbers) != 1:
        return None
    no = numbers.pop()
    for r in tj_rows:
        if str(r["no"]) == str(no) and norm(r["title"]) == nt:
            return dict(r, artist_ok=False, via="credit", doubt=False)
    return None


def _search_all(search_fn, forms):
    """검색어 후보를 모두 시도해 결과를 합친다 (번호 기준 중복 제거). (rows, error)."""
    merged, seen, err = [], set(), None
    for q in forms:
        try:
            rows = search_fn(q)
        except Exception as e:  # noqa: BLE001
            err = "%s: %s" % (type(e).__name__, e)
            continue
        for r in rows:
            key = str(r.get("no"))
            if key in seen:
                continue
            seen.add(key)
            merged.append(r)
    return merged, err


def _queries(wants, extra=()):
    """해석 목록 -> 검색어 문자열 (제목, 공백 제거 제목)."""
    out = []
    for _, t, _ in wants:
        for q in (t, re.sub(r"\s+", "", t)):
            if q and q not in out:
                out.append(q)
    for q in extra:
        if q and q not in out:
            out.append(q)
    return out[:8]


def _run_parallel(jobs, wait):
    """[(name, fn)] 을 동시에 돌리고 {name: 결과 or 예외} 반환."""
    box = {}

    def wrap(name, fn):
        try:
            box[name] = fn()
        except Exception as e:  # noqa: BLE001
            box[name] = e

    threads = []
    for name, fn in jobs:
        th = threading.Thread(target=wrap, args=(name, fn), daemon=True)
        th.start()
        threads.append(th)
    for th in threads:
        th.join(wait)
    return box


def _search_tj(queries):
    rows, err = _search_all(tj_search, queries)
    return rows, err


def _search_manana(queries):
    rows, err = _search_all(manana_search, queries)
    return rows, err


def _prefix_queries(title, artist=""):
    """긴 제목의 앞부분만으로 다시 찾기 (노래방 DB에 잘려 등록된 제목·검색어 제한 대비)."""
    out = []
    nt = re.sub(r"\s+", "", title or "")
    for n in (8, 12, 16, 22, 30):          # 노래방 DB에 잘려 등록된 제목은 짧은 앞부분으로만 걸린다
        if n < len(nt):
            q = nt[:n]
            if q not in out:
                out.append(q)
    toks = [t for t in re.split(r"\s+", title or "") if t]
    for k in (2, 3):
        if len(toks) > k:
            q = " ".join(toks[:k])
            if q not in out:
                out.append(q)
    return out[:5]


def _search_pairs(pairs, wait):
    """[(tag, fn, query)] 를 동시에 돌린다. {tag: [(query, rows|예외)]}."""
    box = {}

    def wrap(tag, fn, q):
        try:
            box.setdefault(tag, []).append((q, fn(q)))
        except Exception as e:  # noqa: BLE001
            box.setdefault(tag, []).append((q, e))

    threads = [threading.Thread(target=wrap, args=p, daemon=True) for p in pairs]
    for th in threads:
        th.start()
    for th in threads:
        th.join(wait)
    return box


def _merge(box, tag):
    """{tag: [(query, rows|예외)]} -> (rows, error)."""
    rows, err, seen = [], None, set()
    for q, res in box.get(tag) or []:
        if isinstance(res, Exception):
            err = "%s: %s" % (type(res).__name__, res)
            continue
        for r in res:
            key = str(r.get("no"))
            if key in seen:
                continue
            seen.add(key)
            rows.append(r)
    return rows, err


def canonical_from_web(wants):
    """멜론 키워드 검색에서 정식 곡명·가수를 찾는다 (실HTTP 검증 경로).

    - 멜론은 한국 곡명·가수 표기가 그대로 나오고 띄어쓰기도 정확하다.
    - 긴 제목은 키워드 검색이 결과를 못 주므로 앞부분으로도 시험한다.
    반환: {"title","artist","source","alternates"} | None
    """
    seeds = []
    for a, t, _ in wants:
        for q in (t, ("%s %s" % (t, a)).strip() if a else ""):
            if q and q not in seeds:
                seeds.append(q)
    for a, t, _ in wants[:2]:
        for q in _prefix_queries(t, a)[:2]:
            if q and q not in seeds:
                seeds.append(q)
    if not seeds:
        return None

    def canon_score(r):
        """후보 곡이 입력 제목을 얼마나 덮는지 + 가수가 맞는지."""
        nc = norm(r["title"])
        best = 0.0
        for a, t, _ in wants:
            nq = norm(t)
            if not nq or not nc:
                continue
            s = 0.35 + 0.65 * _coverage(nq, nc)
            if len(nc) < len(nq) * 0.6:      # 훨씬 짧은 제목은 다른 곡일 가능성이 크다
                s -= 0.15
            if a:
                s += 0.22 * artist_sim(a, r.get("artist"))
            for al in (aliases or ()):
                if a and artist_sim(al, r.get("artist")) >= 0.8:
                    s += 0.06
            best = max(best, s)
        return best

    # 가수 별칭은 여기서 네트워크로 더 부르지 않는다 (resolve가 따로 병렬로 구한다)
    aliases = []
    for a, _, _ in wants:
        if a:
            aliases = [g for g in re.findall(r"[([]([^)]]*)[)]]", a) if g]
            break

    last_rows = []
    best, best_s, tried = None, 0.0, 0
    for q in seeds[:6]:
        tried += 1
        if best_s >= 0.9 or (tried > 4 and best_s >= 0.78):
            break
        try:
            rows = melon_search(q)
        except Exception:  # noqa: BLE001
            continue
        last_rows = rows
        for r in rows:
            s = canon_score(r)
            if s > best_s:
                best, best_s = r, s
    if not best or best_s < 0.78:
        return None
    return {
        "title": plain_title(best["title"]),
        "artist": best["artist"],
        "source": "melon",
        "score": round(best_s, 3),
        "alternates": [(plain_title(r["title"]), r["artist"]) for r in last_rows[:4]],
    }


def resolve(artist, title):
    """신청곡 문자열 -> 정식 곡명·가수 + TJ/금영 번호.

    반환: {
      "tj": {no,title,artist,src,score,via} | None,
      "ky": {...} | None,
      "canon": {"artist","title","source","via","score","same"} | None,
      "wants": [해석한 (가수,제목) 후보],
      "tj_error"/"ky_error": None | "not_found" | "ambiguous" | "error",
      "tj_rows"/"ky_rows", "elapsed_ms"
    }
    """
    started = time.time()
    artist = (artist or "").strip()
    title = (title or "").strip()
    out = {"tj": None, "ky": None, "canon": None,
           "tj_error": None, "ky_error": None, "tj_rows": 0, "ky_rows": 0}
    if not title:
        out["tj_error"] = out["ky_error"] = "no_title"
        out["elapsed_ms"] = 0
        return out

    wants = interpretations(artist, title)
    out["wants"] = [{"artist": a, "title": t, "via": v} for a, t, v in wants]
    queries = _queries(wants)

    # 1단계: TJ·금영을 모든 해석으로 동시에 검색 (검색어마다 스레드 1개)
    pairs = []
    for q in queries:
        pairs.append(("tj", tj_search, q))
        pairs.append(("manana", manana_search, q))
    # 가수 표기 별칭과 외부 정식 곡명도 같은 때에 가져온다
    pairs.append(("alias", lambda q: artist_aliases(artist) if artist else [], ""))
    pairs.append(("web", lambda q: canonical_from_web(wants), ""))
    box = _search_pairs(pairs, 2.8)
    tj_rows, tj_err = _merge(box, "tj")
    man_rows, man_err = _merge(box, "manana")
    aliases = []
    for _, v in box.get("alias") or []:
        if isinstance(v, list):
            aliases = v
            break
    web = None
    for _, v in box.get("web") or []:
        if isinstance(v, dict):
            web = v
            break

    ky_rows = [r for r in man_rows if r["brand"] == "kumyoung"]
    tj_mirror = [r for r in man_rows if r["brand"] == "tj"]

    tj_hit = best_row(tj_rows + tj_mirror, wants, "tjmedia", aliases)
    ky_hit = best_row(ky_rows, wants, "manana", aliases)
    # 두 곳이 같은 곡을 가리키면 그 곡을, 서로 다른 곡이면 점수가 높은 쪽 기준으로 다시 고른다
    if tj_hit and ky_hit and norm(tj_hit[0]["title"]) != norm(ky_hit[0]["title"]):
        pick_first = tj_hit if tj_hit[2] >= ky_hit[2] else ky_hit
        bias = (pick_first[0].get("artist") or "", pick_first[0]["title"])
        tj_hit = best_row(tj_rows + tj_mirror, wants, "tjmedia", aliases, bias)
        ky_hit = best_row(ky_rows, wants, "manana", aliases, bias)

    # 한쪽에서 찾은 곡의 가수·제목을 힌트로 반대쪽도 찾아 본다
    if tj_hit is None and ky_hit:
        wants_c = wants + [(ky_hit[0].get("artist") or "", ky_hit[0]["title"], "cross")]
        tj_hit = best_row(tj_rows + tj_mirror, wants_c, "tjmedia", aliases)
    if ky_hit is None and tj_hit:
        wants_c = wants + [(tj_hit[0].get("artist") or "", tj_hit[0]["title"], "cross")]
        ky_hit = best_row(ky_rows, wants_c, "manana", aliases)

    # 2단계: 외부에서 정식 곡명을 얻었으면 그 이름으로 한 번 더
    #        (긴 제목 오타·잘림, 줄임말처럼 검색 DB에 그대로 없는 경우)
    if web and (tj_hit is None or ky_hit is None) and time.time() - started < 3.0:
        # 정식 곡명만 기준으로 삼는다 (원래 입력의 추측 해석은 배제 — 엉뚱한 곡 방지)
        cw = [(web.get("artist") or "", web["title"], "canon"),
              ("", web["title"], "canon")]
        cq = []
        for _, t, _ in cw:
            for q in (t, re.sub(r"\s+", "", t)):
                if q and q not in cq:
                    cq.append(q)
        cq += _prefix_queries(web["title"])
        pairs2 = []
        for q in cq[:6]:
            pairs2.append(("tj", tj_search, q))
            pairs2.append(("manana", manana_search, q))
        box2 = _search_pairs(pairs2, 2.2)
        r2, e2 = _merge(box2, "tj")
        tj_rows += r2
        tj_err = tj_err or e2
        r2, e2 = _merge(box2, "manana")
        man_rows += r2
        man_err = man_err or e2
        ky_rows = [r for r in man_rows if r["brand"] == "kumyoung"]
        tj_mirror = [r for r in man_rows if r["brand"] == "tj"]
        tj_hit = tj_hit or best_row(tj_rows + tj_mirror, cw, "tjmedia", aliases)
        ky_hit = ky_hit or best_row(ky_rows, cw, "manana", aliases)

    # 3단계: 금영 미러에 없으면 공식 페이지로 한 번 더 (시간이 남을 때만)
    ky_src = "manana"
    if (ky_hit is None and tj_hit is not None and time.time() - started < 2.0):
        rows, err = _search_all(lambda q: ky_search_official(q, timeout=2.2), queries[-1:])
        man_err = man_err or err
        if rows:
            ky_rows += rows
            ky_src = "kysing"
            ky_hit = best_row(ky_rows, wants, "kysing", aliases)

    out["tj_rows"] = len(tj_rows)
    out["ky_rows"] = len(ky_rows)

    if tj_hit:
        row, via, score, _ = tj_hit
        row.pop("brand", None)
        row.update(src="tjmedia", via=via, score=score)
        out["tj"] = row
    if ky_hit:
        row, via, score, _ = ky_hit
        row.pop("brand", None)
        row.update(src=ky_src, via=via, score=score)
        out["ky"] = row

    # 정식 곡명: 멜론(띄어쓰기·표기 정확) > 곡번호를 찾은 DB 순
    hit = out["tj"] or out["ky"]
    if hit:
        c_title = plain_title(hit.get("title") or title)
        c_artist = hit.get("artist") or artist
        c_source = hit["src"]
        if web and web.get("title") and title_sim(web["title"], c_title) >= 0.9:
            c_title = web["title"]
            c_source = web.get("source") or c_source
            if web.get("artist") and (not c_artist or
                                      artist_sim(web["artist"], c_artist) >= 0.8):
                c_artist = web["artist"]
        out["canon"] = {
            "artist": plain_artist(c_artist),
            "title": plain_title(c_title),
            "source": c_source,
            "via": hit.get("via"),
            "score": hit.get("score"),
        }
        out["canon"]["same"] = bool(
            norm(out["canon"]["title"]) == norm(title) and
            (not artist or artist_sim(artist, out["canon"]["artist"]) >= 0.86))
    elif web:
        out["canon"] = {
            "artist": web.get("artist") or "",
            "title": web.get("title") or "",
            "source": web.get("source"),
            "via": "web",
            "score": None,
            "unverified": True,          # 정식 곡명은 찾았지만 노래방 번호는 없음
        }

    if out["tj"] is None:
        out["tj_error"] = "ambiguous" if any(
            title_sim(t, r["title"]) >= 0.9 for r in tj_rows for _, t, _ in wants
        ) else ("not_found" if not tj_err else "error")
    if out["ky"] is None:
        out["ky_error"] = "ambiguous" if any(
            title_sim(t, r["title"]) >= 0.9 for r in ky_rows for _, t, _ in wants
        ) else ("not_found" if not man_err else "error")

    out["elapsed_ms"] = int((time.time() - started) * 1000)
    return out


def lookup(artist, title):
    """(하위 호환) resolve 결과에서 예전 키 이름을 유지한다."""
    return resolve(artist, title)


def lookup_cache_key(artist, title):
    return "%s|%s" % (norm(artist), norm(title))


if __name__ == "__main__":  # 수동 확인용
    import sys

    for arg in sys.argv[1:]:
        if " - " in arg:
            a, t = arg.split(" - ", 1)
        else:
            a, t = "", arg
        res = resolve(a.strip(), t.strip())
        print(json.dumps({"q": arg, **res}, ensure_ascii=False, indent=1))
