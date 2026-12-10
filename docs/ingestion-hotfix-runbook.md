# Ingestion reliability hotfix: ACL, rollback and deployment runbook

Applies to `hotfix/ingestion-reliability` (PR #28), based on production `2bbbe4f`.
Nothing here is automatic: every step is an owner action. Auto-deploy stays disabled.

## What changed in Redis

One new key per mailbox, `translog:store:<account>:held-replies`: a **hash**, one field
per Gmail message id, value = JSON `HeldReplyRecord`. No TTL. Nothing else changes shape;
no existing key is rewritten. A release without the hotfix never reads or writes it.

## Redis ACL requirements (documentation only; do not change production ACLs)

The new key needs `HGETALL` (one read at startup), `HSET` and `HDEL` (changed records only,
sent as one non-transactional pipeline). No new command is introduced.

**Read-only finding, 2026-12-10, against the real mailbox namespaces** (`<slot>-<hash>`):
the Redis user can `EXISTS`/`HGETALL` the `held-replies` key in 2 of the 3 namespaces that
hold data, and is **refused (NOPERM) in the third** (63 requests), although its `requests`
and `watermark` keys are readable. So the grant is per key in at least one namespace, and
a new key is not covered. Bare slot letters and unconfigured namespaces are refused
entirely and are irrelevant. `ACL WHOAMI`/`ACL GETUSER` are refused, so the rules themselves
cannot be read; the owner can read them in the Upstash console.

What the hotfix does about it (tested): a mailbox refused the key **still starts**, runs on
the previous pinning behaviour, and reports `limited_progress`
(`held_ledger_degraded`), never `polling_failed`. Nothing is lost, but that mailbox gets no
benefit of the fix until its ACL is extended by the owner to
`~translog:store:<namespace>:held-replies` with `+hgetall +hset +hdel`.

A write probe on a throwaway key under a namespace-wide pattern was authorised but could not
run: a key in an invented namespace is outside the grant (refused, nothing written), and the
only keys known to be inside the grant are the real ledger keys, which must not be touched.
Safe probe once the owner confirms the pattern: `HSET`/`HGETALL`/`HDEL` of a field on a key
that matches it and is not a real ledger key, then confirm `EXISTS` is 0.

## Crash safety

Order in every poll: ledger write -> quarantine write -> terminal skips -> checkpoint.
The ledger and checkpoint writes are idempotent (the ledger writes only the difference).
A crash at any point leaves either the old checkpoint (messages re-read, de-duplicated by
message id) or the new checkpoint with the ledger already written. A failed ledger write
keeps the checkpoint where it was.

## Rollback compatibility

After the hotfix runs, the watermark may be later than a held reply, which an older release
cannot see. Before rolling back:

1. Run `translog-ops/rollback_floor_remote.py` (read-only, prints hashed labels) inside the
   web container. It prints, per mailbox, the watermark the older release needs
   (`translog_quote.ops.rollback_floor.rollback_watermark`: one hour before the oldest held
   reply), or `REFUSE` if a record has no timestamp.
2. **Owner** sets each mailbox's `last_poll_watermark` to that value (or earlier) *before*
   starting the old release. The old release then re-lists those messages, de-duplicates by
   message id and pins behind them as it always did. No mail is lost; nothing is re-sent
   (sending is disabled and approvals are separate).
3. Do not delete the `held-replies` keys. Rolling forward again re-reads them unchanged.

If step 2 is skipped, held replies behind the advanced watermark are not lost (they remain
in the ledger) but the older release will not show them until the hotfix runs again.

## Deployment procedure (owner, one service at a time)

1. PR #28 merged into its baseline only after CI passes on the exact SHA; confirm the SHA.
2. Run the compatibility check above and `remote_inventory.py` to record the starting counts.
3. Deploy `translog-web` only (the worker is unchanged). Auto-deploy remains disabled.
4. Before step 3 pause automation (`run_remote.sh pause`) and resume after the smoke check, as for 2bbbe4f.
5. Watch: `/health`; per-mailbox `health` on the desk; inventory `held_replies.records`.
   Expect about 45 minutes of "Catching up" on mailbox g after the first restart, while
   the old pinned window is replayed once; new mail is read in each poll from the reserved
   slice. Mailboxes whose grant is revoked show `auth_required` and are not retried more
   than every 10 minutes (doubling to 2 hours).
6. Rollback: follow the previous section, then redeploy `2bbbe4f` to `translog-web`.

## Mailbox consent (human actions)

Revoked grants only recover through a new Gmail consent: admin console -> Reconnect on the
slot -> single-use link (72 h) -> the employee consents with the same Google account.
While the OAuth app is in Testing mode every grant expires after 7 days.

## Ambiguous messages (`ambiguous-messages` hash)

A message whose headers place it in more than one known request is never merged into a
guess. It is recorded in `translog:store:<namespace>:ambiguous-messages` (field = Gmail id,
value = JSON `HeldReplyRecord` with `reason=ambiguous_correlation`, `candidates`, and the
resolution state), shown in the request's manual-review area, and the mailbox checkpoint
may pass it once that write has succeeded.

**Redis commands used, nothing else:** `HGETALL` at start-up; `HSET` and `HDEL` in one
non-transactional pipeline on change. The same per-mailbox namespace pattern that already
admits `held-replies` admits this key. The prepared probe is
`acl_probe_ambiguous_remote.py` in the ops folder (not run by default; owner approves it).

**Rollback.** The previous release (`e70241b`) never reads this hash, and its strict
`held-replies` schema would reject extra fields, which is why the records are kept apart.
Before rolling back, pause automation and set each mailbox's watermark to the value printed
by `rollback_floor_remote.py`. It now takes the older of the held-reply floor and the floor
for ambiguous records still open or dismissed (applied ones have a durable thread, so the
older release already treats them as handled). Never advance a watermark during rollback.

**Reversal.** A dismissal is reversed with *Reopen*. An attachment already went through the
normal reply path and is not silently undone: *Flag as wrongly placed* shows it to the
request's reviewer as disputed (with who and why) until a person clears the flag.
