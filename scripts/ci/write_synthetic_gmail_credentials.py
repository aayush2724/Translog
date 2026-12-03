"""Write fake local OAuth token JSON used only by the isolated container job."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> None:
    directory = Path(sys.argv[1])
    directory.mkdir(parents=True, exist_ok=True)
    payloads = {
        "read.json": {
            "refresh_token": "synthetic-read-refresh-token",
            "client_id": "synthetic-read-client.apps.invalid",
            "client_secret": "synthetic-read-client-secret",
        },
        "send.json": {
            "refresh_token": "synthetic-send-refresh-token",
            "client_id": "synthetic-send-client.apps.invalid",
            "client_secret": "synthetic-send-client-secret",
        },
    }
    for name, payload in payloads.items():
        path = directory / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o644)
    print("Synthetic OAuth token files created; no live Google credentials used.")


if __name__ == "__main__":
    main()
