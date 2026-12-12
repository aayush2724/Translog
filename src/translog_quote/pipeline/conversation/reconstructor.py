"""Conversation reconstruction (plan §7.2, §7.3), including cross-thread
association (G18).

Membership is decided by ``HeaderChainCorrelation`` alone. A message joins the
enquiry when its In-Reply-To or References name the anchor or a message already
admitted, in time order, so a chain that passes through our own Sent reply in
another provider thread is followed (the quotation sent under a new subject,
the customer's acceptance replying to it). A provider thread id, a subject or
a sender never admits a message. A message whose headers place it in two
enquiries is recorded as ambiguous and left out; a message that opened another
enquiry (its own id anchors a different request) is foreign.

Roles come from adapter facts only (§7.1, :func:`assign_role`). Bodies are
reduced to their current text (§8.2); nothing is stored.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from translog_quote.domain.conversation import HeaderChainCorrelation, Thread
from translog_quote.domain.conversation.model import AmbiguousCorrelation
from translog_quote.domain.conversation.observation import Role, normalise_message_id
from translog_quote.domain.conversation.reconstruction import (
    Completeness,
    ConversationMessage,
    MailboxMessage,
    ReconstructedConversation,
)
from translog_quote.domain.conversation.roles import IdentityRegistry, MessageFacts, assign_role
from translog_quote.domain.conversation.successor import root_of
from translog_quote.domain.conversation.text import current_text

if TYPE_CHECKING:
    from translog_quote.ports.conversation_source import ConversationSource

#: Default sub-budget of further GETs per reconstruction (§14.2: the analyzer
#: never starves intake).
DEFAULT_SENT_BUDGET = 10
_EMPLOYEE_ROLES = frozenset({Role.VERIFIED_EMPLOYEE, Role.DESK_SYSTEM})


#: Separates a quotation PDF's text from the mail text (M4, behind a flag).
PDF_TEXT_MARKER = "[attached PDF text]"


class ConversationReconstructor:
    def __init__(
        self,
        source: ConversationSource,
        registry: IdentityRegistry,
        *,
        account_id: str = "",
        sent_budget: int = DEFAULT_SENT_BUDGET,
    ) -> None:
        self._source = source
        self._registry = registry
        self._account = account_id
        self._budget = sent_budget
        #: Upper bound of Gmail calls made: 2 per probe, ``2 + sent_budget``
        #: per full read (§14.2 sub-budget accounting).
        self.gmail_calls = 0
        self._policy = HeaderChainCorrelation()

    def reconstruct(
        self,
        request_id: str,
        *,
        client: str,
        thread_id: str,
        threads: tuple[Thread, ...],
    ) -> ReconstructedConversation:
        own = next((t for t in threads if t.request_id == request_id), None)
        anchor_id = own.message_ids[0] if own and own.message_ids else ""
        empty = ReconstructedConversation(
            request_id=request_id,
            account_id=self._account,
            anchor_message_id=anchor_id,
            client_address=client,
        )
        if not anchor_id:
            return empty
        self.gmail_calls += 2 + self._budget
        mailbox = self._source.conversation_messages(
            thread_id, anchor=anchor_id, client=client, budget=self._budget
        )
        client_key = client.strip().casefold()
        anchors = [
            m
            for m in mailbox.messages
            if normalise_message_id(m.message_id) == normalise_message_id(anchor_id)
            and "SENT" not in m.labels
            and m.sender == client_key
        ]
        if len(anchors) != 1:
            # §7.3: no outcome decision without exactly one anchor.
            return empty.model_copy(
                update={"completeness": Completeness(truncated=mailbox.truncated)}
            )
        anchor = anchors[0]
        root = root_of(request_id)
        anchor_copied = frozenset((*anchor.to, *anchor.cc))
        claimed = {
            normalise_message_id(mid): t.request_id for t in threads for mid in t.message_ids
        }
        scoped = threads
        kept: list[ConversationMessage] = [self._message(anchor, client, anchor_copied, True)]
        ambiguous: list[str] = []
        foreign = 0
        known_ids = {normalise_message_id(m.message_id) for m in mailbox.messages}
        known_ids.update(claimed)
        unresolved: set[str] = set()
        for message in mailbox.messages:
            if message is anchor or "DRAFT" in message.labels:
                continue
            if anchor.sent_at and message.sent_at and message.sent_at <= anchor.sent_at:
                continue
            key = normalise_message_id(message.message_id)
            owner = claimed.get(key)
            if owner is not None and root_of(owner) != root:
                foreign += 1  # it opened or belongs to another enquiry
                continue
            if owner is None:
                result = self._policy.correlate_headers(
                    message.in_reply_to, message.references, scoped
                )
                if isinstance(result, AmbiguousCorrelation):
                    ambiguous.append(message.message_id)
                    continue
                if not isinstance(result, str) or root_of(result) != root:
                    foreign += 1
                    continue
            kept.append(self._message(message, client, anchor_copied, False, mailbox.anchor_thread))
            scoped = tuple(
                t.model_copy(update={"message_ids": (*t.message_ids, message.message_id)})
                if t.request_id == request_id
                else t
                for t in scoped
            )
            # References after the anchor that this mailbox has never seen: a
            # reply exists that we cannot read (§7.3).
            refs = [normalise_message_id(r) for r in message.references]
            if normalise_message_id(anchor_id) in refs:
                after = refs[refs.index(normalise_message_id(anchor_id)) + 1 :]
                unresolved.update(r for r in after if r not in known_ids)
        sent_visible = any(m.role in _EMPLOYEE_ROLES for m in kept) or any(
            "SENT" in m.labels for m in mailbox.messages
        )
        return empty.model_copy(
            update={
                "messages": tuple(kept),
                "completeness": Completeness(
                    anchor_found=True,
                    references_unresolved=tuple(sorted(unresolved)),
                    truncated=mailbox.truncated,
                    sent_side_visible=sent_visible,
                ),
                "foreign_in_provider_thread": foreign,
                "ambiguous": tuple(ambiguous),
                "provider_history_id": mailbox.history_id,
                "sent_after": mailbox.sent_after,
                "sent_ids": mailbox.sent_ids,
            }
        )

    def unchanged_since(self, conversation: ReconstructedConversation, *, thread_id: str) -> bool:
        """True only when the mailbox proves nothing moved since that read
        (§14.2): the anchor thread's ``historyId`` and the Sent search's ids
        are the same. Without a probe-capable source, or on any doubt, False:
        the caller reads in full."""
        probe = getattr(self._source, "conversation_probe", None)
        if (
            not callable(probe)
            or not conversation.provider_history_id
            or conversation.sent_after is None
            or conversation.completeness.truncated
        ):
            return False
        self.gmail_calls += 2
        result = probe(
            thread_id,
            client=conversation.client_address,
            after=conversation.sent_after,
            budget=self._budget,
        )
        return (
            not result.truncated
            and result.history_id == conversation.provider_history_id
            and set(result.sent_ids) <= set(conversation.sent_ids)
        )

    def _message(
        self,
        message: MailboxMessage,
        client: str,
        anchor_copied: frozenset[str],
        is_anchor: bool,
        anchor_thread: str = "",
    ) -> ConversationMessage:
        role = assign_role(
            MessageFacts(
                sender=message.sender,
                labels=message.labels,
                authentication_results=message.authentication_results,
                desk_header=message.desk_header,
                in_sent_ledger=message.in_sent_ledger,
            ),
            self._registry,
            enquiry_client=None if is_anchor else client,
            anchor_copied=anchor_copied,
        )
        split = current_text(message.body_text)
        return ConversationMessage(
            message_id=message.message_id,
            gmail_id=message.gmail_id,
            provider_thread=message.provider_thread,
            role=role,
            direction="outbound" if "SENT" in message.labels else "inbound",
            sender=message.sender,
            recipients=(*message.to, *message.cc),
            sent_at=message.sent_at,
            in_reply_to=message.in_reply_to,
            references=message.references,
            current_text=(
                f"{split.current}\n\n{PDF_TEXT_MARKER}\n{message.attachment_text}"
                if message.attachment_text
                else split.current
            ),
            attachment_names=message.attachment_names,
            attachment_kinds=message.attachment_kinds,
            attachment_unreadable=message.attachment_unreadable or message.body_unreadable,
            split_uncertain=split.split_uncertain,
            is_anchor=is_anchor,
            cross_thread=bool(anchor_thread) and message.provider_thread != anchor_thread,
        )
