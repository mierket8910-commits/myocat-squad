# 프론트엔드 v3 업그레이드 변경 내역 (`ai_v2_0.html` · `web/`)

`API_규격_v3.md` 계약을 기준으로 PC·폰·태블릿 모두에서 바로 쓸 수 있는 모바일 우선(Mobile-First) PWA 대시보드로 개편했습니다.

## 주요 변경 사항

### 1. 전술 피치 & 7인 비서 카드 (`GET /api/agents`, `POST /api/agents/{id}/image`, `PUT /api/agents/{id}`)
- 계약 기준 고정 7개 비서 ID(`chonggwal`, `gihwek`, `pyeonjip`, `geomsu`, `dijan`, `geomsaek`, `ollim`)를 기존 eFootball 3-3-1 전술 피치 카드 스타일(Epic/Show Time/Big Time/Highlight)로 렌더링합니다.
- 카드 이미지는 서버의 `imageUrl`을 사용하며(토큰 설정 시 `?token=` 또는 `&token=` 자동 부착), 비어 있거나 로드 실패 시 기본 카드 그래픽으로 표시됩니다.
- 각 카드에 실시간 상태(`working`·`waiting`·`idle`)와 `currentTask`를 바로 표시합니다.
- 카드 탭 시 수정 모달에서 이미지 업로드(`multipart` 필드명 `file`, 8MB 제한 검증)와 이름·포지션·OVR(+1 버튼 포함)·역할·시스템 프롬프트 편집을 서버에 저장합니다.

### 2. 피치 하단 고정 "묘캣님 컨펌 필요" 섹션 (`POST /api/feed/{id}/decision`)
- `confirm.level === "owner" && confirm.state === "pending"` 항목을 피치 바로 아래에 강조 표시하고, 헤더 알림 종에도 빨간 배지 카운트(및 브라우저 탭 제목 카운트)를 표시합니다.
- 각 카드에서 본문·인라인 미디어를 바로 확인하고, 피드백/반려 사유 입력 후 **승인하기 / 반려하기** 버튼으로 즉시 처리합니다.

### 3. 실시간 활동 피드 (`GET /api/feed?since=<seq>`)
- 5초마다 `GET /api/feed?since=seq` 및 `GET /api/agents`를 자동 폴링합니다.
- 같은 `id` 항목이 갱신되어 오면 기존 항목을 교체하며, 변경이 없을 때는 DOM을 불필요하게 다시 그리지 않아 재생 중인 영상/오디오와 입력 중인 텍스트를 유지합니다.
- `from → to` 비서 화살표, 11종 `kind` 배지, `confirm.state === "auto_approved"` 항목의 **"총괄이 대신 승인"** 배지 및 사유를 표시합니다.

### 4. 인라인 미디어 & 결과물 보관함 (`GET /api/media`, `POST /api/media/upload`)
- 피드와 보관함의 미디어를 타입별로 렌더링합니다:
  - `video`: `<video controls playsinline>`
  - `image`: `<img>` + 탭하여 전체화면 라이트박스 확대
  - `audio`: `<audio controls>`
  - `doc` (`.md`): `fetch`로 본문을 불러와 읽기 전용 모달에 안전하게 표시
- 토큰이 설정되어 있으면 모든 미디어 URL에 `?token=`(또는 `&token=`)을 자동 부착합니다.
- **결과물 보관함** 탭에서 폴더 전환(`outputs`, `sources` 등) 및 파일 업로드(`POST /api/media/upload?folder=...`)를 지원합니다.

### 5. 하단 고정 지시 입력바 (`POST /api/command`)
- 대상 비서 선택기(기본값 `총괄이`), 텍스트 입력, 한국어 음성 인식 마이크 버튼(Web Speech API `ko-KR`), 전송 버튼을 하단에 고정 배치했습니다(모바일 safe-area 대응).

### 6. 위임 규칙 패널 & 능력 업그레이드 (`GET/PUT /api/policy`, `POST /api/upgrade`)
- `research`, `plan`, `design`, `edit`, `upload` 자동 승인 토글과 모든 비서 공통 지침 `notes` 편집기를 제공합니다.
- `upload` 자동 승인을 켤 때 한 번 경고 확인 모달을 띄워 실수로 자동 발행이 켜지지 않도록 보호합니다.
- 위임 규칙 패널 및 총괄이 카드 모달에 **능력 업그레이드** 버튼(`POST /api/upgrade`)을 추가해 과거 승인·반려 기록 기반 프롬프트 개선안(+1 OVR)을 요청할 수 있습니다.
- 피드의 `kind === "error"` 항목은 붉은색 카드 및 오류 박스로 강조 표시하며, `GET /api/health`의 `imageGeneration`·`runningJobs` 상태를 피치 상단 배지와 서버 상태 모달에 반영했습니다.

### 7. 브라우저 알림 & PWA 홈 화면 추가 (`web/`)
- **알림 켜기** 버튼을 눌렀을 때만 `Notification.requestPermission()`을 요청합니다.
- 폴링 중 `pendingOwner` 수가 증가하면 브라우저 알림 + 진동(`navigator.vibrate`) + 효과음을 함께 울립니다.
- 새 `web/` 폴더에 다음 파일을 생성하고 `/sw.js`를 등록했습니다:
  - `web/manifest.json`
  - `web/sw.js` (`/api/*`, `/media/*`는 캐시하지 않음, 알림 클릭 시 앱 포커스)
  - `web/icon-192.png`, `web/icon-512.png`, `web/icon.svg`

### 8. 인증·보안 및 레거시 제거
- 최초 접속 시 주소의 `?token=`을 읽어 `localStorage`에 저장하고 URL에서 제거하며, 모든 API 요청에 `Authorization: Bearer` 헤더를 보냅니다.
- HTTP `401` 응답 시 접근 토큰 입력 모달을 자동으로 띄웁니다.
- 기존 브라우저 측 직접 Gemini/Claude API 키 저장·호출 경로와 시뮬레이션 모드를 모두 제거하고 백엔드 단일 엔진만 사용하도록 정리했습니다.
- `/api/health` 연결 실패 시 상단에 명확한 **"백엔드 연결 안 됨"** 배너와 재연결 버튼을 표시합니다.
- 모든 서버 응답 문자열은 `escapeHtml()`로 이스케이프하고, URL 스킴 검증 및 `data-*` 이벤트 위임으로 XSS 위험을 차단했습니다.
