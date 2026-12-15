# 0원 크립토 자동화 — 일주일 테스트 시작 가이드

> 이 문서는 **코딩을 거의 몰라도** 따라 할 수 있게 쓴 순서표입니다.
> 목표: 하루 4번(KST 07:50 / 11:50 / 17:50 / 21:50) 시세·뉴스를 자동으로 모아
> **텔레그램 → X → (선택) 유튜브 쇼츠** 순서로 발행하는 파이프라인을 **한 푼도 안 쓰고** 돌려보는 것.
>
> 처음부터 끝까지 약 **40~60분** (텔레그램만 하면 25분). 유튜브까지 하면 +30분.

---

## 0. 이 폴더에 들어 있는 것

| 파일 | 하는 일 | 돈 |
|---|---|---|
| `collect.py` | 바이낸스 공개 API·공포탐욕지수·RSS에서 시세/뉴스 수집 → `output/latest_raw.json` | 0원 |
| `generate.py` | Gemini(무료 티어)로 텔레그램·X·쇼츠 초안 생성 + **수치 검증·금지어 필터** | 0원 |
| `publish.py` | 텔레그램 봇 / X API / 유튜브 업로드. `--dry-run`으로 미리보기만 가능 | 0원 |
| `.github/workflows/crypto_auto.yml` | GitHub 서버에서 위 3개를 하루 4번 자동 실행 + 버튼 한 번 수동 실행 | 0원 |
| `requirements.txt` | 설치할 패키지 없음(파이썬 표준 라이브러리만 사용) | — |
| `pipeline_plan.md` | 설계 원문(비용·법률·수익화 계산은 여기) | — |
| `sample_*`, `build_shorts.py` | 지난번에 만든 결과물 샘플과 쇼츠 렌더링 스크립트 | — |

**핵심 구조**: 수집(30초) → 초안 생성(20초) → 검증(1초) → 발행. 한 번 실행에 1~2분.

---

## 1. 왜 0원인가 (한도 포함)

| 항목 | 쓰는 것 | 한도·주의 (2026-12 기준, 바뀔 수 있음) |
|---|---|---|
| 수집 | 바이낸스·업비트·CoinGecko 공개 API, RSS | 무료. CoinGecko는 분당 호출 제한 있음 |
| 초안 생성 | Gemini API 무료 등급 (`gemini-2.5-flash`) | 무료 등급은 **분당·일일 요청 한도**가 있음. 하루 4회면 여유. 한도는 Google AI Studio 콘솔에서 확인 |
| 텔레그램 | Bot API | 완전 무료. 메시지 1개 4,096자, 캡션 1,024자 제한 |
| X | API v2 pay-per-use | 신규 가입 시 **$20 크레딧**(+첫 자동충전 매칭 최대 $50). 포스트 1건 $0.015, **링크 포함 포스트는 $0.20** → 링크는 본문에 넣지 않음 |
| 유튜브 | Data API v3 | 무료. 업로드 전용 할당량 100건/일 |
| 서버 | GitHub Actions | **public 저장소 = 무료 무제한**, private = 월 2,000분 (실행 1회 1~2분이라 4회/일이면 월 180분) |

→ **월 0원**으로 4회/일 발행 + 쇼츠까지 가능. 유일한 변수는 X(크레딧 소진 후).

---

## 2. 준비물 체크리스트

- [ ] Google 계정 (Gemini·유튜브용)
- [ ] 텔레그램 계정 (휴대폰 앱)
- [ ] GitHub 계정 ([github.com/join](https://github.com/join))
- [ ] X 계정 (선택)
- [ ] 유튜브 채널 (선택)

아래 3~6단계에서 받은 값을 메모해 두세요. 마지막에 GitHub **Secrets**에 그대로 붙입니다.

```
GEMINI_API_KEY      = AIza...
TELEGRAM_BOT_TOKEN  = 1234567890:AAH...
TELEGRAM_CHAT_ID    = -1001234567890
X_API_KEY / X_API_SECRET / X_ACCESS_TOKEN / X_ACCESS_SECRET   (선택)
YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / YOUTUBE_REFRESH_TOKEN  (선택)
```

---

## 3. Gemini API 키 (5분)

1. <https://aistudio.google.com/apikey> 접속 → Google 로그인
2. **Create API key** → 프로젝트 선택(없으면 자동 생성) → **키 복사**
3. 끝. (결제 카드 등록 불필요 — 무료 등급으로 시작)

> 키는 비밀번호와 같습니다. 코드에 붙여넣지 말고 **8단계 Secrets**에만 넣으세요.
> 모델명이 404로 거절되면 GitHub **Variables**에 `GEMINI_MODEL`을 추가해 다른 모델명을 넣으면 됩니다(예: `gemini-2.5-flash-lite`).

---

## 4. 텔레그램 채널 + 봇 (15분) — **가장 쉬우니 1순위**

### 4-1. 채널 만들기
1. 텔레그램 앱 → 오른쪽 위 **연필(새 메시지)** → **새 채널**
2. 이름 예: `코인 한 스푼 테스트` → **비공개** 선택(처음엔 비공개 권장) → 만들기
3. 채널 안에 아무 글이나 하나 올립니다("테스트" 한 줄). *chat_id를 얻으려면 채널에 최소 1개 메시지가 필요합니다.*

### 4-2. 봇 만들기 (@BotFather)
1. 텔레그램 검색창에 `@BotFather` → 대화 시작 → `/newbot`
2. 봇 이름: `코인한스푼봇` / 사용자명: `coinspoon_test_bot` (반드시 `_bot`으로 끝나야 함)
3. **토큰**이 나옵니다: `1234567890:AAH...` → 복사 → 이게 `TELEGRAM_BOT_TOKEN`

### 4-3. 봇을 채널 관리자로 추가 (안 하면 403 오류)
1. 만든 채널 → 채널 이름 탭 → **관리자(Administrators)** → **관리자 추가**
2. 방금 만든 봇 검색 → 추가 → **메시지 게시** 권한 켜짐 확인(기본 켜짐)

### 4-4. chat_id 확인
브라우저 주소창에 (토큰 자리에 4-2의 토큰):
```
https://api.telegram.org/bot<토큰>/getUpdates
```
→ `"chat":{"id":-1001234567890, "title":"코인 한 스푼 테스트" ...}` 에서 **-100으로 시작하는 숫자**가 `TELEGRAM_CHAT_ID`.
비어 있으면: 채널에 메시지를 하나 더 올리고 새로고침. (공개 채널이면 `@채널아이디`를 chat_id로 써도 됩니다.)

### 4-5. 바로 테스트
브라우저 주소창에:
```
https://api.telegram.org/bot<토큰>/sendMessage?chat_id=<chat_id>&text=테스트성공
```
채널에 "테스트성공"이 뜨면 성공. `403`이면 4-3(관리자 추가)을 안 한 것, `400 chat not found`면 chat_id가 틀린 것.

### 4-6. 채널 설정 3가지 (법적 안전장치 — 꼭)
- 채널 → 관리자 → **채팅/토론방 연결 안 함** (단방향 유지)
- 채널 설명에 "자동화 운영 · 시장 정보 제공, 투자자문 아님" 한 줄
- 프로필에 봇/자동화 표기

---

## 5. X(트위터) 연결 (선택, 20분)

> X는 무료 티어가 없고 **pay-per-use($20 크레딧)** 입니다. 크레딧이 떨어지면 발행이 402/429로 실패하고, 그때는 크레딧 충전 없이 **텔레그램만** 돌리면 됩니다(파이프라인은 X 실패해도 텔레그램을 계속합니다).

1. <https://developer.x.com> → 가입/로그인 → **Developer Portal** → 프로젝트·앱 생성
2. 앱 **Settings → User authentication settings → Set up**
   - App permissions: **Read and write**
   - Type of App: **Web App / Automated App**
   - Callback URL은 아무거나(`https://localhost`) 입력
3. **Keys and tokens** 탭에서:
   - `API Key` = `X_API_KEY`, `API Key Secret` = `X_API_SECRET`
   - **Access Token and Secret** → *권한을 바꾼 뒤 반드시 재생성(Regenerate)* → `X_ACCESS_TOKEN`, `X_ACCESS_SECRET`
4. 프로필에 "자동화 봇" 표기, 같은 문구 반복 금지(스팸 정책)

> 링크가 들어간 포스트는 1건 $0.20입니다. 이 파이프라인은 **링크를 트윗에 넣지 않습니다**(프로필/고정 포스트에 두세요).

---

## 6. 유튜브 업로드 (선택, 30분)

처음엔 **수동 업로드**로 시작해도 됩니다. 자동화하려면 아래 3개 값을 받습니다.

1. <https://console.cloud.google.com> → 새 프로젝트
2. **API 및 서비스 → 라이브러리 → "YouTube Data API v3" → 사용 설정**
3. **OAuth 동의 화면**: 외부 → 앱 이름/이메일 입력 → **테스트 사용자에 본인 Gmail 추가**
4. **사용자 인증 정보 → OAuth 클라이언트 ID 만들기 → 웹 애플리케이션**
   - 승인된 리디렉션 URI: `https://developers.google.com/oauthplayground`
   - 발급된 `클라이언트 ID` = `YOUTUBE_CLIENT_ID`, `보안 비밀` = `YOUTUBE_CLIENT_SECRET`
5. <https://developers.google.com/oauthplayground> 접속
   - 오른쪽 위 톱니바퀴 → **Use your own OAuth credentials** 체크 → 위 두 값 입력
   - Step 1의 scope 입력칸에 `https://www.googleapis.com/auth/youtube.upload` 입력 → **Authorize APIs** → 본인 계정 로그인/허용
   - Step 2 → **Exchange authorization code for tokens** → **Refresh token** 복사 = `YOUTUBE_REFRESH_TOKEN`

> ⚠️ OAuth 동의 화면이 **테스트 상태**면 refresh token이 7일 후 만료될 수 있습니다. 오래 쓰려면 앱을 **프로덕션**으로 전환하세요(개인 사용은 심사 없이 가능).
> 처음 업로드는 `--privacy private`(기본값)로 올려서 본인만 확인 → 괜찮으면 `unlisted`/`public`.
> 영상 파일은 이 파이프라인이 **자동 생성하지 않습니다**(쇼츠 렌더는 `build_shorts.py` 계열 작업이 따로 필요). `--video`로 mp4를 지정할 때만 업로드합니다.

---

## 7. GitHub에 올리기 (10분)

1. <https://github.com/new> → Repository name: `crypto-auto` → **Public** → Create repository
2. 저장소 첫 화면에서 **uploading an existing file** 클릭
3. **이 폴더(`crypto-media-auto/`) 안의 파일들**을 드래그해서 올립니다.
   - ⚠️ `.github`는 숨김 폴더라 드래그가 안 되는 경우가 많습니다. 그때는:
   - 저장소에서 **Add file → Create new file** → 파일 이름 칸에 `.github/workflows/crypto_auto.yml` 이라고 **슬래시까지 그대로** 입력 → 새 폴더가 자동으로 생깁니다 → 이 폴더의 `.github/workflows/crypto_auto.yml` 내용을 붙여넣고 Commit.
4. 결과 구조(저장소 루트 기준):
   ```
   crypto_auto.yml  →  .github/workflows/crypto_auto.yml
   collect.py  generate.py  publish.py  requirements.txt  README_SETUP.md
   ```
   **`collect.py`가 저장소 루트에 있어야** 워크플로가 동작합니다(폴더 안에 또 폴더로 넣지 마세요).

> 샘플 mp4·png는 용량만 차지하니 올리지 않아도 됩니다(동작에 영향 없음).

---

## 8. Secrets 등록 (5분)

저장소 → **Settings → Secrets and variables → Actions**

**New repository secret** 로 아래를 하나씩 추가:

| 이름 | 값 | 필수 |
|---|---|---|
| `GEMINI_API_KEY` | 3단계 키 | 필수(live) |
| `TELEGRAM_BOT_TOKEN` | 4-2 토큰 | 필수 |
| `TELEGRAM_CHAT_ID` | 4-4 숫자(-100…) | 필수 |
| `X_API_KEY` / `X_API_SECRET` / `X_ACCESS_TOKEN` / `X_ACCESS_SECRET` | 5단계 4개 | X 쓸 때만 |
| `YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` / `YOUTUBE_REFRESH_TOKEN` | 6단계 3개 | 유튜브 자동 업로드할 때만 |
| `AFFILIATE_LINK` / `AFFILIATE_LABEL` | 제휴 링크·버튼 문구 | 선택 |

(모델명을 바꾸려면 같은 화면의 **Variables** 탭에 `GEMINI_MODEL`)

---

## 9. 첫 실행 — 3단계로 확인

**Actions 탭 → 왼쪽 `crypto-auto` → Run workflow**

| 순서 | 설정 | 확인할 것 |
|---|---|---|
| ① 키 없이 구조 확인 | `mock` ✅, `mode` = `dry-run` | 성공(초록). Artifacts에서 `output/.../telegram.md` 열어 초안 확인 |
| ② 진짜 AI 초안 | `mock` ❌, `mode` = `dry-run` | Gemini가 만든 초안 + `validation.json`의 `status: passed` |
| ③ 실제 발행 | `mock` ❌, `mode` = `live`, `channels` = `telegram` | 텔레그램 채널에 실제 게시 |

각 실행에서 **Artifacts → crypto-output-…** 를 내려받으면 그때 만들어진 초안·검증 결과·발행 로그가 들어 있습니다.

> 빨간 X(실패)가 뜨면 그 실행을 눌러 로그 마지막 30줄을 보세요. 11장 표에 거의 다 있습니다.

---

## 10. 매일 무슨 일이 일어나나

```
07:50 KST  수집 → 초안 → 검증 → 텔레그램 + X 발행   (미국장 마감 후 아침 시황)
11:50 KST  같은 흐름 (점심)
17:50 KST  같은 흐름 (저녁)
21:50 KST  같은 흐름 (미국장 전)
```
- 결과물: `output/<날짜_시각>/telegram.md`, `x_thread.md`, `shorts_script.json`(+`.md`), `draft.json`, `validation.json`
- 발행 이력: `logs/publish_log.csv`, 중복 방지 표시: `output/<slot>/.published.json`
- 같은 slot을 다시 돌려도 **이미 발행한 채널은 자동 건너뜀**.

---

## 11. 자주 나는 오류

| 증상(로그) | 원인 | 해결 |
|---|---|---|
| `HTTP 451` + `binance_futures` | 바이낸스가 한국/일부 IP 차단 | **정상 동작**입니다. Actions(미국 러너)에서는 성공. 로컬 PC에서 돌리면 현물로 자동 대체됩니다 |
| `HTTP 429` (Gemini) | 무료 티어 분당/일일 한도 | 몇 분 뒤 재실행. 계속되면 `GEMINI_MODEL`을 lite로 |
| `404 model not found` | 모델명 오류 | Variables `GEMINI_MODEL`을 `gemini-2.5-flash` 로 |
| `401/403` (Telegram) | 토큰 오타 또는 봇이 채널 관리자 아님 | 4-3 단계 확인 |
| `400 chat not found` | `TELEGRAM_CHAT_ID` 오타 | `-100` 포함 전체 숫자. 공개 채널이면 `@채널명`도 가능 |
| `403` (X) / `401` (X) | 권한이 Read만 있거나 토큰 재생성 안 함 | 5단계 3번(App permissions → Read and write 후 Access Token **재생성**) |
| `402/429` (X) | 크레딧 소진 | 충전 또는 `channels=telegram`만 |
| 워크플로가 안 보임 | `.github/workflows/` 위치가 틀림 | 7단계 4번(경로 직접 입력)으로 다시 |
| 초록인데 아무 것도 안 옴 | `mode=dry-run` | `mode=live`로 다시 |
| `검증 차단(exit 2)` | AI가 원본에 없는 가격을 씀 | `validation.json`의 `blocking` 참고. 재실행하면 재생성 1회를 자동 시도 |
| Actions가 5~20분 늦게 시작 | 무료 러너 혼잡 | 정상. 정시 보장 없음 |

---

## 12. 일주일 테스트 플랜

| 일차 | 할 일 | 성공 기준 |
|---|---|---|
| D1 | 3~4단계(키·텔레그램) + 7~8단계(업로드·Secrets) + 9단계 ① | mock dry-run 초록 |
| D2 | 9단계 ② → 초안 품질 보기 | `validation.json` passed, 문장이 읽을 만함 |
| D3 | 9단계 ③ → 텔레그램 live 1회 | 채널에 실제 게시 |
| D4 | 스케줄 그대로 두고 하루 4회 관찰 | 4회 모두 발행, 중복 없음 |
| D5 | X 연결(5단계) → `channels=telegram,x` | 스레드 2개 정상 게시 |
| D6 | 쇼츠 1편 수동 업로드(6단계는 나중에) | 영상 1편 공개 |
| D7 | 회고: 어떤 축(가격/수급/헤드라인)이 반응 좋았나 → 프롬프트 문구 조정 | 운영 노트 1장 |

체크: 발행 4회 중 실패 0회, 수치 검증 차단 0회면 0원 티어는 성공입니다.

---

## 13. 안전장치 (이미 코드에 들어 있음)

1. **수치 대조 검증기** — 본문의 가격·등락률을 원본 API 값과 비교해 **±0.5% 이상 다르면 발행 차단**. 같은 종류의 오류가 2번 나오면 그 회차는 발행하지 않습니다(틀린 숫자 1회가 신뢰를 날립니다).
2. **금지어 필터** — `매수하세요 / 매도하세요 / 목표가 / 손절 / 수익 보장 / 수익 인증 / 적중률 / 리딩방 / 따라오세요 / 풀매수 / 떡상` 등 → **차단**. `확정 / 폭락 / 급등 / 임박 / 간다` 등은 **경고**만 남기고 발행은 허용(시장 기사에 흔한 표현).
3. **면책 문구 자동 부착** — 텔레그램·X·쇼츠 설명에 각각. 중복 삽입 없음.
4. **X 가중치 검증** — 한글 1자 = 가중치 2로 계산해 280 초과 시 자동 트림/경고.
5. **중복 발행 방지** — 같은 slot 재실행 시 이미 보낸 채널은 건너뜀.
6. **발행 직전 재검증** — 초안 파일을 손으로 고쳐도 `publish.py`가 다시 검사합니다.

법률 원칙(`pipeline_plan.md` §6): **단방향 채널**, 데이터·뉴스 큐레이션만, 매매 지시·수익 인증 금지, 유료화·레퍼럴 수익이 붙는 시점엔 유사투자자문업 신고 요건 검토(변호사/세무사 확인). 이 문서는 법률 자문이 아닙니다.

---

## 14. 다음 확장 (0원 유지한 채)

1. **미리보기 승인 플로우** — 발행 전 텔레그램 '미리보기 채널'로 보내고 ✅ 눌러야 본채널(초기 30일 권장)
2. **쇼츠 자동 렌더** — `shorts_script.json`의 `narration`+`cues`를 `build_shorts.py` 방식으로 ffmpeg 렌더 → `publish.py --channels youtube --video`
3. **카드 이미지** — 같은 배경에 핵심 숫자 3줄 얹기 → `--image`로 텔레그램 사진 발행
4. **발행 시각 최적화** — `publish_log.csv` + 조회수로 슬롯 조정
5. **매크로 캘린더** — FOMC/CPI 발표 30분 전 속보 슬롯 추가

---

## 15. 내 PC에서 직접 돌려보기 (선택)

파이썬 3.11+ 만 있으면 됩니다(설치할 패키지 없음). 이 폴더에서:

```bash
python3 collect.py                              # 1) 수집 (한국 IP면 선물→현물 자동 대체)
python3 generate.py --mock                      # 2) 키 없이 초안 + 검증
python3 generate.py                             #    Gemini 사용(GEMINI_API_KEY 필요)
python3 publish.py --dry-run                    # 3) 전송 없이 미리보기
python3 generate.py --selftest                  # 검증기 자체 테스트(20개)
python3 publish.py --selftest                   # 서명·HTML 변환 테스트(4개)
```

`output/latest_raw.json` → `output/<slot>/draft.json` → `output/<slot>/.published.json` 순서로 흐릅니다.
실제 발행은 `python3 publish.py --channels telegram,x` (환경변수에 토큰이 있을 때만).
