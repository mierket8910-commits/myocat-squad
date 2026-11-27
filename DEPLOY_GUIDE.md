# 묘캣 AI 스쿼드 — 클라우드 배포 가이드 (약 15분)

이 가이드를 끝내면 **PC가 꺼져 있어도** 폰·태블릿에서 주소 하나로 대시보드를 열고, 비서들에게 지시하고, 컨펌할 수 있습니다.
코드를 몰라도 위에서부터 순서대로 따라 하면 됩니다.

## 전체 그림
```
 폰·태블릿 ──(PIN 잠금)──▶ Render 서버 (24시간, 대시보드 + 비서 7명 AI 지휘)
                              │
                              ▼
                         Supabase (작업 피드·스쿼드·반려 학습 기록 + 썸네일·미리보기 영상 저장)
                              ▲
 내 PC (켜져 있을 때만) ── 편집이 워커: 30초마다 "편집 대기" 작업을 가져와
                          녹화본을 잘라 미리보기 영상을 올림 → "컨펌 대기"
```
- **Render**: 서버를 24시간 돌려 주는 곳. 무료로 시작할 수 있습니다.
- **Supabase**: 데이터베이스(기록 보관)와 파일 창고. 무료로 시작할 수 있습니다.
- **GitHub**: 코드를 올려 두는 곳. Render가 여기서 코드를 가져갑니다.

## 0. 준비물 (1분)
- [ ] Claude API 키 (`sk-ant-`로 시작). 이미 `backend\.env`에 넣어 둔 키를 그대로 써도 됩니다.
- [ ] 잠금 PIN 정하기: **영문과 숫자를 섞어 8자 이상**을 권장합니다. 예) `myocat2026goal`
  - 인터넷에 공개되는 주소라서 짧은 숫자 PIN은 위험합니다. 서버는 6자 미만이면 아예 잠긴 채로 시작합니다.
- [ ] 이메일 주소 (GitHub·Supabase·Render 가입용)

---

## 1. Supabase — 데이터베이스와 파일 창고 만들기 (4분)
1. https://supabase.com 에 접속해 **Start your project**를 누르고 GitHub 계정으로 가입합니다.
2. **New project**를 누르고 아래처럼 입력합니다.
   - Name: `myocat-squad`
   - Database Password: **Generate a password**를 누릅니다. 이 비밀번호는 따로 쓸 일이 없지만 메모해 두세요.
   - Region: **Northeast Asia (Seoul)**
   - **Create new project**를 누르고 1~2분 기다립니다.
3. 왼쪽 메뉴에서 **SQL Editor**로 들어가 **New query**를 누릅니다.
4. 이 폴더의 `backend\schema.sql`을 메모장으로 엽니다. **Ctrl+A → Ctrl+C**로 전체를 복사해 Supabase 입력창에 붙여 넣고, 오른쪽 아래 **Run**을 누릅니다.
   - 성공하면 아래에 `Success. No rows returned`가 보입니다.
   - 왼쪽 **Table Editor**에 `feed_items`, `squad_agents`, `review_logs`, `edit_jobs` 같은 표가 생깁니다.
   - **Storage**에는 `myocat-media` 창고가 생깁니다.
5. 왼쪽 아래 **Project Settings(톱니바퀴)**에서 서버에 넣을 값 2개를 메모장에 복사해 둡니다.
   - **Data API**(또는 **API**) 화면의 **Project URL**: 예) `https://abcdxyz.supabase.co`
   - **API Keys** 화면의 **Secret key**: `sb_secret_...`로 시작합니다.
     - 화면에 없으면 **Legacy API keys** 탭의 `service_role` 키를 대신 씁니다.

> ⚠️ Secret key는 데이터베이스 전체를 열 수 있는 **마스터키**입니다. Render 설정 화면에만 넣고, 채팅·방송·GitHub에는 절대 올리지 마세요.
> (Publishable/anon 키가 아닙니다. 그 키로는 아무것도 읽지 못하도록 이미 잠가 두었습니다.)

---

## 2. GitHub — 코드 올리기 (4분)
비밀 값이 든 `.env` 파일과 PC 기록(`backend\data`, `media`)은 `.gitignore` 설정 덕분에 **자동으로 빠집니다.**

1. https://github.com 에 가입합니다. 이미 있으면 로그인만 하세요.
2. https://desktop.github.com 에서 **GitHub Desktop**을 설치하고 실행한 뒤 GitHub 계정으로 로그인합니다.
3. 메뉴 **File → Add local repository…**를 누릅니다. **Choose…**에서 `E:\이풋볼 AI 비서 프로젝트` 폴더를 고릅니다.
4. "This directory does not appear to be a Git repository"라고 나오면, 파란 글씨 **create a repository**를 누르고 → **Create repository**를 누릅니다.
5. 위쪽 **Publish repository**를 누릅니다.
   - **Keep this code private**가 ✅ 체크돼 있는지 꼭 확인합니다. 체크돼 있어야 나만 볼 수 있습니다.
   - 그다음 **Publish repository**를 누릅니다.
6. 확인: GitHub 웹사이트의 내 저장소에 `render.yaml`, `backend`, `worker`, `ai_v2_0.html`은 보이고 **`.env` 파일은 없어야** 합니다.

---

## 3. Render — 24시간 서버 켜기 (4분)
1. https://render.com 에서 **Get Started**를 누르고 **GitHub로 가입**합니다.
2. 오른쪽 위 **New + → Blueprint**를 누릅니다.
3. 2단계에서 만든 저장소를 고르고 **Connect**를 누릅니다.
   - 저장소가 안 보이면 **Configure GitHub App**에서 그 저장소 접근을 허용합니다.
4. 이름(Blueprint Name)은 아무거나 입력합니다. 예) `myocat`
5. 아래쪽에 값을 넣는 칸이 나오면 다음처럼 채웁니다.
   | 칸 | 넣을 값 |
   |---|---|
   | `MYOCAT_PIN` | 0단계에서 정한 PIN |
   | `ANTHROPIC_API_KEY` | Claude API 키 (`sk-ant-...`) |
   | `SUPABASE_URL` | 1-5에서 복사한 Project URL |
   | `SUPABASE_SERVICE_KEY` | 1-5에서 복사한 Secret key |
   | `GEMINI_API_KEY`, `NTFY_TOPIC`, `GEMINI_IMAGE_MODEL` | 지금은 비워 둬도 됩니다 |
6. **Apply**를 누르고 3~5분 기다립니다. 진행 상황은 **Logs** 화면에 보입니다.
   - 성공하면 로그 끝에 `Application startup complete`가 보이고, 상태가 초록색 **Live**로 바뀝니다.
7. 서비스 화면 왼쪽 위에서 주소를 복사합니다. 예) `https://myocat-squad.onrender.com`
   - 같은 이름이 이미 있으면 뒤에 글자가 붙습니다.

---

## 4. 폰·태블릿에서 열기 (1분)
1. 폰 크롬(아이폰·아이패드는 사파리)에서 3-7에서 복사한 주소를 엽니다.
2. **접근 토큰 입력** 창이 뜨면 PIN을 입력하고 **저장 및 연결**을 누릅니다.
   - 이 창이 잠금 화면이에요. 한 번 입력하면 그 기기가 기억합니다.
3. 비서 카드 7장이 보이면 성공입니다.
4. 앱처럼 쓰려면:
   - 크롬: 메뉴(⋮) → **홈 화면에 추가**
   - 사파리: 공유 버튼 → **홈 화면에 추가**
5. 🎤 음성 지시도 https 주소라서 그대로 됩니다.

> 무료 요금제 서버는 **15분 동안 아무도 안 쓰면 잠듭니다.** 다시 열면 첫 화면까지 **1분쯤** 걸리고, 그다음부터는 빠릅니다.
> 아래 PC 워커가 켜져 있는 동안에는 워커가 30초마다 서버를 깨워 두기 때문에 바로 열립니다.
> 항상 즉시 열리게 하려면 Render에서 요금제를 **Starter(월 약 $7)**로 올리세요.

---

## 5. 내 PC — 편집이 워커 켜기 (3분)
편집이가 쓴 편집 지시서대로 **내 PC의 녹화본을 잘라서 저용량 미리보기 영상**을 만들어 올리는 프로그램입니다.
- 원본 영상은 밖으로 나가지 않습니다. 밖으로 나가는 건 파일 이름 목록과 완성된 미리보기뿐입니다.

1. 파일 탐색기에서 `E:\이풋볼 AI 비서 프로젝트\worker` 폴더를 엽니다.
2. **`워커실행.bat`을 더블클릭**합니다. 처음에는 필요한 프로그램을 설치하느라 1~2분 걸립니다.
3. 메모장이 열리면 세 줄을 고치고 **Ctrl+S로 저장한 뒤 메모장을 닫습니다.**
   ```
   SERVER_URL=https://myocat-squad.onrender.com      ← 3-7에서 복사한 주소
   MYOCAT_PIN=myocat2026goal                         ← Render에 넣은 PIN과 똑같이
   SOURCE_DIRS=D:\녹화본;D:\뮤팟소스                  ← 내 소스 폴더 (여러 개면 ; 로 구분)
   ```
4. 검은 창에 아래처럼 보이면 성공입니다. 확인했으면 검은 창을 닫으세요.
   ```
   편집이 워커 시작 — 서버 https://..., 30초마다 확인, 소스 폴더 2개
   소스 파일 이름 123개를 서버에 알렸습니다
   ```
5. **PC를 켤 때마다 자동으로 실행**되게 하려면:
   1. **`자동실행_등록.bat`을 더블클릭**합니다.
   2. "이 앱이 디바이스를 변경하도록 허용하시겠어요?"가 뜨면 **예**를 누릅니다.
   3. `등록 완료!`가 보이면 끝입니다.
   - 이제 원격 부팅으로 PC를 켜기만 해도, 로그인하지 않아도 1분 뒤 워커가 백그라운드에서 시작됩니다.
   - 진행 기록은 `worker\worker.log` 파일에 남습니다.
   - 끄고 싶으면 `자동실행_해제.bat`을 실행합니다.
   - 소스 폴더가 NAS 같은 **네트워크 드라이브**면 자동 실행 모드에서는 읽지 못할 수 있습니다. 이 경우 `워커실행.bat`을 직접 켜 두세요.

### 편집이 흐름
1. 대시보드에서 "이번 주 골 모음 쇼츠 편집해줘"처럼 지시합니다. 편집이에게 직접 지시해도 됩니다.
2. 편집이가 **편집 지시서**와 컷 목록을 씁니다. 피드에는 `편집 대기 (EDIT_PENDING)`가 뜹니다.
3. PC 워커가 30초 안에 작업을 가져갑니다. 피드에는 `편집 중 (PC 워커)`가 뜹니다.
4. 워커가 녹화본에서 해당 구간을 자르고 자막을 넣어 **480p 미리보기 MP4**를 만들어 올립니다.
   - 피드에는 `편집 미리보기 완료`가 뜨고 상태가 **컨펌 대기**로 바뀝니다. 폰 알림도 옵니다.
5. 폰에서 영상을 재생해 보고 **승인** 또는 **반려(사유 입력)**를 누릅니다.
   - 반려하면 편집이가 사유를 반영해 다시 만듭니다.
6. 본편집은 PC에서 합니다. `worker\outputs\<작업번호>\..._premiere.xml`을 Premiere Pro에서 **파일 → 가져오기**로 열면, **원본 화질**로 같은 컷이 타임라인에 잡혀 있습니다.

---

## 6. 처음 한 번 확인하기 (체크리스트)
- [ ] 폰에서 주소를 열면 PIN 창이 뜨고, PIN을 넣으면 카드 7장이 보인다.
- [ ] PC 브라우저에서 `<내 주소>/api/health`를 열면 `"storage":"supabase"`, `"pinConfigured":true`가 보인다.
  - 이 주소는 PIN 없이도 열립니다. 비밀 정보는 나오지 않습니다.
- [ ] 워커를 켜 두면 같은 화면에 `"workerOnline":true`가 보인다.
- [ ] 검색이에게 짧은 지시를 하나 보내 피드에 결과가 뜨는지 본다. ⚠️ 실제 AI 비용이 듭니다(한 번에 몇 십 원 수준).

---

## 7. 비용 줄이기 — 비서별 모델 바꾸기
`backend\models.toml`에서 정합니다.

| 비서 | 기본 | 모델 |
|---|---|---|
| 총괄이·기획이·검수이·디잔이·편집이 | heavy | Claude Sonnet 5.5 (똑똑함) |
| 검색이·올림이·새로 영입한 비서 | light | Claude Haiku 5.5 (약 20배 저렴) |

바꾸는 방법:
1. `models.toml`을 메모장으로 열어 `"heavy"`를 `"light"`로 바꾸는 식으로 고치고 저장합니다.
2. GitHub Desktop을 열면 바뀐 파일이 보입니다.
3. 왼쪽 아래 Summary에 `모델 변경`이라고 쓰고 **Commit to main** → 위쪽 **Push origin**을 누릅니다.
4. Render가 자동으로 다시 배포합니다(3~5분).

> 코드를 고친 뒤에도 같은 방법(Commit → Push)으로 올리면 자동 반영됩니다.

## 8. 무료 요금제에서 알아 둘 점
| 서비스 | 무료 한도 | 묘캣 스쿼드에서는 |
|---|---|---|
| Render | 월 750시간, 15분 미사용 시 잠듦 | 서버 1대는 한 달 내내 켜도 한도 안. 잠들면 첫 접속이 1분 느림 |
| Supabase | DB 500MB, 파일 1GB, **파일 1개 50MB**, 7일 동안 안 쓰면 일시정지 | 미리보기는 45MB 이하로 자동 조절. 매일 쓰거나 워커가 켜져 있으면 정지 안 됨 |
| Claude API | 쓴 만큼 결제 | 총괄이에게 한 번 지시하면 AI를 5~9번 부름. Console의 Usage에서 확인 |

- Supabase 파일이 1GB에 가까워지면 Supabase → Storage → `myocat-media` → `outputs`에서 오래된 미리보기를 지우세요.

## 9. 문제 해결
| 증상 | 해결 |
|---|---|
| 폰에서 주소를 열었는데 1분 넘게 하얀 화면 | 서버가 잠에서 깨는 중입니다. 2분 기다렸다가 새로고침 |
| "PIN(인증 토큰)이 맞지 않습니다" | 대소문자까지 정확히 다시 입력. Render → Environment의 `MYOCAT_PIN`과 비교 |
| "PIN 을 여러 번 틀려 15분 동안 잠겼습니다" | 보안 잠금입니다. 15분 뒤 다시 시도 |
| 화면 위에 "서버에 잠금 PIN이 설정되지 않았습니다" | Render → 서비스 → **Environment**에서 `MYOCAT_PIN`(6자 이상) 추가 → Save |
| Render Logs에 `Supabase 'squad_agents' 테이블을 읽지 못했습니다` | 1-4의 `schema.sql` Run을 안 했거나, URL·Secret key가 틀림 |
| 피드에 빨간 "Claude API 키가 올바르지 않습니다" | Render → Environment의 `ANTHROPIC_API_KEY` 확인 |
| 피드에 "PC 편집 실패 — 소스 파일을 찾지 못했습니다" | `worker\.env`의 `SOURCE_DIRS` 폴더 경로 확인. 그 폴더에 영상이 있는지 확인 |
| 피드에 `편집 대기`만 있고 진행이 안 됨 | PC가 꺼져 있거나 워커가 꺼져 있음. `worker\worker.log` 마지막 줄 확인 |
| 워커 창에 "PIN 이 맞지 않습니다" | `worker\.env`의 `MYOCAT_PIN`을 Render와 똑같이 |

## 10. 지금까지 쓰던 PC 버전은?
- `backend\실행하기.bat` + Tailscale로 쓰던 PC 버전도 그대로 실행됩니다. PC 버전 데이터는 `backend\data`, `media` 폴더에 따로 저장됩니다.
- 클라우드 버전은 **새 기록으로 시작**합니다. PC에 쌓인 지시·승인 기록은 PC에 그대로 남아 있습니다.
- 둘 중 하나만 쓰는 것을 권장합니다. 평소에는 클라우드 주소를 쓰세요.

## 파일 지도
| 파일 | 하는 일 |
|---|---|
| `render.yaml` | Render 배포 설정 |
| `backend\server.py` | 서버 (대시보드 제공, 비서 지휘, PIN 잠금, 워커 API) |
| `backend\store.py` | 저장소 (Supabase 또는 PC 폴더) |
| `backend\models.toml` | 비서별 AI 모델 (비용 절감) |
| `backend\schema.sql` | Supabase 표 만들기 |
| `backend\requirements.txt`, `backend\.env.example` | 서버 설치 목록, 설정 예시 |
| `worker\editor_worker.py` | PC 편집이 워커 |
| `worker\워커실행.bat` | 워커 설치 + 직접 실행 |
| `worker\자동실행_등록.bat` / `자동실행_해제.bat` | PC 부팅 시 자동 실행 켜기/끄기 |
| `.gitignore` | GitHub에 올리면 안 되는 파일 목록 |
