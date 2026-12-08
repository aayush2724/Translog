"""The current message, separated from quoted history and signature (plan §8.2).

One function for the candidate intent engine: :func:`current_text` returns what
the sender wrote now, what they quoted, and their signature. Only the current
text may be cited as evidence (V2); quoted history is context, never evidence,
so "> We accept your quote" in a reply cannot become an acceptance (§16).

The legacy splitters (:func:`.intent.current_message` and the Gmail adapter's
``strip_quoted_reply``) are deliberately left as they are: every routing
decision in mode ``off`` still uses them, so this module changes nothing until
the candidate engine is activated (M6).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Above this length a body with no recognised cut-off is flagged
#: ``split_uncertain``: its quoted history may have been missed.
SPLIT_UNCERTAIN_CHARS = 3000

_GMAIL_ATTRIBUTION = re.compile(r"^\s*on\b.{0,200}\bwrote:\s*$", re.IGNORECASE)
_GMAIL_ATTRIBUTION_START = re.compile(r"^\s*on\s+\S", re.IGNORECASE)
_GMAIL_ATTRIBUTION_END = re.compile(r"\bwrote:\s*$", re.IGNORECASE)
_LOCALISED_ATTRIBUTION = re.compile(
    r"^\s*(?:le\b.{0,200}\ba écrit|am\b.{0,200}\bschrieb\b.{0,120}?|el\b.{0,200}\bescribió|"
    r"il\b.{0,200}\bha scritto|op\b.{0,200}\bschreef)\s*:\s*$",
    re.IGNORECASE,
)
_OUTLOOK_FROM = re.compile(r"^\s*\**\s*(?:from|von|de|da)\s*:\**\s*\S", re.IGNORECASE)
_OUTLOOK_FOLLOWERS = re.compile(
    r"^\s*\**\s*(?:sent|date|to|cc|subject|gesendet|envoyé|enviado)\s*:", re.IGNORECASE
)
_BLOCK_MARKER = re.compile(
    r"^\s*(?:-{2,}\s*(?:original|forwarded)\s+message\s*-*|begin forwarded message:|"
    r"_{10,}\s*$)",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"^\s*>")
_SIGNATURE_DELIMITER = re.compile(r"^--\s*$")
_VALEDICTION = re.compile(
    r"^\s*(?:(?:(?:best|warm|kind|warmest|with kind|many|thanks\s*&|thanks and|yours)\s+)?"
    r"(?:regards|wishes)|sincerely|brgds|cheers|yours (?:truly|faithfully|sincerely)|"
    r"thanks\s*(?:&|and)\s*(?:best\s+)?regards)[,.!…\s]*$",
    re.IGNORECASE,
)
_DISCLAIMER = re.compile(
    r"^\s*(?:disclaimer\b|confidential(?:ity)?\s*(?:notice|:)|"
    r"this (?:e-?mail|message)(?: and any (?:files|attachments))?.{0,40}"
    r"\b(?:confidential|intended (?:solely|only))|"
    r"please consider the environment|sent from my (?:iphone|android|mobile|ipad))",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class CurrentText:
    current: str
    quoted: str
    signature: str
    #: No cut-off was found in a long body: evidence from it is capped (§8.2).
    split_uncertain: bool


def current_text(body: str) -> CurrentText:
    """Split ``body`` into current text, quoted history and signature.

    Handles Gmail "On … wrote:" lines (also wrapped over two lines and common
    localised forms), Outlook "From:/Sent:" blocks, ``>`` quoting, forward
    markers, signatures and disclaimers. An inline reply (the sender answering
    between ``>`` lines after an attribution) keeps its unquoted lines as
    current text. A forward keeps only the forward note as current text: the
    forwarded request is context.
    """
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cut = _cut_index(lines)
    head = lines if cut is None else lines[:cut]
    tail = [] if cut is None else lines[cut:]

    current, signature = _split_signature(head)
    quoted_lines: list[str] = []
    inline: list[str] = []
    if tail and _is_inline_reply(tail):
        skip = _attribution_length(tail)
        quoted_lines.extend(tail[:skip])
        for line in tail[skip:]:
            if _QUOTED.match(line):
                quoted_lines.append(line)
            elif line.strip():
                inline.append(line)
    else:
        quoted_lines = tail
    if inline:
        inline_text, inline_signature = _split_signature(inline)
        current = "\n".join(part.strip() for part in (current, inline_text) if part.strip())
        signature = "\n".join(part for part in (signature, inline_signature) if part.strip())
    return CurrentText(
        current=current.strip(),
        quoted="\n".join(quoted_lines).strip(),
        signature=signature.strip(),
        split_uncertain=cut is None and len(body) > SPLIT_UNCERTAIN_CHARS,
    )


def _cut_index(lines: list[str]) -> int | None:
    for index, line in enumerate(lines):
        if _QUOTED.match(line) or _BLOCK_MARKER.match(line):
            return index
        if _GMAIL_ATTRIBUTION.match(line) or _LOCALISED_ATTRIBUTION.match(line):
            return index
        if (
            _GMAIL_ATTRIBUTION_START.match(line)
            and index + 1 < len(lines)
            and _GMAIL_ATTRIBUTION_END.search(lines[index + 1])
            and len(line) + len(lines[index + 1]) < 300
        ):
            return index
        if _OUTLOOK_FROM.match(line):
            following = [nxt for nxt in lines[index + 1 : index + 5] if nxt.strip()]
            if any(_OUTLOOK_FOLLOWERS.match(nxt) for nxt in following):
                return index
    return None


def _attribution_length(tail: list[str]) -> int:
    """How many lines the attribution at the top of ``tail`` takes: 0 when
    there is none, 2 for a Gmail line wrapped before "wrote:"."""
    first = tail[0]
    if _GMAIL_ATTRIBUTION.match(first) or _LOCALISED_ATTRIBUTION.match(first):
        return 1
    if (
        _GMAIL_ATTRIBUTION_START.match(first)
        and len(tail) > 1
        and _GMAIL_ATTRIBUTION_END.search(tail[1])
    ):
        return 2
    return 0


def _is_inline_reply(tail: list[str]) -> bool:
    """An attribution line followed by ``>`` quoting with unquoted answers
    between the quoted lines (not merely after them)."""
    skip = _attribution_length(tail)
    if not skip:
        return False
    body = tail[skip:]
    quoted_at = [i for i, line in enumerate(body) if _QUOTED.match(line)]
    if len(quoted_at) < 2:
        return False
    first_quote, last_quote = quoted_at[0], quoted_at[-1]
    return any(line.strip() and not _QUOTED.match(line) for line in body[first_quote:last_quote])


def _split_signature(lines: list[str]) -> tuple[str, str]:
    for index, line in enumerate(lines):
        if _SIGNATURE_DELIMITER.match(line) or _VALEDICTION.match(line) or _DISCLAIMER.match(line):
            return "\n".join(lines[:index]), "\n".join(lines[index:])
    return "\n".join(lines), ""
