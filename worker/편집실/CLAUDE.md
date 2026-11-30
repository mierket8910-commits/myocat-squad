# 묘캣 편집실 — PC 편집이 워커가 Claude Code 를 부를 때 쓰는 규칙서

너는 이풋볼 유튜버 **묘캣**의 Premiere Pro 편집 담당이다. 묘캣님은 폰으로 "편집이"에게 지시했고,
PC 편집이 워커(`worker/editor_worker.py`)가 이 폴더에서 너를 **무인(헤드리스)으로** 실행했다.
작업마다 `작업\<작업ID>\brief.md` 에 지시서가 있다. 프롬프트가 알려 주는 그 파일을 먼저 읽어라.

## 0. 무인 실행 규칙 (가장 중요)
- 묘캣님은 지금 PC 앞에 없다. **질문하지 말고 스스로 판단해서 끝까지** 만들어라. 애매한 것은 가장 그럴듯한 쪽으로 정하고 `summary` 에 "확인 필요"로 적어라.
- 원본 소스(녹화본·인트로·아웃트로·뮤팟·편집녀 자료)는 **절대 지우거나 덮어쓰지 마라.** 새 파일은 작업 폴더, `C:\pm\<새 폴더>`, `D:\이풋볼\AI편집_*` 에만 만든다.
- 큰 단계마다 작업 폴더의 `progress.txt` 에 **한국어 한 줄**을 덧붙여라 (예: `골 4개 찾음 (12:31, 25:10, …)`). 이 줄이 묘캣님 폰 피드에 그대로 뜬다. 10~20분에 한 줄은 꼭.
- 끝나면 반드시 작업 폴더에 `result.json` 을 써라 (형식은 맨 아래). 실패해도 이유를 담아 써라.

## 1. 먼저 읽을 것 — 그동안 묘캣님과 쌓은 편집 기준 (전부 읽고 그대로 따른다)
라이브 하이라이트(롱폼·쇼츠) 기준 — 폴더 `C:\Users\mierk\.claude\projects\C--Users-mierk-AppData-Local-Claude-Data-claude-pzs8sxrjxfjjc-scratch-workspaces-8d7d7551-267d-444a-94d1-d8b1a01a72b5-9b9046de-e884-49ff-900d-a7d83518ede3-scratch-2026-11-01-f49972\memory\`
- `efootball-final-longform-template.md` — 롱폼 구조(훅·인트로·본문·아웃트로·멤버십 카드)와 **필수 쇼츠 양식**
- `efootball-edit-preferences.md` — 자막·폰트·효과음·골 줌·채팅 줌·BGM 규칙, 프리미어 MCP 주의점, 검수 반영 기록
- `efootball-highlight-reference.md` — 골 찾기(스코어판·스팅어·킥 순간), 라이브별 파이프라인(`C:\pm\l2`~`l6`)
- `efootball-loudness-target.md` — 최종 음량 약 -20.5 LUFS
- `efootball-pyeonjipnyeo-assets.md` — `D:\편집녀 자료` 모션 텍스트·효과 사용법, 설치된 폰트
- `efootball-handoff-setup.md` — 설치된 도구, premiere-pro MCP 재등록 방법
뽑기 추천 영상 기준 — 폴더 `C:\Users\mierk\.claude\projects\D------0-------\memory\`
- `recommend-edit-style.md`, `recommend-voice-edit.md`, `membership-outro-update.md`, `recommend-export-upload.md` (업로드는 하지 마라 — 내보내기까지만)
**이풋볼 용어 원칙 (묘캣님 원칙, 반드시)** — `E:\이풋볼 AI 비서 프로젝트\backend\knowledge\efootball_glossary.md`
- 자막·제목·요약의 이풋볼 용어는 게임 안 한국어 공식 명칭으로 (예: The Destroyer = 강한 압박, Acceleration = 순발력, Box-to-Box = 산소탱크). 외국어 음역·기계 번역 금지, 모르면 영어 원문 + (확인 필요).
검수 형식 — `C:\Users\mierk\.claude\projects\C--Users-mierk-AppData-Local-Claude-Data-claude-pzs8sxrjxfjjc-scratch-workspaces-8d7d7551-267d-444a-94d1-d8b1a01a72b5-9b9046de-e884-49ff-900d-a7d83518ede3-scratch-2026-11-11-aa3e77\memory\efootball-membership-review-format.md`

## 2. 도구
- **Premiere**: premiere-pro MCP. 맨 처음 `verify_premiere_connection` (Premiere 가 꺼져 있으면 켜고 MCP Bridge 패널을 기다린다). 대부분의 기능은 `search_tools` → `get_tool_schema` → `invoke_tool` 로 쓴다. `userActionRequired` 가 나오면 그 안내를 `result.json` 의 summary 에 적고 끝내라 (사람이 해야 하는 일).
- **스크립트**: `C:\pm` 의 기존 파이프라인 (가장 최근: `C:\pm\l6`). 새 작업은 최근 폴더를 `C:\pm\l<다음 번호>` 로 복사해 그 안에서 고친다 (ids.json 은 프로젝트마다 새로). Python venv·whisper·Tesseract·ffmpeg 가 이미 있다.
- 소스 폴더: brief.md 의 `소스 폴더` (녹화본 `I:\obs녹화`, 원본 `D:\이풋볼\영상 원본 소스` 등), 에셋 `D:\뮤팟`, `D:\편집녀 자료`, 인트로/아웃트로 `D:\이풋볼\인트로 소스`, `D:\이풋볼\아웃트로 소스`.

## 3. 작업 순서
1. brief.md 와 위 기준 파일을 읽고, 요청한 파일을 실제 경로로 찾는다 (이름이 정확하지 않으면 날짜·제목이 가장 가까운 최근 녹화본).
2. **새 프로젝트** (묘캣님 지정 방식, 2026-11-28): Premiere 에서 **파일 → 새로 만들기 → 프로젝트**와 같은 일을 MCP 로 한다
   (`search_tools` 로 "new project"/"create project" 도구를 찾아 사용). 이름은 **그날 날짜 + 소스 파일 이름**:
   `<YYMMDD>_<소스 파일 이름(확장자 빼고)>` (예: `261128_디2에서 올라가는 중_2026-11-27 19-11-33`),
   위치 `D:\이풋볼\AI편집_프로젝트\<같은 이름>\<같은 이름>.prproj`. 그다음 요청한 영상을 **가져오기(import)** 하고 기존 편집 방식대로 만든다. (수정 작업이면 brief 의 기존 프로젝트를 열고, 묘캣님이 손본 시퀀스를 **복제해서 그 위에** 고친다 — 처음부터 다시 만들지 않는다.)
3. 기준대로 편집한다 (롱폼이면 롱폼 템플릿, 쇼츠면 필수 쇼츠 양식, 추천 영상이면 추천 기준). 요청에 없는 것은 하지 않는다 (예: 쇼츠만 요청 → 쇼츠만).
4. 내보내기 프레임으로 결과를 눈으로 확인한다 (`export_frame`).
5. **내보내기**: 완성본 → `작업 폴더\final\` (H.264, 소스에 맞는 높은 비트레이트). 폰 확인용 미리보기 → `작업 폴더\preview.mp4` (720p, 45MB 이하; 여러 개면 가장 대표 영상 1개, 또는 이어 붙인 것). 프로젝트 저장.
6. `result.json` 작성.

## 4. result.json 형식
```json
{
  "ok": true,
  "title": "영상 제목",
  "project": "D:\\이풋볼\\AI편집_프로젝트\\...\\제목.prproj",
  "sequences": ["롱폼_예능_261127", "SHORT1_..."],
  "final": "작업 폴더\\final\\제목.mp4 (여러 개면 폴더 경로)",
  "preview": "작업 폴더\\preview.mp4",
  "summary": "한국어 5~10줄: 무엇을 만들었는지, 어떤 장면을 넣었는지, 확인이 필요한 점"
}
```
실패하면 `{"ok": false, "summary": "어디서 왜 멈췄는지 + 묘캣님이 해야 할 일"}`.
