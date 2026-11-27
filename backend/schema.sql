-- =====================================================================
--  묘캣 AI 스쿼드 — Supabase 테이블 만들기
--  Supabase 대시보드 → SQL Editor → New query → 이 파일 전체를 붙여 넣고 Run.
--  여러 번 실행해도 안전합니다 (이미 있으면 건너뜀).
--
--  보안: 모든 테이블에 RLS(행 단위 보안)를 켜고 정책을 만들지 않습니다.
--  → 공개 키(anon)로는 아무것도 못 읽고, 서버의 service_role(secret) 키로만 읽고 씁니다.
-- =====================================================================

-- 1) 스쿼드 정보 (기본 비서 7명 + 커스텀 영입 비서)
create table if not exists public.squad_agents (
  id            text primary key,              -- chonggwal, gihwek, ... 또는 c_xxxxxx(영입 비서)
  name          text not null,
  role          text,
  position      text,
  ovr           int  default 80 check (ovr between 1 and 99),
  system_prompt text,
  image_url     text default '',               -- /media/_cards/<id>.png?v=...
  kind          text,                          -- research | plan | design | edit | upload ...
  tier          text default '',               -- light | heavy | '' (models.toml 기본값 사용)
  custom        boolean default false,         -- 커스텀 영입 비서면 true
  sort_order    int default 0,
  updated_at    timestamptz default now()
);

-- 2) 위임 규칙 (한 줄만 사용, id = 1)
create table if not exists public.squad_policy (
  id           int primary key default 1 check (id = 1),
  auto_approve jsonb not null default '{"research": true, "plan": false, "design": false, "edit": false, "upload": false}',
  notes        text default '',
  updated_at   timestamptz default now()
);

-- 3) 작업 피드 (비서끼리 주고받은 일, 컨펌 요청, 결과물 링크)
create table if not exists public.feed_items (
  id          text primary key,                -- f_...
  seq         bigint not null,                 -- 화면이 since=seq 로 새 항목만 가져감 (갱신될 때마다 커짐)
  job_id      text,
  created_at  timestamptz default now(),
  from_agent  text,
  to_agent    text,
  kind        text,                            -- command|dispatch|research|plan|design|edit|review|upload|report|status|error
  title       text,
  body        text,
  media       jsonb default '[]',              -- [{"type":"video","url":"/media/outputs/a.mp4","name":"a.mp4"}]
  confirm     jsonb,                           -- null | {"level":"owner","state":"pending"} ...
  meta        jsonb,                           -- 서버 내부용 (다음 단계 진행 정보)
  updated_at  timestamptz default now()
);
create index if not exists feed_items_seq_idx on public.feed_items (seq desc);
create index if not exists feed_items_job_idx on public.feed_items (job_id);

-- 4) 검수·반려 학습 로그
--    source = 'owner'  : 묘캣님이 승인/반려한 기록 (반려 사유는 모든 비서 프롬프트에 '배운 기준'으로 들어감)
--    source = 'geomsu' : 검수이가 통과/재작업/애매 판단한 기록
create table if not exists public.review_logs (
  id                  bigserial primary key,
  created_at          timestamptz default now(),
  source              text not null check (source in ('owner', 'geomsu')),
  job_id              text,
  item_id             text,
  item_title          text,
  kind                text,
  decision            text,                    -- owner: approved|rejected  /  geomsu: pass|redo|ask
  feedback            text default '',         -- 반려 사유 또는 검수 이유
  redo_agent          text,
  owner_would_approve text                     -- 검수이의 '묘캣님 승인 예측' yes|no|unsure
);
create index if not exists review_logs_source_idx on public.review_logs (source, id desc);

-- 5) 지시 기록
create table if not exists public.commands (
  id         bigserial primary key,
  created_at timestamptz default now(),
  job_id     text,
  target     text,
  command    text
);

-- 6) 편집 작업 큐 (PC 편집이 워커가 30초마다 확인)
create table if not exists public.edit_jobs (
  id           text primary key,               -- e_...
  job_id       text,
  status       text not null default 'EDIT_PENDING',
  command      text,
  instructions text,                           -- 편집이가 쓴 편집 지시서
  clips        jsonb default '[]',             -- [{"file":"녹화본/a.mp4","start":"00:01:05","end":"00:01:20","caption":"..."}]
  result       jsonb default '{}',             -- {"files":[...], "note":"..."}
  error        text default '',
  worker       text default '',
  feed_item_id text,
  created_at   timestamptz default now(),
  updated_at   timestamptz default now()
);
create index if not exists edit_jobs_status_idx on public.edit_jobs (status, created_at);
-- 작업 상태값 (예전에 만든 표도 이 줄로 새 상태값을 받게 됨 — 여러 번 실행해도 안전)
--   장면 분석 → 미리보기 편집 → 컨펌 → 완성본 렌더링 → 완성
alter table public.edit_jobs drop constraint if exists edit_jobs_status_check;
alter table public.edit_jobs add constraint edit_jobs_status_check check (status in (
  'PREMIERE_PENDING', 'PREMIERE_EDITING', 'ANALYZE_PENDING', 'ANALYZING', 'EDIT_PENDING', 'EDITING', 'CONFIRM_PENDING',
  'RENDER_PENDING', 'RENDERING', 'DONE', 'APPROVED', 'REJECTED', 'FAILED', 'CANCELLED'));

-- 7) 기타 설정값 (PC 워커가 보낸 소스 파일 이름 목록 등)
create table if not exists public.app_kv (
  key        text primary key,
  value      jsonb,
  updated_at timestamptz default now()
);

-- RLS 켜기 (정책 없음 = service_role 키만 접근 가능)
alter table public.squad_agents enable row level security;
alter table public.squad_policy enable row level security;
alter table public.feed_items   enable row level security;
alter table public.review_logs  enable row level security;
alter table public.commands     enable row level security;
alter table public.edit_jobs    enable row level security;
alter table public.app_kv       enable row level security;

-- 서버(service_role) 키에 읽기·쓰기 권한 주기
-- (요즘 Supabase 는 SQL 로 만든 표에 권한을 자동으로 주지 않음 → 없으면 'permission denied' 오류)
-- anon·authenticated(공개 키)에는 주지 않습니다.
grant usage on schema public to service_role;
grant select, insert, update, delete on all tables in schema public to service_role;
grant usage, select on all sequences in schema public to service_role;

-- 기본 위임 규칙 한 줄
insert into public.squad_policy (id) values (1) on conflict (id) do nothing;

-- =====================================================================
--  파일 저장소 (Storage) — 썸네일, 편집 미리보기 MP4, 기획안 문서, 카드 이미지
--  비공개(private) 버킷: 대시보드는 서버가 만들어 주는 1시간짜리 서명 주소로 재생합니다.
--  무료 요금제는 파일 1개당 최대 50MB 입니다.
-- =====================================================================
insert into storage.buckets (id, name, public, file_size_limit)
values ('myocat-media', 'myocat-media', false, 52428800)
on conflict (id) do nothing;
