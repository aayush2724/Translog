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

## November 29, 2026 production cutover record

**Historical record.** The commands and deployment identifiers below describe an earlier recovery attempt and are superseded by the reconnect-only rollout. Do not execute them as the current release procedure.

The operator explicitly accepted the loss of the 59 clarification drafts held only in legacy process memory during testing. Their audit events remain historical evidence that each draft existed. Their delivery and resolution status remains unverified. Preserve the audit history and leave the drafts absent. The cutover includes no reconstruction, regeneration, dispatch, or status updates for these drafts.

The operator confirmed that the legacy Render service `translog-demo` had already been suspended. This is an operator-confirmed shutdown. Railway independently reported both legacy deployments stopped with zero running replicas and no replacements. Keep both services stopped and leave the Redis automation pause and ingress restrictions in place.

### Credential isolation required before starting replacement web

- The production web secret bundle `TRANSLOG_SECRET_FILES_TGZ_B64` currently includes `/etc/secrets/a_send.json` and `/etc/secrets/b_send.json`. Exclude both. The fallback `TRANSLOG_GMAIL__SEND_TOKEN_PATH` targets `/etc/secrets/gmail_send_token.json`, which is absent. Keep it absent. Google confirmed that `a_read.json` and `b_read.json` each refresh with exactly `gmail.readonly` and return the expected profile. Keep `account-a.json` and `account-b.json` disabled as in production.
- Hosted credentials `/var/lib/translog/credentials/{e,f,g}.cred` contain send-capable grants. Exclude those records and their existing `TRANSLOG_TOKEN_ENCRYPTION_KEY` from the replacement. No previous key was configured when inspected. The worker deployment did not receive Gmail credential variables.
- Obtain three new read-only refresh grants in a trusted provisioning environment, with the same hosted slot IDs and exact mailbox addresses. Use a dedicated Google Web OAuth client, request only `gmail.readonly`, and set `include_granted_scopes=false`. Refresh without a scope override and require a provider-reported scope set of exactly `gmail.readonly` and a matching Gmail profile for each slot. Preserve the original hosted connection timestamp when sealing each record. Leave the old grants and encrypted files intact pending a separate decision. Keep the old key outside the replacement runtime.
- Use the existing `EncryptedFileCredentialStore.save` format under a fresh `TRANSLOG_TOKEN_ENCRYPTION_KEY` to seal the new grants as `e.cred`, `f.cred`, and `g.cred`. Deploy them through the replacement secret bundle and set `TRANSLOG_ONBOARDING__CREDENTIALS_DIR=/etc/secrets` for the maintenance window. The entrypoint materializes this bundle before building live sessions. Provisioning takes place outside the production onboarding route, which maintenance blocks. Preserve the production Redis URL, Redis backend, state path, dashboard signing secret, slot IDs, addresses, and existing watermarks. The hosted Redis namespace derives from slot ID and normalized address. Before starting replacement web, require all three new grants and verify that each maps to its existing namespace and watermark. The two disabled file accounts supply no fallback session, and zero usable hosted sessions prevents startup.

### Isolated Gmail provisioning

1. In a dedicated Google Cloud project, enable the **Gmail API**. In **Google Auth Platform → Branding**, set the app name to **Translog Read Only**, with a monitored user support email and developer contact email. In **Audience**, choose **Internal** if all three mailboxes belong to the project's Workspace organization. Otherwise choose **External** and list the three mailbox owners as test users for initial verification. External Testing grants normally expire after seven days. Resolve restricted-scope and Workspace policy requirements before relying on them in production. [Google Auth Platform setup](https://support.google.com/cloud/answer/15544987?hl=en) · [Google OAuth token expiry](https://developers.google.com/identity/protocols/oauth2#expiration)
2. Under **Data Access**, add only `https://www.googleapis.com/auth/gmail.readonly`. Under **Clients**, create a **Web application** client, leave **Authorized JavaScript origins** empty, and add exactly `http://127.0.0.1:8765/onboard/callback` under **Authorized redirect URIs**. The provisioner binds only to that loopback address, so the browser and provisioner must run on the same trusted host. Download the Web client JSON privately as `client.json`. [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes) · [OAuth redirect requirements](https://developers.google.com/identity/protocols/oauth2/web-server)
3. On a clean trusted host with the approved release's Python environment and the provisioner script, create an owner-only directory outside the checkout. Put `client.json` there and set its mode to `0600`. Create a mode-`0600` `slots.json` with the known address and original timezone-aware connection timestamp for each slot, using the schema below. Obtain this metadata through the trusted operator handoff. Keep production token files, keys, Redis credentials, and volumes out of this environment.

```json
{
  "e": {"address": "<existing slot e address>", "connected_at": "<original ISO 8601 timestamp>"},
  "f": {"address": "<existing slot f address>", "connected_at": "<original ISO 8601 timestamp>"},
  "g": {"address": "<existing slot g address>", "connected_at": "<original ISO 8601 timestamp>"}
}
```

4. Generate a fresh key once, then run one slot at a time. The shell sends the key directly into the private file. The script reads its client and slot inputs from the directory.

```bash
set +x
set -euo pipefail
umask 077
provision_dir="/absolute/path/to/private-provisioning-directory"
chmod 600 "$provision_dir/client.json" "$provision_dir/slots.json"
(set -o noclobber
 PYTHONPATH=src .venv/bin/python -c \
   'from translog_quote.adapters.credentials import new_key; print(new_key())' \
   > "$provision_dir/key")

PYTHONPATH=src .venv/bin/python scripts/provision_readonly_gmail.py --directory "$provision_dir" --slot e
PYTHONPATH=src .venv/bin/python scripts/provision_readonly_gmail.py --directory "$provision_dir" --slot f
PYTHONPATH=src .venv/bin/python scripts/provision_readonly_gmail.py --directory "$provision_dir" --slot g
```

5. For each invocation, have the owner open its one-time Google URL in a browser on the same host, select the matching mailbox, and grant read access. Keep the link and callback private. The provisioner checks the callback state, exchanges the code using PKCE, enforces exactly `gmail.readonly` at consent and on a refresh without a scope override, and compares the refreshed Gmail profile to the expected slot address. Successful grants are stored as `credentials/{e,f,g}.cred` under the fresh key. A failed verification leaves that slot without a new record. Keep the client secret, key, and grant files private pending separately approved transfer and cutover.

### External writer confirmation

Both production Railway GitHub autodeploys were disabled when checked. Render suspension was operator-confirmed, and the Fedora `translog-webcargo-worker` systemd user unit was verified inactive and disabled. Confirm any separately hosted pricing API, other worker, scheduled job, CI job with production access, operator script, or direct Upstash writer is idle during the cutover window. Confirm any automation outside Railway that can use the old Gmail grants is idle. Keep the current ingress restriction and Redis automation pause in place.

### Commands after separate approval

Run from a trusted operator environment. Provision `TRANSLOG_READONLY_DIR` as a private directory outside the repository containing only the four allowlisted account and read-token files and the three newly sealed hosted records. Supply `TRANSLOG_READONLY_KEY_FILE` and `TRANSLOG_READONLY_CLIENT_SECRET_FILE` as owner-only files outside the repository, and set `TRANSLOG_READONLY_CLIENT_ID` to the approved OAuth client ID. Keep shell tracing off. Verify the existing web and worker deployment IDs below still identify the active deployments and that neither service has a pending replacement. Review pending Railway changes and confirm the web service still uses `deploy/railway/Dockerfile.web` and operations startup mode.

```bash
set +x
set -euo pipefail
umask 077
project=e1e442b5-76fa-40e6-a639-50ec842b1e7a
environment=production
web=8b4bd60a-3f7b-4020-873d-80c581ccb6cd
worker=753e85fd-f461-4cfc-88fa-888ad0dd792c
release=82b6801d47ca5013b39741471c84a082006c1f92
old_web=b42dff93-80cb-4121-a96d-b5cd9abafc61
old_worker=8da6e27a-0bdb-4c2f-a851-714f9b1a5aa9
credential_files=(account-a.json account-b.json a_read.json b_read.json e.cred f.cred g.cred)
test -n "$TRANSLOG_READONLY_CLIENT_ID"
test -s "$TRANSLOG_READONLY_KEY_FILE"
test -s "$TRANSLOG_READONLY_CLIENT_SECRET_FILE"
for credential_file in "${credential_files[@]}"; do
  test ! -L "$TRANSLOG_READONLY_DIR/$credential_file"
  test -f "$TRANSLOG_READONLY_DIR/$credential_file"
  test -s "$TRANSLOG_READONLY_DIR/$credential_file"
done
src_dir="$(mktemp -d /tmp/translog-cutover-src.XXXXXXXX)"
git archive "$release" | tar -x -C "$src_dir"

railway deployment list --project "$project" --environment "$environment" --service "$web" --limit 3
railway deployment list --project "$project" --environment "$environment" --service "$worker" --limit 3

# Require the two stopped legacy deployments and no replacement.
railway service list --project "$project" --environment "$environment" --json \
  | jq -e --arg web "$old_web" --arg worker "$old_worker" '
      ([.[] | select(.name == "translog-web" and .latestDeployment.id == $web
                     and .deploymentStopped and .replicas.running == 0)] | length == 1)
      and
      ([.[] | select(.name == "translog-worker" and .latestDeployment.id == $worker
                     and .deploymentStopped and .replicas.running == 0)] | length == 1)'

for service in "$web" "$worker"; do
  railway variable set --project "$project" --environment "$environment" \
    --service "$service" --skip-deploys \
    TRANSLOG_GMAIL__SEND_ENABLED=false TRANSLOG_DEMO__MAINTENANCE_READ_ONLY=true
done
railway variable set --project "$project" --environment "$environment" \
  --service "$web" --skip-deploys \
  TRANSLOG_ONBOARDING__CREDENTIALS_DIR=/etc/secrets \
  "TRANSLOG_ONBOARDING__GOOGLE_CLIENT_ID=$TRANSLOG_READONLY_CLIENT_ID"
railway variable set --project "$project" --environment "$environment" \
  --service "$web" --stdin --skip-deploys TRANSLOG_TOKEN_ENCRYPTION_KEY \
  < "$TRANSLOG_READONLY_KEY_FILE" > /dev/null
railway variable set --project "$project" --environment "$environment" \
  --service "$web" --stdin --skip-deploys TRANSLOG_ONBOARDING__GOOGLE_CLIENT_SECRET \
  < "$TRANSLOG_READONLY_CLIENT_SECRET_FILE" > /dev/null
tar -C "$TRANSLOG_READONLY_DIR" -czf - "${credential_files[@]}" \
  | base64 -w0 \
  | railway variable set --project "$project" --environment "$environment" \
      --service "$web" --stdin --skip-deploys TRANSLOG_SECRET_FILES_TGZ_B64 > /dev/null

# Review effective variables and secret presence in a redacted check.
# Confirm no previous hosted key or other send material is inherited.
railway up "$src_dir" --path-as-root --project "$project" --environment "$environment" \
  --service "$web" --detach --message "Translog $release read-only maintenance"
```

If a sealed variable cannot be replaced through the CLI, replace it with the new sealed value in Railway and commit the variable changes without triggering a deployment. Confirm the worker stays stopped. The CI run verified this exact source commit, including maintenance web startup and early worker exit. The upload rebuilds from that source, so record the resulting Railway deployment ID and image digest.

### Acceptance and failure recovery

1. Check `railway deployment list` for the new web deployment and record its ID and image digest. Use status and redacted variable checks to confirm the worker remains stopped, web has both flags and the verified read-only bundle, and the original ingress restriction is still effective.
2. Check `/health` and `/health/ready` on the allowed origin or through SSH loopback. With a pre-existing authenticated session, read `/api/live/state` and `/api/live/archive` and confirm all three hosted slots show their historical records. Through loopback, verify an empty POST to `/__maintenance_probe__` and a GET to `/onboard/callback` with no query parameters both return HTTP 503. Keep the edge restriction active.
3. Compare the post-start durable inventory with the pre-stop baseline. Require the same watermarks, audit and request records, no new drafts or claims, the original persistent pause flag, an empty `rq:queue:rate-search` and no started jobs. Verify that the candidate did not poll or access Gmail or OAuth using available deployment egress telemetry. Missing telemetry leaves the outbound activity check unverified.
4. If a deployment is still building, abort it in Railway. If it has started, use the same exact-ID `deploymentStop` mutation with the new deployment ID and confirm it stopped. Leave the worker stopped, ingress restricted, and automation paused. Preserve the Redis data and watermarks. Recover only with an approved build that starts with both maintenance flags and the read-only credential set. Railway rollback can restore old custom variables along with the image, so the legacy deployment is outside the recovery path.
5. Obtain separate approval before ending maintenance or resuming any worker or automation. Move the new hosted credentials to a clean persistent credential store before reopening OAuth onboarding, since the maintenance bundle is materialized on the container filesystem.
