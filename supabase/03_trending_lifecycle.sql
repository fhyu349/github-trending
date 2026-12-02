-- GitHub Trending · 生命周期档案（repos + developers）
--
-- 口径：GitHub Trending 是“请求时刻往前 24h/7d/30d”的滚动窗口，不是日历桶。
--      每小时采样一次，按项目 upsert：
--        first_seen_at = 最早观测到在榜
--        last_seen_at  = 最后一次观测到在榜
--        max_stars_total  = 在榜期间观测到的最高总星
--        max_stars_period = 在榜期间观测到的最高周期涨星
--        best_rank = 在榜期间最好名次
--
-- 前置：Vault 里已有 fine-grained PAT（Actions: write）：
--   select vault.create_secret('<TOKEN>', 'github_trending_token',
--          'fine-grained PAT: Actions write on fhyu349/github-trending');
--
-- 执行后手动验证：
--   select public.github_trending_dispatch();
--   select id, status_code, left(content,300) from net._http_response order by id desc limit 1;
--   -- 204 = GitHub 已接受触发

create extension if not exists pg_cron;
create extension if not exists pg_net;

-- ---------------------------------------------------------------- 表

create table if not exists public.trending_repos (
  period           text not null check (period in ('daily','weekly','monthly')),
  repo             text not null,
  url              text,
  description      text,
  lang             text,
  forks            bigint,
  built_by         text,
  sponsorable      boolean,
  best_rank        integer,
  first_seen_at    timestamptz not null,
  last_seen_at     timestamptz not null,
  max_stars_total  bigint,
  max_stars_period bigint,
  primary key (period, repo)
);

create table if not exists public.trending_devs (
  period                     text not null check (period in ('daily','weekly','monthly')),
  login                      text not null,
  display_name               text,
  avatar_url                 text,
  profile_url                text,
  popular_repo               text,
  popular_repo_description   text,
  meta_label                 text,
  meta_value                 text,
  best_rank                  integer,
  first_seen_at              timestamptz not null,
  last_seen_at               timestamptz not null,
  primary key (period, login)
);

create index if not exists trending_repos_last_seen_idx
  on public.trending_repos (period, last_seen_at desc);
create index if not exists trending_devs_last_seen_idx
  on public.trending_devs (period, last_seen_at desc);

-- 本机只用 anon 只读；写由 GitHub Actions 的 service_role 完成
alter table public.trending_repos enable row level security;
alter table public.trending_devs  enable row level security;

drop policy if exists "anon read trending_repos" on public.trending_repos;
create policy "anon read trending_repos" on public.trending_repos
  for select to anon using (true);
drop policy if exists "anon read trending_devs" on public.trending_devs;
create policy "anon read trending_devs" on public.trending_devs
  for select to anon using (true);

grant select on public.trending_repos, public.trending_devs to anon;

-- ---------------------------------------------------------------- 触发

create or replace function public.github_trending_dispatch()
returns bigint
language plpgsql
security definer
as $$
declare
  rid bigint;
  token text;
begin
  select decrypted_secret into token
  from vault.decrypted_secrets
  where name = 'github_trending_token';

  if token is null or token = '' then
    raise exception '缺少 vault secret: github_trending_token';
  end if;

  select net.http_post(
    url := 'https://api.github.com/repos/fhyu349/github-trending/actions/workflows/hourly.yml/dispatches',
    body := jsonb_build_object('ref', 'main'),
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || token,
      'Accept', 'application/vnd.github+json',
      'Content-Type', 'application/json',
      'User-Agent', 'supabase-pg-cron'
    ),
    timeout_milliseconds := 20000
  ) into rid;

  return rid;
end $$;

-- 清掉旧任务（日榜的 github-trending-dispatch 和重复执行的本任务）
do $$
begin
  perform cron.unschedule(jobname)
  from cron.job
  where jobname in ('github-trending-dispatch', 'github-trending-hourly');
exception when others then
  null;
end $$;

-- 每小时整点触发；GitHub Actions 只保留 workflow_dispatch，不再用 schedule
select cron.schedule('github-trending-hourly', '0 * * * *',
                     $$select public.github_trending_dispatch();$$);

revoke execute on function public.github_trending_dispatch() from public, anon, authenticated;
grant execute on function public.github_trending_dispatch() to service_role;

-- 查看任务 / 最近触发
-- select jobid, jobname, schedule, active from cron.job order by jobid;
-- select id, status_code, timed_out, error_msg, created from net._http_response order by id desc limit 5;
