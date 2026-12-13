# Engineering decisions

1. Separate platform directory: preserve the existing live voice assistant and permit independent dependencies and deployment.
2. Text cases before audio cases: isolate model/tool regressions before introducing ASR variability. Audio requires an explicit ASR service; missing stage measurements remain null rather than invented.
3. Fixed clock and mocked tools: relative dates must be deterministic, and tests must never create real reminders or manipulate the desktop.
4. Deterministic exact argument checks before model judges: a wrong reminder time is objectively testable. Semantic paraphrase grading can be added only when its false-positive rate is measured.
5. Stable job identity and one result per job: duplicate delivery cannot multiply stored outcomes. Lease tokens fence off workers after another worker reclaims a job.
6. Transactional outbox: a database commit and SQS send cannot be one transaction. Unsent rows are retried; a crash after send may duplicate the message, which stable IDs make safe.
7. Postgres claim mode locally, SQS delivery in AWS: both use the same lease/result contract. SKIP LOCKED enables multiple local workers without Redis.
8. Polling dashboard: runs change over seconds, so WebSockets add operational cost without a demonstrated product benefit.
9. Fixture data has explicit provenance: it demonstrates a faster-but-less-correct candidate, but it is not a measured model benchmark or a valid resume claim.
10. New onboarding-interview product proposal: scope is pending clarification. The evaluation engine could test interview policies without replacing its correctness/recovery core. Workspace isolation, consent, approved excerpts, deletion propagation, theme corrections and distinct-participant denominators would require separate product models and acceptance tests.
