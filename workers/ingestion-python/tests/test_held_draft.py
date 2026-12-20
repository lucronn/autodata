"""Reproduce selection, publication checks and media repair from a saved ordinal response."""
from copy import deepcopy
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import (
    HELD_PATCH_PROFILE, HELD_REWRITE_PROFILE as PROFILE, PUBLISHED_REWRITE_PROFILE,
)
from autodata_ingestion.published_media_repair import repair_published_media
from autodata_ingestion.retained_inline_article_links import INLINE_LINKS_FIELD
from autodata_ingestion.workshop_quality import require_workshop_revision
from test_procedure_rewrite_full import Draft, document
from test_published_media_repair import _fixture


def _reply(*choices):
    return {
        "introduction": "Pump cover removal includes a check for seal damage.",
        "rewrites": [{"slot": i, "candidates": options} for i, options in enumerate(choices, 1)],
    }


def _run(source, response):
    client = Draft(response)
    result = rewrite.rewrite_ordered_document(source, client=client, context={}, profile_version=PROFILE)
    assert client.calls == 1
    return result, client.prompt


def test_held_response_compares_valid_alternatives_and_replays_only_the_bound_choice():
    source = document(
        "Inspect the seal for cracks.", "Tighten the bolts to 25 Nm.",
        "Remove the cover from the pump.", "Remove the 2 clips holding the cable.",
    )
    raw = _reply(
        ["Check the seal for cracks.", "Check for cracks in the seal.", "Fit the seal."],
        ["Install the cover on the pump.", "Remove the cover from the pump.", "Take the cover off the pump."],
        ["Take off the 3 clips that hold the cable.", "Take off the 2 clips that hold the cable.", "Remove both clips."],
    )
    before = deepcopy((source, raw))
    result, prompt = _run(source, raw)
    assert (source, raw) == before
    assert result.error_code is None and result.raw_response == raw
    assert prompt["profile_version"] == PROFILE and "25 Nm" not in json.dumps(prompt)
    assert [row["slot"] for row in prompt["passages"]] == [1, 2, 3]
    assert prompt["passages"][1]["actions"] == ["remove"]
    assert prompt["passages"][2]["literals"] == ["2 clips"]
    assert [block["text"] for block in result.document["blocks"][1:]] == [
        "Check for cracks in the seal.", "Tighten the bolts to 25 Nm.",
        "Take the cover off the pump.", "Take off the 2 clips that hold the cable.",
    ]
    require_workshop_revision(source, result.document, uuid4())
    version = auto._auto_prompt_version(source, context={}, prompt_hash=result.prompt_hash, profile_version=PROFILE)
    assert version == prompt["prompt_version"]
    prior = rewrite.build_rewrite_prompt(source, context={}, profile_version=auto.PROFILE)
    assert auto._auto_prompt_version(
        source, context={}, prompt_hash=sha256(prior.encode()).hexdigest(), profile_version=PROFILE,
    ) is None
    options = {"prompt_version": version, "profile_version": PROFILE}
    assert auto.render_auto(source, result.raw_response, **options) == result.document
    assert auto.validate_auto(source, result.document, response=result.raw_response, **options).passed
    raw["rewrites"][0]["candidates"][1] = "Check the seal for cracks."
    assert not auto.validate_auto(source, result.document, response=raw, **options).passed


def test_link_labels_figures_and_mandatory_steps_survive_candidate_selection():
    source = document(
        "Before fitting the cover, consult Seal Replacement.", "Inspect the seal shown in figure 2.",
        "Install the cover.",
    )
    title = "Seal Replacement"
    source[INLINE_LINKS_FIELD] = [{
        "block_id": "p0", "item_index": -1, "label": title, "label_sha256": sha256(title.encode()).hexdigest(),
        "authored_id_sha256": "a" * 64, "target_ref_sha256": "b" * 64,
    }]
    raw = _reply(
        ["Refer to seal renewal before installing the cover.", "Refer to Seal Replacement before installing the cover.",
         "Refer to Seal Replacement and Seal Replacement before fitting the cover."],
        ["Check the seal in step 2.", "Check the seal in Fig. 3.", "Check the seal in Fig. 2."],
        ["The cover should be installed.", "Fit the cover in place.", "Take the cover off."],
    )
    result, prompt = _run(source, raw)
    assert prompt["passages"][0]["titles"] == [title]
    assert "b" * 64 not in json.dumps(prompt)
    assert result.error_code is None
    assert [block["text"] for block in result.document["blocks"][1:]] == [
        "Refer to Seal Replacement before installing the cover.", "Check the seal in Fig. 2.", "Fit the cover in place.",
    ]
    assert result.document[INLINE_LINKS_FIELD] == source[INLINE_LINKS_FIELD]


@pytest.mark.parametrize("invalid", [
    {"slot": True, "candidates": ["word"] * 3}, {"slot": 2, "candidates": ["word"] * 3},
    {"slot": 1, "candidates": ["word", "word"]}, {"slot": 1, "candidates": ["a", " ", "b"]},
    {"slot": 1, "candidates": ["word"] * 3, "path": "/blocks/0/text"},
])
def test_malformed_held_passage_never_falls_back_to_a_selected_row(invalid):
    source = document("Remove the cover from the pump.")
    raw = _reply(["Take the cover off the pump."] * 3)
    good, _ = _run(source, raw)
    raw["rewrites"][0] = invalid
    result, _ = _run(source, raw)
    assert result.document == source and result.error_code == "REWRITE_CORRECTION_RESPONSE_INVALID"
    assert not auto.validate_auto(source, good.document, response=raw, profile_version=PROFILE).passed


def test_no_valid_action_fails_closed_and_keeps_raw_evidence():
    source = document("Remove the cover from the pump.")
    raw = _reply(["Install the cover on the pump."] * 3)
    result, _ = _run(source, raw)
    assert result.error_code == "REWRITE_ACTION_MUTATION"
    assert result.document == source and result.raw_response == raw


def test_threshold_margin_counts_a_shared_trigram_against_the_unpadded_length():
    original = "one two three four five six seven eight nine ten eleven twelve"
    shorter = "one two three alpha beta gamma delta epsilon zeta eta theta"
    longer = shorter + " iota"
    assert held_draft._rank(original, shorter, ()) < 0
    assert held_draft._rank(original, longer, ()) == 0
    assert held_draft._rank(original, longer + " kappa", ()) == 0


def test_held_replay_survives_figure_placement_repair():
    old, _, repaired, previous = _fixture()
    raw = _reply(*[[row["text"]] * 3 for row in previous["replacements"]])
    raw["introduction"] = previous["introduction"]
    result, prompt = _run(old, raw)
    assert result.error_code is None
    updated = repair_published_media(
        old, result.document, repaired, response=raw, profile=PROFILE, prompt_version=prompt["prompt_version"],
    )
    assert updated.validation.passed and updated.remapped_response == raw
    assert updated.document["blocks"][2]["type"] == "image"
    assert updated.document["blocks"][-1]["text"] == result.document["blocks"][-2]["text"]


@pytest.mark.parametrize("first", ["Check the seal for cracks.", "Inspect the seal for cracks."])
def test_targeted_correction_carries_verified_passages_and_repairs_only_repeated_words(first):
    source = document("Inspect the seal for cracks.", "Tighten the bolts to 25 Nm.", "Remove the cover from the pump.")
    prior = _reply([first] * 3, ["Take the cover off the pump."] * 3)
    patch = held_draft.patch_plan(source, prior)
    assert patch["targets"] == ["/blocks/0/text"]
    reply = {"rewrites": [{"slot": 1, "candidates": [
        "Check the seal for cracks.", "Remove the seal.", "Check for cracks in the seal.",
    ]}]}
    before = deepcopy((source, prior, patch, reply))
    client = Draft(reply)
    context = rewrite.rewrite_prompt_context(HELD_PATCH_PROFILE, {"source_bound_rewrite": {"patch": patch}}, {})
    result = rewrite.rewrite_ordered_document(source, context=context, profile_version=HELD_PATCH_PROFILE, client=client)
    assert result.error_code is None and result.raw_response == reply and client.calls == 1
    assert client.prompt["profile_version"] == HELD_PATCH_PROFILE
    passage, = client.prompt["passages"]
    assert passage["slot"] == 1 and "seal for cracks" in passage["avoid"]
    assert "25 Nm" not in json.dumps(client.prompt) and "Take the cover" not in json.dumps(client.prompt)
    assert (source, prior, patch, reply) == before
    assert [b["text"] for b in result.document["blocks"]] == [
        prior["introduction"], "Check for cracks in the seal.", "Tighten the bolts to 25 Nm.", "Take the cover off the pump.",
    ]
    require_workshop_revision(source, result.document, uuid4())
    version = auto._auto_prompt_version(
        source, context=context, prompt_hash=result.prompt_hash, profile_version=HELD_PATCH_PROFILE,
    )
    expanded = held_draft.resolve_patch(source, reply, patch)
    assert version == client.prompt["prompt_version"]
    assert auto.validate_auto(
        source, result.document, response=expanded, prompt_version=version, profile_version=HELD_PATCH_PROFILE,
    ).passed
    patch["draft"]["introduction"] = "Pump cover service."
    assert auto._auto_prompt_version(
        source, context=patch, prompt_hash=result.prompt_hash, profile_version=HELD_PATCH_PROFILE,
    ) is None


def test_targeted_retry_retains_a_better_prior_choice_but_never_publishes_an_unresolved_placeholder():
    source = document("Inspect the seal for cracks.")
    reply = {"rewrites": [{"slot": 1, "candidates": ["Install the seal."] * 3}]}
    patch = held_draft.patch_plan(source, _reply(["Check the seal for cracks."] * 3))
    assert held_draft.resolve_patch(source, reply, patch) == patch["draft"]
    with pytest.raises(ValueError, match="HELD_PATCH_NOT_REQUIRED"):
        held_draft.patch_plan(source, _reply(["Check for cracks in the seal."] * 3))
    patch = held_draft.patch_plan(source, _reply(["Inspect the seal for cracks."] * 3))
    result = rewrite.rewrite_ordered_document(
        source, context=patch, profile_version=HELD_PATCH_PROFILE, client=Draft(reply),
    )
    assert result.error_code == "REWRITE_UNCHANGED" and result.document == source
    with pytest.raises(ValueError, match="REWRITE_CORRECTION_RESPONSE_INVALID"):
        held_draft.resolve_patch(source, {**reply, "introduction": "Added by model."}, patch)
    with pytest.raises(ValueError, match="REWRITE_INTRODUCTION_INSTRUCTION"):
        held_draft.patch_plan(source, {**_reply(["Inspect the seal for cracks."] * 3), "introduction": "Remove the pump."})


def test_patch_rejects_out_of_sequence_targets_and_changes_to_protected_text():
    source = document("Inspect the seal for cracks.", "Tighten the bolts to 25 Nm.", "Inspect the hose for damage.")
    prior = _reply(["Check the seal for cracks."] * 3, ["Check the hose for damage."] * 3)
    patch = held_draft.patch_plan(source, prior)
    assert patch["targets"] == ["/blocks/0/text", "/blocks/2/text"]
    for targets in ([], patch["targets"][::-1], ["/blocks/1/text"], ["/blocks/0/text"] * 2):
        with pytest.raises(ValueError, match="HELD_PATCH_INVALID"):
            held_draft.build_patch_prompt(source, {**patch, "targets": targets})
    patch["draft"]["replacements"][1]["text"] = "Tighten the bolts to 32 Nm."
    with pytest.raises(ValueError, match="HELD_PATCH_INVALID"):
        held_draft.build_patch_prompt(source, patch)


def _published_passages():
    title = "Seal Replacement"
    source = document(
        "Before fitting the cover, consult Seal Replacement.", "Inspect the seal shown in figure 2.",
        "Remove the cover from the pump.", "Tighten the bolts to 25 Nm.",
    )
    labels = {"/blocks/0/text": [title]}
    old = deepcopy(source)
    old["blocks"][0]["text"] = "Refer to a different article before installing the cover."
    old["blocks"][1]["text"] = "Check the seal in Fig. 3."
    old["blocks"][2]["text"] = "Take the cover off the pump."
    old["blocks"].insert(0, {
        "block_id": "full-prose:introduction:example", "type": "paragraph",
        "text": "Pump cover removal includes a check for seal damage.",
    })
    patch = held_draft.publication_patch_plan(source, old, labels)
    assert patch["targets"] == ["/blocks/0/text", "/blocks/1/text"]
    marker = {"link_labels": labels, "publication_patch": patch}
    context = rewrite.rewrite_prompt_context(PUBLISHED_REWRITE_PROFILE, {"source_bound_rewrite": marker}, None)
    return source, old, context


def test_published_passages_preserve_retained_titles_and_figure_numbers_and_replay():
    source, old, context = _published_passages()
    choices = _reply(
        ["Refer to seal renewal before installing the cover.", "Refer to Seal Replacement before installing the cover.",
         "Refer to Seal Replacement and Seal Replacement before fitting the cover."],
        ["Check the seal in step 2.", "Check the seal in Fig. 3.", "Check the seal in Fig. 2."],
    )
    del choices["introduction"]
    before = deepcopy((source, old, context, choices))
    client = Draft(choices)
    profile = PUBLISHED_REWRITE_PROFILE
    result = rewrite.rewrite_ordered_document(source, context=context, profile_version=profile, client=client)
    assert result.error_code is None and result.raw_response == choices and client.calls == 1
    assert client.prompt["passages"][0]["titles"] == ["Seal Replacement"]
    assert "25 Nm" not in json.dumps(client.prompt) and "different article" not in json.dumps(client.prompt)
    assert [b["text"] for b in result.document["blocks"]] == [
        old["blocks"][0]["text"], "Refer to Seal Replacement before installing the cover.",
        "Check the seal in Fig. 2.", "Take the cover off the pump.", "Tighten the bolts to 25 Nm.",
    ]
    version = auto._auto_prompt_version(source, context=context, prompt_hash=result.prompt_hash, profile_version=profile)
    assert version == client.prompt["prompt_version"]
    expanded = rewrite.resolve_rewrite_response(source, choices, profile, context)
    assert auto.render_auto(source, expanded, prompt_version=version, profile_version=profile) == result.document
    legacy = {"link_labels": context["link_labels"]}
    prompt = rewrite.build_rewrite_prompt(source, context=legacy, profile_version=profile)
    assert auto._auto_prompt_version(
        source, context=legacy, prompt_hash=result.prompt_hash, profile_version=profile,
    ) is None
    assert auto._auto_prompt_version(
        source, context=context, prompt_hash=sha256(prompt.encode()).hexdigest(), profile_version=profile,
    ) is None
    assert (source, old, context, choices) == before


def test_published_passages_fail_closed_on_missing_reply_or_modified_retained_structure():
    source, old, context = _published_passages()
    client = Draft({"rewrites": []})
    result = rewrite.rewrite_ordered_document(
        source, context=context, profile_version=PUBLISHED_REWRITE_PROFILE, client=client,
    )
    assert result.document == source and result.error_code == "REWRITE_CORRECTION_RESPONSE_INVALID"
    old["blocks"][1], old["blocks"][2] = old["blocks"][2], old["blocks"][1]
    assert held_draft.publication_patch_plan(source, old, context["link_labels"]) is None
    assert held_draft.publication_patch_plan(source, source, context["link_labels"]) is None
