"""Exercise the review-to-correction path using real first-draft evidence."""

from uuid import uuid4

import pytest

from autodata_ingestion.article_lifecycle import run_article_job
from autodata_ingestion.article_lifecycle_types import SOURCE_BOUND_CORRECTION_PROFILE, digest_json
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.procedure_rewrite_sentence_correction import (
    OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD, POOLED_TERRA_SENTENCE_CORRECTION_METHOD,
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
    assert binding["correction_method"] == OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD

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
        result = conn.execute("""SELECT j.status,j.error_code,a.current_source_revision_id,r.canonical_document
            FROM canonical_articles a JOIN source_fetch_jobs j ON j.source_fetch_job_id=a.current_job_id
            LEFT JOIN canonical_article_revisions r ON r.canonical_article_revision_id=a.current_canonical_revision_id
            WHERE a.canonical_article_id=%s AND j.source_fetch_job_id=%s""",
            (prior["canonical_article_id"], correction.job_id)).fetchone()
        assert result["current_source_revision_id"] == prior["source_revision_id"]
        if improves:
            assert result["status"] == "completed"
            assert result["canonical_document"]["blocks"][1]["text"] == REVISED
        else:
            assert result["canonical_document"] is None
            assert (result["status"], result["error_code"]) == ("needs_review", WORDING_LOW)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


@pytest.mark.parametrize("method", [
    TERRA_SENTENCE_CORRECTION_METHOD, POOLED_TERRA_SENTENCE_CORRECTION_METHOD, OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD,
])
def test_cross_step_wording_hold_uses_pinned_selection_on_rejoin(fresh_database, monkeypatch, method):
    repo = fresh_database()
    snapshot = rollout()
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
