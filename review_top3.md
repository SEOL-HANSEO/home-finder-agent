# 1라운드 운영 사이트 리뷰 반려장 (`review_top3.md`)

- **대상 운영 주소**: `https://free-parking-finder-j4bh.onrender.com/`
- **대상 프로젝트**: `/home/kim/work/my-agent/MY-FIRST-GAME`
- **리뷰 기준**: PBL 09회차 (`ai_team_review_guide.md`, `qa_crash_checklist.md`, `first_30s_polish_guide.md`)
- **리뷰 역할**: 경찰 AI 3인 팀 (① 첫 방문자 · ② QA · ③ 보안/출시)
- **라운드 상태**: `INPUT_REQUIRED` (1라운드 문서 작성 전용 — 코드 미수정)

---

## 0. 점검 요약 (실측 확인 vs 미확인)

### 실제 확인 완료 (비로그인 신규 세션 HTTP 실측 + 코드/CSS 정적 점검)
| 점검 항목 | 실측 결과 | 판정 |
|---|---|---|
| 첫 화면 접속 (`GET /`) | `200 OK` (`0.74s`, HTML 114KB), 카카오 SDK 및 Leaflet 폴백 코드 포함 | 통과 |
| 비로그인 `서울역` 3km 검색 (1회차 콜드) | `200 OK` (**`23.02s`**), 무료주차장 카드 `5곳` 정상 반환, 기준 좌표 `(37.55285, 126.97257)` | **느림 (TOP 2)** |
| 비로그인 `서울역` 3km 검색 (2회차 캐시) | `200 OK` (`1.04s`), 카드 `5곳` 반환 | 통과 |
| 공백 입력 (`"   "`) 제출 | `400 Bad Request` (`0.34s`), `"검색 위치와 장소 종류를 확인해 주세요."` 출력 | **보완 필요 (TOP 3)** |
| 없는 지역 검색 (`없는외계주차장99999`) | `404 Not Found` (`2.22s`), 입력값 보존·재시도 버튼 정상 표시 | 통과 |
| 로그인·회원가입 페이지 열림 | `/account/login` (`200`, `0.45s`), `/account/signup` (`200`, `0.43s`), 폼·챗봇 정상 | 통과 |
| 오류 페이지 (`/does-not-exist`, 비로그인 `/admin`, CSRF 누락 `POST /`) | `404` / `401` / `403` 정상 차단되나 **영문 기본 Werkzeug 흰 화면** 노출 | **수정 필요 (TOP 1)** |
| 보안 헤더·쿠키·비밀값 노출 | `HSTS`, `nosniff`, `DENY`, `frame-ancestors 'none'`, `Cache-Control: no-store`, 쿠키 `Secure; HttpOnly; SameSite=Lax`, 서버 비밀키 미노출 확인 | 통과 |

### 미확인 항목 (실제 브라우저 렌더링 필요)
* **실제 브라우저(Chromium) 렌더링 및 375px 화면 실측 스크린샷**: 현재 우분투 WSL 환경에 Chromium OS 공유 라이브러리(`libnspr4.so`)가 미설치돼 Playwright 실제 브라우저 기동이 실패했습니다. 아래 3개 항목은 **`미확인`**으로 표시하며, `sudo /home/kim/.local/mcp-node/node_modules/.bin/playwright install-deps chromium` 실행 또는 본인 브라우저 시크릿 창(`F12` → 375px)에서 최종 확인이 필요합니다.
  1. 375px 실제 렌더링 시 가로 스크롤(`scrollWidth > clientWidth`) 및 글자 잘림 여부 *(정적 CSS 분석 결과는 TOP 3에 반영)*
  2. 운영 도메인에서 카카오 지도 SDK 실제 타일 로딩 성공 여부 (또는 실패 시 Leaflet 폴백 전환 동작)
  3. 브라우저 Console 오류 0건 여부

---

## TOP 1 · [QA / 보안·출시] 401·403·404·429 오류 시 영문 기본 Werkzeug 흰 화면 노출 (복귀 경로 없음)

* **관점**: 깐깐한 QA 경찰 · 보안/출시 경찰 (`qa_crash_checklist.md` #3)
* **관련 파일**: `app.py`, `parking_demo.py`, `rate_limit.py`, `templates/`

### 재현 단계
1. 시크릿 창에서 아래 URL 또는 요청을 실행한다.
   * `GET https://free-parking-finder-j4bh.onrender.com/does-not-exist-404-check`
   * 비로그인 상태에서 `GET https://free-parking-finder-j4bh.onrender.com/admin`
   * CSRF 토큰 없이 `POST https://free-parking-finder-j4bh.onrender.com/` (또는 오래 열어 둔 탭에서 세션 만료 후 검색 제출)
   * 1분 내 6회 이상 검색 제출(`429 Too Many Requests`)

### 실제로 본 결과
* `GET /does-not-exist-404-check` → HTTP `404`, 본문: `404 Not Found — The requested URL was not found on the server. If you entered the URL manually please check your spelling and try again.`
* `GET /admin` (비로그인) → HTTP `401`, 본문: `401 Unauthorized — The server could not verify that you are authorized to access the URL requested...`
* `POST /` (CSRF 누락) → HTTP `403`, 본문: `403 Forbidden — You don't have the permission to access the requested resource...`
* 한국어 서비스인데 영문 기본 흰 화면이 그대로 노출되며, **홈(`/`)이나 로그인(`/account/login`)으로 돌아갈 버튼이 전혀 없어** 첫 방문자나 발표 시연 중 막히기 쉽다.

### 수정 후 통과 조건
1. `app.py`에 `400`, `401`, `403`, `404`, `429`, `500`, `503`용 커스텀 오류 핸들러와 한국어 오류 템플릿(`templates/error.html`)을 등록한다.
2. JSON API 경로(`/favorites`, `/favorites/*`, `/assistant`, `/admin/chat-confirm`) 또는 `Accept: application/json` 요청은 기존 JSON 오류 응답 형태를 그대로 유지한다.
3. HTML 오류 페이지에는 현재 테마(다크/라이트)가 적용되고, 상황별 한국어 안내 문구(예: 401은 "로그인 후 이용할 수 있어요" + 로그인 버튼, 403은 "화면이 만료됐어요" + 새로고침/홈 버튼, 429는 "요청이 너무 많아요. 잠시 후 다시 시도해 주세요", 404는 "페이지를 찾을 수 없어요" + 홈 버튼)를 제공한다.
4. 단위 테스트에서 HTML `401`/`403`/`404`/`429`가 한국어 템플릿 + 복귀 링크를 반환하고, 기존 JSON API 오류 테스트(77건)가 모두 통과한다.

---

## TOP 2 · [첫 방문자 / QA] 첫 검색 23초 콜드 대기 체감 · 빠른 입력 칩 1-클릭 체험 미지원 · 결과 자동 스크롤 부재

* **관점**: 첫 방문자 경찰 · 깐깐한 QA 경찰 (`first_30s_polish_guide.md` #1·#2, `qa_crash_checklist.md` #3)
* **관련 파일**: `templates/parking_demo.html` (`1594-1602`, `1824-1848`, `2426-2430`)

### 재현 단계
1. 시크릿 창에서 `https://free-parking-finder-j4bh.onrender.com/`을 연다.
2. 빠른 입력 칩 중 `서울역` 버튼을 1번 클릭한다.
3. 이어서 `검색하기 →` 버튼을 눌러 첫 검색(서버 캐시 워밍 전)을 실행하고 응답 완료까지 지켜본다.
4. 모바일 너비(`375px`) 기준으로 결과가 렌더링된 직후 화면에 보이는 영역을 확인한다.

### 실제로 본 결과
* **1-클릭 체험 불가**: `서울역` 칩을 눌러도 입력창에 `"서울역"` 글자만 채워지고 검색은 실행되지 않는다(`parking_demo.html:1824-1829`). 처음 온 사용자가 2번 조작해야 결과를 볼 수 있다.
* **23초 무표정 대기**: 운영 주소 실측 시 첫 `서울역` 검색에 **`23.02초`**가 걸렸다(2회차 캐시 히트는 `1.04초`). 대기 중 화면에는 작은 텍스트 `"주차장 정보를 불러오고 있어요."`만 보일 뿐, 스피너나 "최초 조회 시 전국 공공데이터를 불러와 20~30초 걸릴 수 있어요" 같은 예상 시간 안내가 없어 사용자가 앱이 멈췄다고 오해하기 쉽다.
* **결과 위치 스크롤 누락**: 23초 뒤 페이지가 다시 렌더링될 때 최상단(Hero·검색폼·안내 카드)부터 표시되어, 특히 375px 모바일에서는 결과 목록과 지도를 보려면 아래로 한참 스크롤해야 한다.

### 수정 후 통과 조건
1. 빠른 입력 칩(`data-quick-location`) 클릭 시 입력칸을 채우고 **즉시 검색을 실행**(`form.requestSubmit(button)`)해 첫 방문자가 1번 클릭으로 대표 기능을 체험할 수 있게 한다(이미 검색 중이면 중복 제출 방지).
2. 검색 제출 중에는 버튼/상태 영역에 시각적 로딩 스피너와 함께 `"공공데이터에서 주변 무료 주차장을 찾고 있어요… (최초 조회는 20~30초 걸릴 수 있어요)"` 안내를 표시한다.
3. 서버 렌더링으로 검색 결과(`results is not none`)가 표시된 직후, 모바일/좁은 화면에서 `#mobile-results`(또는 결과 헤더 `#results-heading`)로 자연스럽게 스크롤해 사용자가 결과를 바로 확인할 수 있게 한다(`prefers-reduced-motion` 존중).
4. 기존 검색·재시도·5km 넓히기 테스트 및 77건 단위 테스트가 모두 통과한다.

---

## TOP 3 · [QA / 첫 방문자·신뢰] 공백 입력 검증 누락 및 모호한 오류 문구 + 풋터 신뢰 고지 및 375px 하단 플로팅 버튼 겹침 위험

* **관점**: 깐깐한 QA 경찰 · 보안/출시 경찰 (`qa_crash_checklist.md` #1·#2, `first_30s_polish_guide.md` #3)
* **관련 파일**: `parking_demo.py` (`305-308`), `templates/parking_demo.html` (`1453-1468`, `1580`, `1804-1809`, `1831-1848`), `templates/_chat_widget.html` (`297`)

### 재현 단계
1. 시크릿 창에서 `https://free-parking-finder-j4bh.onrender.com/` 검색창에 공백 3칸(`"   "`)을 입력하고 `검색하기 →`를 누른다.
2. 화면 최하단 `footer` 문구와 모바일 `375px` 기준 우측 하단 플로팅 버튼(`✦ AI 주차장 도우미`) 위치를 확인한다.

### 실제로 본 결과
* **공백 입력 처리 미흡**: `<input required>`가 공백 문자열을 차단하지 못해 서버로 전송되고, 운영 서버가 `400`과 함께 `"검색 위치와 장소 종류를 확인해 주세요."`를 반환했다. 사용자는 장소 종류를 건드리지 않았는데도 둘 다 확인하라는 모호한 안내를 보게 된다.
* **풋터 신뢰·범위 고지 부족**: 운영 `footer`에는 `"원본 데이터에서 무료 항목을 추려 안내합니다."`만 표시되어, **실시간 빈자리 미제공 · 현장 요금 변동 가능 · AI 챗봇의 외부 전송 범위**를 챗봇 창을 열지 않은 첫 방문자는 하단에서 바로 확인하기 어렵다.
* **375px 하단 여백 부족(정적 CSS 확인)**: `footer`의 하단 패딩이 `36px`인 반면, 우측 하단 플로팅 버튼 `.chat-launch`는 `bottom: 14px; right: 14px`(높이 약 `48px`)에 고정되어 있어 375px 좁은 화면 맨 아래에서 풋터 문구/출처 링크를 가릴 수 있다.

### 수정 후 통과 조건
1. 프론트 제출 핸들러에서 `locationInput.value.trim()`이 비어 있으면 서버 요청을 보내지 않고 입력칸 포커스 + `"검색할 지역이나 주소를 입력해 주세요."` 안내를 즉시 표시한다.
2. 서버(`parking_demo.py`)에서도 위치 누락/길이 초과 오류와 주차장 유형 오류 메시지를 분리해 정확한 안내를 반환한다.
3. `footer`에 `"실시간 빈자리 정보는 제공되지 않으며, 실제 요금·운영시간은 현장과 다를 수 있습니다. AI 도우미 이용 시 입력 내용이 Google Gemini로 전송됩니다."` 수준의 한 줄 신뢰·범위 고지를 추가한다.
4. 모바일(`@media (max-width: 760px)`)에서 `footer` 하단 패딩을 플로팅 챗봇 버튼 높이 이상(`padding-bottom: 88px` 등)으로 확보해 375px 화면 최하단에서도 풋터 링크와 문구가 가려지지 않게 한다.
5. 공백 입력 400 메시지 분리 단위 테스트 및 기존 77건 테스트가 모두 통과한다.
