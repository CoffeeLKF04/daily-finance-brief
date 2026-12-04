#!/usr/bin/env python3
"""发飞书卡片之前，确认卡片里的网页链接真的能打开。

背景（2026-12-04 早报）：GitHub Pages 的 deploy 步骤在 GitHub 侧卡死 13 分钟，
最后超时被取消，线上仍是上一版；而 workflow 里只 `sleep 30` 就直接发卡片，
于是用户点开链接看到的是 GitHub Pages 的 404 页。

本脚本把「等 30 秒」换成「真的校验」：
  1. 从卡片缓存里取出卡片上的网页链接（archive/<edition_id>.html）；
  2. 轮询到 HTTP 200（每次带时间戳参数，绕开 GitHub Pages 的 CDN 缓存）；
  3. 一直打不开就调 Pages rebuild API 重建一次再等一轮；
  4. 仍然打不开 → exit 1，让 workflow 在「发卡片」之前失败。

宁可少发一条推送，也不发死链。

用法：
    python wait_pages.py                       # 读 latest_feishu_card.json
    python wait_pages.py --url <URL>           # 直接指定链接（本地自测）
    python wait_pages.py --max-wait 240 --no-rebuild

环境变量：GITHUB_REPOSITORY、GH_TOKEN（或 GITHUB_TOKEN）——只在需要重建时用到。
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_CACHE = Path("latest_feishu_card.json")
DEFAULT_MAX_WAIT = 240  # 一轮最多等 4 分钟；两轮加起来约 8 分钟，仍在 workflow 的 20 分钟预算内
DEFAULT_INTERVAL = 10
MIN_HTML_BYTES = 500  # 小于这个多半是错误页/空响应


def load_card(path):
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"ERROR: 找不到卡片缓存 {p}（生成步骤没跑成功？）")
    return json.loads(p.read_text(encoding="utf-8"))


def find_target_url(node):
    """递归找出卡片里第一个 http(s) 链接（即「打开旗舰网页版」按钮的 url）。"""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "url" and isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
            found = find_target_url(value)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = find_target_url(item)
            if found:
                return found
    return ""


def with_cache_buster(url):
    ts = int(time.time() * 1000)
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}_dsh_ts={ts}"


def probe(url, timeout=20):
    """返回 (status_code, 响应字节数)。网络错误返回 (0, 0)。"""
    req = urllib.request.Request(
        with_cache_buster(url),
        headers={
            "User-Agent": "daily-finance-brief-pages-check/1.0",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(200_000)
            return resp.status, len(body)
    except urllib.error.HTTPError as exc:
        return exc.code, 0
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"  网络错误: {exc}")
        return 0, 0


def wait_until_ok(url, max_wait, interval, label):
    deadline = time.time() + max_wait
    attempt = 0
    while True:
        attempt += 1
        status, size = probe(url)
        if status == 200 and size >= MIN_HTML_BYTES:
            print(f"[{label}] 第 {attempt} 次探测: HTTP 200, {size} 字节 → 页面已上线")
            return True
        print(f"[{label}] 第 {attempt} 次探测: HTTP {status or 'ERR'}, {size} 字节 → 还没好")
        if time.time() + interval > deadline:
            return False
        time.sleep(interval)


def request_rebuild(repo, token):
    """POST /repos/{repo}/pages/builds，触发一次 Pages 重建。"""
    if not repo or not token:
        print("  跳过重建：缺少 GITHUB_REPOSITORY 或 GH_TOKEN")
        return False
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/pages/builds",
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "daily-finance-brief-pages-check/1.0",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            print(f"  重建请求已提交: HTTP {resp.status}")
            return resp.status in (201, 202, 204)
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "replace")
        # 409 = 已有构建在进行中，直接等它跑完就行
        if exc.code == 409:
            print("  已有 Pages 构建在进行中，继续等待")
            return False
        print(f"  重建请求失败: HTTP {exc.code} {detail}")
        return False
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"  重建请求异常: {exc}")
        return False


def main():
    parser = argparse.ArgumentParser(description="发卡片前校验 GitHub Pages 已刷新")
    parser.add_argument("--url", default="", help="直接指定要校验的链接（默认从卡片缓存里取）")
    parser.add_argument("--cache", default=str(DEFAULT_CACHE), help="卡片缓存文件路径")
    parser.add_argument("--max-wait", type=int, default=DEFAULT_MAX_WAIT, help="每轮最多等多少秒")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="探测间隔秒数")
    parser.add_argument("--no-rebuild", action="store_true", help="失败时不触发 Pages 重建")
    args = parser.parse_args()

    url = args.url.strip()
    if not url:
        url = find_target_url(load_card(args.cache))
    if not url:
        print("ERROR: 卡片里没有可校验的网页链接（SITE_URL 没配？）")
        return 1

    print(f"待校验链接: {url}")

    if wait_until_ok(url, args.max_wait, args.interval, "第一轮"):
        return 0

    if args.no_rebuild:
        print("ERROR: 页面仍未上线，且已禁用重建")
        return 1

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    print("第一轮等待超时，尝试触发 Pages 重建…")
    request_rebuild(repo, token)

    if wait_until_ok(url, args.max_wait, args.interval, "重建后"):
        return 0

    print("ERROR: 页面始终打不开（Pages 部署失败）。为避免推送死链，本次不发送飞书卡片。")
    print(f"       排查: gh api repos/{repo or '<owner>/<repo>'}/pages/builds/latest")
    return 1


if __name__ == "__main__":
    sys.exit(main())
