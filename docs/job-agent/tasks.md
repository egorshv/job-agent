# Job Agent development backlog

## Server release · vacancy discovery

- [x] Run the scheduler inside the server, persist independent collection checkpoints and expose manual collection and source status.
- [x] Collect HH and Habr notifications via read-only IMAP, Himalayas via HTTPS and publisher feeds via RSS or Atom.
- [x] Classify Python vacancies for remote work from Russia at all levels without a salary floor. Explain uncertain geography separately.
- [x] Send the owner a daily text and HTML issue at 09:00 Moscow time. Preserve snapshots, limit safe retries and prevent a second send on ambiguous acceptance.
- [x] Package Docker Compose, interactive Gmail setup, setup checks, operational controls and local end-to-end TLS tests.
- [ ] On the target host, provide the owner's app password, confirm real source coverage and check the first scheduled Gmail issue.

## Wider plan

The numbers match the supplied MVP plan v1.0. Estimates are the plan's engineering days for one developer. Waiting for real notifications, owner authorization and suitable vacancies is additional. [Progress](progress.md) records the implemented subset. A gate stays open until its evidence exists.

| Order | Deliverable | Depends on | Days | Evidence |
|---|---|---|---|---|
| G01 | Reproducible JobNavigator integration and isolated test lab | Clean repository | 1–2 | T01–T04 |
| G02 | Repeatable discovery in Russia and internationally | G01 | 2–3 | T05–T09 and real read checks |
| G03 | Verified employer originals and deduplication | G02 | 2–4 | T10–T16, 40 labeled examples |
| G04 | Approved PDF selection and grounded draft | G01, G03 | 2–3 | T17–T22, 20 independent decisions |
| G05 | One supported form family | G03, G04 | 3–6 | T23–T29 in Playwright |
| G06 | PostgreSQL reservations and recovery | G05 | 2–3 | T30–T36, 20 race repetitions |
| G07 | Daily summary, recovery and release | G06 | 2–3 | T37–T43 and A/B/C sign-off |

## G01 · Foundation

- **1.1** Pin upstream, Python and dependencies. Reproduce fresh install, restart, upgrade and restore in a disposable PostgreSQL cluster. Compare schema and retained data.
- **1.2** Run the upstream non-live backend suite unchanged and map actual API, source, scoring, history and scheduling hooks.
- **1.3** Create a controllable clock, HTTP job feed, model, mail and form receivers. Test request blocking in Python and Chromium, including a lost response after acceptance.
- **1.4** Import two synthetic English PDFs through upstream, score both against each of two jobs, exclude the seeded sample and inspect both stored letter links.
- **1.5** Reuse upstream account scoping and ownership checks. Validate modes at startup, keep external effects disabled, version agent tables and test cross-account access.

## G02 · Discovery

- **2.1** Version bilingual criteria, source toggles, salary policy, blocked companies and limits. Persist the exact profile version on each run.
- **2.2** Define a page of items, cursor and diagnostics. Atomically persist the page and cursor. Replaying a page must insert zero duplicate jobs.
- **2.3** Parse HH and Habr Career text and HTML notices independently, including multiple jobs. Read only approved folders. Never follow email links or open attachments. Distinguish missing configuration from changed templates.
- **2.4** Extend the existing Himalayas adapter with bounded paging, backoff and health metrics. Add RSS with publisher attribution and original URL.
- **2.5** Register Telegram channels, allowed independent feeds and owner-provided employer URLs. Store why an unsupported channel cannot sync.
- **2.6** Add independent scheduled runs to the existing scheduler, idempotent manual triggers and per-source status, timestamps, counts and errors. Test a 429 alongside empty and malformed feeds.
- **2.7** Preserve discovery history and changes. Filter exact repeats and hard mismatches before analysis. Provide a queryable job list. Begin recording form types by market.

## G03 · Verification

- **3.1–3.2** Extend the company catalog with official domains, aliases, board-specific trust evidence, check dates and manual correction. Try direct URL, known boards, then an approved search provider for new companies.
- **3.3–3.4** Check HTTPS, destination, every redirect and board owner before use. Extract board-scoped ID, team, tasks, geography, activity and actual form URL.
- **3.5–3.6** Link multiple observations by trusted ID or canonical URL. Route ambiguous matches and conflicting requirements to review. Preserve separate teams and check manual submissions before drafting.
- **3.7** Revisit archived and unavailable pages independently. Invalidate changed evidence and back off on missing originals.
- **3.8** Split each market's 20 labeled cases equally between tuning and held-out checks. Require zero false automatic links and positive exact matches in both markets. Record coverage and adapter choice in `first-form.md`.

## G04 · Materials

- **4.1** Store exact private bytes, language, role, extracted facts, approval, revocation and SHA-256 by version. Verify identical filenames, tampering and queued cancellation.
- **4.2–4.3** Add confirmed answers. Enforce AI restrictions, eligibility, remote location, salary units and range policy before any model call. Unknown facts require review.
- **4.4–4.5** Score each eligible version against the same requirements with evidence IDs. Calculate in code, review ties and gaps. Target at least 18 correct of 20, ten examples per market.
- **4.6–4.7** Draft in the posting's language with verified examples. Validate names, numbers and experience, resist instructions embedded in listings, allow one repair then require review.
- **4.8** Persist job, CV, letter and policy hashes with prompt, model and evidence versions. Reuse an identical verified pack and rebuild on changes.

## G05 · Browser worker

- **5.1** Select a real family using measured qualified volume, access rules, stable fields and verifiable receipts. Start local fixtures once G03 identifies candidates.
- **5.2–5.3** Implement an isolated Playwright worker with inspect, plan, validate, fill, submit and verify steps. Fingerprint the semantic form schema. Stop dry runs after validation.
- **5.4–5.5** Check the employer, posting, policy and actual attachment before transmission. Stop on login, CAPTCHA, personal declarations, missing answers and unexpected changes.
- **5.6–5.7** Verify position-specific receipts. Exercise success, no letter field, validation errors, ambiguous HTTP 200 and disconnect after acceptance against a local receiver. Block retries when the result is unknown.

## G06 · Submission reliability

- **6.1–6.2** Enforce one application per account and canonical job. Claim work with SKIP LOCKED and reserve both user and employer budget in one short transaction.
- **6.3–6.4** Fence expired workers with a lease token. Recheck approvals, limits and Moscow date. Commit SENDING before transmission. Reconcile expired SENDING and UNKNOWN without another submit. Retry tracker sync independently.
- **6.5** Add manual submission, review resolution, reconciliation with evidence, cancellation and board/global pause. Recheck pause before transfer and submit. Require fresh validation on re-enable.
- **6.6** Alternate markets when eligible. Start at three per day and one per employer. Repeat synchronized PostgreSQL races at least 20 times, comparing receiver counts against the audit log.

## G07 · Reporting and acceptance

- **7.1–7.2** Use the owner’s 09:00 Europe/Moscow cutoff with catch-up. Test both interval boundaries and separate new-position outcomes from activity and late receipts.
- **7.3–7.4** Render escaped HTML and text, including empty days and source errors. Send only to the configured owner, once per account and date. Reconcile uncertain delivery before retry.
- **7.5** Expose stale attempts, source health, backlog, overdue reports and per-market coverage. Extend the existing UI only for the management actions already verified through the API.
- **7.6** Run the synthetic day twice. Expect 12 observations, 2 duplicates, 10 positions, 3 receiver records, 2 confirmations, 1 unknown, 3 reviews, 2 skips, 1 missing original, 1 missing form and 1 owner report. Reconcile the late receipt without a new submission or changed historical report.

### Release decisions

1. **A** requires all local gates, controlled recovery and the repeated demo day.
2. **B** requires approved real sources in both markets, the real model, active originals and verified owner delivery.
3. **C** requires separate owner authorization for a specific supported board and current policy, a confirmed real receipt, the matching scheduled report and a repeat run with no duplicate. No live applications are authorized by this development backlog.
