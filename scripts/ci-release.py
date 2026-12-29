#!/usr/bin/env python3
"""CI 固定 Release 的版本探测与状态管理。

各工作流共用这一个脚本，避免版本命名 / 状态判断在多处漂移：

  version <ref>                      把上游 ref 规范成附件名中的版本片段
  release <owner/repo>               取上游最新稳定发行 tag（--include-prerelease 含 rc）
  tag <artifact>                     返回 artifact 所属的固定 Release tag
  check --project <name>             探测上游最新版本，写 $GITHUB_OUTPUT
  check-stars --csv <f> [--force]    判断 star 数据是否变化，写 $GITHUB_OUTPUT
  record --project <name> ...        把已构建版本写入 versions.json

状态同时看两处（都在则才算最新）：仓库根目录 versions.json，以及固定 Release 里
对应版本的附件名。这样即使状态文件回滚或 Release 附件被手工删掉，也能补构建。
"""

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.github.com"
STATE_FILE = Path(__file__).resolve().parent.parent / "versions.json"

PROJECTS = {
    "vllm-ascend": {
        "tag": "vllm-ascend-offline",
        "asset": "vllm-ascend-docs-zh-{version}.zip",
        "upstream": "vllm-project/vllm-ascend",
    },
    "pi-docs": {
        "tag": "pi-docs-offline",
        "asset": "pi-docs-offline-{version}.zip",
        "upstream": "Q-Peppa/Q-Peppa.github.io",
    },
    "stars": {
        "tag": "stars-latest",
        "asset": "muxuezzz-stars.csv",
        "upstream": None,
    },
}

# 所有构建产物归属的固定 Release；publish-artifact 补发时按此映射复用，不再新建带日期的 Release
ARTIFACT_TAGS = {
    "vllm-ascend-docs-zh": "vllm-ascend-offline",
    "vllm-ascend-docs-en": "vllm-ascend-offline",
    "recipes-mkdocs-offline": "recipes-offline",
    "recipes-next-offline": "recipes-offline",
    "ruff-offline": "astral-offline",
    "uv-offline": "astral-offline",
    "ty-offline": "astral-offline",
    "pi-docs-offline": "pi-docs-offline",
    "litellm-docs-zh": "litellm-offline",
    "litellm-docs-en": "litellm-offline",
    "litellm-docs-zh-report": "litellm-offline",
    "vllm-omni-offline": "vllm-omni-offline",
}


def sanitize_ref(ref):
    """releases/v0.35.0rc -> v0.35.0rc；0.9.0 -> 0.9.0；feature/foo -> feature-foo。"""
    version = (ref or "").strip()
    changed = True
    while changed:
        changed = False
        for prefix in ("refs/heads/", "refs/tags/", "releases/"):
            if version.startswith(prefix):
                version = version[len(prefix):]
                changed = True
    version = version.replace("/", "-")
    version = re.sub(r"[^A-Za-z0-9._+-]", "_", version)
    return version.strip("._-")[:80] or "unknown"


def version_key(text):
    """给 v0.35.0rc / v0.34.0 / v0.30.0.post2 这类版本号排序（rc < 正式 < post）。"""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)(?:(rc|post|a|b)(\d*))?", text or "")
    if not m:
        return None
    major, minor, patch = (int(m.group(i)) for i in (1, 2, 3))
    kind, num = m.group(4), int(m.group(5) or 0)
    rank = {"rc": 0, "a": 0, "b": 0, None: 1, "post": 2}[kind]
    return (major, minor, patch, rank, num, text)


def github_get(path, accept="application/vnd.github+json", range_bytes=None):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    url = path if path.startswith("http") else f"{API}{path}"
    headers = {
        "Accept": accept,
        "User-Agent": "docs-build-ci",
        **({"Authorization": f"Bearer {token}"} if token else {}),
    }
    if range_bytes:
        headers["Range"] = f"bytes=0-{range_bytes}"
    last_err = None
    for _ in range(3):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read()
                text = body.decode("utf-8", "replace")
                return text if accept.startswith("application/vnd.github.raw") else (json.loads(text) if text else None)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"GitHub API HTTP {e.code} ({path}): {detail[:500]}") from e
        except (OSError, TimeoutError) as e:
            last_err = e
    raise RuntimeError(f"GitHub API 请求失败（已重试 3 次）: {path}: {last_err}")


def github_download(path):
    """下载 Release 附件字节；私有仓库带 token 访问 API，重定向到签名地址时 urllib 自动去掉 Authorization。"""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    url = path if path.startswith("http") else f"{API}{path}"
    headers = {
        "Accept": "application/octet-stream",
        "User-Agent": "docs-build-ci",
        **({"Authorization": f"Bearer {token}"} if token else {}),
    }
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as resp:
        return resp.read()


def github_paginate(path):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    items = []
    url = path
    while url:
        req = urllib.request.Request(
            f"{API}{url}" if url.startswith("/") else url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "docs-build-ci",
                **({"Authorization": f"Bearer {token}"} if token else {}),
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            items.extend(json.loads(resp.read()))
            link = resp.headers.get("Link", "")
            url = ""
            for part in link.split(","):
                if 'rel="next"' in part:
                    url = part.split("<")[1].split(">")[0]
    return items


def release_assets(project):
    """读固定 Release 的附件名；本机无仓库上下文时返回 None（跳过这项检查）。"""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        return None
    tag = PROJECTS[project]["tag"]
    try:
        data = github_get(f"/repos/{repo}/releases/tags/{tag}")
        return {a["name"] for a in data.get("assets", [])}
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            return set()  # 首次运行，固定 Release 还没建
        print(f"::warning title=读取固定 Release 失败::{tag}: {e}", file=sys.stderr)
        return None


def load_state():
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as e:
        print(f"::warning title=状态文件读取失败::{STATE_FILE}: {e}", file=sys.stderr)
        return {}


def output(key, value):
    print(f"{key}={value}")
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def latest_vllm_ascend_branch():
    branches = github_paginate("/repos/vllm-project/vllm-ascend/branches?per_page=100")
    candidates = []
    for b in branches:
        name = b.get("name", "")
        if not name.startswith("releases/"):
            continue
        key = version_key(name[len("releases/"):])
        if key is not None:
            candidates.append((key, name, b.get("commit", {}).get("sha", "")))
    if not candidates:
        raise RuntimeError("vllm-ascend 上游没有找到 releases/* 发布分支")
    _, name, sha = max(candidates, key=lambda x: x[0])
    return name, sha


def latest_pi_news_version():
    # news.md 约 450 KB 且按时间倒序，只取开头 32 KB 就够拿到最新版本号
    news = github_get(
        "/repos/Q-Peppa/Q-Peppa.github.io/contents/docs/news.md?ref=master",
        accept="application/vnd.github.raw",
        range_bytes=32768,
    )
    versions = re.findall(r"^##\s*(v\d+\.\d+\.\d+[A-Za-z0-9.+-]*)", news, re.M)
    candidates = [(version_key(v), v) for v in versions if version_key(v)]
    if not candidates:
        raise RuntimeError("Pi 文档 docs/news.md 中没有找到 vX.Y.Z 发布记录")
    return max(candidates, key=lambda x: x[0])[1]


def latest_release_tag(repo, include_prerelease=False):
    """取上游最新发行版 tag；默认用 /releases/latest（最新稳定版，响应也小）。"""
    if not include_prerelease:
        data = github_get(f"/repos/{repo}/releases/latest")
        tag = (data or {}).get("tag_name")
        if not tag:
            raise RuntimeError(f"{repo} 没有找到稳定发行版")
        return tag

    releases = github_paginate(f"/repos/{repo}/releases?per_page=100")
    candidates = []
    for r in releases:
        if r.get("draft"):
            continue
        tag = r.get("tag_name") or ""
        if tag:
            candidates.append((version_key(tag) or (-1,), r.get("published_at") or "", tag))
    if not candidates:
        raise RuntimeError(f"{repo} 没有找到发行版")
    return max(candidates, key=lambda x: (x[0], x[1]))[2]


def cmd_release(args):
    print(latest_release_tag(args.repo, args.include_prerelease))


def cmd_check(args):
    project = args.project
    cfg = PROJECTS[project]

    if project == "vllm-ascend":
        ref, commit = latest_vllm_ascend_branch()
        version = sanitize_ref(ref)
    elif project == "pi-docs":
        version = sanitize_ref(latest_pi_news_version())
        ref = "master"
        commit = github_get("/repos/Q-Peppa/Q-Peppa.github.io/commits/master")["sha"]
    else:
        raise SystemExit(f"不支持的项目: {project}")

    # record 存的就是这里的 12 位短 SHA，比较前先统一截断，否则永远不相等
    commit = commit[:12]
    state = load_state().get(project) or {}
    asset = cfg["asset"].format(version=version)
    assets = release_assets(project)
    asset_exists = (asset in assets) if assets is not None else False

    version_changed = state.get("version") != version
    commit_changed = bool(commit) and state.get("commit") != commit
    should_build = version_changed or commit_changed or not asset_exists

    display = ref if project == "vllm-ascend" else version
    if version_changed:
        reason = f"发现新版本 {display}（上次: {state.get('version') or '无'}）"
    elif commit_changed:
        reason = f"{display} 有新提交 {commit[:12]}（上次: {(state.get('commit') or '')[:12]}）"
    elif not asset_exists:
        reason = f"{cfg['tag']} 缺少附件 {asset}"
    else:
        reason = f"{display} @ {commit[:12]} 已是最新，跳过"

    output("should_build", "true" if should_build else "false")
    output("ref", ref)
    output("version", version)
    output("commit", commit[:12])
    output("reason", reason)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def cmd_check_stars(args):
    digest = sha256_file(args.csv)
    state = load_state().get("stars") or {}
    assets = release_assets("stars")
    release_sha = None
    repo = os.environ.get("GITHUB_REPOSITORY")
    if repo and assets is not None and "muxuezzz-stars.csv" in assets:
        data = github_get(f"/repos/{repo}/releases/tags/stars-latest")
        for a in data.get("assets", []):
            if a["name"] == "muxuezzz-stars.csv":
                content = github_download(f"/repos/{repo}/releases/assets/{a['id']}")
                release_sha = hashlib.sha256(content).hexdigest()
                break

    changed = args.force or state.get("version") != digest or release_sha != digest
    if args.force:
        reason = "手动触发，强制更新"
    elif state.get("version") != digest:
        reason = f"star 数据变化（上次摘要: {(state.get('version') or '')[:12]}）"
    elif release_sha != digest:
        reason = "stars-latest 附件与本地数据不一致"
    else:
        reason = "star 数据无变化，跳过"

    output("changed", "true" if changed else "false")
    output("digest", digest)
    output("reason", reason)


def cmd_record(args):
    state = load_state()
    entry = {
        "version": args.version,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if args.ref:
        entry["ref"] = args.ref
    if args.commit:
        entry["commit"] = args.commit
    if args.count is not None:
        entry["count"] = args.count
    state[args.project] = entry
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"已记录 {args.project}: {args.version}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("version")
    p.add_argument("ref")

    p = sub.add_parser("release")
    p.add_argument("repo")
    p.add_argument("--include-prerelease", action="store_true")

    p = sub.add_parser("tag")
    p.add_argument("artifact")

    p = sub.add_parser("check")
    p.add_argument("--project", required=True, choices=("vllm-ascend", "pi-docs"))

    p = sub.add_parser("check-stars")
    p.add_argument("--csv", required=True)
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("record")
    p.add_argument("--project", required=True, choices=tuple(PROJECTS))
    p.add_argument("--version", required=True)
    p.add_argument("--ref")
    p.add_argument("--commit")
    p.add_argument("--count", type=int)

    args = parser.parse_args()
    if args.cmd == "version":
        print(sanitize_ref(args.ref))
    elif args.cmd == "release":
        cmd_release(args)
    elif args.cmd == "tag":
        print(ARTIFACT_TAGS.get(args.artifact, args.artifact))
    elif args.cmd == "check":
        cmd_check(args)
    elif args.cmd == "check-stars":
        cmd_check_stars(args)
    elif args.cmd == "record":
        cmd_record(args)


if __name__ == "__main__":
    main()
