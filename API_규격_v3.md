# 묘캣 AI 스쿼드 v3 — 백엔드 ↔ 화면 API 약속

담당 분리 (서로의 파일은 수정하지 않는다)
- **Claude**: `backend/` 폴더 전체 (server.py, .env.example, requirements.txt, 실행하기.bat)
- **Antigravity**: `ai_v2_0.html` 그리고 새 폴더 `web/` (manifest.json, sw.js, 아이콘 등)
  - 백엔드는 `web/` 안의 파일을 `/web/<파일명>` 주소로 그대로 내보낸다. `/manifest.json`, `/sw.js` 도 `web/` 안 파일로 연결된다.

모든 주소는 같은 서버(기본 `http://<PC주소>:8000`)에서 나온다. 화면은 `location.origin` 을 기준으로 호출한다.

## 인증
- `.env` 의 `SQUAD_TOKEN` 이 비어 있지 않으면 모든 `/api/*` 와 `/media/*` 요청에 토큰이 필요하다.
- 헤더 `Authorization: Bearer <토큰>` **또는** 주소 뒤 `?token=<토큰>` (video/img 태그용) 둘 다 허용.
- 화면은 처음 접속 시 주소의 `?token=` 값을 localStorage 에 저장하고 이후 모든 호출에 붙인다.
- 토큰이 틀리면 HTTP 401 `{"ok":false,"error":"..."}`.

## 1. 상태
`GET /api/health`
```json
{"ok":true,"provider":"claude","model":"claude-opus-5-5","apiKeyLoaded":true,
 "authRequired":true,"lanUrls":["http://192.168.0.10:8000"],"notify":"ntfy|none","version":"3"}
```

## 2. 비서 카드 (PC·폰·태블릿이 같은 카드를 보도록 서버에 저장)
`GET /api/agents` →
```json
{"agents":[{"id":"chonggwal","name":"총괄이","role":"주장 · 총괄","position":"CMF",
  "ovr":90,"imageUrl":"/media/_cards/chonggwal.png?v=1732700000","status":"idle|working|waiting",
  "currentTask":"검색이 결과 검토 중","systemPrompt":"..."}]}
```
비서 id 고정 7개: `chonggwal`(총괄이) `gihwek`(기획이) `pyeonjip`(편집이) `geomsu`(검수이) `dijan`(디잔이) `geomsaek`(검색이) `ollim`(올림이)
`imageUrl` 이 빈 문자열이면 화면이 기본 카드 그림을 쓴다.

`POST /api/agents/{id}/image` — multipart, 필드명 `file` (jpg/png/webp/gif, 8MB 이하) → `{"ok":true,"imageUrl":"..."}`
`PUT /api/agents/{id}` — JSON `{"name"?, "role"?, "position"?, "ovr"?, "systemPrompt"?}` → `{"ok":true,"agent":{...}}`

## 3. 지시 (채팅·음성 모두 이것 하나)
`POST /api/command` JSON `{"command":"이번 주 갓겜 카드 영상 기획해줘","target":"chonggwal"}`
- `target` 생략 또는 `chonggwal` → 총괄이가 필요한 비서만 골라 순서대로 일을 시킨다.
- 다른 id → 그 비서 한 명만 일한다.
- 즉시 응답 `{"ok":true,"jobId":"j_..."}` (AI 작업은 백그라운드에서 수 분 걸림)

## 4. 피드 (화면은 5초마다 폴링)
`GET /api/feed?since=<마지막으로 받은 seq 숫자>` →
```json
{"ok":true,"seq":42,"pendingOwner":2,
 "items":[{
   "seq":41,"id":"f_...","jobId":"j_...","time":"2026-11-27T10:00:00+09:00",
   "from":"geomsu","to":"dijan",
   "kind":"command|dispatch|research|plan|design|edit|review|upload|report|status|error",
   "title":"썸네일 다시 만들어 주세요","text":"(본문, 일반 텍스트, 줄바꿈 포함)",
   "media":[{"type":"image|video|audio|doc","url":"/media/...","name":"thumb_v2.png"}],
   "confirm":null
 }]}
```
- `from`/`to` 는 비서 id 또는 `"owner"`(묘캣님).
`confirm` 값:
- `null` — 그냥 진행 기록(비서끼리 주고받은 일).
- `{"level":"owner","state":"pending"}` — **묘캣님이 직접 컨펌해야 함** (화면 맨 위 고정 + 빨간 배지 + 알림).
- `{"level":"chonggwal","state":"auto_approved","reason":"위임 규칙: 기획안"}` — 총괄이가 위임받아 대신 승인함.
- `{"level":"owner","state":"approved|rejected","feedback":"..."}` — 결정 끝.
- `since` 를 생략하면 최근 200개. 같은 `id` 가 다시 오면(상태 변경, seq 는 새 번호) 화면은 기존 항목을 교체한다.

`POST /api/feed/{id}/decision` JSON `{"decision":"approved|rejected","feedback":"반려 사유(선택)"}`
→ `{"ok":true}`. 승인되면 총괄이가 다음 단계(예: 올림이 업로드 준비)를 이어서 진행한다. 반려 사유는 모든 비서의 기준으로 학습된다.

## 5. 위임 규칙 ("이건 총괄이가 알아서 해")
`GET /api/policy` / `PUT /api/policy`
```json
{"autoApprove":{"research":true,"plan":false,"design":false,"edit":false,"upload":false},
 "notes":"썸네일은 노란 글씨 금지. 업로드는 무조건 내가 본다."}
```
- `true` 인 종류는 검수이 통과 시 총괄이가 대신 승인한다. `upload` 는 켤 때 화면에서 경고 한 번.
- `notes` 는 모든 비서 프롬프트에 들어간다.

## 6. 결과물 파일 (영상·이미지·기획안 바로 보기)
- `GET /api/media?folder=<하위폴더>` → `{"folder":"outputs","folders":["outputs","sources"],"files":[{"name":"a.mp4","url":"/media/outputs/a.mp4","type":"video|image|audio|doc|other","size":123,"mtime":"..."}]}`
- `GET /media/<경로>` — 파일 자체 (영상은 Range 지원 → `<video controls>` 로 재생/탐색 가능)
- `POST /api/media/upload?folder=sources` multipart `file` — 폰에서 소스 올리기
- 기획안 등 텍스트 결과물은 `.md` 로 저장되고 `type:"doc"` 으로 온다 → 화면은 `fetch` 해서 본문 표시.

## 7. 알림
- 백엔드: `.env` 에 `NTFY_TOPIC` 이 있으면 묘캣님 컨펌 대기 항목이 생길 때 ntfy 앱으로 푸시. (화면이 꺼져 있어도 폰에 옴)
- 화면: 탭이 열려 있으면 `pendingOwner` 가 늘 때 Notification API + 진동 + 소리. (Notification 권한은 사용자가 버튼을 눌렀을 때만 요청)

## 8. 구버전 호환
`POST /webhook/myocat-squad` (ping / agent_command / confirmation_decision) 은 그대로 유지된다.

---
# v4 추가 (2026-11-27, 클라우드 배포 — 배포 방법은 DEPLOY_GUIDE.md)
위 v3 약속은 모두 그대로 유지된다. 화면(ai_v2_0.html)은 고치지 않아도 클라우드에서 동작한다.

## 인증 (PIN)
- 서버 환경변수 `MYOCAT_PIN` 이 있으면 그것이 토큰이다. 화면의 기존 토큰 입력 창 = 잠금 화면.
- 허용 방식: 헤더 `X-Myocat-Pin: <PIN>` / `Authorization: Bearer <PIN>` / 주소 `?token=<PIN>` (video·img 태그용).
- 클라우드에서 PIN 이 없거나 6자 미만이면 모든 `/api/*` 가 503 (`"서버에 잠금 PIN(MYOCAT_PIN…)이 설정되지 않았습니다"`).
- 같은 IP 에서 15분에 10번 틀리면 429 (`"PIN 을 여러 번 틀려 15분 동안 잠겼습니다."`) → 화면은 이 문구를 그대로 보여 주면 된다.
- (화면 담당 참고) 토큰 창의 문구 `SQUAD_TOKEN` → `PIN` 으로 바꾸면 사용자가 덜 헷갈린다.

## 새 주소
| 주소 | 설명 |
|---|---|
| `GET /health` | Render 헬스체크 `{"ok":true,"status":"ok","version":"4"}` (인증 없음) |
| `GET /api/squad` | `{agents:[...], policy:{...}, models:{provider, light, heavy}}` |
| `PUT /api/squad` | 스쿼드 동기화 `{"agents":[{id?, name, role, position, ovr, systemPrompt, kind?, tier?}], "policy"?:{...}}` — 없는 id 는 커스텀 비서로 영입 (최대 8명) |
| `POST /api/squad/agents` | 커스텀 비서 영입 `{name, systemPrompt, role?, position?, ovr?, kind?: research/plan/design/edit/upload, tier?: light/heavy}` |
| `DELETE /api/squad/agents/{id}` | 커스텀 비서 방출 (기본 7명은 불가) |
| `GET /api/review` | 묘캣님 컨펌 대기 목록 `{items:[...]}` |
| `POST /api/review` | 컨펌/반려 `{"itemId":"f_...","decision":"approved|rejected","feedback":"..."}` (= `/api/feed/{id}/decision`) |

## 바뀐 응답 필드
- `GET /api/agents` 의 각 비서에 `kind`, `custom`(영입 비서면 true), `tier`(light/heavy), `model`(실제 쓰는 모델 이름) 추가. 커스텀 비서는 기본 7명 뒤에 온다.
- `GET /api/health` 에 `version:"4"`, `models{light,heavy}`, `storage:"local|supabase"`, `cloud`, `pinConfigured`, `workerOnline`, `editPending` 추가.
- 영상·이미지 `/media/...` 주소는 클라우드에서 **307 로 Supabase 서명 주소(1시간)** 로 넘어간다. `<video src>` 는 그대로 재생·탐색된다. `.md/.xml/.srt` 문서는 서버가 직접 글자로 준다(기존처럼 fetch).

## 편집 작업 (PC 편집이 워커)
- 편집이가 쓴 결과 끝의 `EDIT_JSON: {"title","clips":[{file,start,end,caption}]}` 로 편집 작업이 만들어진다 (피드 본문에서는 이 줄을 숨김).
- 상태: `EDIT_PENDING`(편집 대기) → `EDITING`(편집 중) → `CONFIRM_PENDING`(컨펌 대기) → `APPROVED` / `REJECTED` (그 밖에 `FAILED`, `CANCELLED`)
- 피드에 차례로 뜨는 항목: `편집 대기 (EDIT_PENDING): 컷 N개`(status) → `편집 중 (PC 워커)`(status) → `편집 미리보기 완료 — …`(kind `edit`, media = 미리보기 mp4 + Premiere xml + srt, confirm owner pending)
- 워커 전용 (PIN 필요, 화면에서 쓸 일 없음): `GET /api/worker/jobs?status=EDIT_PENDING|all`, `POST /api/worker/jobs/{id}/claim`, `POST /api/worker/jobs/{id}/files`(multipart `file`), `POST /api/worker/jobs/{id}/complete {files, note}`, `POST /api/worker/jobs/{id}/fail {error}`, `POST /api/worker/sources {files:[이름]}`

### v4.3 검색이 정기 정보 수집 → 멤버십 (2026-11-28 추가)
- `GET /api/intel` → `{enabled, times:["08:00"], membershipTier, sources:[{name,url,note|why}], last:{time,found,notes}, running}` (화면에 '정보 수집' 카드/설정 보여 주기용)
- `POST /api/intel/run` → 지금 바로 수집 (`409` 이미 진행 중). 채팅으로 검색이에게 "심층 정보 수집해"라고 해도 같은 흐름.
- 피드 흐름: `검색이에게 정기 정보 수집 지시`(dispatch) → `새 심층 정보 N건 → 디잔이·총괄이`(research, 문서) → `멤버십 정보 이미지 시안`(design, media = PNG 1080x1350 여러 장) → 검수 결과(review) → `멤버십 정보 브리핑 N건 — 컨펌 요청`(report, confirm owner pending, media = PNG들+문서) → 승인 시 `멤버십 게시물 준비 완료 — 최종 확인`(upload, confirm pending, 글+PNG) → 승인 시 `멤버십 게시 승인 — 올리는 방법`(status). 반려+사유 → 디잔이/올림이가 고친 새 컨펌 항목.
- 새 정보가 없으면 `정기 수집: 새 심층 정보 없음`(research) 한 줄만.
- 이미지 미디어는 세로형(4:5)이니 화면에서 비율대로 보여 주면 좋음 (Antigravity 참고).

### v4.1 자동 편집 (2026-11-27 추가)
- 편집이가 시간을 모르면 `EDIT_JSON` 에 `clips` 대신 `analyze:[파일]`, `goal`, `format`(`shorts`|`landscape`), `bgm`(`auto`|`none`|음악 이름) 을 쓴다. clips 에는 `zoom`(true/false) 이 추가됨.
- 상태 추가: `ANALYZE_PENDING`(장면 분석 대기) → `ANALYZING` → (편집이가 캡처를 보고 컷 결정) → `EDIT_PENDING` … `CONFIRM_PENDING` → 승인 시 `RENDER_PENDING`(완성본 대기) → `RENDERING` → `DONE`(완성). 미리보기 승인은 이제 `APPROVED` 가 아니라 `RENDER_PENDING` 으로 간다.
- 피드에 새로 뜨는 항목: `장면 분석 대기`(status), `장면 분석 중 (PC 워커)`(status), `장면 보고 컷 결정: N개`(kind `edit`, media = 장면 캡처 이미지 최대 4장, 컨펌 없음), `미리보기 승인 → 완성본 만들기 대기`(status), `완성본 만드는 중 (PC 워커)`(status), `완성본 완성 — …`(kind `edit`, media = 1080p 완성본 mp4, 컨펌 없음) → 이어서 올림이 업로드 준비.
- 쇼츠는 미리보기도 세로(480x854)다. 화면에서 영상 비율을 고정하지 말고 원본 비율대로 보여 주면 좋다 (Antigravity 참고).
- 장면 분석은 2단계: ① 경기 화면(초록 잔디) 구간에서 소리 정점 캡처 + 40초 간격 타임라인 시트(칸마다 스코어판 확대) → 편집이가 스코어가 바뀐 구간을 `refine:[{file,from,to}]` 로 지정 → 다시 `ANALYZE_PENDING` ② 그 구간만 2~3초 간격 시트 → 편집이가 정확한 `clips` 결정. 피드에 `골 구간 N개 찾음 → 정밀 확인`(status) 항목이 추가로 뜬다. moments 에 `kind`(`peak`|`sheet`).
- **v4.2 프리미어 편집 (기본, 서버 env `EDIT_ENGINE=premiere`; `ffmpeg` 이면 위 자동 편집)**: 편집이에게 직접 지시하면 서버는 AI 를 부르지 않고 `PREMIERE_PENDING` 작업을 만든다 → PC 워커가 이 PC의 Claude Code 를 무인 실행(`worker\편집실\CLAUDE.md` 규칙, 그동안의 묘캣 편집 기준 메모리 + `C:\pm` 파이프라인 + premiere-pro MCP) → `PREMIERE_EDITING` 동안 `프리미어 편집 진행 중`(status) 피드가 수시로 뜸 → 미리보기 업로드 후 `CONFIRM_PENDING`. 승인 → `DONE`(+올림이), 반려+사유 → 같은 프리미어 프로젝트를 복제해 고치는 새 `PREMIERE_PENDING`. 워커 전용 `POST /api/worker/jobs/{id}/progress {text}`, `complete` 에 `premiere:{project,sequences,final,summary,title,localDir}`.
- 워커 전용 추가: `GET /api/worker/jobs?status=ANALYZE_PENDING,EDIT_PENDING,RENDER_PENDING`(쉼표로 여러 개), `POST /api/worker/jobs/{id}/analysis {moments:[{file,time,score,image}], durations, note}`, `complete` 에 `localPath`(완성본 PC 경로), `sources` 에 `music:[이름]`.

## 지식 서재 (v4.6, 2026-12-01)
깊은 이풋볼 지식은 `backend/knowledge/library/*.md` 에 항목별로 보관된다. AI 호출 없이 검색하므로 **무료·즉시**.
- `GET /api/knowledge/search?q=<검색어>&limit=8` → `{"ok":true,"query":"…","total":전체 항목 수,"results":[{"topic":"mechanics_detail","title":"…","keywords":["…"],"body":"- 키워드: …\n- 내용: …\n- 출처: URL\n- 원문 언어 … · 신뢰도: ★★★"}]}`
- `GET /api/knowledge` → `{"ok":true,"total":N,"topics":{"mechanics_detail":10,…}}`
- 지시 입력창에서 `지식 후방 수비수` 또는 `사전: 급강하 슛` 처럼 보내면(대상 비서 상관없음) AI 없이 서재에서 찾아 피드에 바로 올림. 응답 `{"ok":true,"jobId":"…","instant":true}` — 피드 항목 from `geomsaek` to `owner`, kind `research`, 제목 `지식 서재: <검색어>`.
- 일반 지시는 지시 내용과 관련된 서재 항목이 자동으로 AI 호출에 붙는다(화면 변경 필요 없음).
