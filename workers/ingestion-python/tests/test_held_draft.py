"""Reproduce selection, publication checks and media repair from a saved ordinal response."""
from copy import deepcopy
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import HELD_REWRITE_PROFILE as PROFILE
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
