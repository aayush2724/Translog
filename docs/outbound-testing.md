# Running the live desk with delivery disabled

Set `TRANSLOG_GMAIL__SEND_ENABLED=false` before starting the web service. The default is false. Each live mailbox, including one admitted after OAuth, uses a rejecting sink. Reads, extraction, pricing and dashboard previews retain their normal configuration. Automation pause independently controls whether polls and jobs run. Sending actions return a conflict; both quotation choices use the existing quotation workflow, which normally emails the reviewer. Pending approval is retained. Re-enabling requires a new process and an explicit operator decision for each pending draft or quotation.

Hosted consent created while this setting is false requests Gmail read-only access and does not inherit earlier grants. This does not revoke existing Google grants or remove credentials already present on a volume. The application switch prevents application send transports from being constructed; it does not remove send-capable credentials from a process that can read them.

For an isolated testing runtime, use a separate Redis, state volume, OAuth client, and secret bundle. Do not mount the production Railway volume, production Redis URL, `TRANSLOG_SECRET_FILES_TGZ_B64`, hosted credential-encryption key, or send-token files. Use mock credentials/transports for tests; if real Gmail read access is needed, authorize a dedicated testing mailbox with a read-only grant and verify the returned scopes. Never use a production credential or backup on a developer workstation. Re-enabling send permission later does not replay pending clarification drafts or quotations; operators must authorize each existing item through its normal action.

## Read-only maintenance mode

For maintenance, set these variables together on each web and worker service, staged with the compatible image:

```text
TRANSLOG_GMAIL__SEND_ENABLED=false
TRANSLOG_DEMO__MAINTENANCE_READ_ONLY=true
```

The web process continues to serve health and dashboard reads for sessions already established, rejects every POST with HTTP 503 before route handling (including login/admin/onboarding actions), blocks Gmail OAuth callback completion, and does not start its mailbox poller. The pricing API rejects enqueue requests. The worker exits before opening Redis, acquiring its lock, touching the WebCargo profile, opening WebCargo, or consuming queued jobs. The default is false, so normal operation is unchanged when maintenance mode is omitted. Use the same setting on every application instance; it is not a network firewall and does not restrict direct Redis clients, operator scripts, other services, or work already executing in a process.

Concise cutover: (1) pause automation and settle active jobs; (2) verify the backup by restoring into isolated Redis; (3) verify send-capable credentials are absent from the runtime while Gmail read credentials remain usable; (4) stop the legacy web and worker, plus any API or scripts that can write; (5) stage both variables with the compatible image and start web read-only with the worker parked; (6) verify health, dashboard reads, durable records/watermarks/drafts, empty queues, and zero outbound requests. If the replacement fails, leave services stopped with sending disabled; do not restart the legacy image or re-enable sending. Removing maintenance mode and resuming automation require separate operator approval.

The release branch's `Outbound-disabled Railway container validation` GitHub Actions workflow builds `deploy/railway/Dockerfile.web` and `deploy/railway/Dockerfile.worker` directly. Its smoke harness uses synthetic token JSON, an isolated Redis container, an internal-only Docker network, and a non-forwarding Gmail/OAuth capture proxy. The proxy records hostnames only. The web image is exercised as an application container; the worker image check runs its Python module help via an overridden entrypoint, because the Railway worker entrypoint intentionally ignores command overrides and starts the worker loop. This verifies the worker image's installed package and CLI import path, not a live pricing worker or WebCargo session. A passing run confirms the tested image digest and commit in the workflow summary; it does not establish production access controls or approve deployment.

## Operator cutover after separate approval

1. From an approved trusted environment, verify the Redis automation pause, empty pricing queues, recoverable backup, mailbox watermarks, current durable drafts and delivery claims. Keep public and private workflow writes restricted.
2. Build and exercise the exact candidate container in an isolated environment with delivery disabled and mock Gmail/OAuth transports. Verify startup, health, dashboard reads, persisted synthetic draft recovery, and refused send attempts with no Gmail send request or delivery claim.
3. In Railway, stage `TRANSLOG_GMAIL__SEND_ENABLED=false` for both services and confirm it is part of the same pending deployment as the candidate; do not separately restart the legacy release with this variable. Keep automation paused and outbound network restrictions in place. Deploy only the approved candidate commit to each service. Verify the effective variable, image/commit, readiness, per-mailbox state, and provider activity before restoring any access.
4. If the candidate fails startup, keep sending false, automation paused, and workflow access restricted. Do not restart the legacy binary with sending false: it refuses startup. Do not roll back to that binary as an availability fix. Recover only by deploying a previously verified image that starts with sending false; if none is available, leave the service stopped under the write and outbound gates until a corrected compatible image is approved. Never re-enable sending to recover availability.
5. Reopening access, reconnecting mailboxes, enabling pricing and enabling customer delivery are separate operator decisions.

### Reconciling a held quotation or manual email

Each mailbox keeps a separate `translog:store:<namespace>:delivery-intents` Redis hash.
The live writer requires HSETNX, HGET and HSET on this key. Preserve it in backups,
restores and rollbacks. The viewer does not need access. File-backed desks use
`delivery-intents.sqlite3` in the mailbox's state directory.

A pending record means Translog acquired the intent. Gmail might already have
accepted it, even if no successful send was logged. An accepted record means
Gmail acknowledged the POST; the subsequent business-state commit may still
have failed. Neither record expires. On a hold, check the sending mailbox's
Sent folder, request, recipient, thread, time and audit evidence. Distinguish
the internal review message from the customer quotation. Escalate unresolved
cases for operator reconciliation. Do not clear claims, edit the message to
force a retry, or treat an empty Sent search as proof of non-delivery.
