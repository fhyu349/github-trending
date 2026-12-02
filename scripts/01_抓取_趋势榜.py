#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 GitHub Trending（日/周/月 × 主要语言），直接写入 Supabase。

数据源是网页不是接口，靠解析 github.com/trending 的 HTML：
  https://github.com/trending?since=daily|weekly|monthly&language=<lang>

三张表分开存，各自保留不同周期：
  trending_daily    15 天
  trending_weekly   14 天
  trending_monthly  30 天

环境变量：SUPABASE_URL / SUPABASE_SERVICE_KEY
用法：
    python scripts/01_抓取_趋势榜.py
    python scripts/01_抓取_趋势榜.py --dry-run
    python scripts/01_抓取_趋势榜.py --period daily --language python
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

BASE = "https://github.com/trending"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

PERIODS = {"daily": ("trending_daily", 15),
           "weekly": ("trending_weekly", 14),
           "monthly": ("trending_monthly", 30)}
LANGUAGES = ["", "python", "javascript", "typescript", "go", "rust",
             "java", "c++", "c#"]

SB_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")


def fetch(url: str, retries: int = 3, timeout: int = 30) -> str:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Accept-Language": "en-US,en;q=0.9"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "ignore")
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"请求失败 {url}: {last}")


def _num(text: str) -> int:
    try:
        return int((text or "").replace(",", "").strip())
    except (ValueError, AttributeError):
        return 0


def parse_page(html: str, captured_at: str, period: str, language: str) -> list[dict]:
    rows = []
    blocks = re.findall(r'<article class="Box-row">(.*?)</article>', html, re.S)
    for i, block in enumerate(blocks, 1):
        m = re.search(r'<h2[^>]*>.*?href="/([^"]+)"', block, re.S)
        if not m:
            continue
        repo = m.group(1).strip()
        desc = re.search(r'<p class="col-9[^"]*">(.*?)</p>', block, re.S)
        lang = re.search(r'itemprop="programmingLanguage">\s*([^<]+?)\s*<', block)
        plain = re.sub(r"<[^>]+>", " ", block)
        period_stars = re.search(r"([\d,]+)\s*stars\s*(?:today|this week|this month)", plain)
        stars = re.findall(r'href="/[^"]+/stargazers"[^>]*>(.*?)</a>', block, re.S)
        forks = re.findall(r'href="/[^"]+/forks"[^>]*>(.*?)</a>', block, re.S)
        rows.append({
            "captured_at": captured_at,
            "period": period,
            "language": language or "all",
            "rank": i,
            "repo": repo,
            "url": f"https://github.com/{repo}",
            "description": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", desc.group(1))).strip() if desc else "",
            "lang": (lang.group(1).strip() if lang else ""),
            "stars_total": _num(re.sub(r"<[^>]+>", "", stars[-1])) if stars else 0,
            "stars_period": _num(period_stars.group(1)) if period_stars else 0,
            "forks": _num(re.sub(r"<[^>]+>", "", forks[-1])) if forks else 0,
        })
    return rows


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
        raise RuntimeError(f"Supabase {exc.code}: {detail[:400]}") from exc



def canon_hash(rows) -> str:
    """与接续端一致的规范化哈希：时间字段不参与（数据库会改写其文本形式）。"""
    import hashlib
    parts = []
    for r in rows:
        d = {k: v for k, v in dict(r).items() if k not in ("captured_at", "t")}
        parts.append(json.dumps(d, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")))
    parts.sort()
    return hashlib.sha256(("[" + ",".join(parts) + "]").encode("utf-8")).hexdigest()


def save_checksum(source: str, batch: str, rows: list) -> None:
    """把这一批的校验和记到云端，供本机接续时核对是否被篡改。

    批次键统一截到秒（去掉 Z / +00:00），否则数据库返回的时区写法对不上，
    本机查不到校验和就会静默跳过比对。
    """
    batch = str(batch)[:19]
    try:
        sb("ingest_checksums?on_conflict=source,batch", "POST",
           [{"source": source, "batch": batch, "rows": len(rows),
             "sha256": canon_hash(rows)}],
           {"Prefer": "resolution=merge-duplicates,return=minimal"})
        print(f"  校验和已记：{source}/{batch}（{len(rows)} 行）")
    except Exception as exc:  # noqa: BLE001
        print(f"  ! 记校验和失败：{exc}", file=sys.stderr)


def purge_language(lang: str) -> int:
    """删除某语言的全部行；用于清理 URL 编码 bug 造成的错误历史（如 c#）。"""
    q = urllib.parse.quote(lang, safe="")
    for period, (table, _keep) in PERIODS.items():
        st, _ = sb(f"{table}?language=eq.{q}", "DELETE", None,
                   {"Prefer": "return=minimal"})
        print(f"删除 {table} language={lang}：HTTP {st}")
    # 这些日期的校验和是按含错误语言的行算的，一并删掉；下一轮会重新写
    for source in ("trending_daily", "trending_weekly", "trending_monthly"):
        st, _ = sb(f"ingest_checksums?source=eq.{source}", "DELETE", None,
                   {"Prefer": "return=minimal"})
        print(f"删除 {source} 校验和：HTTP {st}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--period", choices=list(PERIODS), help="只抓一个周期")
    ap.add_argument("--language", help="只抓一个语言（all 或留空表示全部）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-existing", action="store_true",
                    help="当天该周期已有数据就跳过（定时任务防重复/防覆盖）")
    ap.add_argument("--purge-language", help="删除某语言的全部行和 trending 校验和（运维用）")
    ap.add_argument("--yes", action="store_true", help="与 --purge-language 连用，确认删除")
    args = ap.parse_args()

    if args.purge_language:
        if not args.yes:
            raise SystemExit("--purge-language 需要同时加 --yes 确认")
        if not SB_URL or not SB_KEY:
            raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY")
        return purge_language(args.purge_language)

    captured_at = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    periods = [args.period] if args.period else list(PERIODS)
    languages = [args.language] if args.language else LANGUAGES
    if languages == ["all"]:
        languages = [""]

    total = 0
    for period in periods:
        table, keep_days = PERIODS[period]
        if args.skip_existing:
            _st, existing = sb(f"{table}?select=captured_at"
                               f"&captured_at=eq.{captured_at}&limit=1")
            if existing:
                print(f"{period}: {captured_at} 已有数据，跳过")
                continue
        rows_all: list[dict] = []
        for lang in languages:
            # 必须对语言做 URL 编码：c++ 里的 + 会被解码成空格，c# 里的 # 会被当成
            # fragment 截断，结果 C/C++ 页面拿错或拿空，历史数据还会被标成 c#。
            url = (f"{BASE}?since={period}"
                   + (f"&language={urllib.parse.quote(lang, safe='')}" if lang else ""))
            try:
                rows = parse_page(fetch(url), captured_at, period, lang)
            except Exception as exc:  # noqa: BLE001
                print(f"  ! {period}/{lang or 'all'} 失败：{exc}", file=sys.stderr)
                continue
            rows_all.extend(rows)
            print(f"  {period}/{lang or 'all'}: {len(rows)} 条")

        print(f"{period}: 共 {len(rows_all)} 条")
        total += len(rows_all)
        if args.dry_run or not rows_all:
            continue

        st, _ = sb(f"{table}?on_conflict=captured_at,language,repo", "POST", rows_all,
                   {"Prefer": "resolution=merge-duplicates,return=minimal"})
        print(f"  写入 {table}: HTTP {st}")
        save_checksum(f"trending_{period}", captured_at, rows_all)

        cutoff = (datetime.now(timezone.utc).date() - timedelta(days=keep_days)).isoformat()
        st2, _ = sb(f"{table}?captured_at=lt.{cutoff}", "DELETE", None,
                    {"Prefer": "return=minimal"})
        print(f"  清理 {cutoff} 之前：HTTP {st2}")

    print(f"合计 {total} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
