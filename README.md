# GitHub Trending · 采集

每天 UTC 00:40 由 GitHub Actions 抓一次 GitHub Trending（日/周/月 × 主要语言），
**数据直接写进 Supabase**（不落仓库）。仓库只存代码。

## 数据源

网页，无接口，靠解析 HTML：

```
https://github.com/trending?since=daily|weekly|monthly[&language=<lang>]
```

采集语言：全部、python、javascript、typescript、go、rust、java、c++、c#（共 9 档 × 3 周期）。

## 目录

```
scripts/01_抓取_趋势榜.py     抓取 + 写 Supabase + 按周期清理
.github/workflows/daily.yml  每天一次的定时任务
```

## 数据存在哪（三张表分开）

| 表 | 周期 | 保留 |
| --- | --- | --- |
| `trending_daily` | 日榜 | 15 天 |
| `trending_weekly` | 周榜 | 14 天 |
| `trending_monthly` | 月榜 | 30 天 |

字段（三张表一致）：

| 列 | 含义 |
| --- | --- |
| `captured_at` | 抓取日期（date） |
| `period` | daily / weekly / monthly |
| `language` | 语言档位，`all` 表示全站 |
| `rank` | 榜内名次 |
| `repo` | `owner/name` |
| `url` / `description` / `lang` | 仓库地址、简介、主语言 |
| `stars_total` | 总星数 |
| `stars_period` | 本期新增星数（今日/本周/本月） |
| `forks` | fork 数 |

主键 `(captured_at, language, repo)`。

## 密钥

仓库 Settings → Secrets：`SUPABASE_URL`、`SUPABASE_SERVICE_KEY`。

## 本地运行

```bash
python scripts/01_抓取_趋势榜.py                        # 全量
python scripts/01_抓取_趋势榜.py --period daily          # 只抓日榜
python scripts/01_抓取_趋势榜.py --period daily --language python --dry-run
```

零依赖，只用标准库。

本机由 `61129 数据集中心` 从 Supabase 接续入库。

## 调度：Supabase pg_cron 常开触发（推荐）

GitHub schedule 实测会延迟 8–16 小时甚至漏跑。用 Supabase
`pg_cron + pg_net + Vault` 每天 00:40 UTC 调 workflow_dispatch，
GitHub runner 继续跑本脚本：

- SQL：`supabase/02_trending_dispatch.sql`
- Secret：Supabase Vault 存 fine-grained PAT（只对本仓库开 Actions: write）
- 默认 `--skip-existing`：当天已有数据就跳过，先到先写，不覆盖
- GitHub 自己的 `schedule` 保留作兜底；两者都先到先写

本地/手动强制刷新：

```bash
python scripts/01_抓取_趋势榜.py            # 不带 --skip-existing，直接覆盖当天
```
