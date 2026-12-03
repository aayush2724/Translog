# Reconnect-only rollout — historical handover

This handover records a superseded rollout preparation. Deployment identifiers and pending steps below are historical and must be rediscovered for any future rollout.

Goal: deploy reconnect-only mode (candidate **ea787a3**) so an admin can issue
Gmail reconnection links; grants land in AES-GCM quarantine on the fresh empty
volume. Sending/polling/automation/worker/autodeploy stay OFF.

## Gates CLEARED (do not redo)
- `/tmp` recovery tooling reviewed: `history-stage.py` + its three prod-exec'd
  payloads (`*-probe.py`, `*-preflight.py`, `recovery-readonly.py`) are clean,
  read-only, no exfil. Digests are computed fresh in-run, not from transcript.
- No active-attacker evidence (tempered: account compromise would look the
  same — human SHA confirmation is the real root of trust, obtained below).
- **Candidate SHA ea787a3 user-confirmed**, byte-matches GitHub
  `refs/heads/release/outbound-disabled`, both required CI workflows green.
- Volumes: `translog-web-volume-DRWR` (0 MB, empty) attached to web; old
  `translog-web-volume` (95 MB, send-capable) `serviceId:null` = detached. OK.
- Region: staged `multiRegionConfig` pins `asia-southeast1-eqsg3a` (= fresh
  volume's region), drops `us-west2`. Consistent/required.
- Enc key: NO `TOKEN_ENCRYPTION_KEY` committed (dropped at viewer staging) →
  fresh key overwrites nothing. Legacy grants on detached 95 MB volume only
  recoverable if operator archived the pre-viewer key (operator notice given).
- OAuth: operator rotated it in GCP + sealed `TRANSLOG_ONBOARDING__GOOGLE_CLIENT_SECRET`
  directly in Railway (staged, not committed). Kept off this laptop deliberately.
- Railway CLI 5.77.1: `environment config --json` works (transient empties seen;
  guarded_rollout fails safe). `variables --json` returns PLAINTEXT — keys only.

## Key IDs
- ENV 8131969f-4d20-4f3a-be49-b79acea29ff4 · WEB 8b4bd60a-3f7b-4020-873d-80c581ccb6cd
- WORKER 753e85fd-f461-4cfc-88fa-888ad0dd792c · PROJECT e1e442b5-76fa-40e6-a639-50ec842b1e7a
- Rollback anchor: deployment 7ab701e4-54d4-4f04-844b-d6bb4a33d0ab (image of
  1a4906d viewer); currently active = d951c308 (rollback of 7ab701e4), HTTP 302.
- Railway CLI: /home/aayush27/.local/npm/lib/node_modules/@railway/cli/bin/railway

## DONE this phase
- Vendored guard: `deploy/railway/intake-predeploy-guard.py` = reviewed
  `intake-predeploy.py` with ONE sanctioned tweak — excludes
  `TRANSLOG_ONBOARDING__GOOGLE_CLIENT_SECRET` from the pinned digest (still
  REQUIRED present). Uncommitted (operator commits).

## REMAINING (resume here)
1. Fixture-test the vendored guard: positive disconnected env passes; unsafe
   mutations rejected (send on, history_only false, extra GMAIL__/ONBOARDING__
   var, default redis user, http callback, bad manifest, tampered pinned var).
   Extend `/tmp/translog-rehearse-disconnected.py` pattern.
2. Write reconnect orchestrator: reuse reviewed `rollout-safety.guarded_rollout`
   (62 lines) + history-stage primitives (config/patch/edge/wait/deployments/
   runtime_probe/scoped/_read_active_state). Reconnect stage differs from viewer
   only in: `values` ADDS onboarding vars + fresh TOKEN_ENCRYPTION_KEY + scoped
   `translog-history-ro-` redis + manifest + RECONNECT_ONLY=true + disconnected
   flags (NOT drop); guard = vendored intake guard; private probe = onboard
   endpoints reachable + send/poll off + grant store empty + no delivery intents
   + history counts unchanged (121 req/686 thr; E/F/G 63/20/38); final ingress =
   `/tmp/translog-reconnect-dashboard-ingress.json` (9 onboard paths).
3. Resolve the pending staged patch (OAuth secret + region): fold into the
   atomic patch OR commit skipDeploys — guard MUST install before any credential
   var reaches container start (else re-trips the 502).
4. Expected digest = sha256 over the minted TRANSLOG_ vars MINUS the OAuth
   secret (all known locally), matching the vendored guard's DIGEST_EXCLUDE.
5. Run guarded_rollout (restrict ingress → patch+guard skipDeploys → up ea787a3
   → wait → runtime_probe + onboard probe → verify fingerprints → reopen
   ingress). Any failure → auto rollback to 7ab701e4 + restore guard/vars/ingress.
6. Verify: health, dashboard access, history intact, admin invite link issues a
   gmail.readonly consent, mailbox-owner enforcement, blocked ops (503).
7. Update HANDOVER/DECISIONS/FLOW. Operator deletes old OAuth secret in GCP;
   operator commits vendored tooling.
