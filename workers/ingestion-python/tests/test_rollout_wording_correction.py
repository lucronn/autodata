"""Exercise the review-to-correction path using real first-draft evidence."""

from uuid import uuid4

import pytest

from autodata_ingestion.article_lifecycle import run_article_job
from autodata_ingestion.article_lifecycle_types import SOURCE_BOUND_CORRECTION_PROFILE, digest_json
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.procedure_rewrite_sentence_correction import (
    FIELD_TERRA_SENTENCE_CORRECTION_METHOD, OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD,
    PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD, POOLED_TERRA_SENTENCE_CORRECTION_METHOD,
    TERRA_SENTENCE_CORRECTION_METHOD,
)
from autodata_ingestion.rollout_model_lane import claim_rollout_model_job
from autodata_ingestion.source_job_persistence import schedule_source_bound_correction, source_bound_correction_prior_attempt
from autodata_ingestion.workshop_quality import WORDING_LOW
from lifecycle_support import fresh_database
from test_procedure_rewrite_full import Draft, response
from test_rollout_model_lane import grant_scope, rejected_terra_draft, rollout


SOURCE = "Inspect the seal for cracks."
HELD = "Check the seal for cracks."
REVISED = "Check for cracks in the seal."


def wording_hold(repo, snapshot, monkeypatch):
    payload = response(HELD, introduction="This article describes seal inspection.")
    prior = rejected_terra_draft(repo, snapshot, SOURCE, payload)
    assert prior["error_code"] == WORDING_LOW
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None
    grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
    with repo.connect() as conn, conn.cursor() as cur:
        job = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                          (prior["source_fetch_job_id"],)).fetchone()
        assert job["status"] == "needs_review" and job["phase"] == "publishing"
        with pytest.raises(ValueError, match="SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID"):
            source_bound_correction_prior_attempt(cur, job, first_draft=True)
    return job, payload


@pytest.mark.parametrize("improves", [True, False])
def test_wording_hold_has_one_bounded_correction_and_requires_full_publication_checks(
    fresh_database, monkeypatch, improves,
):
    repo = fresh_database()
    snapshot = rollout()
    prior, payload = wording_hold(repo, snapshot, monkeypatch)
    correction = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert correction.source_revision_id == prior["source_revision_id"]
    assert correction.rewrite_profile_version == SOURCE_BOUND_CORRECTION_PROFILE
    binding = correction.checkpoint["source_bound_rewrite"]
    assert binding["prior_job_id"] == str(prior["source_fetch_job_id"])
    assert binding["prior_response_hash"] == digest_json(payload)
    assert binding["model_call_budget"] == 2
    assert binding["correction_method"] == FIELD_TERRA_SENTENCE_CORRECTION_METHOD
    extraction = prior["checkpoint"]["universal_extraction"]
    assert correction.checkpoint["universal_extraction"] == extraction

    options = [SOURCE, HELD, REVISED if improves else "Install the seal."]
    model = Draft({"rewrites": [{"slot": 1, "candidates": options}]})
    model._model = OPENAI_MODEL
    run_article_job(repo, correction, registry={}, object_store=None, model_client=model)
    assert model.prompt["wording_feedback"] == [
        {"slots": [1], "draft": HELD, "repeated_phrases": ["seal for cracks", "the seal for"]},
    ]
    if improves:
        assert model.calls == 1 and model.prompt["passages"][0]["source"] == SOURCE
    else:
        assert model.calls == 2 and "statements" in model.prompt
    with repo.connect() as conn:
        result = conn.execute("""SELECT j.status,j.error_code,j.checkpoint,a.current_source_revision_id,r.canonical_document
            FROM canonical_articles a JOIN source_fetch_jobs j ON j.source_fetch_job_id=a.current_job_id
            LEFT JOIN canonical_article_revisions r ON r.canonical_article_revision_id=a.current_canonical_revision_id
            WHERE a.canonical_article_id=%s AND j.source_fetch_job_id=%s""",
            (prior["canonical_article_id"], correction.job_id)).fetchone()
        assert result["current_source_revision_id"] == prior["source_revision_id"]
        if improves:
            assert result["status"] == "completed"
            assert result["canonical_document"]["blocks"][1]["text"] == REVISED
            assert result["checkpoint"]["universal_extraction"] == extraction
            assert result["checkpoint"]["workshop_quality"]["fields_below_minimum"] == []
            assert result["checkpoint"]["universal_article"]["article"]["system_theory"][0]["points"] == [REVISED]
        else:
            assert result["canonical_document"] is None
            assert (result["status"], result["error_code"]) == ("needs_review", WORDING_LOW)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


def test_ordered_reader_corrects_the_one_passage_hidden_by_the_average(fresh_database, monkeypatch):
    repo = fresh_database()
    snapshot = rollout()
    monkeypatch.setattr("autodata_ingestion.universal_validation.prepare_extraction", lambda *_: None)
    source = (SOURCE, *(["Remove the cover from the pump."] * 12))
    payload = response(HELD, *(["Take the pump cover off."] * 12), introduction="This article describes seal inspection.")
    first = rejected_terra_draft(repo, snapshot, source, payload)
    assert first["error_code"] == WORDING_LOW
    with repo.connect() as conn:
        score = conn.execute("""SELECT checkpoint->'workshop_quality' AS report FROM source_fetch_jobs
            WHERE source_fetch_job_id=%s""", (first["source_fetch_job_id"],)).fetchone()["report"]
    assert score["new_phrases"] * 100 >= 90 * score["phrases"]
    assert score["passages_below_minimum"] == ["/blocks/0/text"]
    grant_scope(repo, first["vehicle_configuration_id"], monkeypatch)
    correction = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    binding = correction.checkpoint["source_bound_rewrite"]
    assert binding["correction_method"] == PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD
    model = Draft({"rewrites": [{"slot": 1, "candidates": [HELD, "Install the seal.", REVISED]}]})
    model._model = OPENAI_MODEL
    run_article_job(repo, correction, registry={}, object_store=None, model_client=model)
    assert model.calls == 1 and [p["source"] for p in model.prompt["passages"]] == [SOURCE]
    assert model.prompt["wording_feedback"][0]["draft"] == HELD
    with repo.connect() as conn:
        row = conn.execute("""SELECT j.status,j.error_code,j.checkpoint->'workshop_quality' AS report,
                r.canonical_document FROM source_fetch_jobs j JOIN canonical_articles a ON a.current_job_id=j.source_fetch_job_id
            LEFT JOIN canonical_article_revisions r ON r.canonical_article_revision_id=a.current_canonical_revision_id
            WHERE j.source_fetch_job_id=%s""", (correction.job_id,)).fetchone()
    assert (row["status"], row["error_code"]) == ("completed", None)
    assert row["report"]["passages_below_minimum"] == []
    assert [b["text"] for b in row["canonical_document"]["blocks"][1:]] == [
        REVISED, *(["Take the pump cover off."] * 12),
    ]


@pytest.mark.parametrize("method", [
    TERRA_SENTENCE_CORRECTION_METHOD, POOLED_TERRA_SENTENCE_CORRECTION_METHOD, OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD,
])
def test_cross_step_wording_hold_uses_pinned_selection_on_rejoin(fresh_database, monkeypatch, method):
    repo = fresh_database()
    snapshot = rollout()
    # These saved methods predate structured publishing. Reproduce both the
    # original admission and the replay without a structured reader proof.
    monkeypatch.setattr("autodata_ingestion.universal_validation.prepare_extraction", lambda *_: None)
    # Four ordered blocks keep their captured IDs through plain-text normalization.
    torque = ("Tighten the bolts to 25 Nm.", "Tighten the nuts to 30 Nm.")
    source = ("Remove the cover from the pump.", "Keep the cover off the pump.", *torque)
    prior = response("Take the cover off the pump.", "Leave the pump uncovered.", *torque,
                     introduction="Pump cover removal.")
    for row in prior["replacements"][2:]:
        row.update(action="retain", reason="Preserve the torque specification.")
    first = rejected_terra_draft(repo, snapshot, source, prior)
    assert first["error_code"] == WORDING_LOW
    grant_scope(repo, first["vehicle_configuration_id"], monkeypatch)
    correction = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    binding = correction.checkpoint["source_bound_rewrite"]
    assert binding["correction_method"] == OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD
    if method != OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD:
        # Reproduce a reservation created with a historical prompt and selection method.
        with repo.connect() as conn:
            conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(
                checkpoint,'{source_bound_rewrite,correction_method}',to_jsonb(%s::text))
                WHERE source_fetch_job_id=%s""", (method, correction.job_id))
    joined = schedule_source_bound_correction(
        repo, first["canonical_article_id"], expected_job_id=first["source_fetch_job_id"],
        expected_source_revision_id=first["source_revision_id"], actor=binding["actor"], reason=binding["reason"],
        model_call_budget=2, by_sentence=True, first_draft=True,
    )
    assert joined.job_id == correction.job_id and not joined.created
    options = ["Take the pump cover off.", "Take the cover off the pump.", "Install the cover on the pump."]
    model = Draft({"rewrites": [{"slot": 1, "candidates": options}]})
    model._model = OPENAI_MODEL
    run_article_job(repo, correction, registry={}, object_store=None, model_client=model)
    assert model.prompt["method"] == method
    assert ("wording_feedback" in model.prompt) == (method == OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD)
    with repo.connect() as conn:
        result = conn.execute("""SELECT j.status,j.error_code,r.canonical_document,
                (SELECT count(*) FROM canonical_article_rewrite_attempts t
                 WHERE t.source_fetch_job_id=j.source_fetch_job_id AND t.dispatched_at IS NOT NULL) AS calls
            FROM source_fetch_jobs j JOIN canonical_articles a ON a.current_job_id=j.source_fetch_job_id
            LEFT JOIN canonical_article_revisions r ON r.canonical_article_revision_id=a.current_canonical_revision_id
            WHERE j.source_fetch_job_id=%s""", (correction.job_id,)).fetchone()
    assert model.calls == result["calls"]
    if method == TERRA_SENTENCE_CORRECTION_METHOD:
        assert (result["status"], result["error_code"], result["calls"]) == ("needs_review", WORDING_LOW, 2)
        assert result["canonical_document"] is None
    else:
        assert result["status"] == "completed" and result["calls"] == 1
        assert [block["text"] for block in result["canonical_document"]["blocks"][1:]] == [
            "Take the pump cover off.", "Leave the pump uncovered.", *torque,
        ]
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


@pytest.mark.parametrize("tamper", ["missing", "other_vehicle"])
def test_structured_correction_verifies_the_original_binding_before_dispatch(fresh_database, monkeypatch, tamper):
    from autodata_ingestion import article_lifecycle_store as store
    from psycopg.types.json import Jsonb

    repo = fresh_database()
    snapshot = rollout()
    prior, _ = wording_hold(repo, snapshot, monkeypatch)
    correction = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    with repo.connect() as conn, conn.cursor() as cur:
        job = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                          (correction.job_id,)).fetchone()
        document = prior["checkpoint"]["normalized_document"]
        job["checkpoint"].update(normalized_document=document, normalized_hash=digest_json(document))
        store._bound_correction_draft(cur, job, document)
        if tamper == "missing":
            job["checkpoint"].pop("universal_extraction")
            expected = "REWRITE_CORRECTION_EVIDENCE_INVALID"
        else:
            extraction = job["checkpoint"]["universal_extraction"]
            extraction["metadata"]["context"]["year"] = 2022
            cur.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(
                checkpoint,'{universal_extraction}',%s) WHERE source_fetch_job_id=%s""",
                (Jsonb(extraction), prior["source_fetch_job_id"]))
            expected = "ARTICLE_EXTRACTION_BINDING_MISMATCH"
        with pytest.raises(ValueError, match=expected):
            store._bound_correction_draft(cur, job, document)
        assert not cur.execute("SELECT 1 FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s",
                               (correction.job_id,)).fetchone()


@pytest.mark.parametrize("fixed_instruction", [False, True])
def test_archived_first_draft_uses_the_original_reader_gate_without_another_call(
    fresh_database, monkeypatch, fixed_instruction,
):
    from autodata_ingestion import procedure_rewrite_recovery as recovery
    from autodata_ingestion.source_job_persistence import publish_source_bound_first_draft
    from autodata_ingestion.workshop_quality import QualityHold

    repo = fresh_database()
    snapshot = rollout()
    paragraphs = ["Remove the cover."]
    if fixed_instruction:
        # Four blocks preserve the source IDs across plain-text normalization.
        paragraphs.extend(["Tighten the bolts to 18 N·m.", "Nut torque: 24 N·m.", "Screw torque: 10 N·m."])
    payload = response(*paragraphs)
    for row in payload["replacements"][1:]:
        row.update(action="retain", reason="Keep the tightening specification.")
    with monkeypatch.context() as legacy:
        legacy.setattr(recovery, "recover_first_draft", lambda *_args, **_kwargs: None)
        legacy.setattr("autodata_ingestion.universal_validation.immutable_prose_fields", lambda *a, **kw: [])
        first = rejected_terra_draft(repo, snapshot, paragraphs, payload)
    assert first["error_code"] == "REWRITE_UNCHANGED"
    grant_scope(repo, first["vehicle_configuration_id"], monkeypatch)
    with repo.connect() as conn, conn.cursor() as cur:
        prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                            (first["source_fetch_job_id"],)).fetchone()
        attempt = source_bound_correction_prior_attempt(cur, prior, first_draft=True)
    extraction = prior["checkpoint"]["universal_extraction"]
    method = recovery.FIRST_DRAFT_RECOVERY_METHOD
    result = recovery.recover_first_draft(
        prior["checkpoint"]["normalized_document"], attempt["response"],
        prompt_version=attempt["guard_version"], method=method,
    )

    def publish():
        return publish_source_bound_first_draft(
            repo, first["canonical_article_id"], expected_job_id=first["source_fetch_job_id"],
            expected_source_revision_id=first["source_revision_id"], recovery_method=method,
            expected_recovery_hash=result.evidence["output_hash"], actor="fixture-editor",
            reason="Review the exact retained service procedure.",
        )

    if fixed_instruction:
        with pytest.raises(QualityHold, match=WORDING_LOW):
            publish()
        with repo.connect() as conn:
            row = conn.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s",
                               (first["canonical_article_id"],)).fetchone()
            assert row["current_job_id"] == first["source_fetch_job_id"]
            assert row["current_canonical_revision_id"] is None
        return
    completed = publish()
    assert completed.state == "completed" and not publish().created
    with repo.connect() as conn:
        checkpoint = conn.execute("SELECT checkpoint FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                                  (completed.job_id,)).fetchone()["checkpoint"]
        assert checkpoint["universal_extraction"] == extraction
        assert checkpoint["universal_article"]["revision_id"] == str(completed.published_revision_id)
        assert checkpoint["workshop_quality"]["fields_below_minimum"] == []
        assert not conn.execute("SELECT 1 FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s",
                                (completed.job_id,)).fetchone()


@pytest.mark.parametrize("tamper", [
    "UPDATE source_fetch_jobs SET checkpoint=checkpoint-'workshop_quality' WHERE source_fetch_job_id=%s",
    "UPDATE canonical_article_rewrite_attempts SET response_hash=repeat('a',64) WHERE source_fetch_job_id=%s",
    """UPDATE canonical_article_revisions SET model_metadata=model_metadata-'model'
       WHERE transformation_key=(SELECT transformation_key FROM source_fetch_jobs WHERE source_fetch_job_id=%s)""",
])
def test_automatic_correction_skips_unverified_wording_holds(fresh_database, monkeypatch, tamper):
    repo = fresh_database()
    snapshot = rollout()
    prior, _ = wording_hold(repo, snapshot, monkeypatch)
    with repo.connect() as conn:
        assert conn.execute(tamper, (prior["source_fetch_job_id"],)).rowcount == 1
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None
    with repo.connect() as conn:
        assert conn.execute("""SELECT current_job_id FROM canonical_articles WHERE canonical_article_id=%s""",
                            (prior["canonical_article_id"],)).fetchone()["current_job_id"] == prior["source_fetch_job_id"]
