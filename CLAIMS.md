# CLAIMS

(Started 16 Dec; claims, gaps and the note to the client are filled in as the factory is built.)

## Known gaps
- **Interim releases have no product repository.** The 16 release lines from the Halden interim runs (contract checks and graded runs 1-3, 16 Dec) were written by the interim harness before the factory existed, when the harness itself was the product. They are kept word for word in [INTERIM_RUNS.md](INTERIM_RUNS.md) and are not in RELEASES.md, which lists product-repo releases only.
- **Hidden checks are private only until submission.** The hidden-checks repository is private in the owner's account and the builder bot has no access while products are built. On Sat 19 Dec, after the last build and before submission, it is made readable to the graders so they can see the checks; from then on a builder could read it, so no build runs after that point.
- **The Halden mold comes from a discovery that did not finish.** Run 01a27ed8's discovery hung after 26 questions (the bug fixed 17 Dec), so Sam was never asked about systems, retries, duplicates or idempotency; those mold fields are marked DEFAULT with the harness's reason, and the mold's open questions say discovery did not finish ([molds/halden-01a27ed8/mold.yaml](molds/halden-01a27ed8/mold.yaml)). Answers that came back about a different rule (R5, R6, R10, R11 asked of Ivy) are cited from the person who did state them or from the written policy page, and the reason says which.
- **Molds are only built for shops with a field spec.** `harness/mold.py` has a spec for Halden Trail only; a shop without one gets no mold (logged as MOLD NOT BUILT).
