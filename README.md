# 치지직 리모컨 (chzzk-live-deck)

치지직 채널 **화니0507**의 방송 상태·채팅·신청곡을 한 화면에서 다루는 리모컨입니다.
이 저장소는 **피클 앱 없이도 돌아가는 독립 웹 서버**와, 그 웹 화면을 띄우는 **독립 안드로이드 APK**를 함께 담고 있습니다.

- 웹: Flask + SQLite (`server.py` → `app.py`의 `/api/...` 라우트)
- 앱: Java WebView APK (`android-app/`), GitHub Actions가 자동 빌드

```
.
├── server.py            # 독립 웹 서버 진입점 (/ 와 /healthz, app.py를 그대로 사용)
├── app.py               # 라우트/DB 로직 (미니앱 원본 그대로)
├── chzzk.py             # 치지직 라이브 상태·채팅 WebSocket
├── karaoke.py           # TJ/금영 노래방 번호 조회
├── lyrics.py            # 가사 조회
├── index.html           # 리모컨 화면 (서버가 / 에서 서빙)
├── requirements.txt · Procfile · render.yaml · Dockerfile
├── android-app/         # 독립 WebView APK (MinSDK 24 / TargetSDK 34)
└── .github/workflows/build-apk.yml   # APK 자동 빌드 + Release 업로드
```

## 1. 웹 서버 실행

```bash
pip install -r requirements.txt
python server.py                     # http://localhost:8000  (개발용)
# 운영용 (워커 1개 고정 — SQLite와 프로세스 내 캐시를 함께 쓰기 때문)
gunicorn server:app --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:8000
```

확인:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8000/            # 200, 리모컨 화면
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8000/api/load    # 200, 초기 데이터
```

환경변수

| 이름 | 기본값 | 설명 |
| --- | --- | --- |
| `PORT` | `8000` | 수신 포트 |
| `DATA_DIR` | `./data` | SQLite(`chzzk.db`) 저장 폴더 |

## 2. 웹 호스팅 (Render 무료 플랜)

가장 빠른 길: **[Render에 이 저장소로 배포하기](https://render.com/deploy?repo=https://github.com/bjhwan1227-ops/chzzk-live-deck)**
(Render 계정으로 로그인 → Apply). `render.yaml`이 그대로 적용되고, 끝나면 `https://<서비스이름>.onrender.com` 주소가 나옵니다.

직접 만들려면:

1. https://render.com → **New → Blueprint** → 이 저장소 선택 (또는 New → Web Service).
2. 저장소에 있는 `render.yaml`이 그대로 적용됩니다. 없이 만들 경우:
   - Build: `pip install -r requirements.txt`
   - Start: `gunicorn server:app --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT`
   - Health check path: `/healthz`
3. 배포가 끝나면 나오는 주소(`https://<서비스이름>.onrender.com`)를 `android-app/app/build.gradle`의 `DEFAULT_SERVER_URL`에 넣고 푸시하면 APK에 기본 주소로 심깁니다(현재 값: `https://chzzk-live-deck.onrender.com`).

> 무료 플랜은 파일 시스템이 임시입니다. 재배포·재시작 때 SQLite(신청곡·채팅 기록)와 캐시가 초기화됩니다.
> 기록을 계속 남기려면 유료 플랜 + 디스크(`/opt/render/project/src/data` → `DATA_DIR`)를 붙이세요.
> 무료 플랜은 15분 미사용 시 잠들고, 첫 요청에서 깨어나는 데 30초쯤 걸릴 수 있습니다.

**잠들지 않게 하기**: `.github/workflows/keep-alive.yml`이 10분마다 `/healthz`를 호출합니다(수동 실행은 Actions 탭 → Keep Render awake → Run workflow).
**피클 미니앱과 같은 대기열**: 피클 미니앱(`화니0507 방송 리모컨`)의 `app.py`는 자체 DB 없이 이 서버의 `/api/...`를 그대로 중계합니다. 그래서 미니앱·APK·PC 화면이 같은 신청곡·채팅·가사 상태를 봅니다(원본은 이 서버의 SQLite 하나).
> ⚠️ 미니앱 원본 폴더(`apps/chzzk-live-deck/app.py`)는 **중계 전용**이고, 이 저장소의 `app.py`는 **서버 본체**입니다. 서로 바꿔 올리지 마세요.

Docker를 쓰는 곳이라면 `Dockerfile`로 바로 띄울 수 있습니다.

## 3. APK 설치

- 최신 빌드(고정 링크): https://github.com/bjhwan1227-ops/chzzk-live-deck/releases/download/apk-latest/chzzk-live-deck.apk
- 릴리스 페이지: https://github.com/bjhwan1227-ops/chzzk-live-deck/releases
- 워크플로 실행 기록별 산출물: https://github.com/bjhwan1227-ops/chzzk-live-deck/actions/workflows/build-apk.yml

`main`에 푸시할 때마다 GitHub Actions가 APK(`chzzk-live-deck.apk`)를 만들어
**고정 태그 `apk-latest` 릴리스**와 워크플로 산출물(artifact)에 올립니다. 위 링크는 항상 최신 APK입니다.

### 서명 키 (v1.4부터 고정)

v1.3까지는 빌드 러너가 매번 새 debug 키를 만들어 서명해서, 새 APK를 받으면 기존 앱을 지우고 다시 깔아야 했습니다.
v1.4부터는 **항상 같은 고정 키**로 서명합니다.

- 키스토어는 공개 저장소에 올리지 않고, GitHub Actions **저장소 시크릿**에 base64로만 보관합니다.
  (`ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`) 
- 워크플로가 시크릿을 `$RUNNER_TEMP/chzzk-release.jks`로 복원하고, `android-app/app/build.gradle`이
  `CHZZK_KEYSTORE` / `CHZZK_KEYSTORE_PASSWORD` / `CHZZK_KEY_ALIAS` 환경변수로 받아 서명합니다.
- 빌드 마지막 단계에서 `apksigner`로 인증서 지문을 확인하고, 고정 키 지문
  `E9:75:2A:E1:1E:69:50:44:E1:2D:26:E2:11:A1:3F:E9:B8:3C:6A:08:3B:EE:4A:F1:DF:B9:45:D4:CF:C6:DC:C6`
  과 다르면 빌드를 실패시킵니다(다른 키로 서명된 APK이 올라가지 않게).
- 로컬에서 같은 키로 빌드하려면 `android-app/keystore/chzzk-release.jks`를 두고
  `CHZZK_KEYSTORE_PASSWORD` 환경변수를 지정합니다(이 경로는 `.gitignore`에 있어 커밋되지 않습니다).
- **v1.3 이하 버전을 설치한 기기는 서명이 달라 v1.4를 덮어쓸 수 없습니다.** v1.4는 한 번만 삭제 후 재설치하면,
  v1.5부터는 삭제 없이 업데이트됩니다.

### 앱 사용법

1. 앱을 열면 기본 주소(`https://chzzk-live-deck.onrender.com`)의 리모컨 화면이 바로 뜹니다.
   무료 플랜은 잠들어 있으면 첫 접속에 30초쯤 걸릴 수 있습니다.
2. 서버 주소 변경: 화면 **왼쪽 가장자리의 ⚙ 핸들** 누르기 (입력 화면이 뜨면 `https://<호스팅주소>`를 넣고 **저장하고 열기**).
3. 새로고침: **⚙ 길게 누르기**.
4. ⚙ 옮기기: 핸들을 **끌어서** 웹 버튼이 없는 곳으로 올길 수 있습니다(손을 때면 가까운 좌·우 가장자리에 붙고 위치는 저장됩니다).
5. 뛰로가기: 화면 안에서 뒤로 갈 수 있으면 이동, 아니면 앱 종료. 조작 중 화면이 꺼지지 않습니다.

> **⚙ 를 왼쪽 가장자리에 두는 이유 (v1.3)** — 웹 헤더 오른쪽에는 `AUTO`·테마·새로고침 버튼이,
> 그 바로 아래에는 `완료·거절` 버튼이 붙어 있어서, 오른쪽 위에 둔 ⚙ 가 그 터치를 가로쳤습니다.
> 지금은 헤더·푸터·각 행 버튼이 없는 왼쪽 가장자리(세로 28×68dp 탭, 투명도 34%)에 있고,
> 기본 세로 위치는 채팅 영역 아래쪽(화면 높이의 0.88)입니다. 웹 화면을 고칠 때는
> **왼쪽 가장자리 28×68dp 자리(신청곡 행과 채팅 영역 왼쪽 아래)에 버튼을 두지 마세요**(⚙ 자리).

### 왜 "앱을 다시 안 깔아도" 되나

APK는 화면을 그리지 않고 **서버 URL을 WebView로 띄우는 껍데기**입니다.
서버 코드를 고쳐 배포하면 앱은 다음 실행(또는 새로고침)에서 새 화면을 받습니다.
호스팅 주소가 바뀌면 앱에서 ⚙ 로 주소만 바꾸면 되고, 재설치가 필요 없습니다.
APK에는 기본 주소(`https://chzzk-live-deck.onrender.com`)가 심겨 있어 최초 실행 때 입력 화면 없이 바로 열립니다.
기본 주소를 바꾸려면 `android-app/app/build.gradle`의 `DEFAULT_SERVER_URL` 값을 바꿔 푸시하면 됩니다
(이미 주소를 저장한 기기에서는 ⚙ 로 바꾸면 되고, 저장값이 우선입니다).

## 4. API

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/` | 리모컨 화면(`index.html`) |
| GET | `/healthz` | 상태 확인 |
| GET | `/api/load` | 초기 데이터(신청곡·거절 사유 등) |
| GET | `/api/poll` | 라이브 상태·채팅·신청곡 갱신(1초 주기 폴링, `poll_ms`). `stream_delay_ms`에 방송 지연(라이브 엣지 + 플레이어 버퍼) 추정값 |
| POST | `/api/request/status` | 신청곡 수락/거절/완료 |
| POST | `/api/request/cancel` | 예약 대기열에서 빼기 |
| POST | `/api/request/lookup` | TJ/금영 번호 조회 |
| POST | `/api/request/lyrics` · GET `/api/lyrics` | 가사 조회 |
| POST | `/api/request/demo` · `/api/request/demo_alert` | 방송 꺼졌을 때 흐름 확인용 샘플 (`demo_alert` kind: donation/subscription/follow/emoji) |
| POST | `/api/chat/send` | 채팅 전송(치지직 인증 연동 전에는 화면 표시만) |
| POST | `/api/session/end` · `/api/clear` | 세션 마무리·정리 |

### 화면 기능 메모 (2026-12-10)

- **신청곡 3개 제한·자동 축소**: 신청곡은 **최대 3건까지만 보이고** 나머지는 목록 안에서 스크롤한다(`#queueScroll`의 max-height를 JS가 앞 3건 높이로 계산). 수락·거절로 1~2건이 되면 덱 높이도 내용에 맞춰 줄고, 0건일 때는 최소 높이(`.queue-empty`)를 지킨다. 3건 이상이면 `body.queue-full`로 덱 상한을 58dvh까지 올리고 채팅은 최소 104px를 유지한다. 예약(수락 후 대기)이 2곡 이상이면 무대 바로 아래에 NEXT·다음 곡을 인라인으로 보여 준다.
- **방송 지연 표시**: `/api/poll`의 `stream_delay_ms`(라이브 엣지 `stream_edge_ms` + 플레이어 버퍼 `stream_hold_ms`)를 헤더에 `지연 ≈N.N초`로 보여 준다. 서버가 1초마다 LL-HLS 플레이리스트를 한 번 읽어 갱신하고 화면은 1초 폴링으로 따라간다. 가사창의 `지연반영` 버튼을 누르면 그만큼 자막을 늦춘다.
- **치지직 이모티콘**: 채팅 패킷 `extras.emojis`(`{emojiId: URL}`)를 저장해 `{:emojiId:}` 토큰을 이미지로 바꾼다. 주소는 https + `pstatic.net`/`naver.com`/`naver.net`만 허용하고 텍스트는 이스케이프한다.
- **코노(코인노래방) 채팅 배경**: 채팅 본문(`.chat-body`) 뒤에 `.kono` 레이어 하나로 **실제 1~2인 코인노래방 부스 안**을 그린다 (`pointer-events:none; z-index:0`, 말풍선은 z-index 1). 1점 원근의 방 셸(정면 벽 + 좌우 사선 벽 + 천장 + 바닥)을 SVG로 깔고, 정면 벽은 흡음 패드 4×4 격자, 좌우 벽은 원근으로 모이는 세로 루버로 채운다. 천장 몰딩을 따라 마젠타 코브등, 벽 모서리에 세로 LED, 바닥 경계에 시안 LED, 천장 중앙에는 존재감 있게 키운 미러볼(8.6cqw, 광택·후광)과 벽면에 천천히 회전하는 색망울. 정면 벽에는 노래방 TV(곡번호·잔여곡 표시 + 하단 2줄 가사), 그 아래 **원목 선반** 위에 나란히 **TJ 스타일 반주기**(TJ 로고·곡번호 LED 1580·우선예약 표시 · 예약/취소/시작/반주 버튼 · 마이크 단자 2개)와 **동전 투입기**(COIN · 코인 슬롯 · 500원 스티커 · 빨강/초록 7세그먼트 잔여곡 · 동전 반환구), 양옆 벽걸이 스피커, 왼쪽 벽에는 **벽의 원근에 맞춘 사다리꼴 방음 출입문**(clip-path, 유리창 복도 불빛·5번방·사용중 표찰·손잡이·문밑 불빛). 아래에는 와인레드 인조가죽 소파(쿠션 3칸)와 **원형 테이블**(상판·기둥·받침 + 음료캔·컵·리모컨·휴지), 벽에는 네온 "노래방" 사인. 가구·글자는 컨테이너 쿼리(`cqw`, 반주기·동전 투입기 내부는 `cqh`)로 패널 크기에 맞춰 스케일하고, 채팅 높이가 170px 미만(완료·거절 펼침)이면 가구를 숨기고 TV만 남긴다. 라이트 테마는 베이지 벽·원목 바닥·레드 소파의 밝은 방으로 바꾼다. `prefers-reduced-motion`에서는 회전·영상 모션만 멈춘다.
- **채팅 글자 검은 윤곽선**: 코노 조명 위에서도 글자가 선명하도록 본문·닉네임·알림카드 금액/메시지·시간에 8방향 1px `text-shadow` 윤곽선(`--ol`)과 4px 소프트 섀도(`--ol-soft`)를 준다. 라이트 테마는 같은 목적의 흰 윤곽선. 말풍선에는 얇은 유리판 한 겹(`--msg-veil`, 다크 `rgba(9,7,15,.42)`)과 1px 헤어라인(`outline`, 레이아웃 영향 없음)을 더했다.
- **앵무새 애니메이션 (2026-12-10 개편)**: 채팅 영역 가운데 아래에 노랑왕관앵무(코카티엘) SVG를 폭 `clamp(132px, 42vmin, 200px)`로 띄운다. 채팅 말풍선(z-index 1)보다 뒤(z-index 0)에 `opacity .52` 워터마크로 서서, **골드 프레임 선글라스**를 쓰고 **한쪽 날개로 코노 마이크(은색 그릴 + 핑크 링 + 크롬 자루)**를 쥔 채 좌우 스웨이 + 통통 바운스(1.3s)·머리 까딱·볏 흔들림·날개 펄럭임(4°↔40°, .65s)·마이크 든 날개 스웨이(±5°)·부리 벌리기(.65s)로 노래하고, 음표 ♪♫ 4개가 떠오른다. **날개는 정확히 두 장**이다. 왼쪽 날개는 몸통 뒤에서 어깨(74,128)를 축으로 펄럭이고, 오른쪽 날개는 어깨(126,132)에서 바깥으로 내려왔다가 안쪽으로 말려 **자루를 감싸 쥔 날개 끝(주먹·엄지·손가락 주름)**으로 마이크를 든다(마이크도 같은 그룹 안에 있어 날개와 함께 움직인다). 어느 각도로 펄럭여도 어깨가 몸 밖으로 삐져나오지 않는다. 날개는 깃 끝 두 갈래가 있는 실루엣 + 흰 날개띠. (라이트 테마는 `opacity .5` + `filter:brightness(.58)`.) 모션은 `transform`/`opacity`만 써서 60fps를 유지하고, `prefers-reduced-motion`에서도 앵무새 애니메이션은 계속 돈다. 앵무새 켜기/끄기는 채팅 **본문 맨 위 오른쪽 구석의 동그란 🐦 버튼**이며 상태는 localStorage에 저장되고, 방송이 꺼져 있어도 켜져 있으면 보인다.
- **완료·거절 펼침 레이아웃**: 노래를 재생 중이고 예약이 여러 곡 쌓인 상태에서 `완료·거절`을 펼쳐도 목록이 잘리지 않는다. 펼친 동안에는 신청곡 덱이 남는 높이를 먼저 갖고(`flex:1 1 auto`), 대기 목록이 그 안에서 줄어들며, 완료·거절 목록은 자기 높이(최대 96px, 짧은 화면 84px)를 지킨 뒤 자체 스크롤한다. 채팅은 최소 높이만 남고, 화면 높이가 700px 미만이면 앵무새는 펼친 동안 잠시 숨는다.

## 5. 로컬에서 APK 직접 빌드

```bash
cd android-app
gradle assembleDebug          # 또는 Android Studio에서 열기
# 결과: android-app/app/build/outputs/apk/debug/app-debug.apk
```

CI는 JDK 17 + Gradle 8.9 + AGP 8.5.2로 빌드합니다.
