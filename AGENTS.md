# Translog release security gate

This requirement applies before every commit, push, or production deployment.

1. Reuse the trusted clean-history audit for release baseline
   `1b2bfc018fb026e8c22f082a70f37ebdef74440d`. Verify that the candidate
   descends from that clean lineage. Scan the working tree, index, candidate
   commit, all changed files, and every newly reachable Git object since the
   baseline for malicious code, suspicious imports, obfuscated payloads,
   remote execution loaders, credential exposure, and unexpected ancestry.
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
