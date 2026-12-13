"""자동 DB 마이그레이션.

DATABASE_URL(Supabase Session pooler URI) 환경변수가 설정되어 있으면
콜드스타트 시 미적용 마이그레이션을 자동 실행한다.
미설정 시 조용히 건너뛴다 (수동 SQL 실행 방식과 병행 가능).

모든 문장은 IF NOT EXISTS 등으로 멱등하게 작성한다 —
이미 수동으로 적용한 변경과 겹쳐도 안전하다.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

MIGRATIONS: list[tuple[int, str]] = [
    (1, """
        create table if not exists favs (
          email text primary key,
          data jsonb not null default '{}'::jsonb
        );
    """),
    (2, """
        create table if not exists todos (
          id bigint generated always as identity primary key,
          email text not null,
          title text not null,
          done boolean not null default false,
          created_at timestamptz not null default now(),
          done_at timestamptz
        );
    """),
    (3, """
        alter table todos add column if not exists area text not null default 'work';
        alter table todos add column if not exists category text not null default '';
        alter table todos add column if not exists due_date date;
        alter table todos add column if not exists priority int not null default 2;
        create index if not exists todos_email_idx on todos (email, done, due_date);
    """),
    (4, """
        alter table todos add column if not exists parent_id bigint;
    """),
    (5, """
        create table if not exists reader_jobs (
          job_id text primary key,
          email text not null,
          result jsonb not null,
          created_at timestamptz not null default now()
        );
    """),
    (6, """
        create table if not exists gemini_usage (
          day date not null,
          kind text not null,
          requests int not null default 0,
          tokens bigint not null default 0,
          primary key (day, kind)
        );
        create or replace function bump_gemini_usage(d date, k text, t bigint)
        returns void language sql as $func$
          insert into gemini_usage (day, kind, requests, tokens)
          values (d, k, 1, t)
          on conflict (day, kind) do update
            set requests = gemini_usage.requests + 1,
                tokens = gemini_usage.tokens + excluded.tokens;
        $func$;
    """),
    (7, """
        create table if not exists genie_chats (
          id bigint generated always as identity primary key,
          email text not null,
          title text not null default '',
          messages jsonb not null default '[]'::jsonb,
          created_at timestamptz not null default now(),
          updated_at timestamptz not null default now()
        );
        create index if not exists genie_chats_email_idx
          on genie_chats (email, updated_at desc);
    """),
    (8, """
        create table if not exists quick_searches (
          id bigint generated always as identity primary key,
          email text not null,
          page text not null,
          label text not null,
          params jsonb not null default '{}'::jsonb,
          created_at timestamptz not null default now()
        );
        create index if not exists quick_searches_email_idx
          on quick_searches (email, page, created_at);
    """),
    (9, """
        create table if not exists english_sessions (
          id bigint generated always as identity primary key,
          email text not null,
          scenario text not null,
          level int not null default 1,
          messages jsonb not null default '[]'::jsonb,
          feedback jsonb,
          created_at timestamptz not null default now()
        );
        create index if not exists english_sessions_email_idx
          on english_sessions (email, created_at desc);
        create table if not exists english_scripts (
          id bigint generated always as identity primary key,
          email text not null,
          title text not null,
          source text not null default '',
          sentences jsonb not null default '[]'::jsonb,
          created_at timestamptz not null default now(),
          updated_at timestamptz not null default now()
        );
        create table if not exists english_cards (
          id bigint generated always as identity primary key,
          email text not null,
          front text not null,
          back text not null,
          note text not null default '',
          box int not null default 1,
          due_date date not null default current_date,
          created_at timestamptz not null default now()
        );
        create index if not exists english_cards_due_idx
          on english_cards (email, due_date);
    """),
    (10, """
        create table if not exists meetings (
          id bigint generated always as identity primary key,
          email text not null,
          title text not null default '',
          mode text not null default 'offline',
          transcript text not null default '',
          minutes jsonb,
          duration_sec int not null default 0,
          created_at timestamptz not null default now()
        );
        create index if not exists meetings_email_idx
          on meetings (email, created_at desc);
    """),
    (11, """
        create table if not exists google_tokens (
          email text primary key,
          refresh_token text not null,
          history_id text,
          watch_expiry bigint,
          updated_at timestamptz not null default now()
        );
        create table if not exists mail_items (
          id bigint generated always as identity primary key,
          email text not null,
          gmail_id text not null unique,
          thread_id text not null default '',
          sender text not null default '',
          subject text not null default '',
          snippet text not null default '',
          received_at timestamptz,
          category text not null default 'fyi',
          summary text not null default '',
          schedule jsonb,
          tasks jsonb not null default '[]'::jsonb,
          status text not null default 'new',
          created_at timestamptz not null default now()
        );
        create index if not exists mail_items_email_idx
          on mail_items (email, status, received_at desc);
    """),
    (12, """
        create table if not exists places (
          id bigint generated always as identity primary key,
          email text not null,
          name text not null,
          address text not null default '',
          lat double precision,
          lng double precision,
          category text not null default '',
          phone text not null default '',
          place_url text not null default '',
          status text not null default 'wish',
          rating int,
          menu text not null default '',
          note text not null default '',
          visited_at date,
          created_at timestamptz not null default now()
        );
        create index if not exists places_email_idx on places (email, status);
    """),
    (13, """
        create table if not exists routines (
          id bigint generated always as identity primary key,
          email text not null,
          title text not null,
          area text not null default 'personal',
          category text not null default '',
          weekdays text not null default '0123456',
          goal text not null default '',
          active boolean not null default true,
          created_at timestamptz not null default now()
        );
        create index if not exists routines_email_idx on routines (email, active);
        create table if not exists routine_logs (
          routine_id bigint not null,
          day date not null,
          email text not null,
          created_at timestamptz not null default now(),
          primary key (routine_id, day)
        );
        create index if not exists routine_logs_email_idx on routine_logs (email, day);
    """),
    (14, """
        alter table routines add column if not exists weekly_goal int not null default 0;
    """),
    (15, """
        create table if not exists trend_keywords (
          id bigint generated always as identity primary key,
          email text not null,
          keyword text not null,
          active boolean not null default true,
          created_at timestamptz not null default now()
        );
        create index if not exists trend_keywords_email_idx
          on trend_keywords (email, active);
        create table if not exists trend_videos (
          id bigint generated always as identity primary key,
          email text not null,
          video_id text not null,
          title text not null default '',
          channel text not null default '',
          channel_subs bigint not null default 0,
          views bigint not null default 0,
          likes bigint not null default 0,
          comments bigint not null default 0,
          duration_sec int not null default 0,
          published_at timestamptz,
          thumb text not null default '',
          keyword text not null default '',
          source text not null default 'search',
          tags jsonb not null default '[]'::jsonb,
          description text not null default '',
          collected_at timestamptz not null default now(),
          unique (email, video_id)
        );
        create index if not exists trend_videos_email_idx
          on trend_videos (email, collected_at desc);
        create table if not exists trend_reports (
          id bigint generated always as identity primary key,
          email text not null,
          kind text not null default 'report',
          data jsonb not null default '{}'::jsonb,
          created_at timestamptz not null default now()
        );
        create index if not exists trend_reports_email_idx
          on trend_reports (email, kind, created_at desc);
        create table if not exists trend_refs (
          id bigint generated always as identity primary key,
          email text not null,
          url text not null,
          platform text not null default '',
          title text not null default '',
          thumb text not null default '',
          analysis jsonb not null default '{}'::jsonb,
          created_at timestamptz not null default now()
        );
        create index if not exists trend_refs_email_idx
          on trend_refs (email, created_at desc);
    """),
    (16, """
        alter table trend_videos add column if not exists region text not null default 'KR';
        alter table trend_keywords add column if not exists region text not null default 'KR';
        create index if not exists trend_videos_region_idx
          on trend_videos (email, region, collected_at desc);
    """),
    (17, """
        create schema if not exists epub_private;
        revoke all on schema epub_private from public;
        create table if not exists epub_private.library (
          email text not null, job text not null, info text not null,
          files text not null default '{}', done integer not null default 0,
          updated_at bigint not null, primary key (email, job)
        );
        create table if not exists epub_private.steps (
          email text not null, job text not null, idx integer not null, body text not null,
          primary key (email, job, idx),
          foreign key (email, job) references epub_private.library(email, job) on delete cascade
        );
        revoke all on all tables in schema epub_private from public;
    """),
]

_ran = False


def database_url() -> str | None:
    return (os.environ.get("DATABASE_URL") or "").strip() or None


def run() -> None:
    """미적용 마이그레이션 실행. 실패해도 앱 기동을 막지 않는다."""
    global _ran
    if _ran:
        return
    _ran = True
    url = database_url()
    if not url:
        return
    try:
        import psycopg

        with psycopg.connect(url, autocommit=True, connect_timeout=8) as conn:
            conn.execute(
                "create table if not exists schema_migrations "
                "(version int primary key, applied_at timestamptz default now())"
            )
            applied = {row[0] for row in
                       conn.execute("select version from schema_migrations").fetchall()}
            for version, sql in MIGRATIONS:
                if version in applied:
                    continue
                conn.execute(sql)
                conn.execute(
                    "insert into schema_migrations (version) values (%s)", (version,)
                )
                logger.info("마이그레이션 v%d 적용", version)
    except Exception as e:  # 마이그레이션 실패가 서비스 전체를 막으면 안 됨
        logger.error("자동 마이그레이션 실패: %s", e)


def applied_version() -> int | None:
    """적용된 최신 마이그레이션 버전 (DATABASE_URL 미설정/오류 시 None)."""
    status = db_status()
    return int(status[3:]) if status.startswith("ok:") else None


def db_status() -> str:
    """'unset' | 'ok:N' | 'error:<사유 요약>' — 비밀정보는 노출하지 않는다."""
    url = database_url()
    if not url:
        return "unset"
    try:
        import psycopg

        with psycopg.connect(url, autocommit=True, connect_timeout=5) as conn:
            row = conn.execute(
                "select coalesce(max(version), 0) from schema_migrations"
            ).fetchone()
            return f"ok:{row[0] if row else 0}"
    except Exception as e:
        reason = str(e).split("\n")[0][:120]
        return f"error:{type(e).__name__}: {reason}"
