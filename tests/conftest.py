"""Shared test configuration.

`pythonpath = ["src"]` in pyproject.toml puts the package on the path, so tests
run against the source tree without an editable install being strictly required.
"""

from collections.abc import Iterator

import pytest

from translog_quote.interface.jobs.queue import reset_shared_redis


@pytest.fixture(autouse=True)
def _fresh_shared_redis() -> Iterator[None]:
    """Each test builds its own shared Redis client, so a fake one test patched
    in is never handed to the next."""
    reset_shared_redis()
    yield
    reset_shared_redis()
