"""Bounded sentence correction uses only source and accounted model replies."""

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from autodata_ingestion import procedure_rewrite_auto as auto, procedure_rewrite_full as full
from autodata_ingestion.article_lifecycle_types import digest_json
from autodata_ingestion.procedure_rewrite_correction import correction_recovery_for_method, replay_retained_correction
from autodata_ingestion.procedure_rewrite_sentence_correction import (
    FIELD_TERRA_SENTENCE_CORRECTION_METHOD, MAX_SENTENCE_CORRECTION_CALLS,
    OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD, POOLED_TERRA_SENTENCE_CORRECTION_METHOD,
    SENTENCE_CORRECTION_METHOD, SENTENCE_INSTRUCTION_RECOVERY_METHOD,
    SENTENCE_RECOVERY_METHOD, SENTENCE_SERVICE_PROCEDURE_RECOVERY_METHOD, SENTENCE_TOOL_RECOVERY_METHOD,
    STANDALONE_NOTE_CORRECTION_METHOD, TERRA_SENTENCE_CORRECTION_METHOD, first_draft_sentence_correction_method,
    _instruction_equivalent, _service_procedure_equivalent, _statement_options,
    _tool_installation_equivalent, correct_sentence_draft, recover_numbered_sentence_instructions,
    recover_sentence_correction, require_terra_first_draft_targets,
)
from test_procedure_rewrite_full import document, response


class Replies:
    def __init__(self, *rounds):
        self._rounds = iter(rounds)
        self.prompts = []
        self.exchanges = []

    def complete(self, prompt):
        decoded = json.loads(prompt)
        self.prompts.append(decoded)
        assert decoded["method"] == SENTENCE_CORRECTION_METHOD
        choices = next(self._rounds)(decoded)
        reply = {"rewrites": [{"slot": index, "candidates": variants}
                             for index, variants in enumerate(choices, 1)]}
        self.exchanges.append({"prompt_hash": sha256(prompt.encode()).hexdigest(),
                               "response_hash": digest_json(reply)})
        return reply


def echo_passages(prompt):
    return [[passage["source"]] * 3 for passage in prompt["passages"]]


def echo_statements(prompt):
    return [[statement["statement"]] * 3 for statement in prompt["statements"]]


@pytest.mark.parametrize("delay", [False, True])
def test_structured_hold_corrects_one_failing_field_even_when_the_average_passes(delay):
    from autodata_ingestion import universal_validation as gate, workshop_quality as quality
    from test_universal_validation import captured

    source = document("Inspect the seal for cracks.", *(["Remove the cover from the pump."] * 12))
    previous = response("Check the seal for cracks.", *(["Take the pump cover off."] * 12),
                        introduction="This article describes seal inspection.")
    saved = deepcopy((source, previous))
    extraction = gate.prepare_extraction(captured(source), source)
    assert not quality.wording_correction_paths(source, previous["replacements"])
    paths = gate.field_correction_paths(source, **previous, universal_extraction=extraction)
    assert paths == {"/blocks/0/text"}
    require_terra_first_draft_targets(source, previous, preserve_notes=True, universal_extraction=extraction)
    method = FIELD_TERRA_SENTENCE_CORRECTION_METHOD
    attempts = []

    def complete(prompt):
        request = json.loads(prompt)
        assert request["method"] == method
        assert "pump" not in prompt
        if not attempts:
            assert [row["source"] for row in request["passages"]] == [source["blocks"][0]["text"]]
        else:
            assert [row["statement"] for row in request["statements"]] == [source["blocks"][0]["text"]]
        good = "Check for cracks in the seal."
        choices = ["Remove the seal.", previous["replacements"][0]["text"], good if attempts or not delay else "Fit it."]
        reply = {"rewrites": [{"slot": 1, "candidates": choices}]}
        attempts.append({"prompt_hash": sha256(prompt.encode()).hexdigest(),
                         "response": reply, "response_hash": digest_json(reply)})
        return reply

    options = {"model_call_budget": 2, "preserve_notes": True, "universal_extraction": extraction}
    result = correct_sentence_draft(source, previous, complete_json=complete, correction_method=method, **options)
    assert result.error_code is None and len(attempts) == 1 + delay
    assert (source, previous) == saved
    assert result.response["replacements"][1:] == previous["replacements"][1:]
    assert result.document["blocks"][1]["text"] == "Check for cracks in the seal."
    _, scores = gate.reader_projection({"universal_extraction": extraction}, source, result.document, "fixture")
    quality.require_workshop_revision(source, result.document, "fixture", field_scores=scores)
    assert replay_retained_correction(
        source, previous, method=method, evidence=result.evidence, attempts=attempts, **options,
    ) == result
    extraction["extraction_hash"] = "0" * 64
    with pytest.raises(ValueError, match="ARTICLE_EXTRACTION_BINDING_MISMATCH"):
        replay_retained_correction(
            source, previous, method=method, evidence=result.evidence, attempts=attempts, **options,
        )


def test_structured_hold_with_an_uneditable_instruction_cannot_spend_a_correction():
    from autodata_ingestion import universal_validation as gate
    from test_universal_validation import captured

    torque = "Tighten the bolts to 18 N·m."
    source = document("Inspect the seal for cracks.", torque)
    draft = response("Check the seal for cracks.", torque, introduction="This article describes seal inspection.")
    draft["replacements"][1].update(action="retain", reason="Keep the tightening specification.")
    extraction = gate.prepare_extraction(captured(source), source)
    assert gate.field_correction_paths(source, **draft, universal_extraction=extraction) == {"/blocks/0/text"}
    with pytest.raises(ValueError, match="SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID"):
        require_terra_first_draft_targets(source, draft, preserve_notes=True, universal_extraction=extraction)
    with pytest.raises(ValueError, match="SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID"):
        correct_sentence_draft(
            source, draft, complete_json=lambda _: pytest.fail("unexpected dispatch"), model_call_budget=2,
            correction_method=FIELD_TERRA_SENTENCE_CORRECTION_METHOD, universal_extraction=extraction,
        )


def test_compact_round_keeps_valid_v2_prose_and_binds_exchanges():
    source = document("Remove the cover.", "Install the shield.", "Tighten the bolts to 25 Nm.")
    previous = response("Take the cover off.", "Install the shield.", "Tighten the bolts to 20 Nm.")
    original = deepcopy((source, previous))
    replies = Replies(lambda _: [["Take off the shield.", "Fit the shield.", "Install the shield."]])

    result = correct_sentence_draft(source, previous, complete_json=replies.complete, model_call_budget=2)

    assert (source, previous) == original
    assert len(replies.prompts) == 1
    [passage] = replies.prompts[0]["passages"]
    assert passage["source"] == "Install the shield."
    assert passage["rejection"] == "REWRITE_UNCHANGED"
    assert result.error_code is None
    assert result.response["introduction"] == previous["introduction"]
    assert result.response["replacements"][0] == previous["replacements"][0]
    assert [block["text"] for block in result.document["blocks"][1:]] == [
        "Take the cover off.", "Fit the shield.", "Tighten the bolts to 25 Nm.",
    ]
    assert result.evidence == {
        "method": SENTENCE_CORRECTION_METHOD, "input_hash": digest_json(source),
        "guard_version": result.evidence["guard_version"], "prior_response_hash": digest_json(previous),
        "model_call_budget": 2, "exchanges": replies.exchanges, "draft_hash": digest_json(result.response),
    }
    assert result.evidence["guard_version"]


def test_terra_repairs_only_overlapping_prose_and_replays_the_best_valid_choice():
    from autodata_ingestion.workshop_quality import WORDING_LOW, require_workshop_revision

    source = document("Inspect the seal for cracks.", "Remove the cover.", "Tighten the bolts to 25 Nm.")
    previous = response("Check the seal for cracks.", "Take the cover off.", "Tighten the bolts to 25 Nm.",
                        introduction="Check the seal for cracks.")
    saved = deepcopy(previous)
    attempts = []

    def complete(prompt):
        request = json.loads(prompt)
        assert request["method"] == TERRA_SENTENCE_CORRECTION_METHOD
        assert any("90%" in rule for rule in request["rules"])
        [passage] = request["passages"]
        assert passage["source"] == "Inspect the seal for cracks."
        assert passage["rejection"] == WORDING_LOW
        assert "introduction" in request["response_shape"]
        reply = {
            "introduction": "Seal inspection helps identify cracks.",
            "rewrites": [{"slot": 1, "candidates": [
                "Check the seal for cracks.", "Remove the seal.", "Check for cracks in the seal.",
            ]}],
        }
        attempts.append({"prompt_hash": sha256(prompt.encode()).hexdigest(), "response": reply,
                         "response_hash": digest_json(reply)})
        return reply

    method = TERRA_SENTENCE_CORRECTION_METHOD
    corrected = correct_sentence_draft(source, previous, complete_json=complete, model_call_budget=2,
                                       correction_method=method)
    assert len(attempts) == 1 and previous == saved
    assert corrected.error_code is None
    assert corrected.response["introduction"] == "Seal inspection helps identify cracks."
    assert corrected.document["blocks"][1]["text"] == "Check for cracks in the seal."
    assert corrected.response["replacements"][1] == previous["replacements"][1]
    assert corrected.document["blocks"][3]["text"] == "Tighten the bolts to 25 Nm."
    require_workshop_revision(source, corrected.document, "fixture")
    assert replay_retained_correction(
        source, previous, model_call_budget=2, evidence=corrected.evidence, attempts=attempts, method=method,
    ) == corrected


@pytest.mark.parametrize("method, defer, calls", [
    (TERRA_SENTENCE_CORRECTION_METHOD, False, 2),
    (POOLED_TERRA_SENTENCE_CORRECTION_METHOD, False, 1),
    (POOLED_TERRA_SENTENCE_CORRECTION_METHOD, True, 2),
    (OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD, False, 1),
    (OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD, True, 2),
])
def test_terra_scores_matches_with_other_steps_and_replays_pinned_methods(method, defer, calls):
    from autodata_ingestion.workshop_quality import wording_overlaps

    source = document("Remove the cover from the pump.", "Keep the cover off the pump.")
    prior = response("Take the cover off the pump.", "Leave the pump uncovered.", introduction="Pump cover removal.")
    saved = deepcopy((source, prior))
    attempts = []

    def complete(prompt):
        request = json.loads(prompt)
        assert request["method"] == method
        if method == OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD:
            assert request["wording_feedback"] == [{
                "slots": [1], "draft": prior["replacements"][0]["text"],
                "repeated_phrases": ["cover off the", "off the pump", "the cover off"],
            }]
            assert "Leave the pump uncovered." not in prompt
        else:
            assert "wording_feedback" not in request
        best = "Take the pump cover off."
        if defer and "passages" in request:
            best = "Take the cover off the pump."
        options = [best, "Take the cover off the pump.", "Install the cover on the pump."]
        reply = {"rewrites": [{"slot": 1, "candidates": options}]}
        attempts.append({"prompt_hash": sha256(prompt.encode()).hexdigest(), "response": reply,
                         "response_hash": digest_json(reply)})
        return reply

    result = correct_sentence_draft(
        source, prior, complete_json=complete, model_call_budget=2, preserve_notes=True, correction_method=method,
    )
    assert result.error_code is None and len(attempts) == calls
    rows = result.response["replacements"]
    assert rows[1] == prior["replacements"][1]
    changed, total, _ = wording_overlaps(source, rows)
    if method == POOLED_TERRA_SENTENCE_CORRECTION_METHOD and defer:
        assert digest_json(result.evidence) == "f6c365c91ab8d50fa79abd3f83d3023682d136deccc5953101f223a102daeff7"
    if method == TERRA_SENTENCE_CORRECTION_METHOD:
        # Pin both historical prompts, the draft and all archived exchange hashes.
        assert digest_json(result.evidence) == "6f11e767c417b7f26234b5f4b0a1bccc95c9262293946c1962438e10b95c7d87"
        assert rows[0]["text"] == "Take the cover off the pump." and (changed, total) == (3, 6)
    else:
        assert rows[0]["text"] == "Take the pump cover off." and (changed, total) == (5, 5)
    assert replay_retained_correction(
        source, prior, model_call_budget=2, evidence=result.evidence, attempts=attempts, method=method,
        preserve_notes=True,
    ) == result
    assert (source, prior) == saved


@pytest.mark.parametrize("method", [POOLED_TERRA_SENTENCE_CORRECTION_METHOD, OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD])
def test_pooled_terra_rejects_better_scoring_changes_to_figures_actions_or_literals(method):
    source = document("Inspect the seal shown in Figure 7.", "Tighten the bolts to 25 Nm.")
    prior = response("Check the seal shown in Figure 7.", "Tighten the bolts to 25 Nm.")
    prior["replacements"][1].update(action="retain", reason="Preserve the torque.")
    attempts = []

    def complete(prompt):
        attempts.append(json.loads(prompt))
        return {"rewrites": [{"slot": 1, "candidates": [
            "Examine the seal in step 7.", "Install the seal in Figure 7.", "Check the seal in Figure 8.",
        ]}]}

    result = correct_sentence_draft(
        source, prior, complete_json=complete, model_call_budget=2, preserve_notes=True,
        correction_method=method,
    )
    assert len(attempts) == 2 and result.error_code is None
    assert [row["text"] for row in result.response["replacements"]] == [
        "Check the seal shown in Figure 7.", "Tighten the bolts to 25 Nm.",
    ]


def test_overlap_feedback_tracks_the_selected_draft_across_statement_groups():
    source = document(
        "Inspect the seal for cracks and damage. Remove the cover from the pump.",
        "Keep the cover off the pump.", "Inspect the hose for wear.",
    )
    prior = response(
        "Check the seal for cracks and damage. Take the cover off the pump.",
        "Leave the pump uncovered.", "Check the hose for wear.",
    )
    partial = "Check for cracks and damage on the seal. Take the cover off the pump."
    attempts = []

    def complete(prompt):
        request = json.loads(prompt)
        cover, hose = request["wording_feedback"]
        if "passages" in request:
            assert cover["slots"] == [1] and hose["slots"] == [2]
            assert cover["draft"] == prior["replacements"][0]["text"]
            assert "seal for cracks" in cover["repeated_phrases"]
            choices = [partial, "Check the hose for wear."]
        else:
            assert cover["slots"] == [1, 2] and hose["slots"] == [3]
            assert cover["draft"] == partial
            assert "seal for cracks" not in cover["repeated_phrases"]
            assert "off the pump" in cover["repeated_phrases"]
            choices = ["Check for damage and cracks on the seal.", "Take the pump cover off.",
                       "Check for wear on the hose."]
        reply = {"rewrites": [{"slot": i, "candidates": [text] * 3} for i, text in enumerate(choices, 1)]}
        attempts.append({"prompt_hash": sha256(prompt.encode()).hexdigest(), "response": reply,
                         "response_hash": digest_json(reply)})
        return reply

    method = OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD
    result = correct_sentence_draft(source, prior, complete_json=complete, model_call_budget=2, correction_method=method)
    assert result.error_code is None and len(attempts) == 2
    assert result.response["replacements"][1] == prior["replacements"][1]
    assert replay_retained_correction(
        source, prior, model_call_budget=2, evidence=result.evidence, attempts=attempts, method=method,
    ) == result


@pytest.mark.parametrize("method, changed", [
    (POOLED_TERRA_SENTENCE_CORRECTION_METHOD, 16), (OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD, 17),
])
def test_statement_round_can_reuse_a_passage_choice_after_a_neighbor_changes(method, changed):
    from autodata_ingestion.workshop_quality import wording_overlaps

    source = document(
        "Inspect the pump cover for wear.", "Inspect the pump seal for cracks.",
        "Inspect the base of the pump for leaks.", "Inspect the sensor on the pump for corrosion.",
    )
    cover = "Check for wear on the cover of the pump."
    alternative = "Check for wear at the cover on the pump."
    seal = "Check the pump seal for cracks."
    prior = response(cover, seal, "Check for leaks at the pump base.", "Check for corrosion at the pump sensor.")

    def complete(prompt):
        if "passages" in json.loads(prompt):
            choices = [alternative, seal]
        else:
            choices = [cover, "Check for cracks in the seal on the pump."]
        return {"rewrites": [{"slot": i, "candidates": [text] * 3} for i, text in enumerate(choices, 1)]}

    result = correct_sentence_draft(source, prior, complete_json=complete, model_call_budget=2, correction_method=method)
    assert result.error_code is None and len(result.evidence["exchanges"]) == 2
    rows = result.response["replacements"]
    assert rows[0]["text"] == (alternative if method == OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD else cover)
    assert wording_overlaps(source, rows)[:2] == (changed, 18)


def test_oversized_feedback_drops_only_optional_hints_before_the_prompt_limit(monkeypatch):
    from autodata_ingestion import procedure_rewrite_sentence_correction as correction

    source = document("Inspect the seal shown in Figure 7.")
    prior = response("Check the seal shown in Figure 7.")
    prompts = []

    def complete(prompt):
        prompts.append(prompt)
        return {"rewrites": [{"slot": 1, "candidates": ["Check the seal in Fig. 7."] * 3}]}

    for _ in range(3):
        result = correct_sentence_draft(
            source, prior, complete_json=complete, model_call_budget=1,
            correction_method=OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD,
        )
        assert result.error_code is None
        monkeypatch.setattr(correction, "_MAX_PROMPT_BYTES", len(prompts[-1].encode()) - 1)
    full_prompt, compact, minimal = map(json.loads, prompts)
    assert "draft" in full_prompt["wording_feedback"][0]
    assert "draft" not in compact["wording_feedback"][0] and compact["wording_feedback"][0]["repeated_phrases"]
    assert "wording_feedback" not in minimal
    assert full_prompt["passages"] == compact["passages"] == minimal["passages"]
    assert minimal["passages"][0]["protected_literals"]
    with pytest.raises(ValueError, match="REWRITE_CORRECTION_INPUT_LIMIT"):
        correct_sentence_draft(
            source, prior, complete_json=pytest.fail, model_call_budget=1,
            correction_method=OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD,
        )


def test_missing_prose_does_not_hide_overlaps_elsewhere_in_the_draft():
    from autodata_ingestion.workshop_quality import WORDING_LOW, require_workshop_revision

    source = document("Install the pump (1).", "Inspect the seal for cracks.", "Remove the bracket.")
    prior = response("(1).", "Check the seal for cracks.", "Take the bracket off.")
    saved = deepcopy(prior)
    method = "source-bound-sentence-correction-v6"
    attempts = []

    def complete(prompt):
        request = json.loads(prompt)
        assert [row["rejection"] for row in request["passages"]] == ["REWRITE_PROSE_MISSING", WORDING_LOW]
        reply = {"rewrites": [
            {"slot": 1, "candidates": ["Fit the pump (2).", "Remove the pump (1).", "Fit the pump (1)."]},
            {"slot": 2, "candidates": ["Check for cracks in the seal."] * 3},
        ]}
        attempts.append({"prompt_hash": sha256(prompt.encode()).hexdigest(), "response": reply,
                         "response_hash": digest_json(reply)})
        return reply

    result = correct_sentence_draft(source, prior, complete_json=complete, model_call_budget=1,
                                    correction_method=method)
    assert prior == saved
    assert result.document["blocks"][1]["text"] == "Fit the pump (1)."
    assert result.response["replacements"][2] == prior["replacements"][2]
    require_workshop_revision(source, result.document, "fixture")
    assert replay_retained_correction(
        source, prior, model_call_budget=1, evidence=result.evidence, attempts=attempts, method=method,
    ) == result

    def original_round(prompt):
        [passage] = json.loads(prompt)["passages"]
        assert passage["rejection"] == "REWRITE_PROSE_MISSING"
        return {"rewrites": [{"slot": 1, "candidates": ["Fit the pump (1)."] * 3}]}

    legacy = correct_sentence_draft(source, prior, complete_json=original_round, model_call_budget=1,
                                    correction_method=TERRA_SENTENCE_CORRECTION_METHOD)
    assert legacy.response["replacements"][1] == prior["replacements"][1]


def test_terra_replaces_a_blank_only_with_verified_prose():
    source = document("Install the shield.", "Remove the cover.", "Tighten the bolts to 25 Nm.")
    previous = response("", "Take the cover off.", "Tighten the bolts to 25 Nm.")
    saved = deepcopy(previous)
    attempts = []

    def complete(prompt):
        [passage] = json.loads(prompt)["passages"]
        assert passage["source"] == "Install the shield."
        reply = {"rewrites": [{"slot": 1, "candidates": options}]}
        attempts.append({"prompt_hash": sha256(prompt.encode()).hexdigest(), "response": reply,
                         "response_hash": digest_json(reply)})
        return reply

    method = TERRA_SENTENCE_CORRECTION_METHOD
    options = ["Install the shield.", "Remove the shield.", "Fit the shield."]
    result = correct_sentence_draft(source, previous, complete_json=complete, model_call_budget=1,
                                    correction_method=method)
    assert result.document["blocks"][1]["text"] == "Fit the shield."
    assert result.response["replacements"][1] == previous["replacements"][1]
    assert result.evidence["prior_response_hash"] == digest_json(saved)
    assert replay_retained_correction(
        source, previous, model_call_budget=1, evidence=result.evidence, attempts=attempts, method=method,
    ) == result
    options = ["Remove the shield.", "Install the shield.", "Fit the shield to 10 Nm."]
    rejected = correct_sentence_draft(source, previous, complete_json=complete, model_call_budget=1,
                                      correction_method=method)
    assert rejected.document is None and rejected.error_code
    assert previous == saved


@pytest.mark.parametrize("change", [
    {"path": "/blocks/2/text"}, {"block_id": "p2"}, {"action": "retain"}, {"text": None},
])
def test_terra_blank_correction_requires_exact_editable_row(change):
    previous = response(" ")
    previous["replacements"][0].update(change)
    with pytest.raises(ValueError, match="REWRITE_CORRECTION_PRIOR_INVALID"):
        correct_sentence_draft(document("Install the shield."), previous, complete_json=pytest.fail,
                               model_call_budget=1, correction_method=TERRA_SENTENCE_CORRECTION_METHOD)


def test_protected_or_legacy_blanks_remain_invalid():
    for method, text in [(SENTENCE_CORRECTION_METHOD, "Install the shield."),
                         (TERRA_SENTENCE_CORRECTION_METHOD, "Tighten the bolts to 25 Nm.")]:
        with pytest.raises(ValueError, match="REWRITE_CORRECTION_PRIOR_INVALID"):
            correct_sentence_draft(document(text), response(""), complete_json=pytest.fail,
                                   model_call_budget=1, correction_method=method)


def test_new_terra_correction_requires_a_blank_at_an_editable_target():
    source = document("Inspect the seal for cracks.", "Remove the cover.")
    prior = response("Check the seal for cracks.", "Take the cover off.")
    require_terra_first_draft_targets(source, prior, preserve_notes=True)
    with pytest.raises(ValueError, match="SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID"):
        require_terra_first_draft_targets(source, prior, preserve_notes=True, require_blank=True)
    prior["replacements"][1]["text"] = " "
    require_terra_first_draft_targets(source, prior, preserve_notes=True, require_blank=True)


def test_terra_blank_recovery_never_exposes_retained_labels_to_the_correction_rounds():
    from test_service_label_retention import ACTION, service_reply, service_source

    source = service_source()
    prior = service_reply(json.loads(auto.build_auto_prompt(source, context={})))
    next(row for row in prior["replacements"] if row["path"] == ACTION)["text"] = ""
    with pytest.raises(ValueError, match="SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID"):
        require_terra_first_draft_targets(source, prior, preserve_notes=True, require_blank=True)


def test_terra_keeps_figure_target_when_selecting_less_similar_wording():
    source = document("Inspect the seal shown in Figure 7.")
    previous = response("Examine the seal in step 7.")

    def complete(prompt):
        assert json.loads(prompt)["passages"][0]["rejection"] == "REWRITE_FIGURE_REFERENCE_MUTATION"
        return {"rewrites": [{"slot": 1, "candidates": [
            "Examine the seal in step 7.", "Check the seal shown in Figure 7.", "Check the seal in Fig. 7.",
        ]}]}

    result = correct_sentence_draft(source, previous, complete_json=complete, model_call_budget=1,
                                    correction_method=TERRA_SENTENCE_CORRECTION_METHOD)
    assert result.error_code is None
    assert result.document["blocks"][1]["text"] == "Check the seal in Fig. 7."


def test_first_draft_correction_preserves_standalone_note_and_replays_its_exchange():
    source = document("NOTE:", "Install the shield.", "Note: Remove the cover.")
    previous = response("NOTE:", "Install the shield.", "Note: Take the cover off.")
    previous["replacements"][0].update(action="retain", reason="Preserve the label.")
    first = json.loads(auto.build_auto_prompt(source, context={}))
    assert [slot["required_action"] for slot in first["slots"]] == ["retain", "rewrite", "rewrite"]
    method = first_draft_sentence_correction_method(source, first["prompt_version"])
    assert method == STANDALONE_NOTE_CORRECTION_METHOD
    assert first_draft_sentence_correction_method(document("Note: Remove the cover."), first["prompt_version"]) == (
        SENTENCE_CORRECTION_METHOD
    )
    attempts = []

    def complete(prompt):
        request = json.loads(prompt)
        assert request["method"] == method
        assert [passage["source"] for passage in request["passages"]] == ["Install the shield."]
        reply = {"rewrites": [{"slot": 1, "candidates": ["Fit the shield.", "Install the shield.", "Remove the shield."]}]}
        attempts.append({"prompt_hash": sha256(prompt.encode()).hexdigest(), "response": reply,
                         "response_hash": digest_json(reply)})
        return reply

    corrected = correct_sentence_draft(source, previous, complete_json=complete, model_call_budget=2,
                                       preserve_notes=True, correction_method=method)
    assert corrected.error_code is None
    assert [block["text"] for block in corrected.document["blocks"][1:]] == [
        "NOTE:", "Fit the shield.", "Note: Take the cover off.",
    ]
    assert replay_retained_correction(source, previous, model_call_budget=2, evidence=corrected.evidence,
                                      attempts=attempts, method=method, preserve_notes=True) == corrected
    with pytest.raises(ValueError, match="REWRITE_CORRECTION_EVIDENCE_INVALID"):
        replay_retained_correction(source, previous, model_call_budget=2, evidence=corrected.evidence,
                                   attempts=attempts, method=SENTENCE_CORRECTION_METHOD, preserve_notes=True)


@pytest.mark.parametrize("reference", ("[TOKEN1]", "2"))
def test_second_round_splits_and_preserves_exact_marker_or_literal(reference):
    text = "Install the cover over the pump housing. Connect the plug shown in figure 2."
    source, previous = document(text), response(text)
    def sentences(prompt):
        assert [row["statement"] for row in prompt["statements"]] == [
            "Install the cover over the pump housing.", "Connect the plug shown in figure [TOKEN1].",
        ]
        return [
            ["Fit the cover over the pump housing.", "Detach the cover.", "Install the cover."],
            ["Attach the plug shown in figure [TOKEN2].", "Attach the plug shown in figure 3.",
             f"Attach the plug shown in figure {reference}."],
        ]
    replies = Replies(echo_passages, sentences)

    result = correct_sentence_draft(source, previous, complete_json=replies.complete, model_call_budget=2)

    assert result.error_code is None
    assert result.document["blocks"][1]["text"] == (
        "Fit the cover over the pump housing. Attach the plug shown in figure 2."
    )
    assert result.evidence["exchanges"] == replies.exchanges
    assert len(replies.exchanges) == MAX_SENTENCE_CORRECTION_CALLS


def test_sentence_round_can_recover_an_action_rejection_from_source_only():
    source, previous = document("Install the shield."), response("Remove the shield.")
    def sentences(prompt):
        [statement] = prompt["statements"]
        assert statement["statement"] == "Install the shield."
        assert "Remove the shield" not in json.dumps(prompt)
        return [["Remove the shield.", "Fit the shield.", "Take off the shield."]]
    replies = Replies(echo_passages, sentences)

    result = correct_sentence_draft(source, previous, complete_json=replies.complete, model_call_budget=2)

    assert replies.prompts[0]["passages"][0]["rejection"] == "REWRITE_ACTION_MUTATION"
    assert result.error_code is None
    assert result.document["blocks"][1]["text"] == "Fit the shield."


@pytest.mark.parametrize("separator", (",", ""))
def test_local_inspection_equivalent_preserves_condition_and_installed_state(separator):
    condition = f"If the module is warm{separator} check to make sure the seal is installed."
    bad_variants = [
        "Check to confirm the seal is installed if the module is cold.",
        "Check to confirm the seal is installed.",
        "Check to confirm the seal is not installed if the module is warm.",
    ]
    source, previous = document(condition), response(bad_variants[0])
    replies = Replies(lambda _: [bad_variants], lambda _: [bad_variants])

    result = correct_sentence_draft(source, previous, complete_json=replies.complete, model_call_budget=2)

    assert len(replies.prompts) == 2
    assert replies.prompts[0]["passages"][0]["rejection"] == "REWRITE_QUALIFIER_MUTATION"
    assert result.error_code is None
    assert result.document["blocks"][1]["text"] == "Check to confirm the seal is installed if the module is warm."


def test_local_inspection_equivalent_cannot_reorder_an_action():
    condition = "If the service cover was removed, check to make sure the sealing ring is installed."
    source, previous = document(condition), response(condition)
    replies = Replies(echo_passages, echo_statements)

    result = correct_sentence_draft(source, previous, complete_json=replies.complete, model_call_budget=2)

    assert result.document is None
    assert result.error_code == "REWRITE_UNCHANGED"
    assert len(replies.exchanges) == 2


@pytest.mark.parametrize(("subject", "verb", "recovered"), [
    ("The two receivers", "does not communicate", True),
    ("Only the spare modules", "does not communicate", True),
    ("They", "does not communicate", True),
    ("The two receivers", "communicates", False),
])
def test_sentence_archive_recovery_preserves_wiring_and_communication_state(subject, verb, recovered):
    text = (f"{subject} are not wired to the central controller, thus the monitor "
            f"{verb} directly on a service data network.")
    source, previous = document(text), response(text)
    replies = Replies(echo_passages, echo_statements)
    archive = []

    def record(prompt):
        reply = replies.complete(prompt)
        archive.append({**replies.exchanges[-1], "response": reply})
        return reply

    original = correct_sentence_draft(source, previous, complete_json=record, model_call_budget=2)
    result = recover_sentence_correction(source, previous, model_call_budget=2, attempts=archive)

    assert original.document is None
    assert original.error_code == "REWRITE_UNCHANGED"
    assert result.evidence["method"] == SENTENCE_RECOVERY_METHOD
    assert result.evidence["original_error_code"] == original.error_code
    assert result.evidence["base_draft_hash"] == original.evidence["draft_hash"]
    assert result.evidence["exchanges"] == original.evidence["exchanges"]
    if recovered:
        assert result.error_code is None
        assert result.document["blocks"][1]["text"] == (
            f"{subject} lack wiring to the central controller, so the monitor "
            "has no direct communication on a service data network."
        )
        assert result.evidence["draft_hash"] != original.evidence["draft_hash"]
    else:
        assert result.document is None and result.error_code == original.error_code
    archive[-1]["response_hash"] = "0" * 64
    with pytest.raises(ValueError, match="^REWRITE_CORRECTION_EVIDENCE_INVALID$"):
        recover_sentence_correction(source, previous, model_call_budget=2, attempts=archive)


@pytest.mark.parametrize(("source_text", "wording"), [
    ("Vehicle Fuel Management System Control Wiring Harness(1)@Main Pressure Regulator Connector(2)»Disconnect",
     "Disconnect wiring harness (1) for the Vehicle Fuel Management System Control from the Main Pressure Regulator Connector (2)."),
    ("Vehicle Fuel Management System Control Wiring Harness(1)@Main Pressure Regulator Connector(2)»Connect",
     "Connect wiring harness (1) for the Vehicle Fuel Management System Control to the Main Pressure Regulator Connector (2)."),
    ("Engine Coolant Supply Air Bleed Pipe(3)»Remove— Engine Coolant Supply Air Bleed Pipe Replacement",
     "Remove the component identified by (3) using the steps in Engine Coolant Supply Air Bleed Pipe Replacement."),
    ("Remove the engine lower oil pan and the pressure supply baffle as an assembly (4).",
     "Remove assembly (4) in one piece, keeping the engine lower oil pan together with the pressure supply baffle."),
    ("Loosen the EN-12345 locking screw (5), then slide the retaining arm of the EN-12345 holding fixture (6) "
     "away from the engine block.",
     "Loosen the EN-12345 locking screw (5) first. Then move the retaining arm of the EN-12345 holding fixture (6) "
     "by sliding it away from the engine block."),
])
def test_numbered_instruction_recovery_keeps_bound_meaning_and_saved_rounds(source_text, wording):
    source, previous = document(source_text), response(source_text)
    replies = Replies(echo_passages, echo_statements)
    archive = []

    def record(prompt):
        reply = replies.complete(prompt)
        archive.append({**replies.exchanges[-1], "response": reply})
        return reply

    original = correct_sentence_draft(source, previous, complete_json=record, model_call_budget=2)
    legacy = recover_sentence_correction(source, previous, model_call_budget=2, attempts=archive)
    result = recover_numbered_sentence_instructions(source, previous, model_call_budget=2, attempts=archive)

    assert original.document is None and original.error_code == "REWRITE_UNCHANGED"
    assert legacy.document is None and legacy.evidence["method"] == SENTENCE_RECOVERY_METHOD
    assert result.error_code is None and result.document["blocks"][1]["text"] == wording
    assert result.evidence == {
        **legacy.evidence, "method": SENTENCE_INSTRUCTION_RECOVERY_METHOD, "draft_hash": digest_json(result.response),
    }
    assert len(replies.exchanges) == 2


@pytest.mark.parametrize("text", [
    "Upper Pump Wiring Harness(1)@Main Switch Connector(2)»Disconnect",
    "Pump Supply Pipe(1)»Remove— Return Pipe Replacement",
    "Remove the engine lower oil pan or the pressure supply baffle as an assembly (4).",
    "Loosen the EN-12345 locking screw (5), then slide the retaining arm of the EN-54321 holding fixture (6) "
    "away from the engine block.",
    "Loosen the EN-12345 locking screw (5), then slide the retaining arm of the EN-12345 holding fixture (6) "
    "toward the engine block.",
])
def test_numbered_instruction_recovery_declines_ambiguous_or_different_actions(text):
    assert _instruction_equivalent(text) is None


def test_tool_installation_recovery_preserves_action_and_reference_in_saved_draft():
    text = "Install the seal wrench (7) to the seal carrier."
    wording = "The seal wrench (7) must be fitted to the seal carrier."
    prior = "Attach the seal wrench (7) to the seal carrier."
    source, previous = document(text), response(prior)
    replies = Replies(
        lambda _: [[prior] * 3],
        lambda prompt: [[entry["statement"].replace("Install", "Connect", 1)] * 3
                        for entry in prompt["statements"]],
    )
    archive = []

    def record(prompt):
        reply = replies.complete(prompt)
        archive.append({**replies.exchanges[-1], "response": reply})
        return reply

    terminal = correct_sentence_draft(source, previous, complete_json=record, model_call_budget=2)
    assert terminal.document is None and terminal.error_code == "REWRITE_ACTION_MUTATION"
    stale = recover_numbered_sentence_instructions(source, previous, model_call_budget=2, attempts=archive)
    assert stale.document is None
    recover = correction_recovery_for_method(SENTENCE_CORRECTION_METHOD)
    result = recover(source, previous, model_call_budget=2, attempts=archive)
    assert result.error_code is None and result.document["blocks"][1]["text"] == wording
    assert len(replies.exchanges) == 2
    assert result.evidence == {
        **stale.evidence, "method": SENTENCE_TOOL_RECOVERY_METHOD, "draft_hash": digest_json(result.response),
    }
    replay = correction_recovery_for_method(SENTENCE_CORRECTION_METHOD, archived_method=result.evidence["method"])
    assert replay(source, previous, model_call_budget=2, attempts=archive) == result


@pytest.mark.parametrize("text", [
    "Install the seal wrench to the seal carrier.",
    "Install the seal wrench (7) near the seal carrier.",
    "Install the seal wrench (7) to the seal carrier and tighten it.",
    "Install the seal cover (7) to the seal carrier.",
])
def test_tool_installation_recovery_declines_other_instruction_forms(text):
    assert _tool_installation_equivalent(text) is None


@pytest.mark.parametrize("side", ("LH", "RH"))
def test_service_procedure_recovers_the_removal_action_and_side_from_source(side):
    authored = f"Remove the bolts, pin-type retainer and the {side} cowl cover."
    rejected = authored.replace("Remove", "Detach", 1)
    source, previous = document(authored), response(rejected)
    replies = Replies(lambda _: [[rejected] * 3], lambda _: [[rejected] * 3])
    rounds = []

    def record(prompt):
        reply = replies.complete(prompt)
        rounds.append({**replies.exchanges[-1], "response": reply})
        return reply

    held = correct_sentence_draft(source, previous, complete_json=record, model_call_budget=2)
    assert held.document is None and held.error_code == "REWRITE_DIRECTION_MUTATION"
    older = correction_recovery_for_method(SENTENCE_CORRECTION_METHOD, archived_method=SENTENCE_TOOL_RECOVERY_METHOD)
    assert older(source, previous, model_call_budget=2, attempts=rounds).document is None

    recover = correction_recovery_for_method(SENTENCE_CORRECTION_METHOD)
    repaired = recover(source, previous, model_call_budget=2, attempts=rounds)
    restored = repaired.document["blocks"][1]["text"]
    assert restored == f"The bolts and pin-type retainer must be removed along with the {side} cowl cover."
    assert auto._direction_scope(restored) == auto._direction_scope(authored)
    assert repaired.evidence["method"] == SENTENCE_SERVICE_PROCEDURE_RECOVERY_METHOD
    assert repaired.evidence["original_error_code"] == held.error_code
    assert repaired.evidence["exchanges"] == replies.exchanges
    replay = correction_recovery_for_method(SENTENCE_CORRECTION_METHOD, archived_method=repaired.evidence["method"])
    assert replay(source, previous, model_call_budget=2, attempts=rounds) == repaired


ENGINE_SUPPORT = (
    "Using the feet from 681-P314 and the car bar adapters 681-N212-45 assemble them on the 681-X476 "
    "engine support bar and support the engine. Install Special Service Tool: 681-X476 Support Bar, Engine. "
    "Install Suggested Tool: 681-N212-45 Adapter, Car-Bar. Tool shown or a commercially available equivalent "
    "can be used., 681-P314 Support Bar, Engine. Tool shown or a commercially available equivalent can be used."
)


@pytest.mark.parametrize(("text", "preserves"), [
    ("Disconnect the controller harness pin-type retainers, remove the fasteners and bracket.",
     "First disconnect the pin-type retainers for the controller harness."),
    (ENGINE_SUPPORT, "For the suggested tool, install the 681-N212-45 Adapter, Car-Bar."),
    ("Make sure that the mating surface is clean and free of foreign material. Refer to: Seal Surface Care "
     "and Preparation (270-15 Transmission Assembly - General Information, General Procedures).",
     "Seal Surface Care and Preparation (270-15 Transmission Assembly - General Information, General Procedures)"),
    ("Install the air inlet grille. Refer to: Air Inlet Grille (501-22 Cooling Air Ducts, Removal and Installation).",
     "Follow the steps in Air Inlet Grille (501-22 Cooling Air Ducts, Removal and Installation)"),
    ("NOTE: Only tighten the bolts finger tight at this stage. Install the oil pan and the bolts.",
     "NOTE: Limit bolt tightening to finger tight at this stage."),
])
def test_service_procedure_keeps_technical_values_action_order_and_scope(text, preserves):
    wording = _service_procedure_equivalent(text)
    assert preserves in wording
    assert full._technical_tokens(wording) == full._technical_tokens(text)
    assert auto._execution_order(wording) == auto._execution_order(text)
    assert auto._direction_scope(wording) == auto._direction_scope(text)
    assert wording in _statement_options(text, [wording])


@pytest.mark.parametrize("text", [
    ENGINE_SUPPORT.replace("Install Suggested Tool: 681-N212-45", "Install Suggested Tool: 681-P314"),
    ENGINE_SUPPORT.replace("681-P314", "681-X476"),
    "Install the air inlet grille. Refer to: Air Outlet Grille (501-22 Cooling Air Ducts, Removal and Installation).",
    "NOTE: Tighten the bolts firmly at this stage. Install the oil pan and the bolts.",
    "Remove the bolts, pin-type retainer and the LH cowl cover. Do not scratch the panel.",
])
def test_service_procedure_recovery_declines_unmatched_evidence(text):
    assert _service_procedure_equivalent(text) is None


def test_single_call_budget_keeps_unresolved_source():
    text = "Install the shield."
    replies = Replies(echo_passages)

    result = correct_sentence_draft(document(text), response(text), complete_json=replies.complete, model_call_budget=1)

    assert result.document is None
    assert result.error_code == "REWRITE_UNCHANGED"
    assert result.response["replacements"][0]["text"] == text
    assert len(replies.exchanges) == 1


@pytest.mark.parametrize("budget", (True, 0, 3, "2"))
def test_rejects_invalid_budget_before_any_call(budget):
    replies = Replies()
    with pytest.raises(ValueError, match="^REWRITE_CORRECTION_BUDGET_INVALID$"):
        correct_sentence_draft(
            document("Install the shield."), response("Install the shield."),
            complete_json=replies.complete, model_call_budget=budget,
        )
    assert replies.prompts == []


def test_sentence_count_limit_blocks_the_second_call():
    texts = ("Install the shield.",) * 61
    replies = Replies(echo_passages)
    with pytest.raises(ValueError, match="^REWRITE_CORRECTION_INPUT_LIMIT$"):
        correct_sentence_draft(
            document(*texts), response(*texts), complete_json=replies.complete, model_call_budget=2,
        )
    assert len(replies.exchanges) == 1


def test_terra_keeps_validation_errors_when_repeated_phrases_fill_the_statement_budget(monkeypatch):
    from autodata_ingestion import procedure_rewrite_sentence_correction as correction

    monkeypatch.setattr(correction, "_MAX_STATEMENTS", 2)
    source = document("Inspect the seal for cracks.", "Inspect the cover for cracks.", "Install the shield.")
    previous = response("Check the seal for cracks.", "Check the cover for cracks.", "Install the shield.")
    attempts = []

    def complete(prompt):
        request = json.loads(prompt)
        if "passages" in request:
            assert len(request["passages"]) == 3
            choices = echo_passages(request)
        else:
            assert [item["statement"] for item in request["statements"]] == [
                "Inspect the seal for cracks.", "Install the shield.",
            ]
            choices = [["Check for cracks in the seal."] * 3, ["Fit the shield."] * 3]
        reply = {"rewrites": [{"slot": i, "candidates": row} for i, row in enumerate(choices, 1)]}
        attempts.append({"prompt_hash": sha256(prompt.encode()).hexdigest(), "response": reply,
                         "response_hash": digest_json(reply)})
        return reply

    method = TERRA_SENTENCE_CORRECTION_METHOD
    result = correct_sentence_draft(source, previous, complete_json=complete, model_call_budget=2,
                                    correction_method=method)
    assert len(attempts) == 2
    assert result.document["blocks"][3]["text"] == "Fit the shield."
    assert result.document["blocks"][2]["text"] == previous["replacements"][1]["text"]
    assert replay_retained_correction(
        source, previous, model_call_budget=2, evidence=result.evidence, attempts=attempts, method=method,
    ) == result
    assert correction.prior_statement_overflow(source, previous, attempts=attempts[:1], preserve_notes=False)
    assert not correction.prior_statement_overflow(source, previous, attempts=attempts, preserve_notes=False)


def test_terra_never_splits_a_multi_statement_passage_to_fit(monkeypatch):
    from autodata_ingestion import procedure_rewrite_sentence_correction as correction

    monkeypatch.setattr(correction, "_MAX_STATEMENTS", 1)
    slots = [{"text": "Inspect the seal for cracks. Check the housing for damage."}]
    assert correction._second_round(slots, {0: "REWRITE_WORDING_BELOW_90"}) == {}
    with pytest.raises(ValueError, match="REWRITE_CORRECTION_INPUT_LIMIT"):
        correction._second_round(slots, {0: "REWRITE_TECHNICAL_MUTATION"})


def test_rejects_malformed_alternative_row():
    text = "Install the shield."
    with pytest.raises(ValueError, match="^REWRITE_CORRECTION_RESPONSE_INVALID$"):
        correct_sentence_draft(
            document(text), response(text), model_call_budget=2,
            complete_json=lambda _: {"rewrites": [{"slot": True, "candidates": ["Fit the shield."] * 3}]},
        )
