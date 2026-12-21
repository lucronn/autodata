"""Exercise reviewed reservoir alternatives through the normal source and draft guards."""

from copy import deepcopy
from hashlib import sha256
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, phrase_edit, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import PUBLISHED_FEEDBACK_PROFILE, PUBLISHED_PASSAGE_FORMAT, digest_json
from autodata_ingestion.bankone_brake_recovery import (
    brake_level_alternatives, recast_reservoir_filling, reservoir_wording_alternatives,
)
from autodata_ingestion.retained_held_patch import _check_recovered_document
from autodata_ingestion.workshop_quality import wording_correction_paths
from test_procedure_rewrite_full import Draft
from test_procedure_rewrite_recovery import _reservoir_filling_draft


def _ordinal(texts):
    return {"rewrites": [{"slot": index, "candidates": [text] * 3} for index, text in enumerate(texts, 1)]}


@pytest.fixture
def reservoir_draft():
    source, raw = _reservoir_filling_draft("brake", "brake")
    items = source["blocks"][0]["items"]
    items[-1] = items[-1].replace("brake master", "master cylinder")
    old = _ordinal(map(recast_reservoir_filling, items))
    patch = held_draft.patch_plan(source, {"introduction": raw["introduction"], **old})
    return source, patch, old


def test_reservoir_feedback_replays_original_prompt_and_reaches_publication_quality(reservoir_draft):
    source, patch, old = reservoir_draft
    feedback = phrase_edit.feedback_plan(source, patch["draft"], old, {"publication_patch": patch}, labels={})
    marker = {
        "publication_patch": held_draft.bind_selection(feedback), "link_labels": {}, "draft_format": PUBLISHED_PASSAGE_FORMAT,
    }
    profile = PUBLISHED_FEEDBACK_PROFILE
    context = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
    before = deepcopy((source, old, context))
    prompt = rewrite.build_rewrite_prompt(source, context=context, profile_version=profile)
    saved_hash = "19f713fc54d88b7518aef95fae74a43d73c6b74907f05ee5959569c1091bcb25"
    assert sha256(prompt.encode()).hexdigest() == saved_hash
    version = auto._auto_prompt_version(source, context=context, profile_version=profile, prompt_hash=saved_hash)
    saved = rewrite.resolve_rewrite_response(source, old, profile, context)
    assert saved == patch["draft"]
    targets = wording_correction_paths(source, saved["replacements"], retained_labels={})
    choices = reservoir_wording_alternatives(source, feedback["targets"])
    assert choices.keys() == targets and len(choices) == 5
    selected = rewrite.resolve_rewrite_response(source, _ordinal(choices.values()), profile, context)
    assert [row["text"] for row in selected["replacements"][:-1]] == list(choices.values())
    assert selected["replacements"][-1] == saved["replacements"][-1]
    assert before == (source, old, context)

    # The same archived suggestions still select the old draft without the new
    # binding. New feedback can use reviewed alternatives in its own column.
    bound = brake_level_alternatives(source, iter(feedback["targets"]))
    assert bound == choices
    marker = {**marker, "brake_level_hash": digest_json(bound)}
    current = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
    result = rewrite.rewrite_ordered_document(source, context=current, profile_version=profile, client=Draft(old))
    assert result.error_code is None and result.raw_response == old
    assert result.prompt_hash != saved_hash
    assert auto._auto_prompt_version(source, context=current, profile_version=profile, prompt_hash=saved_hash) is None
    assert rewrite.resolve_rewrite_response(source, old, profile, current) == selected
    assert rewrite.resolve_rewrite_response(source, old, profile, context) == saved
    with pytest.raises(ValueError, match="^PUBLISHED_REWRITE_STALE$"):
        rewrite.resolve_rewrite_response(source, old, profile, {**current, "brake_level_hash": "0" * 64})

    feedback_options = {"prompt_version": version, "profile_version": profile}
    assert result.document == auto.render_auto(source, selected, **feedback_options)
    for options in (feedback_options, {"prompt_version": held_draft._plan(source)["prompt_version"]}):
        document = auto.render_auto(source, selected, **options)
        validation = auto.validate_auto(source, document, response=selected, **options)
        assert validation.passed
        quality = _check_recovered_document(source, document, validation, options["prompt_version"], uuid4())
        assert quality["phrases"] - quality["new_phrases"] <= 12


@pytest.mark.parametrize("index,old,new", [
    (0, "routine", "special"), (0, "or less", "or more"), (0, "possible leaks", "leaks"),
    (1, "or less", "or more"), (1, "neither wear nor", "wear or"), (1, "may", "must"),
    (1, "maximum-fill", "minimum-fill"), (2, "Immediately after", "Before"),
    (2, "brake system", "clutch system"), (2, "may", "must"), (3, "above", "at or above"),
    (3, "normal", "abnormal"), (3, "discouraged", "recommended"), (4, "prior to", "after"),
    (4, "master cylinder", "clutch"), (4, "on and around", "around"), (4, " and the diaphragm", ""),
])
def test_reservoir_edits_reject_changed_conditions_actions_and_parts(reservoir_draft, index, old, new):
    source, patch, _ = reservoir_draft
    path = patch["targets"][index]
    proposed = reservoir_wording_alternatives(source, [path])
    assert set(proposed) == {path} and old in proposed[path]
    draft = patch["draft"]
    draft["replacements"][index]["text"] = proposed[path].replace(old, new)
    with pytest.raises(ValueError, match="^REWRITE_(QUALIFIER|PROCEDURE_CONDITION)_MUTATION$"):
        auto.render_auto(source, draft, prompt_version=held_draft._plan(source)["prompt_version"])


@pytest.mark.parametrize("index,old,new", [
    (0, "brake system", "clutch system"), (1, "brake fluid", "hydraulic fluid"), (2, "just ", ""),
    (3, "above", "at or above"), (4, "master cylinder", "auxiliary"),
])
def test_reservoir_edits_require_the_complete_bound_source(reservoir_draft, index, old, new):
    source, patch, _ = reservoir_draft
    path = patch["targets"][index]
    approved = reservoir_wording_alternatives(source, [path])[path]
    items = source["blocks"][0]["items"]
    original = items[index]
    for altered in (original.replace(old, new), original + " Check the fixture seal."):
        items[index] = altered
        assert reservoir_wording_alternatives(source, [path]) == {}
        draft = patch["draft"]
        draft["replacements"][index]["text"] = approved
        with pytest.raises(ValueError, match="^REWRITE_PROCEDURE_CONDITION_MUTATION$"):
            auto.render_auto(source, draft, prompt_version=held_draft._plan(source)["prompt_version"])
