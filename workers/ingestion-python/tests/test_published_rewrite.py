"""Replace an old Workshop publication only after its retained-source draft passes."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace
from uuid import uuid4

from PIL import Image
import pytest

from autodata_ingestion import authored_procedure_scope, workshop_quality
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, NORMALIZATION_VERSION, PUBLISHED_CORRECTION_PROFILE, PUBLISHED_REWRITE_PROFILE,
    digest_json,
)
from autodata_ingestion.held_draft import build_patch_prompt
from autodata_ingestion.published_media_publication import _publication_evidence
from autodata_ingestion.published_rewrite import schedule_published_rewrite
from autodata_ingestion.source_job_persistence import claim_source_job, ensure_article_job, refresh_article_job
from lifecycle_support import fresh_database, runtime, seed_snapshot
from test_first_draft_recovery_worker import scope_fixture_article
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import WorkerStopped, source_job, stop_after_candidate
from test_source_revision_reprojection import all_rows


_SOURCE = "Remove the cover from the pump."
_PUBLISHED = "Take off the cover from the pump."
_REPLACEMENT = "Take the pump cover off."
_TORQUE = "Bolt torque: 18 N·m."
_INSPECTION = "Inspect the seal for cracks."
_ACCEPTED = "Check for cracks in the seal."


def _reply(prompt, text, torque=_TORQUE, *, extra=None):
    instruction, spec, *additional = prompt["slots"]
    assert [row["text"] for row in additional] == list(extra or {})
    assert (instruction["text"], spec["text"]) == (_SOURCE, _TORQUE)
    assert spec["required_action"] == "retain"
    reply = {
        "introduction": "This procedure describes pump cover removal.",
        "replacements": [
            {"block_id": instruction["block_id"], "path": instruction["path"], "text": text,
             "action": "rewrite", "reason": ""},
            {"block_id": spec["block_id"], "path": spec["path"], "text": torque,
             "action": "retain", "reason": "Preserve the exact torque specification."},
        ],
    }
    for row in additional:
        reply["replacements"].append({
            "block_id": row["block_id"], "path": row["path"],
            "action": "rewrite", "text": extra[row["text"]], "reason": "",
        })
    return reply


class HistoricalDraft:
    _model = "mercury-3"

    def __init__(self, extra=None):
        self.extra = extra

    def complete_json(self, prompt):
        return _reply(json.loads(prompt), _PUBLISHED, extra=self.extra)


def _terra(runtime, outcome="success", *, respond=None, profile=PUBLISHED_REWRITE_PROFILE):
    def transport(request, timeout):
        payload = json.loads(request.data)
        assert payload["model"] == "gpt-6.1-terra"
        prompt = json.loads(payload["messages"][-1]["content"])
        assert prompt["profile_version"] == profile
        runtime.model.calls += 1
        if outcome == "timeout":
            raise TimeoutError("fixture")
        if respond:
            reply = respond(prompt)
        else:
            text = "The cover must be removed from the pump." if outcome == "overlap" else _REPLACEMENT
            torque = _TORQUE.replace("18", "28") if outcome == "mutation" else _TORQUE
            reply = _reply(prompt, text, torque)
        choice = {"finish_reason": "stop", "message": {"content": json.dumps(reply)}}
        return BytesIO(json.dumps({"choices": [choice]}).encode())

    return runtime.terra_client(transport=transport)


def _served(runtime):
    # The reader binds presentation roles to the exact completed job and revision.
    with runtime.repo.connect() as conn:
        return conn.execute("""
            SELECT v.canonical_revision_id, v.source_revision_id, v.content_origin, v.body,
                   v.document, v.images, j.checkpoint->'workshop_quality' AS quality
            FROM catalog_article_current v
            JOIN source_fetch_jobs j ON j.source_fetch_job_id=v.job_id
                AND j.canonical_article_id=v.canonical_article_id AND j.source_revision_id=v.source_revision_id
                AND j.status='completed'
                AND j.checkpoint #>> '{workshop_quality,revision_id}'=v.canonical_revision_id::text
            WHERE v.canonical_article_id=%s
        """, (runtime.article_id,)).fetchone()


def _saved_publication(runtime, source_id):
    binding = SimpleNamespace(source_revision_id=source_id, context=SimpleNamespace(vehicle={}))
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s",
                              (runtime.article_id,)).fetchone()
        revision, _, _, saved, reply, _, _ = _publication_evidence(
            cur, article, binding, fixture_mode=False, lock=False,
        )
    return revision, saved, reply


def _historical_quality(source, candidate, revision_id, **options):
    # This seed predates both independent scoring plans.
    return workshop_quality.assess_workshop_revision(source, candidate, revision_id)


def _seed_publication(runtime, monkeypatch, *, extra=None):
    extra = extra or {}
    scope_fixture_article(runtime)
    connector = runtime.servers["bankone"]
    html = f'<p>{_SOURCE}</p><img data-resource-ref="cover" alt="Pump cover"><p>{_TORQUE}</p>'
    html += "".join(f"<p>{text}</p>" for text in extra)
    connector.body(html.encode(), "text/html", assets=["cover"])
    with Image.new("RGB", (64, 32), "blue") as image, BytesIO() as output:
        image.save(output, format="PNG")
        connector.body(output.getvalue(), "image/png", ref="cover", kind="asset")
    first = ensure_article_job(
        runtime.repo, runtime.article_id, normalization_version=NORMALIZATION_VERSION,
        rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    )
    # Earlier publications received their real score retroactively.
    with monkeypatch.context() as legacy:
        legacy.setattr("autodata_ingestion.universal_validation.prepare_extraction", lambda *_: None)
        legacy.setattr(workshop_quality, "require_workshop_revision", _historical_quality)
        assert run_job(runtime, first.job_id, HistoricalDraft(extra), registry=runtime.registry)
    original = _served(runtime)
    assert original and original["content_origin"] == "canonical", runtime.diagnostics()
    assert _PUBLISHED in original["body"] and original["images"][0]["status"] == "available"
    score = original["quality"]
    assert score["below_minimum"]
    assert "fields_below_minimum" not in score and "passages_below_minimum" not in score
    if not extra:
        assert (score["new_phrases"], score["phrases"]) == (1, 4)
    assert score["layout"] == ["summary", "reading", "diagram", "reading"] + ["reading"] * len(extra)
    runtime.reset_counters()
    return {
        "expected_job_id": first.job_id, "expected_source_revision_id": original["source_revision_id"],
        "expected_published_revision_id": original["canonical_revision_id"],
        "actor": "fixture", "reason": "Rewrite editable prose below the Workshop wording minimum.",
    }


@pytest.fixture
def published(runtime, monkeypatch):
    return _seed_publication(runtime, monkeypatch)


def _schedule(runtime, arguments):
    return schedule_published_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)


def _set_queued_format(runtime, job_id, draft_format):
    # Reproduce a job admitted by another worker release, before its first claim.
    with runtime.repo.connect() as conn:
        updated = conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(
            CASE WHEN %s THEN checkpoint #- '{source_bound_rewrite,patch,selection}'
                                         #- '{source_bound_rewrite,publication_patch,selection}'
                 ELSE checkpoint END,
            '{source_bound_rewrite,draft_format}', to_jsonb(%s::text))
            WHERE source_fetch_job_id=%s AND status='pending' AND retry_count=0""",
            (draft_format.endswith("-v2"), draft_format, job_id))
        assert updated.rowcount == 1


def _assert_passage_prompt(runtime, job_id, attempt, draft_format):
    checkpoint = source_job(runtime, job_id)["checkpoint"]
    marker = checkpoint["source_bound_rewrite"]
    assert marker["draft_format"] == draft_format
    patch = marker["publication_patch"] if "publication_patch" in marker else marker["patch"]
    prompt = build_patch_prompt(
        checkpoint["normalized_document"], patch, published_labels=marker.get("link_labels"),
        publication_scope=True, profile_version=attempt["profile_version"], pooled=draft_format.endswith("-v3"),
    )
    assert attempt["prompt_hash"] == sha256(prompt.encode()).hexdigest()


@pytest.fixture
def patch_job(runtime, monkeypatch):
    arguments = _seed_publication(runtime, monkeypatch, extra={_INSPECTION: _ACCEPTED})
    old = _served(runtime)
    assert (old["quality"]["new_phrases"], old["quality"]["phrases"]) == (4, 7)
    job = _schedule(runtime, arguments).job_id
    marker = source_job(runtime, job)["checkpoint"]["source_bound_rewrite"]
    assert marker["draft_format"] == "published-passages-v3"
    patch = marker["publication_patch"]
    assert patch["targets"] == ["/blocks/0/text"]
    assert patch["draft"]["introduction"] == old["document"]["blocks"][0]["text"]
    assert [row["text"] for row in patch["draft"]["replacements"]] == [_PUBLISHED, _TORQUE, _ACCEPTED]
    return job, patch, old


@pytest.mark.parametrize("draft_format", ["published-passages-v2", "published-passages-v3"])
def test_published_patch_replays_only_the_overlapping_passage(runtime, patch_job, draft_format):
    job, patch, old = patch_job
    if draft_format == "published-passages-v2":
        _set_queued_format(runtime, job, draft_format)
    raw = {"rewrites": [{"slot": 1, "candidates": [
        "Install the cover on the pump.", _PUBLISHED, _REPLACEMENT,
    ]}]}

    def respond(prompt):
        assert prompt["draft_hash"] == digest_json(patch)
        assert prompt["response_shape"] == {"rewrites": [{"slot": 1, "candidates": ["string"] * 3}]}
        [passage] = prompt["passages"]
        assert (passage["slot"], passage["source"], passage["actions"]) == (1, _SOURCE, ["remove"])
        assert "cover from the" in passage["avoid"]
        encoded = json.dumps(prompt, ensure_ascii=False)
        for text in (_TORQUE, _INSPECTION, _ACCEPTED, patch["draft"]["introduction"]):
            assert text not in encoded
        return raw

    with pytest.raises(WorkerStopped):
        run_job(runtime, job, _terra(runtime, respond=respond), hooks=stop_after_candidate)
    [attempt] = attempt_rows(runtime, job)
    _assert_passage_prompt(runtime, job, attempt, draft_format)
    assert attempt["response"] == raw and attempt["response_hash"] == digest_json(raw)
    assert _served(runtime) == old

    runtime.expire_lease(job)
    assert run_job(runtime, job, None), runtime.diagnostics()
    current = _served(runtime)
    assert current["canonical_revision_id"] == attempt["canonical_article_revision_id"]
    assert current["source_revision_id"] == old["source_revision_id"]
    assert current["images"] == old["images"]
    assert current["quality"]["new_phrases"] == current["quality"]["phrases"] == 6
    expected = deepcopy(old["document"])
    # The generated introduction ID is specific to the new rewrite profile.
    expected["blocks"][0]["block_id"] = current["document"]["blocks"][0]["block_id"]
    expected["blocks"][1]["text"] = _REPLACEMENT
    assert current["document"] == expected

    revision, saved, reply = _saved_publication(runtime, old["source_revision_id"])
    assert revision["canonical_document"] == expected and saved == attempt
    resolved = deepcopy(patch["draft"])
    resolved["replacements"][0]["text"] = _REPLACEMENT
    assert reply == resolved
    assert source_job(runtime, job)["checkpoint"]["source_bound_rewrite"]["publication_patch"] == patch
    assert attempt_rows(runtime, job) == [attempt]
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 1, "schedule": 1}


@pytest.mark.parametrize("remove_patch", [False, True])
def test_published_patch_rejects_changed_or_missing_draft_before_dispatch(runtime, patch_job, remove_patch):
    job, _, old = patch_job
    with runtime.repo.connect() as conn:
        if remove_patch:
            conn.execute("""UPDATE source_fetch_jobs
                SET checkpoint=checkpoint #- '{source_bound_rewrite,publication_patch}'
                WHERE source_fetch_job_id=%s""", (job,))
        else:
            conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(checkpoint,
                '{source_bound_rewrite,publication_patch,draft,replacements,2,text}', '"Check for leaks in the seal."')
                WHERE source_fetch_job_id=%s""", (job,))
    assert run_job(runtime, job, _terra(runtime))
    assert source_job(runtime, job)["error_code"] == "PUBLISHED_REWRITE_STALE"
    assert not attempt_rows(runtime, job) and runtime.model.calls == 0
    assert _served(runtime) == old


def test_published_patch_rejects_future_formats_before_dispatch(runtime, patch_job):
    job, _, old = patch_job
    _set_queued_format(runtime, job, "published-passages-v4")
    assert run_job(runtime, job, _terra(runtime))
    assert source_job(runtime, job)["error_code"] == "PUBLISHED_REWRITE_STALE"
    assert not attempt_rows(runtime, job) and runtime.model.calls == 0
    assert _served(runtime) == old


def test_published_patch_rejects_an_unsolicited_introduction(runtime, patch_job):
    job, _, old = patch_job
    raw = {"introduction": "This article describes a pump.", "rewrites": [
        {"slot": 1, "candidates": [_REPLACEMENT] * 3},
    ]}
    assert run_job(runtime, job, _terra(runtime, respond=lambda prompt: raw))
    [attempt] = attempt_rows(runtime, job)
    assert attempt["status"] == "failed" and attempt["response"] == raw
    assert source_job(runtime, job)["error_code"] == "REWRITE_CORRECTION_RESPONSE_INVALID"
    with pytest.raises(ValueError, match="^PUBLISHED_CORRECTION_UNAVAILABLE$"):
        schedule_published_rewrite(
            runtime.repo, runtime.article_id, correct=True, expected_job_id=job,
            expected_source_revision_id=old["source_revision_id"],
            expected_published_revision_id=old["canonical_revision_id"],
            actor="fixture", reason="Check the rejected reply before proposing a correction.",
        )
    assert _served(runtime) == old
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 1, "schedule": 1}


def test_correction_localizes_a_verified_near_copy_and_rechecks_the_replacement(runtime, published):
    original = _served(runtime)
    prior = _schedule(runtime, published).job_id
    copied = "First, remove the cover from the pump."
    client = _terra(runtime, respond=lambda prompt: _reply(prompt, copied))
    assert run_job(runtime, prior, client)
    assert source_job(runtime, prior)["error_code"] == "REWRITE_PROSE_TOO_SIMILAR"
    assert _served(runtime) == original

    arguments = {**published, "expected_job_id": prior, "correct": True}
    before = all_rows(runtime.repo)
    assert schedule_published_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    assert all_rows(runtime.repo) == before
    correction = _schedule(runtime, arguments).job_id
    assert _schedule(runtime, arguments).job_id == correction

    def respond(prompt):
        [passage] = prompt["passages"]
        assert passage["source"] == _SOURCE
        assert _TORQUE not in json.dumps(prompt, ensure_ascii=False)
        return {"rewrites": [{"slot": 1, "candidates": [copied, _PUBLISHED, _REPLACEMENT]}]}

    client = _terra(runtime, profile=PUBLISHED_CORRECTION_PROFILE, respond=respond)
    assert run_job(runtime, correction, client)
    current = _served(runtime)
    assert current["document"]["blocks"][1]["text"] == _REPLACEMENT
    assert current["document"]["blocks"][2:] == original["document"]["blocks"][2:]
    assert not current["quality"]["below_minimum"]
    revision, _, _ = _saved_publication(runtime, original["source_revision_id"])
    assert revision["canonical_document"] == current["document"]
    assert not run_job(runtime, correction, client)
    assert runtime.model.calls == 2


@pytest.fixture
def correction_arguments(runtime, published):
    prior = _served(runtime)
    rejected = _schedule(runtime, published).job_id
    assert run_job(runtime, rejected, _terra(runtime, "overlap"))
    assert source_job(runtime, rejected)["error_code"] == workshop_quality.WORDING_LOW
    assert _served(runtime) == prior
    return {**published, "expected_job_id": rejected, "correct": True}


@pytest.mark.parametrize("draft_format", ["published-passages-v2", "published-passages-v3"])
def test_published_correction_replays_one_saved_delivery_and_replaces_only_after_validation(
    runtime, correction_arguments, draft_format,
):
    arguments = correction_arguments
    rejected = arguments["expected_job_id"]
    prior = _served(runtime)
    before = all_rows(runtime.repo)
    assert schedule_published_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    assert all_rows(runtime.repo) == before
    scheduled = _schedule(runtime, arguments)
    job_id = scheduled.job_id
    assert scheduled.created and _schedule(runtime, arguments).job_id == job_id
    job = source_job(runtime, job_id)
    assert job["rewrite_profile_version"] == PUBLISHED_CORRECTION_PROFILE and job["max_attempts"] == 1
    marker = job["checkpoint"]["source_bound_rewrite"]
    assert marker["correction_job_id"] == str(rejected)
    assert marker["prior_canonical_revision_id"] == str(prior["canonical_revision_id"])
    assert marker["draft_format"] == "published-passages-v3"
    if draft_format == "published-passages-v2":
        _set_queued_format(runtime, job_id, draft_format)
        assert _schedule(runtime, arguments).job_id == job_id
    patch = marker["publication_patch"]
    assert patch["targets"] == ["/blocks/0/text"]
    assert claim_source_job(runtime.repo, worker_id=uuid4()) is None
    raw = {"rewrites": [{"slot": 1, "candidates": [
        "Install the cover on the pump.", _PUBLISHED, _REPLACEMENT,
    ]}]}

    def respond(prompt):
        assert prompt["draft_hash"] == digest_json(patch)
        assert prompt["response_shape"] == {"rewrites": [{"slot": 1, "candidates": ["string"] * 3}]}
        [passage] = prompt["passages"]
        assert (passage["slot"], passage["source"]) == (1, _SOURCE)
        assert _TORQUE not in json.dumps(prompt, ensure_ascii=False)
        return raw

    client = _terra(runtime, profile=PUBLISHED_CORRECTION_PROFILE, respond=respond)
    with pytest.raises(WorkerStopped):
        run_job(runtime, job_id, client, hooks=stop_after_candidate)
    [attempt] = attempt_rows(runtime, job_id)
    _assert_passage_prompt(runtime, job_id, attempt, draft_format)
    assert attempt["response"] == raw and attempt["response_hash"] == digest_json(raw)
    assert _served(runtime) == prior
    runtime.expire_lease(job_id)
    assert run_job(runtime, job_id, None), runtime.diagnostics()
    current = _served(runtime)
    assert current["canonical_revision_id"] == attempt["canonical_article_revision_id"]
    assert current["source_revision_id"] == prior["source_revision_id"] and current["images"] == prior["images"]
    assert current["quality"]["new_phrases"] == current["quality"]["phrases"] == 3
    assert current["document"]["blocks"][0]["text"] == patch["draft"]["introduction"]
    assert current["document"]["blocks"][1]["text"] == _REPLACEMENT
    assert current["document"]["blocks"][2:] == prior["document"]["blocks"][2:]

    revision, saved, reply = _saved_publication(runtime, prior["source_revision_id"])
    assert revision["canonical_document"] == current["document"] and saved == attempt
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _TORQUE]
    attempts = all_rows(runtime.repo)["canonical_article_rewrite_attempts"]
    assert len(attempts) == len(before["canonical_article_rewrite_attempts"]) + 1
    assert all(row in attempts for row in before["canonical_article_rewrite_attempts"])
    joined = _schedule(runtime, arguments)
    assert not joined.created and joined.job_id == job_id
    assert not run_job(runtime, job_id, client)
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 2, "schedule": 2}


def test_published_correction_combines_valid_steps_after_a_rejected_procedure_referral(runtime, monkeypatch):
    referral = "Panel Clip » Install — Panel Clip Guide"
    retained = "Install the panel clip as described in Panel Clip Guide."
    arguments = _seed_publication(runtime, monkeypatch, extra={
        referral: retained, _INSPECTION: "Check the seal for cracks.",
    })
    old = _served(runtime)
    rejected = _schedule(runtime, arguments).job_id

    def omit_referral(prompt):
        return _reply(prompt, _PUBLISHED, extra={referral: "Fit the panel clip.", _INSPECTION: _ACCEPTED})

    assert run_job(runtime, rejected, _terra(runtime, respond=omit_referral))
    assert source_job(runtime, rejected)["error_code"] == "REWRITE_CLAUSE_MUTATION"
    assert _served(runtime) == old
    job = _schedule(runtime, {**arguments, "expected_job_id": rejected, "correct": True}).job_id
    patch = source_job(runtime, job)["checkpoint"]["source_bound_rewrite"]["publication_patch"]
    assert [row["text"] for row in patch["draft"]["replacements"]] == [_PUBLISHED, _TORQUE, retained, _ACCEPTED]

    def correct(prompt):
        assert [row["source"] for row in prompt["passages"]] == [_SOURCE, referral]
        return {"rewrites": [
            {"slot": 1, "candidates": [_REPLACEMENT] * 3},
            {"slot": 2, "candidates": ["Fit the panel clip."] * 3},
        ]}

    assert run_job(runtime, job, _terra(runtime, profile=PUBLISHED_CORRECTION_PROFILE, respond=correct))
    current = _served(runtime)
    assert current["canonical_revision_id"] != old["canonical_revision_id"]
    assert current["images"] == old["images"] and current["source_revision_id"] == old["source_revision_id"]
    assert (current["quality"]["new_phrases"], current["quality"]["phrases"]) == (9, 10)
    assert [block["text"] for block in current["document"]["blocks"][1:] if block["type"] == "paragraph"] == [
        _REPLACEMENT, _TORQUE, retained, _ACCEPTED,
    ]
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 2, "schedule": 2}


@pytest.mark.parametrize("restore_title", [False, True])
def test_published_correction_reopens_only_the_failed_scoped_passage(runtime, monkeypatch, restore_title):
    referral = "Panel Clip » Install — Panel Clip Guide"
    omitted = "Fit the panel clip."
    restored = "Install the panel clip as described in Panel Clip Guide."
    # Reproduce a publication from before procedure titles were checked.
    with monkeypatch.context() as legacy:
        legacy.setattr(authored_procedure_scope, "require_authored_procedure_scope", lambda *args, **kwargs: None)
        arguments = _seed_publication(runtime, legacy, extra={referral: omitted, _INSPECTION: _ACCEPTED})
    old = _served(runtime)
    rejected = _schedule(runtime, arguments).job_id
    raw = {"rewrites": [
        {"slot": 1, "candidates": [_REPLACEMENT] * 3},
        {"slot": 2, "candidates": [omitted] * 3},
    ]}

    def incomplete(prompt):
        assert [passage["source"] for passage in prompt["passages"]] == [_SOURCE, referral]
        return raw

    assert run_job(runtime, rejected, _terra(runtime, respond=incomplete))
    assert source_job(runtime, rejected)["error_code"] == "REWRITE_UNCHANGED"
    [attempt] = attempt_rows(runtime, rejected)
    assert attempt["status"] == "failed" and attempt["response"] == raw
    assert _served(runtime) == old
    arguments.update(expected_job_id=rejected, correct=True)
    before = all_rows(runtime.repo)
    assert schedule_published_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    assert all_rows(runtime.repo) == before
    job = _schedule(runtime, arguments).job_id
    patch = source_job(runtime, job)["checkpoint"]["source_bound_rewrite"]["publication_patch"]
    rows = patch["draft"]["replacements"]
    assert [row["text"] for row in rows] == [_REPLACEMENT, _TORQUE, referral, _ACCEPTED]
    assert patch["targets"] == [rows[2]["path"]]

    def correct(prompt):
        assert [passage["source"] for passage in prompt["passages"]] == [referral]
        assert prompt["draft_hash"] == digest_json(patch)
        return {"rewrites": [{"slot": 1, "candidates": [restored if restore_title else omitted] * 3}]}

    assert run_job(runtime, job, _terra(runtime, profile=PUBLISHED_CORRECTION_PROFILE, respond=correct))
    assert attempt_rows(runtime, rejected) == [attempt]
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 2, "schedule": 2}
    current = _served(runtime)
    if not restore_title:
        assert source_job(runtime, job)["error_code"] == "REWRITE_UNCHANGED"
        assert current == old
        return
    assert current["canonical_revision_id"] != old["canonical_revision_id"]
    assert current["images"] == old["images"] and current["source_revision_id"] == old["source_revision_id"]
    assert (current["quality"]["new_phrases"], current["quality"]["phrases"]) == (9, 10)
    _, _, reply = _saved_publication(runtime, old["source_revision_id"])
    assert reply["introduction"] == old["document"]["blocks"][0]["text"]
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _TORQUE, restored, _ACCEPTED]


@pytest.mark.parametrize("change", ["response_hash", "draft_format"])
def test_published_correction_rechecks_binding_before_dispatch(runtime, correction_arguments, change):
    arguments = correction_arguments
    prior = _served(runtime)
    job = _schedule(runtime, arguments).job_id
    if change == "draft_format":
        _set_queued_format(runtime, job, "published-passages-v4")
        with pytest.raises(ValueError, match="PUBLISHED_REWRITE_STALE"):
            _schedule(runtime, arguments)
    else:
        with runtime.repo.connect() as conn:
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET response_hash=repeat('0', 64)
                WHERE source_fetch_job_id=%s""", (arguments["expected_job_id"],))
    assert run_job(runtime, job, _terra(runtime, profile=PUBLISHED_CORRECTION_PROFILE))
    assert source_job(runtime, job)["error_code"] in ("PUBLISHED_CORRECTION_UNAVAILABLE", "PUBLISHED_REWRITE_STALE")
    assert not attempt_rows(runtime, job) and runtime.model.calls == 1
    assert _served(runtime) == prior


def test_failed_correction_of_a_targeted_replacement_keeps_publication_readable(runtime, patch_job):
    rejected, _, old = patch_job
    raw = {"rewrites": [{"slot": 1, "candidates": [_PUBLISHED] * 3}]}
    assert run_job(runtime, rejected, _terra(runtime, respond=lambda prompt: raw))
    assert source_job(runtime, rejected)["error_code"] == workshop_quality.WORDING_LOW
    arguments = {
        "correct": True, "expected_job_id": rejected, "expected_source_revision_id": old["source_revision_id"],
        "expected_published_revision_id": old["canonical_revision_id"],
        "actor": "fixture", "reason": "Correct only the held passage.",
    }
    job = _schedule(runtime, arguments).job_id
    client = _terra(runtime, profile=PUBLISHED_CORRECTION_PROFILE, respond=lambda prompt: raw)
    assert run_job(runtime, job, client)
    assert source_job(runtime, job)["error_code"] == workshop_quality.WORDING_LOW
    assert _served(runtime) == old
    joined = _schedule(runtime, arguments)
    assert not joined.created and joined.job_id == job
    assert not run_job(runtime, job, client)
    assert len(all_rows(runtime.repo)["publication_events"]) == 1
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 2, "schedule": 2}


@pytest.mark.parametrize(("outcome", "code"), [
    ("timeout", "PUBLISHED_CORRECTION_UNAVAILABLE"),
    ("success", "PUBLISHED_REWRITE_NOT_REQUIRED"),
])
def test_published_correction_rejects_ambiguous_and_published_attempts(runtime, published, outcome, code):
    replacement = _schedule(runtime, published).job_id
    assert run_job(runtime, replacement, _terra(runtime, outcome))
    [attempt] = attempt_rows(runtime, replacement)
    assert attempt["status"] == ("ambiguous" if outcome == "timeout" else "succeeded")
    current = _served(runtime)
    arguments = {
        **published, "expected_job_id": replacement, "correct": True,
        "expected_published_revision_id": current["canonical_revision_id"],
    }
    before = all_rows(runtime.repo)
    for apply in (False, True):
        with pytest.raises(ValueError, match=f"^{code}$"):
            schedule_published_rewrite(runtime.repo, runtime.article_id, **arguments, apply=apply)
    assert all_rows(runtime.repo) == before and _served(runtime) == current
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 1, "schedule": 1}


def test_published_rewrite_swaps_only_after_validation(runtime, published):
    old = _served(runtime)
    before = all_rows(runtime.repo)
    assert schedule_published_rewrite(runtime.repo, runtime.article_id, **published) is None
    assert all_rows(runtime.repo) == before
    with ThreadPoolExecutor(max_workers=2) as pool:
        scheduled = list(pool.map(lambda _: _schedule(runtime, published), range(2)))
    assert sum(result.created for result in scheduled) == 1
    job = scheduled[0].job_id
    assert scheduled[1].job_id == job
    assert claim_source_job(runtime.repo, worker_id=uuid4()) is None
    assert _served(runtime) == old
    observed = []

    def check_reader(point):
        if point in ("after_model_result_commit", "inside_publication"):
            observed.append(point)
            assert _served(runtime) == old

    assert run_job(runtime, job, _terra(runtime), hooks=check_reader)
    assert observed == ["after_model_result_commit", "inside_publication"], runtime.diagnostics()
    current = _served(runtime)
    assert current["canonical_revision_id"] != old["canonical_revision_id"]
    assert current["source_revision_id"] == old["source_revision_id"]
    assert current["images"] == old["images"] and current["quality"]["layout"] == old["quality"]["layout"]
    assert not current["quality"]["below_minimum"] and current["quality"]["new_phrases"] == 3
    assert _REPLACEMENT in current["body"] and _TORQUE in current["body"]
    after = all_rows(runtime.repo)
    for table in ("source_snapshots", "source_artifacts", "canonical_article_source_revisions",
                  "canonical_article_source_observations"):
        assert after[table] == before[table]
    for table in ("canonical_article_revisions", "publication_events", "canonical_article_rewrite_attempts"):
        assert len(after[table]) == len(before[table]) + 1
        assert all(row in after[table] for row in before[table])
    [attempt] = [row for row in after["canonical_article_rewrite_attempts"] if row["source_fetch_job_id"] == job]
    assert (attempt["provider"], attempt["model"], attempt["status"]) == ("openai", "gpt-6.1-terra", "succeeded")
    assert attempt["canonical_article_revision_id"] == current["canonical_revision_id"]
    joined = _schedule(runtime, published)
    assert not joined.created and joined.job_id == job
    assert not run_job(runtime, job, _terra(runtime))
    assert all_rows(runtime.repo) == after
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 1, "schedule": 1}


@pytest.mark.parametrize("outcome", ["timeout", "overlap", "mutation"])
def test_rejected_replacement_preserves_publication(runtime, published, outcome):
    old = _served(runtime)
    job = _schedule(runtime, published).job_id
    assert run_job(runtime, job, _terra(runtime, outcome))
    assert _served(runtime) == old
    with runtime.repo.connect() as conn:
        failed = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job,)).fetchone()
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 1
    assert failed["status"] in ("dead_letter", "needs_review") and not failed["retryable"]
    if outcome == "overlap":
        assert failed["error_code"] == workshop_quality.WORDING_LOW
        assert failed["checkpoint"]["workshop_quality"]["below_minimum"]
    elif outcome == "timeout":
        assert failed["error_code"] == "MODEL_TRANSPORT_FAILED"
    else:
        assert failed["error_code"] == "REWRITE_RETENTION_INVALID"
    joined = _schedule(runtime, published)
    assert not joined.created and joined.job_id == job
    assert not run_job(runtime, job, _terra(runtime))
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 1, "schedule": 1}


def test_published_rewrite_rejects_stale_selection(runtime, published):
    before = all_rows(runtime.repo)
    for field in ("expected_source_revision_id", "expected_published_revision_id", "expected_job_id"):
        with pytest.raises(ValueError, match="^PUBLISHED_REWRITE_"):
            _schedule(runtime, {**published, field: uuid4()})
    assert all_rows(runtime.repo) == before


@pytest.mark.parametrize("point", ["before_dispatch", "before_publication"])
def test_published_rewrite_rechecks_descriptor_scope(runtime, published, point):
    old = _served(runtime)
    job = _schedule(runtime, published).job_id
    changed = seed_snapshot(runtime.repo, b"replacement catalog descriptor")

    def refresh_descriptor(stage):
        if stage == point:
            with runtime.repo.connect() as conn:
                conn.execute("UPDATE canonical_articles SET descriptor_source_snapshot_id=%s "
                             "WHERE canonical_article_id=%s", (changed, runtime.article_id))

    refresh_descriptor("before_dispatch")
    assert run_job(runtime, job, _terra(runtime), hooks=refresh_descriptor)
    assert _served(runtime) == old
    with runtime.repo.connect() as conn:
        row = conn.execute("SELECT status, error_code FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                           (job,)).fetchone()
    assert row == {"status": "dead_letter", "error_code": "PUBLISHED_REWRITE_SOURCE_UNAVAILABLE"}
    assert runtime.model.calls == int(point == "before_publication")


@pytest.mark.parametrize("interruption", ["before_dispatch", "after_model_result_commit"])
def test_published_rewrite_resumes_exact_job_once(runtime, published, interruption):
    old = _served(runtime)
    job = _schedule(runtime, published).job_id
    model = _terra(runtime)
    if interruption == "before_dispatch":
        lease = claim_source_job(runtime.repo, worker_id=uuid4(), job_id=job)
        assert lease.job_id == job
    else:
        def interrupt(point):
            if point == interruption:
                raise RuntimeError("fixture stopped after saving the draft")

        with pytest.raises(RuntimeError, match="fixture stopped"):
            run_job(runtime, job, model, hooks=interrupt)
    assert _served(runtime) == old
    runtime.expire_lease(job)
    assert claim_source_job(runtime.repo, worker_id=uuid4()) is None
    assert run_job(runtime, job, model), runtime.diagnostics()
    assert _REPLACEMENT in _served(runtime)["body"]
    assert not run_job(runtime, job, model)
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 1, "schedule": 1}


def test_published_rewrite_cli_preview_and_apply(runtime, published, tmp_path, capsys):
    from automatic_article_refresh import main

    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps([{
        "canonical_article_id": str(runtime.article_id),
        "expected_source_revision_id": str(published["expected_source_revision_id"]),
    }]))
    args = [
        "--selection", str(selection), "--actor", published["actor"], "--reason", published["reason"],
        "--replace-published-from", str(published["expected_job_id"]),
        "--expected-published-revision-id", str(published["expected_published_revision_id"]),
    ]
    before = all_rows(runtime.repo)
    assert main(args, repo=runtime.repo) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["action"] == "would_replace"
    assert all_rows(runtime.repo) == before
    assert main([*args, "--apply"], repo=runtime.repo) == 0
    [result] = json.loads(capsys.readouterr().out)["items"]
    assert result["action"] == "scheduled"
    assert main([*args, "--apply"], repo=runtime.repo) == 0
    [joined] = json.loads(capsys.readouterr().out)["items"]
    assert joined["action"] == "joined_existing" and joined["job_id"] == result["job_id"]
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 1}


def test_published_rewrite_waits_for_credentials_without_delivery(runtime, published):
    old = _served(runtime)
    job = _schedule(runtime, published).job_id
    assert run_job(runtime, job, None)
    with pytest.raises(ValueError, match="PUBLISHED_REWRITE_BUSY"):
        refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="Overlapping refresh")
    assert _served(runtime) == old
    assert not run_job(runtime, job, None)
    assert claim_source_job(runtime.repo, worker_id=uuid4()) is None
    assert runtime.model.calls == 0
    assert run_job(runtime, job, _terra(runtime))
    assert _REPLACEMENT in _served(runtime)["body"]
    assert runtime.model.calls == 1


def test_published_rewrite_rejects_legacy_model_before_dispatch(runtime, published):
    old = _served(runtime)
    job = _schedule(runtime, published).job_id
    assert run_job(runtime, job, HistoricalDraft())
    with runtime.repo.connect() as conn:
        row = conn.execute("SELECT status, error_code FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                           (job,)).fetchone()
        assert row == {"status": "dead_letter", "error_code": "PUBLISHED_REWRITE_MODEL_INVALID"}
        assert not conn.execute("SELECT 1 FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s",
                                (job,)).fetchone()
    assert _served(runtime) == old


@pytest.mark.parametrize("change_label", [False, True])
def test_published_rewrite_preserves_retained_inline_links(runtime, published, change_label):
    from hashlib import sha256

    prior = _served(runtime)
    [instruction] = [block for block in prior["document"]["blocks"] if block.get("text") == _PUBLISHED]
    with runtime.repo.connect() as conn:
        original = conn.execute("""
            INSERT INTO canonical_article_inline_link_bindings (
                canonical_article_id, source_revision_id, canonical_article_revision_id, body_sha256,
                block_id, item_index, label, label_sha256, authored_id_sha256, target_ref_sha256
            )
            SELECT s.canonical_article_id, s.source_revision_id, %s, snap.content_sha256,
                   %s, -1, 'cover', %s, %s, %s
            FROM canonical_article_source_revisions s
            JOIN source_snapshots snap ON snap.source_snapshot_id=s.body_source_snapshot_id
            WHERE s.canonical_article_id=%s AND s.source_revision_id=%s
            RETURNING *
        """, (prior["canonical_revision_id"], instruction["block_id"], sha256(b"cover").hexdigest(),
              sha256(b"fixture-cover").hexdigest(), sha256(b"fixture-target").hexdigest(),
              runtime.article_id, prior["source_revision_id"])).fetchone()

    prompts = []

    def transport(request, timeout):
        payload = json.loads(request.data)
        assert payload["model"] == "gpt-6.1-terra"
        prompt = json.loads(payload["messages"][-1]["content"])
        prompts.append(prompt)
        text = _REPLACEMENT.replace("cover", "Cover") if change_label else _REPLACEMENT
        reply = _reply(prompt, text)
        choice = {"finish_reason": "stop", "message": {"content": json.dumps(reply)}}
        return BytesIO(json.dumps({"choices": [choice]}).encode())

    job = _schedule(runtime, published).job_id
    assert run_job(runtime, job, runtime.terra_client(transport=transport))
    [prompt] = prompts
    slot = prompt["slots"][0]
    assert slot["block_id"] == original["block_id"]
    assert prompt["authored_link_labels_by_path"] == {slot["path"]: ["cover"]}
    assert original["target_ref_sha256"] not in json.dumps(prompt)
    assert original["authored_id_sha256"] not in json.dumps(prompt)
    current = _served(runtime)
    with runtime.repo.connect() as conn:
        rows = conn.execute("SELECT * FROM canonical_article_inline_link_bindings WHERE canonical_article_id=%s",
                            (runtime.article_id,)).fetchall()
        if change_label:
            assert conn.execute("SELECT error_code FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                                (job,)).fetchone()["error_code"] == "REWRITE_INLINE_ARTICLE_LINK_MUTATION"
            assert current == prior and rows == [original]
            assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 1
            return
    assert current["canonical_revision_id"] != prior["canonical_revision_id"]
    assert _REPLACEMENT in current["body"]
    # The title is bound in a separate historical row. Only the four
    # editable words in “Take the pump off” form scorable phrases.
    assert current["quality"]["new_phrases"] == current["quality"]["phrases"] == 2
    [updated] = [b for b in current["document"]["blocks"] if b.get("block_id") == original["block_id"]]
    assert updated["text"] == _REPLACEMENT
    assert len(rows) == 2 and original in rows
    assert {**original, "canonical_article_revision_id": current["canonical_revision_id"]} in rows


def test_published_rewrite_copies_standalone_document_link(runtime, monkeypatch):
    from hashlib import sha256
    from autodata_ingestion.source_article_capture import _walk

    scope_fixture_article(runtime)
    html = (f"<p>{_SOURCE}</p><ul><li><mtr-doc-link document-id='fixture-details'>Pump Service</mtr-doc-link>"
            f"</li></ul><p>{_TORQUE}</p>").encode()
    runtime.servers["bankone"].body(html, "text/html")
    first = ensure_article_job(
        runtime.repo, runtime.article_id, normalization_version=NORMALIZATION_VERSION,
        rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    )
    with monkeypatch.context() as legacy:
        legacy.setattr("autodata_ingestion.universal_validation.prepare_extraction", lambda *_: None)
        legacy.setattr(workshop_quality, "require_workshop_revision", _historical_quality)
        assert run_job(runtime, first.job_id, HistoricalDraft(), registry=runtime.registry)
    prior = _served(runtime)
    assert prior and prior["quality"]["below_minimum"], runtime.diagnostics()
    [link] = [node for node in _walk(prior["document"]) if node.get("type") == "link"]
    assert link["text"] == "Pump Service"
    with runtime.repo.connect() as conn:
        original = conn.execute("""
            INSERT INTO canonical_article_link_bindings (
                canonical_article_id, source_revision_id, canonical_article_revision_id, block_id,
                label_sha256, authored_id_sha256, target_ref_sha256, body_sha256
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """, (runtime.article_id, prior["source_revision_id"], prior["canonical_revision_id"], link["block_id"],
              sha256(b"Pump Service").hexdigest(), sha256(b"fixture-details").hexdigest(),
              sha256(b"fixture-target").hexdigest(), sha256(html).hexdigest())).fetchone()
    job = _schedule(runtime, {
        "expected_job_id": first.job_id, "expected_source_revision_id": prior["source_revision_id"],
        "expected_published_revision_id": prior["canonical_revision_id"],
        "actor": "fixture", "reason": "Improve the text around a retained document link.",
    }).job_id
    assert run_job(runtime, job, _terra(runtime))
    current = _served(runtime)
    assert current["canonical_revision_id"] != prior["canonical_revision_id"], runtime.diagnostics()
    [successor] = [node for node in _walk(current["document"]) if node.get("type") == "link"]
    assert successor == link and _REPLACEMENT in current["body"]
    with runtime.repo.connect() as conn:
        rows = conn.execute("SELECT * FROM canonical_article_link_bindings WHERE canonical_article_id=%s",
                            (runtime.article_id,)).fetchall()
    assert len(rows) == 2 and original in rows
    [copied] = [row for row in rows if row["canonical_article_revision_id"] == current["canonical_revision_id"]]
    assert copied == {**original, "canonical_article_revision_id": current["canonical_revision_id"],
                      "created_at": copied["created_at"]}


@pytest.mark.parametrize("code", [
    "PUBLISHED_REWRITE_SOURCE_CHANGED", "PUBLISHED_REWRITE_FIXED_WORDING", "REWRITE_INPUT_LIMIT",
])
def test_replacement_preflight_preserves_the_only_job(runtime, published, monkeypatch, tmp_path, capsys, code):
    from automatic_article_refresh import main
    from autodata_ingestion import procedure_normalize, procedure_rewrite, published_rewrite

    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps([{
        "canonical_article_id": str(runtime.article_id),
        "expected_source_revision_id": str(published["expected_source_revision_id"]),
    }]))
    args = [
        "--selection", str(selection), "--actor", published["actor"], "--reason", published["reason"],
        "--replace-published-from", str(published["expected_job_id"]),
        "--expected-published-revision-id", str(published["expected_published_revision_id"]),
    ]
    before = all_rows(runtime.repo)
    with monkeypatch.context() as patch:
        if code == "PUBLISHED_REWRITE_SOURCE_CHANGED":
            patch.setattr(procedure_normalize, "normalize_captured_document", lambda captured: {})
        elif code == "REWRITE_INPUT_LIMIT":
            patch.setattr(procedure_rewrite, "build_rewrite_prompt", lambda *args, **kwargs: "é" * 102401)
        else:
            patch.setattr(published_rewrite, "fixed_wording_below_minimum", lambda *args: True)
        for flags in ([], ["--apply"]):
            assert main([*args, *flags], repo=runtime.repo) == 1
            result = capsys.readouterr()
            assert not result.out
            assert json.loads(result.err) == {"status": "blocked", "code": code}
            assert all_rows(runtime.repo) == before
    assert _schedule(runtime, published).created
