#!/usr/bin/env python3
"""Print release asset names absent from the expected list (URL-decoded comparison)."""

import sys
import urllib.parse

from pathlib import Path


def main():
    current = [
        line.strip()
        for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    keep = {
        urllib.parse.unquote(line.strip())
        for line in Path(sys.argv[2]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    for name in current:
        if urllib.parse.unquote(name) not in keep:
            print(name)


if __name__ == "__main__":
    main()
