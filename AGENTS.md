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
   `1b2bfc018fb026e8c22f082a70f37ebdef74440d`. Verify that the candidate
   descends from that clean lineage. Reuse prior findings for unchanged material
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
   Push only the approved clean release branch with an explicit refspec; never
   push all branches or tags, and never merge, rebase, or cherry-pick
   contaminated history without independent verification.
5. Deploy only the exact security-reviewed commit SHA after its required CI
   checks pass. Record the verified SHA and destination. Do not substitute a
   branch name for the SHA.

Disable Git hooks for recovery Git operations with
`-c core.hooksPath=/dev/null`. This gate does not authorize production changes,
credential activation, or customer email delivery.
