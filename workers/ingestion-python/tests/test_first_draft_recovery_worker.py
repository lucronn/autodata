"""Recover one verbatim automatic draft through the ordinary article worker."""

from copy import deepcopy
from io import BytesIO
import json

from PIL import Image
import pytest

from autodata_ingestion import article_lifecycle_store as store
from autodata_ingestion import procedure_rewrite_auto as auto
from autodata_ingestion import procedure_rewrite_recovery as recovery
from autodata_ingestion.article_document import project_ordered_document
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, NORMALIZATION_VERSION, SOURCE_BOUND_CORRECTION_PROFILE, digest_json,
)
from autodata_ingestion.catalog_coverage import ensure_article_catalog_jobs
from autodata_ingestion.procedure_rewrite_correction import ARCHIVED_FIRST_DRAFT_METHOD
from autodata_ingestion.procedure_rewrite_recovery import (
    BANKONE_LINKED_RECOVERY_METHOD,
    BANKONE_REFERENCED_RECOVERY_METHOD,
    BANKONE_STRUCTURAL_RECOVERY_METHOD,
    FIRST_DRAFT_COOLING_RECOVERY_METHOD,
    FIRST_DRAFT_COOLING_SEQUENCE_RECOVERY_METHOD,
    FIRST_DRAFT_COMPOUND_REMOVAL_RECOVERY_METHOD,
    FIRST_DRAFT_DIRECTIVE_RECOVERY_METHOD,
    FIRST_DRAFT_MAINTENANCE_RECOVERY_METHOD,
    FIRST_DRAFT_PLACEMENT_RECOVERY_METHOD,
    FIRST_DRAFT_RECOVERY_METHOD,
    FIRST_DRAFT_REQUIRED_ACTION_RECOVERY_METHOD,
    FIRST_DRAFT_SINGLE_USE_PARTS_RECOVERY_METHOD,
)
from autodata_ingestion.published_media_publication import _publication_evidence
from autodata_ingestion.source_job_persistence import (
    ensure_article_job, publish_source_bound_first_draft, read_bankone_archive_structure,
    source_bound_correction_prior_attempt,
)
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from lifecycle_support import fresh_database, runtime, seed_configuration
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_revision_reprojection import all_rows


COVER = "Remove the upper cover."
TORQUE = "Bolt torque: 18 N·m."


class EchoedDraft:
    _model = "fixture-auto"

    def __init__(self, variant="exact", *, instruction=COVER):
        self.instruction = instruction
        self.variant = variant
        self.responses = []

    def complete_json(self, prompt):
        request = json.loads(prompt)
        assert request["profile_version"] == AUTOMATIC_REWRITE_PROFILE
        slots = request["slots"]
        assert [(slot["text"], slot["required_action"]) for slot in slots] == [
            (self.instruction, "rewrite"), (TORQUE, "retain"),
        ]
        rows = [{
            "block_id": slot["block_id"], "path": slot["path"], "text": slot["text"],
            "action": slot["required_action"], "reason": "Preserve the exact specification." if slot["text"] == TORQUE else "",
        } for slot in slots]
        if self.variant == "retain":
            rows[0].update(action="retain", reason="Keep the source wording.")
        if self.variant == "near-copy":
            rows[0]["text"] = "First, remove the upper cover."
        if self.variant == "changed-torque":
            rows[1]["text"] = "Bolt torque: 8 N·m."
        result = {"introduction": "This article describes service information.", "replacements": rows}
        self.responses.append(result)
        return result


def queue_article(runtime, *, figure=False, instruction=COVER, procedure_html=None):
    connector = runtime.servers["bankone"]
    illustration = ""
    resource = {}
    if figure:
        illustration = "<img src='/fixture/diagram' alt='Cover locations'>"
        resource = {"assets": ["figure"], "asset_bindings": [{
            "source_url": "/fixture/diagram", "resource_ref": "figure",
        }]}
        image = BytesIO()
        Image.new("RGB", (10, 8), (23, 89, 132)).save(image, format="PNG")
        connector.body(image.getvalue(), media_type="image/png", ref="figure", kind="asset")
    procedure = procedure_html or f"<ol start='3'><li>{instruction}</li></ol>"
    connector.body((f"<h2>Upper Cover Service</h2>{procedure}"
                    f"{illustration}<p>{TORQUE}</p>").encode(), **resource)
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE canonical_articles SET target_rewrite_profile_version=%s WHERE canonical_article_id=%s",
                     (AUTOMATIC_REWRITE_PROFILE, runtime.article_id))
    return ensure_article_job(
        runtime.repo, runtime.article_id, normalization_version=NORMALIZATION_VERSION,
        rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    ).job_id


def test_echoed_draft_reuses_one_delivery_and_preserves_retained_media(runtime):
    # This short command can be faithfully recast without repeating any trigram.
    instruction = "Remove the cover."
    job_id = queue_article(runtime, figure=True, instruction=instruction)
    model = EchoedDraft(instruction=instruction)
    source_at_dispatch = []

    class WorkerStopped(Exception):
        pass

    def observe_then_interrupt(phase):
        if phase == "after_model_dispatch":
            source = runtime.read_current()
            assert source["content_origin"] == "source" and source["availability"] == "available"
            assert instruction in source["body"] and TORQUE in source["body"]
            assert source["images"][0]["status"] == "available"
            [sent] = attempt_rows(runtime, job_id)
            assert sent["status"] == "dispatched" and sent["response"] is None
            assert model.responses == []
            source_at_dispatch.append(source)
        if phase == "after_model_result_commit":
            raise WorkerStopped

    with pytest.raises(WorkerStopped):
        run_job(runtime, job_id, model, registry=runtime.registry, hooks=observe_then_interrupt)
    [source] = source_at_dispatch
    [archived] = attempt_rows(runtime, job_id)
    [raw] = model.responses
    assert raw["replacements"][0]["text"] == instruction
    assert archived["status"] == "succeeded" and archived["response"] == raw
    assert archived["response_hash"] == digest_json(raw)
    assert runtime.read_current()["content_origin"] == "source"
    assert runtime.counters() == {"source": 1, "asset": 1, "model": 0, "schedule": 1}
    runtime.reset_counters()
    runtime.expire_lease(job_id)
    assert run_job(runtime, None, None)
    assert not run_job(runtime, None, model)

    current = runtime.read_current()
    assert current["content_origin"] == "canonical"
    assert current["canonical_revision_id"] == archived["canonical_article_revision_id"]
    assert current["source_revision_id"] == source["source_revision_id"]
    assert "The cover must be removed." in current["body"] and TORQUE in current["body"]
    assert [block["start"] for block in current["document"]["blocks"] if block["type"] == "ordered_list"] == [3]
    assert current["images"] == [{**image, "source_order": image["source_order"] + 1} for image in source["images"]]
    assert attempt_rows(runtime, job_id) == [archived]
    assert model.responses == [raw]
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 0}

    binding = store.load_source_revision(runtime.repo, source["source_revision_id"])
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s",
                              (runtime.article_id,)).fetchone()
        revision, _, decision, attempt, effective, version, _ = _publication_evidence(
            cur, article, binding, fixture_mode=True, lock=False,
        )
        events = cur.execute("SELECT canonical_article_revision_id FROM publication_events").fetchall()
    assert events == [{"canonical_article_revision_id": current["canonical_revision_id"]}]
    assert decision == "UNREVIEWED" and attempt == archived
    assert revision["model_metadata"]["transformation_method"] == FIRST_DRAFT_RECOVERY_METHOD
    evidence = revision["model_metadata"]["first_draft_recovery"]
    assert evidence["raw_response_hash"] == archived["response_hash"]
    assert evidence["guard_version"] == version
    assert effective["replacements"][0]["text"] == "The cover must be removed."
    assert effective["replacements"][1] == raw["replacements"][1]


def scope_fixture_article(runtime):
    configuration = seed_configuration(runtime.repo, runtime.vehicle)
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE vehicle_configurations SET trim='Touring' WHERE vehicle_configuration_id=%s",
                     (configuration,))
    for job in ensure_article_catalog_jobs(
        runtime.repo, vehicle_id=runtime.vehicle, vehicle_configuration_id=configuration,
    ):
        assert run_job(runtime, job.job_id, None, registry=runtime.registry)
    with runtime.repo.connect() as conn:
        runtime.article_id = conn.execute("""
            SELECT canonical_article_id FROM canonical_articles
            WHERE vehicle_configuration_id=%s AND provider_slug='bankone'
            """, (configuration,)).fetchone()["canonical_article_id"]


def test_publish_archived_first_draft_is_atomic_and_reuses_the_figure(runtime, monkeypatch):
    scope_fixture_article(runtime)
    instruction = "Remove the cover."
    prior_id = queue_article(runtime, figure=True, instruction=instruction)
    model = EchoedDraft(instruction=instruction)
    # Reproduce an older worker that stored the error and the model reply.
    with monkeypatch.context() as old_worker:
        old_worker.setattr(recovery, "recover_first_draft", lambda *_args, **_kwargs: None)
        assert run_job(runtime, prior_id, model, registry=runtime.registry)
    source = runtime.read_current()
    assert source["content_origin"] == "source" and source["availability"] == "available"
    assert source["processing_error_code"] == "REWRITE_UNCHANGED"
    assert source["job_id"] == prior_id and source["canonical_revision_id"] is None
    [archived] = attempt_rows(runtime, prior_id)
    assert archived["status"] == "failed" and archived["response"] == model.responses[0]
    assert len(source["images"]) == 1 and source["images"][0]["status"] == "available"
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (prior_id,)).fetchone()
        [old_revision] = cur.execute("SELECT * FROM canonical_article_revisions").fetchall()
        attempt = source_bound_correction_prior_attempt(cur, prior, first_draft=True)
    assert prior["status"] == "dead_letter" and old_revision["status"] == "building"
    reviewed = recovery.recover_first_draft(
        prior["checkpoint"]["normalized_document"], archived["response"],
        prompt_version=attempt["guard_version"], method=FIRST_DRAFT_RECOVERY_METHOD,
    )
    assert reviewed.document is not None and reviewed.error_code is None
    output_hash = reviewed.evidence["output_hash"]
    assert output_hash == digest_json(reviewed.document)
    arguments = {
        "expected_job_id": prior_id, "expected_source_revision_id": source["source_revision_id"],
        "recovery_method": FIRST_DRAFT_RECOVERY_METHOD, "expected_recovery_hash": output_hash,
        "actor": "fixture-editor", "reason": "Publish a checked recovery of the archived draft.",
    }

    class PublicationInterrupted(Exception):
        pass

    def interrupt(phase):
        assert phase == "inside_publication"
        raise PublicationInterrupted

    runtime.reset_counters()
    with pytest.raises(ValueError, match="FIRST_DRAFT_ARCHIVE_RECOVERY_MISMATCH"):
        publish_source_bound_first_draft(runtime.repo, runtime.article_id, **{**arguments, "expected_recovery_hash": "0" * 64})
    with pytest.raises(PublicationInterrupted):
        publish_source_bound_first_draft(runtime.repo, runtime.article_id, **arguments, hooks=interrupt)

    assert runtime.read_current() == source
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 0}
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT * FROM canonical_article_revisions").fetchall() == [old_revision]
        assert conn.execute("SELECT 1 FROM publication_events").fetchone() is None

    published = publish_source_bound_first_draft(runtime.repo, runtime.article_id, **arguments)
    joined = publish_source_bound_first_draft(runtime.repo, runtime.article_id, **arguments)
    assert published.created and not joined.created
    assert published.job_id != prior_id and published.job_id == joined.job_id
    assert published.state == joined.state == "completed"
    current = runtime.read_current()
    assert current["canonical_revision_id"] == published.published_revision_id == joined.published_revision_id
    assert current["source_revision_id"] == source["source_revision_id"]
    assert current["content_origin"] == "canonical"
    assert "The cover must be removed." in current["body"] and TORQUE in current["body"]
    assert [block["start"] for block in current["document"]["blocks"] if block["type"] == "ordered_list"] == [3]
    assert current["images"] == [{**image, "source_order": image["source_order"] + 1} for image in source["images"]]
    assert attempt_rows(runtime, published.job_id) == [] and attempt_rows(runtime, prior_id) == [archived]
    assert len(model.responses) == 1
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 1}

    binding = store.load_source_revision(runtime.repo, source["source_revision_id"])
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s",
                              (runtime.article_id,)).fetchone()
        revision, _, _, provenance, effective, guard, _ = _publication_evidence(
            cur, article, binding, fixture_mode=True, lock=False,
        )
        assert cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (prior_id,)).fetchone() == prior
        assert cur.execute("SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s",
                           (old_revision["canonical_article_revision_id"],)).fetchone() == old_revision
        assert cur.execute("SELECT canonical_article_revision_id FROM publication_events").fetchall() == [
            {"canonical_article_revision_id": published.published_revision_id},
        ]
        assert cur.execute("SELECT count(*) AS n FROM canonical_article_source_observations").fetchone()["n"] == 1
    assert revision["rewrite_profile_version"] == SOURCE_BOUND_CORRECTION_PROFILE
    assert revision["model_metadata"]["transformation_method"] == ARCHIVED_FIRST_DRAFT_METHOD
    assert revision["rewrite_result_hash"] != output_hash
    assert provenance["rewrite_attempt_id"] == archived["rewrite_attempt_id"]
    assert provenance["response_hash"] == archived["response_hash"]
    assert effective == reviewed.response and guard == attempt["guard_version"]


def test_archive_recovers_single_use_labels_without_another_model_dispatch(runtime, monkeypatch):
    scope_fixture_article(runtime)
    labels = ["Fixture Mount Bolt[3x]", "Return Line Filter"]
    procedure = "<p>Single Use Fasteners and Components</p><ul>" + "".join(
        f"<li>{label}</li>" for label in labels
    ) + "</ul>"
    prior_id = queue_article(runtime, figure=True, procedure_html=procedure)

    class OldDraft:
        _model = "fixture-auto"

        def complete_json(self, prompt):
            request = json.loads(prompt)
            assert request["prompt_version"] != auto.SINGLE_USE_PARTS_PROMPT_VERSION
            replacements = []
            for slot in request["slots"]:
                text = slot["text"]
                action = "retain" if text == TORQUE else "rewrite"
                replacements.append({"block_id": slot["block_id"], "path": slot["path"], "action": action,
                                     "text": "Use new parts for the listed items." if text.startswith("Single Use") else text,
                                     "reason": "Exact specification." if action == "retain" else ""})
            return {"introduction": "This article covers the 18 N·m specification.", "replacements": replacements}

    with monkeypatch.context() as old_worker:
        old_worker.setattr(auto, "build_auto_prompt", lambda document, *, context, profile_version, include_unique_tokens:
            auto._encode_prompt_with_technical_tokens(auto._auto_prompt_payload_v67(document, context=context),
                                                       retain_standalone_notes=True))
        assert run_job(runtime, prior_id, OldDraft(), registry=runtime.registry)

    source = runtime.read_current()
    assert source["processing_error_code"] == "REWRITE_UNCHANGED"
    assert source["canonical_revision_id"] is None and len(source["images"]) == 1
    [archived] = attempt_rows(runtime, prior_id)
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (prior_id,)).fetchone()
        attempt = source_bound_correction_prior_attempt(cur, prior, first_draft=True)

    candidate = recovery.recover_single_use_parts_first_draft(prior["checkpoint"]["normalized_document"], attempt)
    assert candidate is not None and candidate.evidence["introduction_replaced"]
    args = {
        "expected_job_id": prior_id, "expected_source_revision_id": source["source_revision_id"],
        "recovery_method": FIRST_DRAFT_SINGLE_USE_PARTS_RECOVERY_METHOD,
        "expected_recovery_hash": candidate.evidence["output_hash"],
        "actor": "fixture-editor", "reason": "Preserve the component list and its single-use instruction.",
    }
    published = publish_source_bound_first_draft(runtime.repo, runtime.article_id, **args)
    joined = publish_source_bound_first_draft(runtime.repo, runtime.article_id, **args)
    assert published.created and not joined.created
    current = runtime.read_current()
    assert current["content_origin"] == "canonical"
    assert current["canonical_revision_id"] == published.published_revision_id == joined.published_revision_id
    assert current["source_revision_id"] == source["source_revision_id"]
    assert next(block["items"] for block in current["document"]["blocks"] if block["type"] == "unordered_list") == labels
    assert current["images"] == [{**image, "source_order": image["source_order"] + 1} for image in source["images"]]
    assert attempt_rows(runtime, published.job_id) == [] and attempt_rows(runtime, prior_id) == [archived]
    binding = store.load_source_revision(runtime.repo, source["source_revision_id"])
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s",
                              (runtime.article_id,)).fetchone()
        _, _, _, provenance, effective, guard, _ = _publication_evidence(cur, article, binding, fixture_mode=True, lock=False)
        assert cur.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 1
    assert provenance["response_hash"] == archived["response_hash"]
    assert effective == candidate.response and guard == auto.SINGLE_USE_PARTS_PROMPT_VERSION


def held_first_draft(cur, job_id, current, attempt):
    """Replay the validated repair while the below-threshold article stays on its source."""
    assert current["content_origin"] == "source" and current["canonical_revision_id"] is None
    assert current["processing_state"] == "needs_review" and current["processing_error_code"] == WORDING_LOW
    job = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job_id,)).fetchone()
    revision = cur.execute("SELECT * FROM canonical_article_revisions WHERE transformation_key=%s",
                           (job["transformation_key"],)).fetchone()
    assert job["status"] == "needs_review" and not job["retryable"]
    assert revision["status"] == "validated" and revision["published_at"] is None
    assert revision["source_revision_id"] == current["source_revision_id"]
    assert revision["canonical_article_revision_id"] == attempt["canonical_article_revision_id"]
    quality = job["checkpoint"]["workshop_quality"]
    assert quality["revision_id"] == str(revision["canonical_article_revision_id"])
    assert quality["below_minimum"]
    if revision["model_metadata"]["transformation_method"] == FIRST_DRAFT_DIRECTIVE_RECOVERY_METHOD:
        # A novel summary cannot make up for overlap in the guide plate instruction.
        assert (quality["new_phrases"], quality["phrases"]) == (12, 13)
        assert quality["fields_below_minimum"] == ["service_procedures/0/steps/0/action"]
    else:
        assert 0 <= 10 * quality["new_phrases"] < 9 * quality["phrases"]
    assert cur.execute("SELECT 1 FROM publication_events").fetchone() is None
    assert store.automatic_candidate_validation(cur, job, revision, require_current=True).passed
    evidence = revision["model_metadata"]["first_draft_recovery"]
    recovered = store.resolve_first_draft_recovery(
        cur, job, revision, attempt, prompt_version=evidence["guard_version"],
    )
    return job, revision, recovered.response


def assert_archived_wording_hold(runtime, source, checked, arguments):
    """The archive-only publication transaction must roll back on each quality hold."""
    before = all_rows(runtime.repo)
    for _ in range(2):
        with pytest.raises(QualityHold, match=WORDING_LOW) as caught:
            publish_source_bound_first_draft(runtime.repo, runtime.article_id, object_store=runtime.objects, **arguments)
        quality = caught.value.report
        assert 0 <= 10 * quality["new_phrases"] < 9 * quality["phrases"]
        assert runtime.read_current() == source
        assert all_rows(runtime.repo) == before
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 0}
    candidate = project_ordered_document(checked.document)
    assert [image["content_sha256"] for image in candidate["images"]] == [
        image["content_sha256"] for image in source["images"]
    ]
    return candidate["body"]


def assert_automatic_bankone_recovery(runtime, job_id, model, *, method, proof_kinds):
    current = runtime.read_current()
    assert current["source_revision_id"] == model.original["source_revision_id"]
    assert current["images"] == model.original["images"]
    [attempt] = attempt_rows(runtime, job_id)
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        job, revision, effective = held_first_draft(cur, job_id, current, attempt)
        metadata = revision["model_metadata"]
        assert metadata["transformation_method"] == method
        assert metadata["first_draft_recovery"]["raw_response_hash"] == digest_json(model.raw)
        saved = metadata["bankone_first_draft_structure"]
        assert {slot["kind"] for slot in saved["proof"]["slots"].values()} == proof_kinds
        assert metadata["first_draft_recovery"]["bankone_structure_hash"] == digest_json(saved["proof"])
        invalid = deepcopy(revision)
        invalid["model_metadata"]["bankone_first_draft_structure"]["body_sha256"] = "0" * 64
        with pytest.raises(ValueError, match="FIRST_DRAFT_RECOVERY_BINDING_INVALID"):
            store.automatic_candidate_validation(cur, job, invalid)
    assert attempt_rows(runtime, job_id) == [attempt]
    assert attempt["response"] == model.raw and effective != model.raw
    return revision["canonical_body"]


@pytest.mark.parametrize("automatic", [False, True])
def test_bankone_archive_requires_verified_body_and_retains_authored_alternatives(runtime, monkeypatch, automatic):
    scope_fixture_article(runtime)
    authored = (
        'Fixture test adapter (2) » Remove <mtr-doc-link id="fixture-a">ordinary adapter</mtr-doc-link> '
        '(test scope), <mtr-doc-link id="fixture-b">adapter (top to middle)</mtr-doc-link>, '
        '<mtr-doc-link id="fixture-c">adapter (left to right)</mtr-doc-link>, or '
        '<mtr-doc-link id="fixture-d">adapter (front to rear)</mtr-doc-link>'
    )
    prior_id = queue_article(runtime, figure=True, instruction=authored)

    class CloseCopy:
        _model = "fixture-auto"

        def complete_json(self, prompt):
            self.original = runtime.read_current()
            assert self.original["availability"] == "available" and self.original["content_origin"] == "source"
            slots = json.loads(prompt)["slots"]
            self.raw = {"introduction": "This article covers the service information that follows.", "replacements": [
                {"block_id": slot["block_id"], "path": slot["path"], "action": slot["required_action"],
                 "text": f"First, {slot['text']}" if slot["required_action"] == "rewrite" else slot["text"],
                 "reason": "Preserve the authored parameter." if slot["required_action"] == "retain" else ""}
                for slot in slots
            ]}
            return self.raw

    model = CloseCopy()
    with monkeypatch.context() as patch:
        if not automatic:
            # Reproduce the historic failure that the operator path repairs.
            patch.setattr(store, "_read_automatic_bankone_structure", lambda *_: None)
        assert run_job(runtime, prior_id, model, registry=runtime.registry)
    if automatic:
        candidate_body = assert_automatic_bankone_recovery(
            runtime, prior_id, model, method=BANKONE_STRUCTURAL_RECOVERY_METHOD, proof_kinds={"alternatives"},
        )
        assert "follow the applicable removal option" in candidate_body
        return
    source = runtime.read_current()
    assert source["content_origin"] == "source" and source["availability"] == "available"
    assert source["processing_error_code"] == "REWRITE_PROSE_TOO_SIMILAR"
    source_id = source["source_revision_id"]
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (prior_id,)).fetchone()
        attempt = source_bound_correction_prior_attempt(cur, prior, first_draft=True)
    structure = read_bankone_archive_structure(
        runtime.repo, runtime.article_id, prior_id, source_id, object_store=runtime.objects,
    )
    [slot] = structure["proof"]["slots"].values()
    assert slot["kind"] == "alternatives" and len(slot["reference_hashes"]) == 4
    checked = recovery.recover_structured_bankone_first_draft(
        prior["checkpoint"]["normalized_document"], attempt, structure["proof"],
    )
    assert checked is not None and checked.error_code is None
    arguments = dict(
        expected_job_id=prior_id, expected_source_revision_id=source_id, recovery_method=BANKONE_STRUCTURAL_RECOVERY_METHOD,
        expected_recovery_hash=checked.evidence["output_hash"], actor="fixture-editor", reason="Check the retained choices.",
    )

    class WrongBody:
        def get_object(self, key, *, max_bytes):
            return b"<p>Changed fixture body.</p>"

    runtime.reset_counters()
    with pytest.raises(ValueError, match="FIRST_DRAFT_ARCHIVE_STRUCTURE_MISMATCH"):
        publish_source_bound_first_draft(runtime.repo, runtime.article_id, object_store=WrongBody(), **arguments)
    assert runtime.read_current() == source
    candidate_body = assert_archived_wording_hold(runtime, source, checked, arguments)
    assert "follow the applicable removal option" in candidate_body


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("referenced", [False, True])
def test_bankone_linked_archive_replays_from_the_exact_retained_body(runtime, monkeypatch, automatic, referenced):
    scope_fixture_article(runtime)
    prior_id = queue_article(runtime, figure=True)
    body = (
        "<h2>Filter Service</h2><dl><dt>Removal Procedure</dt><dd><ol>"
        '<li>Fixture Filter (7) » Remove—<mtr-doc-link id="fixture-removal">'
        "Fixture Filter Replacement</mtr-doc-link></li><li>Guide Plate (8) » Remove</li></ol></dd>"
        "<dt>Installation Procedure</dt><dd><ol>"
        '<li>Fixture Filter (7) » Install—<mtr-doc-link id="fixture-install">'
        "Fixture Filter Replacement</mtr-doc-link></li></ol></dd></dl>"
        "<img src='/fixture/diagram' alt='Filter locations'>"
    ).encode()
    if referenced:
        body = (
            '<h2>Fixture System Service</h2><dl><dt>Installation Procedure</dt><dd><ol>'
            '<li>Install the hinge bracket. Refer to <mtr-doc-link id="fixture-install">'
            'Hinge Bracket Installation</mtr-doc-link>.</li>'
            '<li>Fill the fixture reservoir. Refer to <mtr-doc-link id="fixture-fill">'
            'Reservoir Filling Instructions.</mtr-doc-link></li></ol></dd></dl>'
            "<img src='/fixture/diagram' alt='Component locations'>"
        ).encode()
    method = BANKONE_REFERENCED_RECOVERY_METHOD if referenced else BANKONE_LINKED_RECOVERY_METHOD
    link_kind = "referenced_directive" if referenced else "single_link_directive"
    runtime.servers["bankone"].body(body, assets=["figure"], asset_bindings=[
        {"source_url": "/fixture/diagram", "resource_ref": "figure"},
    ])

    class CopyDraft:
        _model = "fixture-auto"

        def complete_json(self, prompt):
            self.original = runtime.read_current()
            assert self.original["availability"] == "available" and self.original["content_origin"] == "source"
            self.raw = {"introduction": "This article covers the service information that follows.", "replacements": [
                {"block_id": slot["block_id"], "path": slot["path"], "action": slot["required_action"],
                 "text": slot["text"], "reason": "Preserve the authored parameter."}
                for slot in json.loads(prompt)["slots"]
            ]}
            return self.raw

    model = CopyDraft()
    with monkeypatch.context() as patch:
        if not automatic:
            patch.setattr(store, "_read_automatic_bankone_structure", lambda *_: None)
        assert run_job(runtime, prior_id, model, registry=runtime.registry)
    if automatic:
        assert_automatic_bankone_recovery(
            runtime, prior_id, model, method=method,
            proof_kinds={"procedure_section", link_kind},
        )
        return
    current = runtime.read_current()
    assert current["availability"] == "available" and current["content_origin"] == "source"
    assert current["processing_error_code"] == "REWRITE_UNCHANGED"
    source_id = current["source_revision_id"]
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (prior_id,)).fetchone()
        attempt = source_bound_correction_prior_attempt(cur, prior, first_draft=True)
    archived = read_bankone_archive_structure(
        runtime.repo, runtime.article_id, prior_id, source_id, object_store=runtime.objects,
        structure_version=3 if referenced else 2,
    )
    proof = archived["proof"]
    assert [entry["kind"] for entry in proof["slots"].values()].count("procedure_section") == (1 if referenced else 2)
    assert [entry["kind"] for entry in proof["slots"].values()].count(link_kind) == 2
    checked = recovery.recover_structured_bankone_first_draft(
        prior["checkpoint"]["normalized_document"], attempt, proof, method=method,
    )
    assert checked is not None and checked.error_code is None
    arguments = dict(
        expected_job_id=prior_id, expected_source_revision_id=source_id, recovery_method=method,
        expected_recovery_hash=checked.evidence["output_hash"], actor="fixture-editor", reason="Check the retained links.",
    )

    class ChangedLinkIdentity:
        def get_object(self, key, *, max_bytes):
            return body.replace(b'id="fixture-install"', b'id="fixture-other"')

    runtime.reset_counters()
    with pytest.raises(ValueError, match="FIRST_DRAFT_ARCHIVE_STRUCTURE_MISMATCH"):
        publish_source_bound_first_draft(runtime.repo, runtime.article_id, object_store=ChangedLinkIdentity(), **arguments)
    assert runtime.read_current() == current
    with pytest.raises(ValueError, match="FIRST_DRAFT_ARCHIVE_RECOVERY_MISMATCH"):
        publish_source_bound_first_draft(
            runtime.repo, runtime.article_id, object_store=runtime.objects,
            **{**arguments, "recovery_method": BANKONE_STRUCTURAL_RECOVERY_METHOD},
        )
    candidate_body = assert_archived_wording_hold(runtime, current, checked, arguments)
    if referenced:
        assert "The hinge bracket must be installed. See Hinge Bracket Installation for the procedure." in candidate_body
        assert "The fixture reservoir must be filled. See Reservoir Filling Instructions for the procedure." in candidate_body
    else:
        for action in ("Remove", "Install"):
            assert f"{action} the component identified by (7) as described in Fixture Filter Replacement." in candidate_body


@pytest.mark.parametrize(("variant", "error_code"), (
    ("retain", "REWRITE_UNCHANGED"),
    ("near-copy", "REWRITE_PROSE_TOO_SIMILAR"),
    ("changed-torque", "REWRITE_UNCHANGED"),
))
def test_echoed_draft_does_not_relax_other_rewrite_guards(runtime, variant, error_code):
    job_id = queue_article(runtime)
    model = EchoedDraft(variant)
    assert run_job(runtime, job_id, model, registry=runtime.registry)

    current = runtime.read_current()
    assert current["content_origin"] == "source" and current["canonical_revision_id"] is None
    assert current["processing_error_code"] == error_code
    assert COVER in current["body"] and TORQUE in current["body"]
    [archived] = attempt_rows(runtime, job_id)
    [raw] = model.responses
    assert archived["status"] == "failed" and archived["error_code"] == error_code
    assert archived["response"] == raw and archived["response_hash"] == digest_json(raw)
    assert not run_job(runtime, None, model)
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT 1 FROM publication_events").fetchone() is None


@pytest.mark.parametrize(("instruction", "bad_wording", "introduction", "expected", "method"), [
    (
        COVER,
        COVER,
        "This article describes service information.",
        "The upper cover must be removed.",
        FIRST_DRAFT_RECOVERY_METHOD,
    ),
    (
        "Install the guide plate. For additional information, refer to Section 410-07C .",
        "Put the guide plate in place. See Section 510-07C.",
        "This article covers the service sequence for the cover.",
        "Fit the guide plate. Details are in Section 410-07C.",
        FIRST_DRAFT_DIRECTIVE_RECOVERY_METHOD,
    ),
    (
        "Loosen the mounting plate bolts.",
        "Remove the mounting plate bolts.",
        "It is safe to service the cover while the engine is running.",
        "The mounting plate bolts must be loosened.",
        FIRST_DRAFT_COOLING_RECOVERY_METHOD,
    ),
    (
        "Loosen the mounting plate bolts.",
        "The mounting plate bolts must be loosened.",
        "It is safe to service the cover while the engine is running.",
        "The mounting plate bolts must be loosened.",
        FIRST_DRAFT_COOLING_RECOVERY_METHOD,
    ),
    (
        "Place the gauge on the open part of the service tray.",
        "Position the gauge on the exposed section of the service tray.",
        "The article includes an 18 N·m torque specification.",
        "Position the gauge on the open section of the service tray.",
        FIRST_DRAFT_PLACEMENT_RECOVERY_METHOD,
    ),
    (
        "Install the protective cap over the port.",
        "The protective cap should be installed over the port.",
        "This article describes service information.",
        "The protective cap must be installed over the port.",
        FIRST_DRAFT_REQUIRED_ACTION_RECOVERY_METHOD,
    ),
    (
        "Remove the shield and the reservoir screen and return tube.",
        "Separate the shield from the reservoir screen and return tube.",
        "The article includes an 18 N·m torque specification.",
        "The shield and the reservoir screen and return tube must be removed.",
        FIRST_DRAFT_COMPOUND_REMOVAL_RECOVERY_METHOD,
    ),
    (
        "Close the fixture valve.",
        "Open the fixture valve.",
        "This article covers the service sequence for the cover.",
        "The fixture valve must be closed.",
        FIRST_DRAFT_COOLING_SEQUENCE_RECOVERY_METHOD,
    ),
    (
        "Lubricate the pump seal with clean machine oil.",
        "Apply clean machine oil to the flange.",
        "This article describes the service procedure.",
        "The pump seal must be lubricated with clean machine oil.",
        FIRST_DRAFT_MAINTENANCE_RECOVERY_METHOD,
    ),
])
def test_worker_replays_recovery_with_its_original_response_and_media(
    runtime, instruction, bad_wording, introduction, expected, method,
):
    job_id = queue_article(runtime, figure=True, instruction=instruction)

    class ChangedReference:
        _model = "fixture-auto"

        def complete_json(self, prompt):
            slots = json.loads(prompt)["slots"]
            assert [(s["text"], s["required_action"]) for s in slots] == [
                (instruction, "rewrite"), (TORQUE, "retain"),
            ]
            self.raw = {
                "introduction": introduction,
                "replacements": [
                    {
                        "block_id": s["block_id"], "path": s["path"],
                        "action": s["required_action"], "text": s["text"],
                        "reason": "Keep the technical value." if s["required_action"] == "retain" else "",
                    }
                    for s in slots
                ],
            }
            self.raw["replacements"][0]["text"] = bad_wording
            return self.raw

    model = ChangedReference()
    assert run_job(runtime, job_id, model, registry=runtime.registry)
    current = runtime.read_current()
    assert instruction in current["body"] and TORQUE in current["body"]
    assert current["images"][0]["status"] == "available"
    [archived] = attempt_rows(runtime, job_id)
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        _, revision, effective = held_first_draft(cur, job_id, current, archived)
    assert expected in revision["canonical_body"]
    assert archived["response"] == model.raw
    assert revision["model_metadata"]["transformation_method"] == method
    evidence = revision["model_metadata"]["first_draft_recovery"]
    assert evidence["raw_response_hash"] == digest_json(model.raw)
    assert effective["replacements"][0]["text"] == expected
    if method in (FIRST_DRAFT_COOLING_RECOVERY_METHOD, FIRST_DRAFT_COMPOUND_REMOVAL_RECOVERY_METHOD):
        assert evidence["introduction_replaced"] is True
        assert effective["introduction"] != introduction
