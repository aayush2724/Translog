"""Conversation observers: implementations of ``ports.ConversationObserver``.

* :class:`OpenRouterConversationObserver`: the model, over the same
  ``ChatTransport`` as extraction. Built by nothing in mode ``off``. It is
  wired only when a later milestone activates it with owner approval.
* :class:`ScriptedConversationObserver`: the scenario fake for tests. Its
  observations are hand-written, so it must never be scored as if it were a
  model.
* :class:`CachingObserver`: the replay cache keyed by prompt version, model id
  and the canonical view (§14.4), so a repeated view never repeats a call.

Nothing here logs message content: only fixed labels and counts (§16).
"""

from __future__ import annotations

import contextlib
import json
import secrets
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from translog_quote.domain.conversation.observation import (
    ConversationView,
    Observation,
    ObservationSet,
    normalise_message_id,
)
from translog_quote.domain.conversation.observe_prompt import (
    build_observation_messages,
    observation_cache_key,
)
from translog_quote.errors import ContractViolation
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, MutableMapping

    from translog_quote.adapters.extraction.transport import ChatTransport

_log = get_logger("adapters.extraction.observer")
_MAX_OBSERVATIONS = 60
_UNREADABLE = object()


class OpenRouterConversationObserver:
    def __init__(
        self,
        *,
        transport: ChatTransport,
        model: str,
        max_tokens: int = 1500,
        nonce: Callable[[], str] = lambda: secrets.token_hex(8),
    ) -> None:
        self._transport = transport
        self._model = model
        self._max_tokens = max_tokens
        self._nonce = nonce

    @property
    def model_id(self) -> str:
        return self._model

    def observe_conversation(self, view: ConversationView) -> ObservationSet:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": role, "content": content}
                for role, content in build_observation_messages(view, self._nonce())
            ],
            "temperature": 0,
            "max_tokens": self._max_tokens,
            "response_format": {"type": "json_object"},
            "reasoning": {"enabled": False},
        }
        body = self._transport.post_chat_completion(payload)
        result = parse_observations(_content_of(body), model_id=self._model)
        _log.info(
            "conversation_observed",
            extra={"observations": len(result.observations), "messages": len(view.messages)},
        )
        return result


def parse_observations(content: str, *, model_id: str) -> ObservationSet:
    """Strict: anything but the schema is a contract violation, never an empty set."""
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    # Raised outside the handlers: a chained JSONDecodeError or ValidationError
    # would carry the model's output into any traceback that prints it.
    raw: Any = _UNREADABLE
    with contextlib.suppress(json.JSONDecodeError):
        raw = json.loads(text)
    if raw is _UNREADABLE:
        raise ContractViolation("Observation output was not JSON")
    if not isinstance(raw, dict) or set(raw) - {"observations", "language"}:
        raise ContractViolation("Observation output had an unexpected shape")
    items = raw.get("observations", [])
    if not isinstance(items, list) or len(items) > _MAX_OBSERVATIONS:
        raise ContractViolation("Observation list missing or too long")
    language = raw.get("language")
    observations: tuple[Observation, ...] | None = None
    with contextlib.suppress(ValidationError):
        observations = tuple(Observation.model_validate(item) for item in items)
    if observations is None:
        raise ContractViolation("An observation did not match the schema")
    return ObservationSet(
        observations=observations,
        language=language if isinstance(language, str) else None,
        model_id=model_id,
        provider="openrouter",
    )


def _content_of(body: dict[str, Any]) -> str:
    if body.get("error") is not None:
        raise ContractViolation("OpenRouter reported an error")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ContractViolation("Model response contained no choices")
    if choices[0].get("finish_reason") == "length":
        raise ContractViolation("Observation output was truncated")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ContractViolation("Model returned empty content")
    return content


class ScriptedConversationObserver:
    """Returns hand-written observations for the messages in a view.

    For unit tests only: its output was written by a person who knew the
    answer, so scoring it would fabricate an evaluation result."""

    model_id = "scripted"

    def __init__(self, script: Mapping[str, tuple[Observation, ...]]) -> None:
        self._script = {normalise_message_id(k): v for k, v in script.items()}
        self.calls = 0

    def observe_conversation(self, view: ConversationView) -> ObservationSet:
        self.calls += 1
        found: list[Observation] = []
        for message in view.messages:
            found.extend(self._script.get(normalise_message_id(message.message_id), ()))
        return ObservationSet(observations=tuple(found), model_id=self.model_id)


class CachingObserver:
    def __init__(
        self,
        inner: Any,
        cache: MutableMapping[str, ObservationSet] | None = None,
    ) -> None:
        self._inner = inner
        self._cache: MutableMapping[str, ObservationSet] = {} if cache is None else cache
        self.hits = 0
        self.model_id = str(getattr(inner, "model_id", ""))

    def observe_conversation(self, view: ConversationView) -> ObservationSet:
        key = observation_cache_key(view, str(getattr(self._inner, "model_id", "")))
        cached = self._cache.get(key)
        if cached is not None:
            self.hits += 1
            return cached
        result: ObservationSet = self._inner.observe_conversation(view)
        self._cache[key] = result
        return result
