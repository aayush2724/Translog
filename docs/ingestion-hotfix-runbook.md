# Ingestion reliability hotfix: ACL, rollback and deployment runbook

Applies to `hotfix/ingestion-reliability` (PR #28), based on production `2bbbe4f`.
Nothing here is automatic: every step is an owner action. Auto-deploy stays disabled.

## What changed in Redis

One new key per mailbox, `translog:store:<account>:held-replies`: a **hash**, one field
per Gmail message id, value = JSON `HeldReplyRecord`. No TTL. Nothing else changes shape;
no existing key is rewritten. A release without the hotfix never reads or writes it.

## Redis ACL requirements (documentation only; do not change production ACLs)

The web user already needs, for the other store keys: `GET`, `SET`, `HGETALL`, `HSET`,
`HDEL`, `HLEN`, `EXISTS`, `PIPELINE`-style batching (no `MULTI` needed: the ledger uses
a non-transactional pipeline). The ledger adds **no new command**, only a new key:

| Command | Key | Used for |
|---|---|---|
| `HGETALL` | `translog:store:*:held-replies` | one read at startup |
| `HSET` | same | add or change a record |
| `HDEL` | same | remove a released record |

Confirmed read-only on production on 2026-12-09: `EXISTS` on the new key returns 0 with no
permission error, and `HGETALL`/`HSET`/`HDEL` already work on sibling store keys, so a
key-pattern ACL of `~translog:store:*` covers the new key. Still **unverified**: a write to
the new key (no production writes were authorised). `HKEYS`, `TYPE` and `SCAN` are denied
and are not used.

Authorised compatibility check, to run once before deploying, by someone allowed to write:
`redis-cli ... HSET translog:store:<throwaway-slot>:held-replies probe '{}'` then `HDEL`
the same field, using a slot that holds no data. If `HSET` is refused, stop: with the
ledger unwritable the hotfix fails closed (the checkpoint stays pinned and health shows
`polling_failed`), so it degrades to the old behaviour rather than losing mail.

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
4. Watch: `/health`; per-mailbox `health` on the desk; inventory `held_replies.records`.
   Expect about 45 minutes of "Catching up" on mailbox g after the first restart, while
   the old pinned window is replayed once; new mail is read in each poll from the reserved
   slice. Mailboxes whose grant is revoked show `auth_required` and are not retried more
   than every 10 minutes (doubling to 2 hours).
5. Rollback: follow the previous section, then redeploy `2bbbe4f` to `translog-web`.

## Mailbox consent (human actions)

Revoked grants only recover through a new Gmail consent: admin console -> Reconnect on the
slot -> single-use link (72 h) -> the employee consents with the same Google account.
While the OAuth app is in Testing mode every grant expires after 7 days.
