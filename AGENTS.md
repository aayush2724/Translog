# Translog deployment workflow

## Verification by risk

- For **minor fixes**, run focused tests, the mandatory clean-history security
  gate, and required CI. Deploy the reviewed commit and verify the affected
  behavior.
- For **configuration changes**, validate the changed settings and the
  functionality they affect. Use targeted production checks for that behavior.
- For **business logic changes**, run the full regression suite and verify the
  affected workflow in production.
- For **storage, authentication, security, and outbound delivery changes**,
  add compatibility, integrity, and safety checks in proportion to the actual
  risks introduced by the change.

Reuse completed audits and verification for unchanged code and configuration.
Review the relevant differences when new changes invalidate earlier evidence.
Check credentials, watermarks, mailbox history, worker deployments, and Redis
records only when the change can affect them or evidence points to a problem
there. Keep approvals and progress reports limited to material decisions,
findings, and blockers. Stay within the requested scope and prioritize
restoring normal business operations and verifying the intended outcome.

Keep customer email sending disabled on both production services unless the
user explicitly authorizes enabling it. Verify that sending remains disabled
when a change can affect outbound delivery or its configuration.

## Mandatory clean-history security gate

This requirement applies before every commit, push, or production deployment.

1. Reuse the trusted clean-history audit for release baseline
   `4e6c0b640e935246d4c7a105a6b918f16cf55b61`. Verify that the candidate
   descends from that clean lineage (`scripts/ci/verify_clean_ancestry.sh`
   checks this in CI). This baseline is the author-corrected rewrite of the
   originally audited baseline `1b2bfc018fb026e8c22f082a70f37ebdef74440d`. Only
   author, committer and AI co-author trailer metadata changed: both commits
   have tree `bdaa04340cf6a664d3d8fd9a105e63d659fd78c6`, and every one of the 204 rewritten commits kept its tree,
   parents, dates and message body. The evidence is the commit map
   `translog-authored-rewrite-2026-12-08.map.json` (SHA-256
   `1891917fa6a4412a7b0854d9c4d02b839040329c43a2672a3755d38a45ad5b94`) and the
   bundle `translog-authored-rewrite-2026-12-08.bundle` (SHA-256
   `9c83a37884d3baa657aff45e34d9741851b815b257788831acb41da79a15e238`). The
   original lineage stays on `archive/production-recovery-original` and in the
   verified recovery bundles. Production deployment records name original SHAs
   (for example `ea932b21cdf05f89a75402318cbad20232155c11`, rewritten as
   `48bcf945a0df3194e571e11ed4cc2b757ccba47f`); resolve them through the map. Reuse prior findings for unchanged material
   from the same lineage. Scan unaudited changes in the working tree, index,
   candidate commit, and newly reachable Git objects since the baseline for
   malicious code, suspicious imports, obfuscated payloads, remote execution
   loaders, credential exposure, and unexpected ancestry.
2. Specifically confirm that these known malicious or suspicious objects
   remain unreachable: commit
   `2997523a6220dbd774c1309ec24d9160ead39bbd` and blobs
   `0302eeba73c5e1b9717b60e6c07de110349cb4e9`,
   `6bb82ffd5bb2955b67aa21ff33f3634528909792`, and
   `1e91236d3f70a97b02b4ba7944d94bfc51a01c38`.
3. Inspect new dependencies, executable scripts, GitHub Actions, Dockerfiles,
   installation hooks, and deployment/build inputs. Stop if any suspicious
   content or unexpected ancestry is found.
4. Before pushing, verify the canonical remote and destination branch ancestry.
   CI enforces items 1 and 2 on every push to `main`, the clean release branch
   and `staging/**`. For pull requests into `main`, the required check is the
   `trusted-ancestry-gate` commit status. It runs from `main`'s own copy of the
   workflow and scripts (`pull_request_target`), inspects the pull request head
   and the merge candidate as data without running any of their code, and
   cannot be changed by the pull request it judges. Keep it required, with
   workflow approval required for all outside contributors.
   Push only the approved clean release branch with an explicit refspec; never
   push all branches or tags, and never merge, rebase, or cherry-pick
   contaminated history without independent verification.
5. Deploy only the exact security-reviewed commit SHA after its required CI
   checks pass. Record the verified SHA and destination. Do not substitute a
   branch name for the SHA.

Disable Git hooks for recovery Git operations with
`-c core.hooksPath=/dev/null`. This gate does not authorize production changes,
credential activation, or customer email delivery.
