-- GitHub Trending · Supabase 常开触发（pg_cron + pg_net + Vault）
--
-- 目标：不依赖 GitHub Actions 的 schedule（实测会延迟 8–16 小时甚至漏跑），
--      由 Supabase 每天 00:40 UTC 触发一次 workflow_dispatch；
--      GitHub runner 继续跑现有 Python 爬虫（HTML 解析 + 写三张表）。
--
-- 前置：一个 fine-grained GitHub PAT，只对本仓库开 Actions: Read and write。
--      （classic PAT 也行：repo + workflow）
--      在 Supabase SQL Editor 执行一次，把 <TOKEN> 换成实际 token：
--        select vault.create_secret('<TOKEN>', 'github_trending_token',
--               'fine-grained PAT: Actions write on fhyu349/github-trending');
--
-- 然后整段执行本文件。执行后手动测一次：
--   select public.github_trending_dispatch();
--   -- 等 5 秒
--   select id, status_code, left(content, 300)
--   from net._http_response order by id desc limit 1;
-- 如果 status_code=204，说明 GitHub 已接受触发（204 无响应体）。
-- 如果是 401/403，检查 token 的 Actions 权限；404 检查仓库/工作流名。

create extension if not exists pg_cron;
create extension if not exists pg_net;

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
    url := 'https://api.github.com/repos/fhyu349/github-trending/actions/workflows/daily.yml/dispatches',
    body := jsonb_build_object(
      'ref', 'main',
      'inputs', jsonb_build_object('skip_existing', 'true')
    ),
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

-- 重建定时任务（先清同名）
do $$
begin
  perform cron.unschedule(jobname)
  from cron.job
  where jobname = 'github-trending-dispatch';
exception when others then
  null;
end $$;

select cron.schedule('github-trending-dispatch', '40 0 * * *',
                     $$select public.github_trending_dispatch();$$);

-- 安全：只让 cron 的 definer（postgres）和 service_role 执行；anon 不能触发
revoke execute on function public.github_trending_dispatch() from public, anon, authenticated;
grant execute on function public.github_trending_dispatch() to service_role;

-- 查看任务 / 最近触发
-- select jobid, jobname, schedule, active from cron.job order by jobid;
-- select id, status_code, timed_out, error_msg, created
-- from net._http_response order by id desc limit 5;
