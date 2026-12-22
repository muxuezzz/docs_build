#!/usr/bin/env python3

import csv
import json
import os
import re
import sys
import urllib.error
import urllib.request

from argparse import ArgumentParser
from pathlib import Path

from github import Auth, Github, GithubException, GithubObject
from urllib3 import Retry


GROUP_SEPARATOR = "; "
UNGROUPED = "ungrouped"  # ASCII stem: GitHub Release asset names mangle non-ASCII characters
FILE_PREFIX = "muxuezzz-stars-"
TRANSLATIONS_FILE = Path(__file__).resolve().with_name("star-descriptions-zh.json")
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

LISTS_QUERY = """
query($login: String!, $first: Int!, $after: String) {
  user(login: $login) {
    lists(first: $first, after: $after) {
      nodes { id name }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

LIST_ITEMS_QUERY = """
query($id: ID!, $first: Int!, $after: String) {
  node(id: $id) {
    ... on UserList {
      items(first: $first, after: $after) {
        nodes { ... on Repository { nameWithOwner } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def starred_repos(user):
    """Return every repository the user has starred, across all pages, as one flat list."""
    return list(user.get_starred())


def config_retry(backoff_factor=1.0, total=8):
    """urllib3 will sleep for:
        {backoff factor} * (2 ** ({number of total retries} - 1))

    Caps the backoff at the longest sleep this schedule produces."""
    return Retry(
        total=total,
        backoff_factor=backoff_factor,
        backoff_max=backoff_factor * 2 ** (total - 1),
    )


def graphql(token, query, variables):
    """Run one authenticated GraphQL query and return its data."""
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    request = urllib.request.Request(
        "https://api.github.com/graphql",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "export-user-stars",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.load(response)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"GraphQL HTTP {e.code}: {detail}") from e
    if body.get("errors"):
        raise RuntimeError(f"GraphQL errors: {body['errors']}")
    return body.get("data") or {}


def fetch_user_lists(login, token):
    """Map repository full names to the user's List names containing them.

    GitHub Lists are only exposed through GraphQL; starred repository objects
    themselves carry no list membership. Public lists work for any user, while
    private lists are only visible when the token belongs to that user.
    """
    lists = []
    after = None
    while True:
        data = graphql(token, LISTS_QUERY, {"login": login, "first": 100, "after": after})
        connection = (data.get("user") or {}).get("lists")
        if not connection:
            break
        lists.extend(node for node in connection["nodes"] if node)
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            break
        after = page["endCursor"]

    groups = {}
    for item_list in lists:
        after = None
        while True:
            data = graphql(
                token,
                LIST_ITEMS_QUERY,
                {"id": item_list["id"], "first": 100, "after": after},
            )
            node = data.get("node")
            if not node:
                break
            connection = node.get("items")
            if not connection:
                break
            for item in connection["nodes"]:
                name_with_owner = (item or {}).get("nameWithOwner")
                if name_with_owner:
                    groups.setdefault(name_with_owner, []).append(item_list["name"])
            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                break
            after = page["endCursor"]
    return groups


def repo_extras(repo):
    """Extra columns already present in the REST response; no extra API calls."""
    license_obj = getattr(repo, "license", None)
    license_id = getattr(license_obj, "spdx_id", "") if license_obj else ""
    return (
        repo.stargazers_count,
        repo.language or "",
        license_id or "",
        "yes" if repo.archived else "no",
    )


def safe_filename(group, used):
    """Build a unique, filesystem-safe filename stem for a group name."""
    stem = INVALID_FILENAME_CHARS.sub("_", group)
    stem = re.sub(r"\s+", "_", stem).strip(" .") or "unnamed"
    if stem.upper() in RESERVED_FILENAMES:
        stem = "_" + stem
    stem = stem[:80]
    candidate = f"{FILE_PREFIX}{stem}.csv"
    suffix = 2
    while candidate in used:
        candidate = f"{FILE_PREFIX}{stem}_{suffix}.csv"
        suffix += 1
    used.add(candidate)
    return candidate


def write_csv(path, rows):
    """Write a UTF-8 CSV with BOM so Windows Excel detects Chinese correctly."""
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)


def load_translations(path):
    """Load the English→Chinese description dictionary; never fail the export for it."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"Failed to load translations from {path}: {e}", file=sys.stderr)
        print("Descriptions will be kept in their original language.", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        print(f"Translations in {path} is not a JSON object; skipping.", file=sys.stderr)
        return {}
    return data


def translate_description(description, translations):
    """Return the Chinese description, falling back to the original text."""
    if not description:
        return ""
    return translations.get(description.strip()) or translations.get(description) or description


def parse_args():
    parser = ArgumentParser(description="export a GitHub user's starred repositories to CSV")
    parser.add_argument("--user")
    parser.add_argument(
        "--auth-token",
        default=os.environ.get("GITHUB_TOKEN"),
        help="GitHub token (defaults to $GITHUB_TOKEN)",
    )
    parser.add_argument(
        "--split-dir",
        help="also write one CSV per GitHub List (and one for ungrouped repos) into this directory",
    )
    parser.add_argument(
        "--no-translate",
        action="store_true",
        help="skip dictionary lookup; the Chinese column then mirrors the original text",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    if not (args.auth_token or args.user):
        print("Please set `--user` to a valid GitHub user name.", file=sys.stderr)
        sys.exit(1)

    auth = Auth.Token(args.auth_token) if args.auth_token else None
    client = Github(auth=auth, per_page=100, retry=config_retry())

    try:
        user = client.get_user(args.user or GithubObject.NotSet)
        repos = starred_repos(user)
    except GithubException as e:
        print(f"GitHub request failed ({e.status}): {e.data}", file=sys.stderr)
        if e.status == 403 and not args.auth_token:
            print("You may be rate limited; pass --auth-token or set GITHUB_TOKEN.", file=sys.stderr)
        sys.exit(1)

    if args.auth_token:
        try:
            groups = fetch_user_lists(user.login, args.auth_token)
        except Exception as e:
            print(f"Failed to fetch GitHub Lists: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        print("No token: the group column will be empty.", file=sys.stderr)
        groups = {}

    translations = {} if args.no_translate else load_translations(TRANSLATIONS_FILE)
    base_rows = []
    for repo in repos:
        description = repo.description or ""
        base_rows.append(
            (
                repo.html_url,
                description,
                translate_description(description, translations),
                *repo_extras(repo),
            )
        )
    repo_groups = [groups.get(repo.full_name, []) for repo in repos]
    group_columns = [GROUP_SEPARATOR.join(memberships) for memberships in repo_groups]

    if args.split_dir:
        os.makedirs(args.split_dir, exist_ok=True)
        used_names = set()
        filenames = {}
        for name in sorted({g for memberships in repo_groups for g in memberships} | {UNGROUPED}):
            filenames[name] = safe_filename(name, used_names)
        split_rows = {name: [] for name in filenames}
        for base_row, memberships in zip(base_rows, repo_groups):
            for name in memberships or [UNGROUPED]:
                split_rows[name].append(base_row)
        for name, rows in split_rows.items():
            path = os.path.join(args.split_dir, filenames[name])
            write_csv(path, rows)
            print(f"wrote {path} ({len(rows)} rows)", file=sys.stderr)

    sys.stdout.reconfigure(encoding="utf-8", newline="")
    sys.stdout.write("\ufeff")  # Excel on Windows needs the BOM to detect UTF-8
    writer = csv.writer(sys.stdout)
    writer.writerows(
        (base_row[0], base_row[1], base_row[2], column, *base_row[3:])
        for base_row, column in zip(base_rows, group_columns)
    )


if __name__ == "__main__":
    main()
