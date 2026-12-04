"""Compare synthetic durable Translog Redis records without printing values."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from typing import Any

from redis import Redis

from translog_quote.config import load_settings


def snapshot(connection: Redis[bytes]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for key in sorted(connection.scan_iter(match="translog:*")):
        value = connection.dump(key)
        if value is None:
            continue
        result[key.decode("utf-8")] = {
            "type": connection.type(key).decode("ascii"),
            "sha256": hashlib.sha256(value).hexdigest(),
            "pttl_ms": connection.pttl(key),
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--compare", help="compare current Redis state with this snapshot JSON")
    parser.add_argument("--elapsed-ms", type=int, default=0)
    args = parser.parse_args()
    current = snapshot(Redis.from_url(load_settings().queue.redis_url))
    if not args.compare:
        json.dump(current, sys.stdout, sort_keys=True, separators=(",", ":"))
        sys.stdout.write("\n")
        return

    with open(args.compare, encoding="utf-8") as stream:
        previous: dict[str, dict[str, Any]] = json.load(stream)
    if previous.keys() != current.keys():
        raise SystemExit("Translog Redis key inventory changed during maintenance")
    for key, old in previous.items():
        new = current[key]
        if old["type"] != new["type"] or old["sha256"] != new["sha256"]:
            raise SystemExit(f"Durable Redis value changed during maintenance: {key}")
        old_ttl = int(old["pttl_ms"])
        new_ttl = int(new["pttl_ms"])
        if old_ttl >= 0 and not (0 <= old_ttl - new_ttl <= args.elapsed_ms + 5_000):
            raise SystemExit(f"Redis TTL changed unexpectedly during maintenance: {key}")
        if old_ttl == -1 and new_ttl != -1:
            raise SystemExit(f"Persistent Redis key gained a TTL during maintenance: {key}")
    print(f"Redis state preserved: {len(current)} Translog key(s), values and TTLs verified.")


if __name__ == "__main__":
    main()
