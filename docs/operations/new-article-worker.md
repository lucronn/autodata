# New article automatic worker

For an existing continuous rollout, the reviewed target checkout can update the
source pin while the worker is stopped. Run its worker module with
`--continuous --rebind-source-from <previous-full-sha>` and set
`AUTODATA_NEW_ARTICLE_SOURCE_SHA` to the target checkout's full SHA. This uses the
existing state directory and worker lock. The rollout ID, enablement, cutoff,
provider scope, and spent reservations are preserved.

## Workshop article rewrites

The continuous worker and the exact-job CLI use OpenAI `gpt-6.1-terra`
with JSON output, storage disabled, a 32,768-token completion limit and a
120-second socket timeout per request. Set `OPENAI_API_KEY` in the root-only
`/etc/autodata/new-article-runtime.env` and restart
`autodata-new-article-worker.service` after a key change.
Without the key, continuous capture keeps source articles readable and parks
editable prose until the worker has credentials. OpenAI access and quota
refusals pause both suppliers' rewrite requests for up to one hour.
A later model response clears the pause. The worker records the provider and
model for each attempt and verifies that evidence during publication.

The worker renews the 90-second job lease every 10 seconds during model calls.
On shutdown it stops admitting jobs and lets a correction finish both rounds.
The service allows Docker 270 seconds for those requests and publication, with
a 280-second systemd stop limit. A timeout after dispatch leaves the attempt
consumed because delivery is uncertain.

## Re-author an unpublished retained article

Run this with a reviewed article-worker revision that supports
`full-prose-auto-v2`. Before scheduling, verify that every generic article
worker on the same database supports v2 or is stopped. The operator selects
the existing article and source revision using the normal selection JSON
for `automatic_article_refresh.py`.
For one selected article, pass `--apply --source-bound-from PRIOR_JOB_ID`
with the usual operator and reason arguments. Then run
`scripts/dev/article_worker.py --job-id NEW_JOB_ID` with the returned job ID.
The exact job uses the retained source. The continuous new-article worker
admits pristine catalog requests independently.

Verify the job and article state after the exact worker exits. Before
returning a generic dispatcher to an older revision, finish any queued
or in-flight v2 jobs with the compatible worker.

## Correct a rejected Terra draft

For a retained Terra reply that failed validation, select the same article and
source revision in `automatic_article_refresh.py`. Use
`--correct-first-draft-from FAILED_V1_JOB_ID` for an original draft or
`--correct-from FAILED_V2_JOB_ID --by-sentence` for a source-bound draft.
Supply `--model-call-budget 1` for one passage pass or `--model-call-budget 2`
to allow a second pass on unresolved sentences. Apply the selection and run
`scripts/dev/article_worker.py --job-id NEW_JOB_ID` with the returned ID.

The correction targets validation errors and any repeated phrases that put
the article below 90%. It can also replace a rejected introduction in the same
request. Publication replays the saved replies and verifies the complete
article, including figure references and both quality thresholds.

## Rewrite a held article from the original source

Select one unpublished article and its exact retained source revision in
`scripts/dev/automatic_article_refresh.py`. Use `--rewrite-held-from PRIOR_JOB_ID`
with `--selection`, `--actor` and `--reason` to preview a Terra draft held below
90% wording originality or a rejected Terra sentence correction. A
`would_rewrite` result means the saved evidence and current source permissions
passed review. Add `--apply` to schedule one fresh draft, then run
`scripts/dev/article_worker.py --job-id NEW_JOB_ID` with the returned ID.
Repeating the selection returns the same job. The source stays readable until
the new draft passes technical validation and both publication thresholds.

Preview the same selection with `--rewrite-held-from V5_JOB_ID` if that draft
(v5) still falls below 90% or fails with `REWRITE_UNCHANGED` or
`REWRITE_DIRECTION_MUTATION`. For a direction error, replay must confirm
that all three alternatives for each rejected passage changed a direction
and that the patch targets every such passage.
Apply and run the returned job as above. This final job (v6) sends only the
affected passages to Terra, carries forward the checked introduction and
accepted wording, and validates the whole article again. One source revision
can receive one such job.

New v6 corrections rank alternatives only after checking service references
and location details. For an earlier v6 job rejected at publication for
dropping a service reference, preview the same selection with
`--recover-held-patch-from FAILED_V6_JOB_ID`. The preview verifies the saved
reply and reports which passages can use the previously verified wording.
Apply the same selection with `--apply --expected-repaired-hash SHA256`,
using the preview's `repaired_document_hash`. This publishes a separate
revision from the saved drafts after validation, with zero model requests.

## Replace a published article below the wording minimum

Use `scripts/dev/automatic_article_refresh.py` with `--actor`, `--reason` and
a `--selection` JSON array containing one `canonical_article_id` and its
`expected_source_revision_id`. Add `--replace-published-from PUBLISHED_JOB_ID`
and `--expected-published-revision-id REVISION_ID` to preview eligibility.
A `would_replace` result means the current article has editable phrases and
scores below 90%. Add `--apply` to reserve one draft with the retained source.
Run `scripts/dev/article_worker.py --job-id NEW_JOB_ID` with the returned ID
and check the result. Repeating the selection returns the existing job.
Preview and apply check the current normalized source, the encoded prompt
size and the wording required by the technical rules before reserving a new
job. A blocked result reports `PUBLISHED_REWRITE_SOURCE_CHANGED`,
`REWRITE_INPUT_LIMIT` or `PUBLISHED_REWRITE_FIXED_WORDING`. The last code means
that even completely original prose in all free passages would miss 90%.
When the published introduction and some editable passages still pass the
current checks, Terra receives just the passages that repeat source wording
or fail validation. It returns three alternatives for each passage. The
worker checks the alternatives against the original, restores the retained
passages and verifies the complete article. Other eligible articles and
older reservations use the full article prompt.
The current text, images and layout stay live until a validated draft passes
the technical, wording and presentation checks in the publication transaction.

If a replacement fails the wording threshold or a supported technical check,
use the same selection and published revision with
`--correct-published-from REJECTED_REPLACEMENT_JOB_ID`. A `would_correct`
preview verifies the stored Terra response and identifies overlapping or
invalid passages. Apply and run the returned job as above. The worker can
reserve one correction per source revision. It compares alternative passages
with both drafts and rechecks the complete article before publication.
`PUBLISHED_CORRECTION_UNAVAILABLE` means the original rejection could not be
verified. `PUBLISHED_CORRECTION_NO_TARGETS` means no editable passage needs
another model request.

## Edit remaining repeated phrases

For a verified wording hold after a correction, preview the same one-article
selection, actor and reason with `--edit-published-from HELD_CORRECTION_JOB_ID`
and `--expected-published-revision-id REVISION_ID`. For an unpublished article
with a held patch, use `--edit-held-from HELD_PATCH_JOB_ID` instead.

A `would_edit` preview checks both earlier replies and identifies passages
that still share phrases with the source. Add `--apply` to reserve one edit.
Run the worker with the returned `--job-id`. Repeating the same selection
joins its existing job. The reader keeps its current version until the new
draft passes technical checks and the 90% wording minimum.

## Historical rollout and verification

Status: reviewed implementation merged; the first finite worker is disabled and stopped after two admissions, with both reservations retained. Bankone published automatically as UNREVIEWED; Banktwo failed once with readable source fallback. The [bounded live proof](../verification/2026-11-06-new-article-live-proof.md) does not establish two-bank publication or full-rewrite quality. The implementation gate is `docs/superpowers/plans/2026-11-06-new-article-worker.md`, record `docs/agents/records/2026-11-06-new-article-worker.json`; Issue https://github.com/lucronn/autodata/issues/186 and Project https://github.com/users/lucronn/projects/8 track the same work. Source base is merged PR350 `b3618fb6e68f1734ef029096748e30e655451a26` / tree `b686966c9bb4c01c7d35262c661f8645f9fb9f04`.

The Workshop's persistent ingestion HTTP schedules jobs but does not process article jobs. Its separately gated prompt-v2 source refresh does not authorize a generic worker. The existing generic worker can resume historical rows, so this successor instead wraps existing exact-job dispatch with a persisted new-only eligibility boundary. No API/schema/validator change is proposed.

The first rollout admits at most10 genuinely new article identities, created with their jobs after one persisted database-clock cutoff, within24hours and only from configured bankone/banktwo. One worker selects only pristine pending generation0 automatic jobs with retry0, no prior job/source/attempt/candidate/publication, and exact current owner pointers. Existing historical, failed, parked, review, recovered and refreshed jobs are excluded. Frozen Bankone and completed canaries retain all counters and evidence. Existing descriptors created before activation are also excluded even if later scheduled.

A protected fixed state directory holds cutoff/source/provider/quota/expiry/enable state and consumed reservations. Short state locking allows an operator to disable subsequent admission while a job runs; a separate lifetime lock prevents a second worker. Reserve and fsync quota before SQL, commit max_attempts1 before `run_article_worker_once(job_id=exact_uuid)`, and never automatically revisit a reserved UUID. A crash may conservatively spend unused quota or leave a job pending; it must not replay a provider call. The existing claim and immutable attempt evidence cap actual model dispatch to one per selected job. No generic worker, global sweep, historical retry or cap increase is authorized.

Implementation scope is only the new Python wrapper, its unit tests, existing PostgreSQL lifecycle integration tests and one new preview worker service file. The service stays disabled until reviewed exact-source code and focused real PostgreSQL evidence pass and the coordinator authorizes installation/enablement. Reuse the pinned existing image, approved private configuration and immutable source; Mercury3 remains32768 output tokens/60second request with no automatic retry. Preserve checkout disabled, API/HTTP routing and all prior source/canonical/business data. Installing a new dependency, changing model/provider scope or resetting a rollout requires another explicit decision.

Rollback is disable admission and stop only this worker. An already reserved/in-flight job can finish; uncertain delivery remains consumed. Never reset a lease/attempt or restore/delete database rows to make a retry possible. A successful source refresh or one-shot canary does not establish this service's readiness or grant continuing dispatch authority.

Concrete todo:

- [ ] Implement one small new-only worker around exact-job dispatch with persisted database-clock cutoff, provider allowlist,10-job/24hour quota, disable control and no historical resume or generic queue drain.
- [ ] Commit each pristine selected job's durable max_attempts1 before dispatch; preserve reservations across crashes/restarts and leave frozen/history-bearing jobs and all existing source/canonical records unchanged.
- [ ] Prove eligibility, cap/claim ordering, crash/disable/quota/concurrency behavior and actual automatic publication with focused unit and isolated PostgreSQL tests; add only the minimal worker service configuration.
- [ ] Push validated exact-source milestones for independent review/CI, record evidence in the operator document and tracking, and require separate coordinator service-install/enable dispatch with checkout disabled.

Tracking synchronized through [Issue186 comment6695221432](https://github.com/lucronn/autodata/issues/186#issuecomment-6695221432) and dedicated Project8 text field `New article worker reference` (`PVTF_lAHOCSJ8cc4BiQ2Bzho439s`). Issue body, prior comments and unrelated Project fields remain intact. This docs-only checkpoint awaits exact-SHA machine preflight and coordinator implementation dispatch.

## Reviewed implementation and operator handoff

[PR352](https://github.com/lucronn/autodata/pull/352) implements the wrapper and service from synchronized gate `2a8525b36c990babffe4c83e9e4288a9f0c0137c`. The exact-base preflight returned `{"status":"synchronized","errors":[]}` before implementation. This is a code handoff; independent review/CI and a separate exact-source runtime dispatch still precede installation, initialization, enablement or start.

The service template reads root-only `/etc/autodata/new-article-worker.conf` with `AUTODATA_NEW_ARTICLE_SOURCE` (immutable reviewed checkout root) and `AUTODATA_NEW_ARTICLE_SOURCE_SHA` (its approved full SHA). `/etc/autodata/new-article-runtime.env` supplies the privately reviewed DB/S3/provider/model configuration. The original rollout used `INCEPTION_MODEL=mercury-3`, `INCEPTION_MAX_TOKENS=32768`, and `INCEPTION_API_TIMEOUT_SECONDS=60`, plus the existing private key/base URL; configuration mismatch stops before admission. The pinned image defaults to UID0. State directory and files must therefore be **root-owned** mode0700/0600; a corp-owned0700 directory is inaccessible with all capabilities dropped. Bind the whole state directory, so atomic replacements remain visible. Keep the source mount read-only.

The module has only `--initialize`, `--enable`, `--disable` and default run controls; it accepts no runtime state-path, quota or cutoff override. A later approved operator manifest must use the same pinned image/source/environment/state mount for controls and service. Initialize once while no worker runs to capture DB cutoff and disabled state. Inspect the non-secret rollout scope, then separately authorize enable and explicit service start. There is no systemd Install target and `Restart=no`; disable/quota/expiry exit is terminal. SIGTERM is checked after blocking reads, under the reservation lock and before exact dispatch. A reservation spent before shutdown remains consumed even when no claim follows.

Stop/rollback means atomically disable, then stop only this worker; do not delete state, increase quota, reset leases, drain queues or rerun a reserved UUID. Preserve a pending job/uncertain attempt for read-only diagnosis. A later rollout cannot overwrite the existing state through the CLI and requires another recorded decision. Existing article identities created before initialization are intentionally ineligible, even if their job is new. Article-index jobs are also outside this worker's scope.

Verification used an isolated Compose network/database/S3 plus loopback-only fixture HTTP. Focused new-worker acceptance: **28 passed**, including unchanged historical rows, cap commit before exact claim, automatic `UNREVIEWED` publication, rollback/crash/stop boundaries, and an actual SIGKILL after a real model HTTP response with no second call on restart. Existing automatic runtime plus new-worker integration selection: **20 passed** before the subsequent stop regression was added. State and automatic/full/v2 rewrite unit selection: **200 passed**. Python syntax, service-unit verification, CLI `--help` in the pinned read-only/cap-drop runtime image, and `git diff --check` passed. No live article/provider request or application database write occurred.

Reproduce unit selection with `PYTHONPATH=workers/ingestion-python/src:packages/contracts/python python3 -m pytest -p no:cacheprovider -q workers/ingestion-python/tests/test_new_article_worker.py workers/ingestion-python/tests/test_procedure_rewrite_auto.py workers/ingestion-python/tests/test_procedure_rewrite_full.py workers/ingestion-python/tests/test_procedure_rewrite_v2.py`. Run focused acceptance in the repository's isolated lifecycle runner with `AUTODATA_LIFECYCLE_TEST=1`, selecting `test_new_article_worker.py` and `test_article_lifecycle_integration.py -k new_article_worker`; the broader selection is integration `-k 'new_article_worker or automatic'`. The local SeaweedFS fixture needed an external test-only `-volume.max=256 -master.volumeSizeLimitMB=16` override after its automatic free-volume limit was exhausted; production configuration was untouched. JUnit evidence is retained under `/home/corp/autodata-evidence/new-article-worker-tests/` on the verification host.

## First runtime activation successor

Goal: Permit one worker-only S3 URL normalization and one third enable/start attempt of the same disabled ten-job/24-hour rollout after two verified zero-reservation rollbacks, without resetting or replaying work.

The runtime plan is `docs/superpowers/plans/2026-11-06-new-article-worker-activation.md`, record `docs/agents/records/2026-11-06-new-article-worker-activation.json`. It pins reviewed source `39a90ef58225aabeef242c63f231c220a47ccee7` and the existing image, requiring PR352 merge/required CI plus successful exact HTTP refresh before any runtime write. The refreshed donor is `38f3bc41eb2433096fe469c6b4dd4d368d52a28b43ba678c395b48ba7c478e22` on3031, sourceb3618fb6. Select only the16 donor names explicitly listed in the activation plan, then add worker-specific `INCEPTION_MAX_TOKENS=32768` and `INCEPTION_API_TIMEOUT_SECONDS=60`:18 exact env-file names. The unit adds the source-SHA binding, making19 application names plus the unchanged pinned-image defaults. Exclude commerce/webhook/internal-token/image-signing/NATS/admin credentials; no full-environment clone. Root-owned immutable source, unit/config/state and backup evidence are fixed by the plan.

Initialization remains disabled and creates only one persisted database-clock cutoff with ten-job/24-hour Bankone/Banktwo scope. Coordinator separately dispatches enable/start after disabled evidence; observe at most120seconds initially without manufacturing provider/model work, then retain the same finite worker only until quota/expiry. During initial observation the operator disables and stops it on detected failure/ambiguity/scope drift. The existing worker can continue after an unseen failed dispatch; detection latency can permit further admissions up to the same ten-job cap. No first-failure stop or unattended fail-stop is promised. After healthy initial120second observation, leave the same finite worker until cap/expiry, explicitly accepting the worst case of ten one-attempt jobs if failure occurs between polls or afterwards, with truthful source fallback. Later read-only checks are optional diagnostics, not a prerequisite. No periodic observer or new monitor framework is required. Disable+stop on any failure detected during initial observation. Rollback preserves reservations/history and the unchanged HTTP/API/checkout; no restore, job reset, rearm or generic sweep. Planning performs no runtime write or control operation.

Concrete runtime todo:

- [ ] Retain both failed-start receipts and original installation/backup; verify the same UUID/cutoff/expiry, disabled state, zero reservations, stopped worker, historical fingerprints and healthy HTTP/checkout.
- [ ] Privately derive only AUTODATA_S3_ENDPOINT=http:// plus the exact bare donor host:port; validate the18-name candidate and unchanged values, then atomically replace only that worker environment entry after exact-gate static review.
- [ ] After synchronized preflight and explicit coordinator dispatch, permit one enable and one service start using the retained rollout; observe at most120seconds and disable+stop on any detected failure without another retry.
- [ ] Preserve original state, receipts, backup and finite ten-job/24-hour authorization; no initialize, reset, replay, source/unit/model change, cap increase or expiry extension.

Tracking is synchronized through [Issue186 comment6695599756](https://github.com/lucronn/autodata/issues/186#issuecomment-6695599756) and Project8 dedicated `New article worker activation reference` field `PVTF_lAHOCSJ8cc4BiQ2Bzho49NY`; all prior Issue/body/Project fields were preserved. Exact committed/pushed pin and machine preflight precede any later runtime dispatch. HTTP successful outcome is [comment6695577548](https://github.com/lucronn/autodata/issues/186#issuecomment-6695577548).

The runtime environment/observation amendment supersedes the initial e06 checkpoint; worker code and the finite budget remain unchanged. All control operations remain deferred to later exact-gate coordinator dispatch.

Amended environment and finite-continuation tracking: [Issue186 comment6695699309](https://github.com/lucronn/autodata/issues/186#issuecomment-6695699309), clarified by [comment6695712232](https://github.com/lucronn/autodata/issues/186#issuecomment-6695712232), and the same dedicated activation field. The coordinator independently instantiated configured model, connector registry and S3 client from the16 selected donor names plus two limits, and completed a DB SELECT1; no provider/model/S3 call or runtime write was needed. Later checks are optional; the first10/24h bounded risk is accepted after healthy initial observation.

## One corrected enable/start retry amendment

This section supersedes the first-start/no-retry instructions **only for one corrected retry of the already initialized rollout**. Task1 is historical completed work, not authority to install or initialize again. The first attempt failed `WORKER_EFFECTIVE_ENV_DRIFT` and was rolled back with disabled/stopped verified true and zero reservations. Retain successful installed-disabled receipt SHA256 `2a9a3067f87643829eaae1305c0ae0a799e64444bf237501e8af8ddff622df78`, baseline SHA256 `88063c1537c0f1313813120e1518c0cf479a9c7b546376c17c2f32a6e728f7ad`, failure receipt SHA256 `1b34a77af48667c36e98ee47814b4cfc51a070048567f58688f552f6bf76b454`, stage1 helper SHA256 `6495ac99507d7bbba4227630a1f22f72da03487bda136ec58d74cc30f375bf9c` and the existing verified private backup. The failed stage2 script SHA256 was `d1062baadfdde67ba88d550a0b69a5ef83d7b686a611b220ccf7ddffe47f6da3`; it is evidence, not the retry payload.

The same rollout must remain UUID `b4ac970f-684a-491e-8a52-5900cfcefc61`, cutoff `2026-11-06T21:26:51.149443+00:00`, expiry `2026-11-07T21:26:51.149443+00:00`, providers bankone/banktwo and max_jobs10. No reinitialize, reset, new rollout/cutoff, expiry extension, cap increase, source/model work, environment-file edit or service/source/config replacement is authorized. Existing installed source/image/unit/environment/security/mount checks remain mandatory. Fresh bounded preflight immediately before retry must verify disabled state, zero reservations, stopped service/no running worker container, remaining original time window, singleton, unchanged historical/frozen fingerprints and public readiness/purchase200 with purchase disabled. Any mismatch blocks the retry.

Docker CLI28.5.2 appends repeated user environment entries and the daemon preserves them. The unchanged unit repeats two settings already present in the exact18-name env-file. The revised effective-environment guard may accept **exactly two occurrences each** of `PYTHONDONTWRITEBYTECODE=1` and `PYTHONPATH=/app/workers/ingestion-python/src:/app/packages/contracts/python`, with both occurrences equal to their pinned values. Every other approved application name must occur exactly once; reject any other duplicate, missing/extra application name or unequal value. Preserve the pinned image defaults and validate them separately. The env-file itself must still have exactly18 unique approved names; this is solely an effective-container inspection correction, not permission to relax env-file validation or expose additional credentials.

Before runtime dispatch, independently statically review the complete revised retry script at its exact SHA256 against this committed/pushed gate, including the two-name exception and all original bounds/rollback checks. Record that digest and review approval in the private retry evidence. Use fresh retry-specific receipt paths; never overwrite the retained stage1/baseline/failure evidence. A coordinator then separately authorizes **one** `--enable` control and **one** `systemctl start` of the same installed service, using the original15second control and120second initial-observation bounds. No automatic or manual second retry is implied; any failure or uncertain execution consumes this authorization and requires disable+stop plus a new synchronized decision before another start. During initial observation any detected failure triggers disable+stop; rollback retains the same UUID/cutoff/expiry and all reservations.

After healthy initial observation, the unchanged truthful finite contract applies: the same worker may remain until its original ten reservations or original expiry; an unseen failure may consume remaining slots, each with at most one model attempt. No automatic first-failure stop, unattended fail-stop or ongoing monitor prerequisite is promised. Later read-only checks remain optional diagnostics. This amendment performs no runtime operation and changes no implementation file.


One-retry amendment tracking: [Issue186 comment6696148312](https://github.com/lucronn/autodata/issues/186#issuecomment-6696148312) and unchanged dedicated activation field `PVTF_lAHOCSJ8cc4BiQ2Bzho49NY`. The prior stage1/failure evidence remains retained; this checkpoint changes only the exact same-rollout retry boundary. Runtime controls remain deferred to independently reviewed exact-script coordinator dispatch.

## Third-start amendment: worker-only S3 URL normalization

This amendment supersedes checkpoint `0d74e3aa666d03398401aff598ae82c192dc648f` only for **one additional enable/start attempt after an endpoint-only environment correction**. Earlier start/retry authority is consumed. No runtime action is performed by this checkpoint.

The second start exited before admission because the reviewed new entrypoint requires an explicit S3 URL while the donor supplies a bare host:port. Existing worker construction prefixes `http://`; the coordinator verified the same host/port is TCP reachable without an S3/provider/model request. The second observation reported `ENGINE_STATUS_404`, not proof of an S3 service failure. Retain second baseline SHA256 `a13826c92bb8939d9bb30d02f3edb0cdf5c51f2aabf2baf59de38a95711b8f1a`, second failure SHA256 `789fe93feddc494700b720e37445ee6e090de7a06da1b967828737b9ef1b6d0e`, and executed retry script SHA256 `0f08789b60b5fb09fa74c7f78f5f1556be4334e23149154f5cf9506877978e21`. Both first and second failure receipts must have verified disable/stop rollback with zero reservations; preserve the first receipts and original installed-disabled receipt `2a9a3067f87643829eaae1305c0ae0a799e64444bf237501e8af8ddff622df78`.

The rollout remains UUID `b4ac970f-684a-491e-8a52-5900cfcefc61`, cutoff `2026-11-06T21:26:51.149443+00:00`, expiry `2026-11-07T21:26:51.149443+00:00`, providers bankone/banktwo and max_jobs10. Retain the original PG17 backup (archive SHA256 `ffe3bc02df2ff87f7d82c5754e17035548089c1005db1523f17460b4760c7dba`; backup receipt SHA256 `144d7350795f6dab5b1269731303f31552527706597087d7314326edc2de7391`) and unchanged source/image/unit/config/state. Do not initialize, reset, replace the rollout, replay a UUID, extend expiry or raise the cap.

The sole environment derivation is `normalized = "http://" + donor["AUTODATA_S3_ENDPOINT"]`. Require the retained donor value to be bare host:port with no existing scheme, whitespace, path, userinfo, query or fragment; parse the derived URL and require scheme exactly `http`, netloc exactly the original donor value and a valid original port. This preserves transport/authority used by the existing bare-endpoint worker. Do not substitute another hostname/port, add TLS settings or discover endpoints. Every other selected donor value and both model limits remain byte-identical, with exactly18 unique approved env-file names. The two equal-value Python duplicates in effective Docker environment remain the sole duplicate exception; image defaults remain pinned. HTTP donor/configuration and other services are untouched.

After exact committed-gate preflight and independent review of the complete third-attempt script, allow one private root0600 candidate under the existing rollout evidence directory, a bounded offline constructor/import proof in the same pinned image with networknone and admission/dispatch suppressed, and one atomic root0600 replacement of `/etc/autodata/new-article-runtime.env` changing only the S3 endpoint line. Preserve original bytes/digest privately; fsync and verify exact candidate/installed equality, names and unchanged-value verdicts without printing secrets. No other installation/config/source/unit/state replacement is authorized. Any candidate/normalization uncertainty blocks before enable/start; do not repair or retry it.

Fresh prestart checks must pin both failures/baselines and original disabled receipt, confirm same scope, disabled/zero reservations, remaining original time window, no worker container/other dispatcher, stopped systemd state `inactive` or retained `failed`, unchanged historical/frozen fingerprints and local/canonical readiness/purchase200 with purchase disabled. No `reset-failed` is required or authorized. Use a new private `worker-enable-start-third-review.json` and fresh `stage2-third-*` receipts; never overwrite earlier reviews/receipts. Static review pins the exact script SHA256 and this checkpoint. Coordinator dispatch then permits exactly one `--enable` (15second bound) and one `systemctl start`; uncertain execution consumes this authorization.

Retain the original at-most120second initial observation (eight15second-spaced samples, each bounded5seconds), exact payload/environment/security checks, job cap1 and UNREVIEWED publication checks, and independent bounded disable+stop rollback. If anything fails, disable+stop and retain state/evidence; no fourth start follows from this gate. The corrected S3 environment may remain installed while disabled. No restore, lease/attempt reset, state deletion, generic worker or manufactured provider/model work is authorized. After healthy observation the same finite worker may run only until its original ten reservations or expiry, accepting unseen-failure risk within that budget; no automatic first-failure stop is claimed.


Third-start S3 normalization tracking is synchronized through [Issue186 comment6696274065](https://github.com/lucronn/autodata/issues/186#issuecomment-6696274065) and dedicated activation field `PVTF_lAHOCSJ8cc4BiQ2Bzho49NY`. Prior Issue body/comments and unrelated Project fields passed exact readback preservation checks. This docs-only checkpoint still requires committed/pushed exact-base preflight and separate reviewed runtime dispatch.

## Third-start outcome: healthy initial observation, no article admission yet

The coordinator executed the independently reviewed third-start script SHA256 `2e56808cb16495d6c7ee2564446536a1dccdda113fd540237263c74c6da8e428` under exact synchronized gate `2dca9672ee570ddce5f55756f6300014c6f6962b`. PR352 reviewed head `39a90ef58225aabeef242c63f231c220a47ccee7` merged as `29c90d9ab5c6d008231f8e94f063d7aea7df1ee0`; its [required autonomy check](https://github.com/lucronn/autodata/actions/runs/42293299020/job/128151989945) passed before runtime dispatch.

Private `stage2-third-result.json` SHA256 `744d5322d599014288c62438a0df4a2d0cec7e23ea16c85d2df060ac556119e6` reports **healthy_initial_observation**. The same worker container `665da18f7ba3c953eaa8a961509beaf70868b1ed74ccd7143c87667bd2e01bdf` remained running, rollout enabled, through eight successful samples over105.603seconds (database clocks21:38:28–21:40:13UTC on2026-11-06). Local/canonical readiness and purchase-config checks passed; purchase stayed disabled. Historical/frozen row checks passed at each sample.

Only `AUTODATA_S3_ENDPOINT` changed in the worker's18-name environment: bare donor authority gained its existing-compatible `http://` scheme. Original root-only bytes were preserved and verified before atomic replacement. Original env SHA256 `efc2b536b94143a3ea456d25ba246aac3724afa77fb12af98c2686fc0d2b38e3`; corrected SHA256 `b9ddac9b5d0bbe7897e76d290922b5d0e45724c94448e085a9ca1072024db1b7`. Offline exact-main constructor proof passed. Docker effective environment had33 entries/31 unique names, exactly the two equal-value Python duplicates, no missing/extra names, and all values matched the reviewed model. No secret values are recorded here.

The receipt records **zero reservations and no admitted jobs in every sample**. This proves the initial service/configuration/idle readiness milestone; **no end-to-end article, provider fetch, model rewrite or new publication is proven by this observation**. No work was manufactured for the rollout. The finite worker was left active under the accepted ten-job/24-hour contract, with no automatic first-failure-stop guarantee. Unseen failures may consume remaining reservations; later read-only checks are optional.

The retained rollout is still `b4ac970f-684a-491e-8a52-5900cfcefc61`, cutoff `2026-11-06T21:26:51.149443+00:00`, expiry `2026-11-07T21:26:51.149443+00:00`, max_jobs10 and providers bankone/banktwo. Source/image/unit/state, original backup, and both failed-start/rollback receipts remain retained. No reset, replay, cap increase, expiry extension, new rollout or further start is authorized by this outcome. This documentation update performs no runtime mutation.


Successful initial-observation tracking: [Issue186 comment6696428755](https://github.com/lucronn/autodata/issues/186#issuecomment-6696428755) and dedicated Project8 activation field; this is idle service evidence, not end-to-end article acceptance.
