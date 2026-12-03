"""A synthetic Redis TCP tripwire: any connection is logged and rejected."""

from __future__ import annotations

from contextlib import suppress
from socketserver import BaseRequestHandler, TCPServer


class Handler(BaseRequestHandler):
    def handle(self) -> None:
        print("UNEXPECTED_REDIS_CONNECTION", flush=True)
        with suppress(OSError):
            self.request.sendall(b"-ERR CI Redis tripwire\r\n")


class ReusableTCPServer(TCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    with ReusableTCPServer(("0.0.0.0", 6379), Handler) as server:
        print("REDIS_TRIPWIRE_READY", flush=True)
        server.serve_forever()
