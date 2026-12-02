#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 GitHub Trending 全站榜（Repositories / Developers × 日/周/月），
按项目 upsert 到 Supabase 的生命周期档案表。

口径：
  GitHub Trending 是“请求时刻往前 24h/7d/30d”的滚动窗口，不是日历桶。
  每小时抓一次，按项目合并：
    first_seen_at    最早观测到在榜
    last_seen_at     最后一次观测到在榜
    max_stars_total  在榜期间观测到的最高总星
    max_stars_period 在榜期间观测到的最高周期涨星
    best_rank        在榜期间最好名次

表：
  trending_repos  (period, repo)   仓库档案
  trending_devs   (period, login)  开发者档案

环境变量：SUPABASE_URL / SUPABASE_SERVICE_KEY
用法：
  python scripts/04_抓取_项目档案.py
  python scripts/04_抓取_项目档案.py --dry-run
  python scripts/04_抓取_项目档案.py --period daily --track repos
"""

from __future__ import annotations

import argparse
import gzip
import html as html_lib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

BASE = "https://github.com/trending"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
PERIODS = ("daily", "weekly", "monthly")
TRACKS = ("repos", "devs")

SB_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(text: str) -> int:
    try:
        return int(re.sub(r"[^\d]", "", text or ""))
    except (TypeError, ValueError):
        return 0


def _text(fragment: str) -> str:
    fragment = re.sub(r"<script.*?</script>|<style.*?</style>", " ", fragment, flags=re.S)
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html_lib.unescape(fragment)).strip()


def fetch(url: str, retries: int = 3, timeout: int = 45) -> str:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    data = gzip.decompress(data)
                return data.decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            last = exc
            if 400 <= exc.code < 500 and exc.code != 429:
                break
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"请求失败 {url}: {last}")


# ------------------------------------------------------------------ 解析

def parse_repos(html: str, period: str, observed_at: str) -> list[dict]:
    rows = []
    blocks = re.findall(r'<article class="Box-row">(.*?)</article>', html, re.S)
    for i, block in enumerate(blocks, 1):
        m = re.search(r'<h2[^>]*>.*?href="/([^"]+)"', block, re.S)
        if not m:
            continue
        repo = html_lib.unescape(m.group(1)).strip().strip("/")
        desc = re.search(r'<p class="col-9[^"]*">(.*?)</p>', block, re.S)
        lang = re.search(r'itemprop="programmingLanguage">\s*([^<]+?)\s*<', block)
        stars = re.findall(r'href="/[^"]+/stargazers"[^>]*>(.*?)</a>', block, re.S)
        forks = re.findall(r'href="/[^"]+/forks"[^>]*>(.*?)</a>', block, re.S)
        period_stars = re.search(r"([\d,]+)\s*stars\s*(?:today|this week|this month)",
                                 _text(block))
        built_by = re.findall(r'alt="@([^"]+)"', block)
        rows.append({
            "period": period,
            "repo": repo,
            "url": f"https://github.com/{repo}",
            "description": _text(desc.group(1)) if desc else "",
            "lang": html_lib.unescape(lang.group(1)).strip() if lang else "",
            "forks": _num(_text(forks[-1])) if forks else 0,
            "built_by": ",".join(built_by[:5]),
            "sponsorable": "/sponsors/" in block,
            "rank": i,
            "stars_total": _num(_text(stars[-1])) if stars else 0,
            "stars_period": _num(period_stars.group(1)) if period_stars else 0,
            "first_seen_at": observed_at,
            "last_seen_at": observed_at,
        })
    return rows


def parse_devs(html: str, period: str, observed_at: str) -> list[dict]:
    rows = []
    parts = re.split(r'(?=<article class="Box-row d-flex")', html)
    blocks = [p for p in parts if p.startswith('<article class="Box-row d-flex"')]
    for i, block in enumerate(blocks, 1):
        img = re.search(r'<img class="rounded avatar-user"[^>]*src="([^"]+)"[^>]*alt="@([^"]+)"', block)
        if not img:
            continue
        avatar = html_lib.unescape(img.group(1))
        login = html_lib.unescape(img.group(2)).strip()
        rank = re.search(r'class="Link color-fg-muted f6">(\d+)</a>', block)
        name = re.search(r'<h1 class="h3[^"]*"[^>]*>\s*<a[^>]*>(.*?)</a>', block, re.S)
        popular = re.search(
            r'data-ga-click="Explore, go to repository[^"]*"[^>]*href="/([^"/]+/[^"/]+)"',
            block)
        pdesc = re.search(r'<div class="f6 color-fg-muted mt-1">\s*(.*?)\s*</div>', block, re.S)

        meta_label, meta_value = "", ""
        sr = re.search(r'<span class="sr-only">(Works for|Is from)([^<]*)</span>', block)
        if sr:
            meta_label = sr.group(1)
            meta_value = sr.group(2).strip()
        else:
            joined = re.search(r'Joined on\s+([^<]+)</p>', block)
            if joined:
                meta_label = "Joined on"
                meta_value = joined.group(1).strip()

        rows.append({
            "period": period,
            "login": login,
            "display_name": _text(name.group(1)) if name else login,
            "avatar_url": avatar,
            "profile_url": f"https://github.com/{login}",
            "popular_repo": html_lib.unescape(popular.group(1)) if popular else "",
            "popular_repo_description": _text(pdesc.group(1)) if pdesc else "",
            "meta_label": meta_label,
            "meta_value": meta_value,
            "rank": int(rank.group(1)) if rank else i,
            "first_seen_at": observed_at,
            "last_seen_at": observed_at,
        })
    return rows


# ------------------------------------------------------------------ Supabase

def sb(path: str, method: str = "GET", payload=None, extra: dict | None = None):
    url = f"{SB_URL}/rest/v1/{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}",
               "Content-Type": "application/json"}
    headers.update(extra or {})
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode()
            return resp.status, (json.loads(body) if body.strip() else None)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")
        raise RuntimeError(f"Supabase {exc.code}: {detail[:500]}") from exc


def get_existing(table: str, period: str) -> dict[str, dict]:
    _st, rows = sb(f"{table}?select=*&period=eq.{period}")
    return {r["repo" if table == "trending_repos" else "login"]: r for r in (rows or [])}


def upsert(table: str, rows: list[dict]) -> None:
    if not rows:
        return
    key = "repo" if table == "trending_repos" else "login"
    for i in range(0, len(rows), 200):
        sb(f"{table}?on_conflict=period,{key}", "POST", rows[i:i + 200],
           {"Prefer": "resolution=merge-duplicates,return=minimal"})


# ------------------------------------------------------------------ 合并

def merge_repo(row: dict, old: dict | None) -> dict:
    rank = row.pop("rank")
    stars_total = row.pop("stars_total")
    stars_period = row.pop("stars_period")
    if old:
        row["first_seen_at"] = min(old.get("first_seen_at") or row["last_seen_at"],
                                   row["last_seen_at"])
        row["last_seen_at"] = max(old.get("last_seen_at") or row["last_seen_at"],
                                  row["last_seen_at"])
        row["max_stars_total"] = max(int(old.get("max_stars_total") or 0), stars_total)
        row["max_stars_period"] = max(int(old.get("max_stars_period") or 0), stars_period)
        old_rank = int(old.get("best_rank") or 0)
        row["best_rank"] = min(old_rank, rank) if old_rank else rank
        for k in ("description", "lang", "built_by", "url"):
            if not row.get(k) and old.get(k):
                row[k] = old[k]
    else:
        row["max_stars_total"] = stars_total
        row["max_stars_period"] = stars_period
        row["best_rank"] = rank
    return row


def merge_dev(row: dict, old: dict | None) -> dict:
    rank = row.pop("rank")
    if old:
        row["first_seen_at"] = min(old.get("first_seen_at") or row["last_seen_at"],
                                   row["last_seen_at"])
        row["last_seen_at"] = max(old.get("last_seen_at") or row["last_seen_at"],
                                  row["last_seen_at"])
        old_rank = int(old.get("best_rank") or 0)
        row["best_rank"] = min(old_rank, rank) if old_rank else rank
        for k in ("display_name", "avatar_url", "profile_url", "popular_repo",
                  "popular_repo_description", "meta_label", "meta_value"):
            if not row.get(k) and old.get(k):
                row[k] = old[k]
    else:
        row["best_rank"] = rank
    return row


def run_page(track: str, period: str, dry_run: bool) -> tuple[int, dict]:
    url = f"{BASE}?since={period}" if track == "repos" else f"{BASE}/developers?since={period}"
    observed_at = utcnow()
    html = fetch(url)
    rows = parse_repos(html, period, observed_at) if track == "repos" else \
        parse_devs(html, period, observed_at)
    if not rows:
        raise RuntimeError(f"{track}/{period} 解析为 0 行，页面结构可能变了")

    table = "trending_repos" if track == "repos" else "trending_devs"
    old = {} if dry_run else get_existing(table, period)
    merged = []
    for r in rows:
        key = r["repo"] if track == "repos" else r["login"]
        merged.append(merge_repo(r, old.get(key)) if track == "repos"
                      else merge_dev(r, old.get(key)))
    if not dry_run:
        upsert(table, merged)
    return len(merged), {"track": track, "period": period, "rows": len(merged),
                         "observed_at": observed_at,
                         "sample": merged[0] if merged else {}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--period", choices=PERIODS)
    ap.add_argument("--track", choices=TRACKS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not args.dry_run and (not SB_URL or not SB_KEY):
        raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY")

    periods = [args.period] if args.period else list(PERIODS)
    tracks = [args.track] if args.track else list(TRACKS)
    failed = {}
    total = 0
    for track in tracks:
        for period in periods:
            try:
                n, info = run_page(track, period, args.dry_run)
                total += n
                print(f"{track}/{period}: {n} 行"
                      + (f"，样例 {info['sample'].get('repo') or info['sample'].get('login')}"
                         if args.dry_run else ""))
                if args.dry_run:
                    print(json.dumps(info["sample"], ensure_ascii=False)[:300])
            except Exception as exc:  # noqa: BLE001
                failed[f"{track}/{period}"] = str(exc)
                print(f"! {track}/{period} 失败：{exc}", file=sys.stderr)

    print(f"合计 {total} 行；失败 {len(failed)} 页")
    if failed:
        print(json.dumps(failed, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
