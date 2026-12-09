"""The administrator-maintained identity and alias registry (plan §7.1, Q6).

Configured data, never inferred, kept in a reviewed JSON file per deployment
(owner decision 2026-12-09: a config file, no admin UI). It records identities
and aliases, **not** fixed customer or supplier roles: an organisation's
addresses are one counterparty, whichever side of a conversation it is on.

Pure: parsing and validation only. The file is read by the composition root,
and only while the conversation engine is on.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from translog_quote.domain.conversation.roles import IdentityRegistry

_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_DOMAIN = re.compile(r"@?[a-z0-9-]+(?:\.[a-z0-9-]+)+")


def _clean(value: str) -> str:
    return value.strip().casefold()


class RegistryFile(BaseModel):
    """The file's shape. Unknown keys are refused, so a typo cannot silently
    drop an identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    #: Colleague address -> the DKIM signer domain that proves it (§7.1 rule 2).
    employees: dict[str, str] = Field(default_factory=dict)
    company_domains: tuple[str, ...] = ()
    #: Reviewed automated senders: addresses or ``@domain`` (§7.1 rule 4).
    automated_senders: tuple[str, ...] = ()
    #: Organisation id -> its addresses or ``@domain`` entries (aliases).
    organisations: dict[str, tuple[str, ...]] = Field(default_factory=dict)

    @field_validator("employees")
    @classmethod
    def _employees(cls, value: dict[str, str]) -> dict[str, str]:
        out = {}
        for address, signer in value.items():
            a, s = _clean(address), _clean(signer).lstrip("@")
            if not _ADDRESS.fullmatch(a) or not _DOMAIN.fullmatch(s):
                raise ValueError(f"employee {address!r} needs an address and a signer domain")
            out[a] = s
        return out

    @field_validator("company_domains")
    @classmethod
    def _domains(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(_clean(d).lstrip("@") for d in value)
        for domain in cleaned:
            if not _DOMAIN.fullmatch(domain):
                raise ValueError(f"company domain {domain!r} is not a domain")
        return cleaned

    @field_validator("automated_senders")
    @classmethod
    def _automated(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(_clean(v) for v in value)
        for entry in cleaned:
            if not (
                _ADDRESS.fullmatch(entry) or entry.startswith("@") and _DOMAIN.fullmatch(entry)
            ):
                raise ValueError(f"automated sender {entry!r} is not an address or @domain")
        return cleaned

    @field_validator("organisations")
    @classmethod
    def _organisations(cls, value: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        out: dict[str, tuple[str, ...]] = {}
        for org, entries in value.items():
            if not org.strip():
                raise ValueError("an organisation needs an id")
            cleaned = tuple(_clean(e) for e in entries)
            for entry in cleaned:
                if not (
                    _ADDRESS.fullmatch(entry) or entry.startswith("@") and _DOMAIN.fullmatch(entry)
                ):
                    raise ValueError(f"alias {entry!r} of {org!r} is not an address or @domain")
            out[org.strip()] = cleaned
        return out

    @model_validator(mode="after")
    def _consistent(self) -> RegistryFile:
        seen: dict[str, str] = {}
        for org, entries in self.organisations.items():
            for entry in entries:
                if entry in seen and seen[entry] != org:
                    raise ValueError(f"{entry!r} is listed under {seen[entry]!r} and {org!r}")
                seen[entry] = org
        ours = set(self.company_domains)
        for entry in seen:
            domain = entry.rpartition("@")[2]
            if entry in self.employees or domain in ours:
                raise ValueError(f"{entry!r} is ours; it cannot be a counterparty alias")
        for entry in self.automated_senders:
            if entry in self.employees:
                raise ValueError(f"{entry!r} cannot be both an employee and automated")
        return self


def parse_registry(text: str) -> IdentityRegistry:
    """The registry from the file's JSON text. Raises ``ValueError`` (pydantic's
    ``ValidationError``) on anything malformed."""
    data = RegistryFile.model_validate_json(text)
    return IdentityRegistry(
        employees=dict(data.employees),
        company_domains=frozenset(data.company_domains),
        automated_senders=frozenset(data.automated_senders),
        aliases={entry: org for org, entries in data.organisations.items() for entry in entries},
    )
