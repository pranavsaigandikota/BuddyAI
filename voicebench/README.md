# Voicebench — BuddyAI evaluation platform

Checkpoint 1: evaluation core and service scaffold. This checkpoint is not a completed platform.

Implemented: 30 versioned text cases, deterministic tool/argument grading, clearly labelled synthetic baseline/candidate adapter, sandboxed Buddy prompt/model/TTS adapter, Python worker, artifact writer, Spring Boot API, Postgres/Flyway schema, transactional jobs/outbox, lease tokens and idempotent result writes.

Validated: `python -m pytest voicebench/worker/tests -q` — 5 tests passed. Java API, container integration, SQS recovery and real Buddy benchmark have not yet been validated. Dashboard and AWS infrastructure are pending; compose.yaml will become runnable after the dashboard checkpoint. No portfolio performance claims are made from fixtures.

The work lives separately from the live Buddy voice/robot server. The Buddy adapter extracts the prompt through Python AST and runs tools as mocks, preventing evaluations from changing the real planner or opening applications.

Run the worker tests from the BuddyAI root. The intended local workflow after the next checkpoint is Docker Compose, scripts/seed.py, dashboard comparison, and scripts/benchmark.py for evidence-backed exports.
