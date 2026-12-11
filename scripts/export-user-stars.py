#!/usr/bin/env python3

import csv
import json
import os
import sys
import urllib.error
import urllib.request

from argparse import ArgumentParser

from github import Auth, Github, GithubException, GithubObject
from urllib3 import Retry


GROUP_SEPARATOR = "; "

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


def parse_args():
    parser = ArgumentParser(description="export a GitHub user's starred repositories to CSV")
    parser.add_argument("--user")
    parser.add_argument(
        "--auth-token",
        default=os.environ.get("GITHUB_TOKEN"),
        help="GitHub token (defaults to $GITHUB_TOKEN)",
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

    sys.stdout.reconfigure(encoding="utf-8", newline="")
    sys.stdout.write("\ufeff")  # Excel on Windows needs the BOM to detect UTF-8
    writer = csv.writer(sys.stdout)
    writer.writerows(
        (
            repo.html_url,
            repo.description,
            GROUP_SEPARATOR.join(groups.get(repo.full_name, [])),
        )
        for repo in repos
    )


if __name__ == "__main__":
    main()
