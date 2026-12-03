"""Fail unless the isolated Gmail capture proxy observed exactly zero attempts."""

from __future__ import annotations

import json
import sys
from urllib.request import urlopen


def main() -> None:
    with urlopen(sys.argv[1], timeout=5) as response:
        payload = json.load(response)
    if payload.get("count") != 0 or payload.get("hosts"):
        raise SystemExit(f"Unexpected outbound Google request host(s): {payload.get('hosts')}")
    print("Gmail/OAuth request capture count: 0")


if __name__ == "__main__":
    main()
