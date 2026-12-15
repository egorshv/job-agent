# Acceptance status

The discovery and owner digest release has passed isolated server tests. Live provider acceptance is outstanding. Run `bash scripts/verify_job_agent.sh local` after [bootstrap](../../README.md). The [verification log](progress.md) records the upstream baseline separately. The mappings below refer to [stage-one tests](../../tests/test_stage1.py), [saved-page tests](../../tests/test_imports.py) and [daily tests](../../tests/test_daily.py).

| Plan test | Local evidence | Status |
|---|---|---|
| T01 | `test_t01_restore_and_restart` checks PostgreSQL initialization, idempotent settings, dump and restore. T02 also boots the extension on upstream data | Passed |
| T02 | `test_t02_upstream_two_by_two` verifies four scores, sample exclusion, two winning IDs and both letter links | Passed with local model |
| T03 | `test_t03_demo_network` tests the HTTP and Chromium boundary, local feed, mail receiver and a dropped response after recording a synthetic request | Passed locally |
| T04 | `test_t04_another_account` checks foreign metadata and original downloads, rejected approval and unchanged state | Passed for résumés |
| T05 | `test_t05_saved_pages_and_provenance` covers HH, Habr and a saved international page | Two pages tested in test_himalayas_pages_and_restart. Arbitrary external-link intake pending |
| T06 | `test_t06_replay_then_change` checks replay and changed descriptions. `test_concurrent_imports_share_one_listing` checks simultaneous writers | Passed for saved pages |
| T07 | `test_t07_partial_page_rolls_back` checks transaction rollback and reimport | test_rollback_keeps_cursor also covers the saved checkpoint |
| T08 | `test_t08_parser_changed_vs_empty` distinguishes malformed notices and empty feeds | test_run_and_retry covers rate limits and health. test_server_scheduler_on_restart covers the scheduler |
| T09 | `test_t09_disabled_source_and_profile_snapshot` confirms disabled import and version history | test_collect_applies_changed_profile covers the next collection |
| T10–T16 | Employer identity, primary listings, verified destinations, cross-source merge, archive and outage cases | Pending |
| T17–T22 | `test_originals_and_revocation` and `test_tamper_blocks_approval` cover local file integrity for T18. T02 demonstrates paired scores | Pending full decision, attachment and real-model checks |
| T23–T29 | Local lab receivers exist. No real form family has been chosen | Pending |
| T30–T36 | Import concurrency is tested separately. Application reservations, limits and recovery await a worker | Pending |
| T37 | test_times and test_moscow_boundary_and_repeat_in_another_feed | Passed for the updated 09:00 cutoff |
| T38 | test_mail_read_and_daily_delivery and test_server_scheduler_on_restart | Passed locally for simultaneous claims and restart |
| T39–T40 | Application outcomes and late receipts | Pending |
| T41 | test_mail_read_and_daily_delivery drops the SMTP response after receipt. test_failed_smtp_has_bounded_retries exercises known failures | Passed locally |
| T42 | test_mail_read_and_daily_delivery covers escaping, one envelope recipient and no attachments | Passed for synthetic escaped input |
| T43 | Full application control day | Pending |

## Release levels

- **A remains open.** The initial local checks passed. Employer verification, production scoring, form handling, application reservations and the repeated application day remain open.
- **B remains open.** One redacted HH sample was parsed. Server login, real feeds and end-to-end Gmail delivery remain unverified. No coverage or accuracy figures are available.
- **C has not started.** No live permission is enabled. No applications or emails went to real recipients. There is no supported live ATS family.

The only available verification targets are `baseline`, `stage 1`, `daily` and `local`. Unsupported stages, `all`, `read-only` and `demo-day` exit with an error to prevent an incomplete acceptance run from appearing successful.
