"""Reproduce selection, publication checks and media repair from a saved ordinal response."""
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, phrase_edit, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import (
    HELD_EDIT_PROFILE, HELD_FEEDBACK_PROFILE, HELD_PASSAGE_FORMAT, HELD_PATCH_PROFILE,
    HELD_REWRITE_PROFILE as PROFILE, PUBLISHED_FEEDBACK_PROFILE, PUBLISHED_PASSAGE_FORMAT, PUBLISHED_REWRITE_PROFILE,
)
from autodata_ingestion.authored_procedure_scope import require_authored_procedure_scope
from autodata_ingestion.held_rewrite import _matches_binding, _rejected_edit_plan, schedule_held_rewrite
from autodata_ingestion.published_media_repair import repair_published_media
from autodata_ingestion.retained_inline_article_links import INLINE_LINKS_FIELD
from autodata_ingestion.workshop_quality import assess_workshop_revision, require_workshop_revision
from lifecycle_support import fresh_database, runtime
from test_held_rewrite import _held
from test_procedure_rewrite_full import Draft, document
from test_published_media_repair import _fixture
from test_source_revision_reprojection import all_rows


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


def test_held_prompt_guides_only_editable_phrases_and_preserves_the_original_slots():
    source = document(
        "The panel displays “Service mode available” during diagnostics.",
        "The switch labeled 'Ventilation override' controls the fan.",
        "Inspect the seal. Inspect the seal.", "Seal Removal", "Removal",
        "Tighten the bolts to 25 Nm.", "Remove the 2 clips holding the cable.",
    )
    before = deepcopy(source)
    old = held_draft.build_held_prompt(source, phrase_guidance=False)
    assert sha256(old.encode()).hexdigest() == "0fe9a8a667149af35976facf5c7364a425b0d4397a9d6bb267b94912502f0de3"
    legacy = json.loads(old)
    assert all("avoid" not in passage for passage in legacy["passages"])
    current = held_draft.build_held_prompt(source)
    assert current == rewrite.build_rewrite_prompt(source, context={}, profile_version=PROFILE)
    guided = json.loads(current)
    assert any("three distinct alternatives" in rule.lower() for rule in guided["rules"])
    assert guided["response_shape"] == legacy["response_shape"]
    assert [row.pop("avoid") for row in guided["passages"]] == [
        ["displays during diagnostics", "panel displays during", "the panel displays"],
        ["controls the fan", "labeled controls the", "switch labeled controls", "the switch labeled"],
        ["inspect the seal", "seal inspect the", "the seal inspect"],
        ["seal removal"], ["removal"],
        ["holding the cable", "remove the holding", "the holding the"],
    ]
    assert guided["passages"] == legacy["passages"]
    assert source == before
    for saved in (old, current):
        assert auto._auto_prompt_version(
            source, context={}, prompt_hash=sha256(saved.encode()).hexdigest(), profile_version=PROFILE,
        ) == legacy["prompt_version"]


def test_large_held_prompt_drops_optional_guidance_before_the_utf8_limit(monkeypatch):
    text = "Inspect the coupé’s door seals for signs of wear or damage."
    source = document(*([text] * 725))
    with monkeypatch.context() as expanded:
        expanded.setattr(auto, "_MAX_PROMPT_BYTES", 400 * 1024)
        guided = held_draft.build_held_prompt(source)
    assert len(guided) < 200 * 1024 < len(guided.encode())
    prompt = held_draft.build_held_prompt(source)
    assert prompt == held_draft.build_held_prompt(source, phrase_guidance=False)
    assert len(prompt.encode()) <= 200 * 1024
    assert len(json.loads(prompt)["passages"]) == len(source["blocks"])
    assert auto._auto_prompt_version(
        source, context={}, prompt_hash=sha256(prompt.encode()).hexdigest(), profile_version=PROFILE,
    ) == json.loads(prompt)["prompt_version"]


def test_new_held_draft_rejects_oversize_before_reservation(runtime, monkeypatch):
    arguments = _held(runtime, kind="second")
    before = all_rows(runtime.repo)
    monkeypatch.setattr(held_draft, "build_held_prompt", lambda *args, **kwargs: "é" * (101 * 1024))
    for apply in (False, True):
        with pytest.raises(ValueError, match="^REWRITE_INPUT_LIMIT$"):
            schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=apply)
        assert all_rows(runtime.repo) == before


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
    assert prompt["passages"][0]["avoid"] == ["before fitting the", "fitting the cover", "the cover consult"]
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


def test_pooled_patch_removes_an_overlap_with_a_different_source_step():
    source = document("Remove the cover from the pump.", "Keep the cover off the pump.")
    old = deepcopy(source)
    old["blocks"][0]["text"] = "Take the cover off the pump."
    old["blocks"][1]["text"] = "Leave the pump uncovered."
    old["blocks"].insert(0, {
        "block_id": "full-prose:introduction:example", "type": "paragraph", "text": "Pump cover removal.",
    })
    patch = held_draft.publication_patch_plan(source, old, {}, publication_scope=True)
    assert patch["targets"] == ["/blocks/0/text"]
    choices = {"rewrites": [{"slot": 1, "candidates": [
        "Install the cover on the pump.", "Take the pump cover off.", "Take the pump cover off!",
    ]}]}
    options = {"published_labels": {}, "publication_scope": True}
    before = deepcopy((source, patch, choices))
    legacy = held_draft.build_patch_prompt(source, patch, **options)
    assert sha256(legacy.encode()).hexdigest() == "0d9d523f0e29d7f87ef06cd6df20bf260839e917fbedf90c75052d354f503252"
    assert json.loads(legacy)["passages"][0]["avoid"] == []
    assert held_draft.resolve_patch(source, choices, patch, **options) == patch["draft"]
    old_score = assess_workshop_revision(source, old, uuid4())
    assert (old_score["new_phrases"], old_score["phrases"]) == (3, 6)

    prompt = json.loads(held_draft.build_patch_prompt(source, patch, pooled=True, **options))
    assert prompt["response_shape"] == json.loads(legacy)["response_shape"]
    assert prompt["passages"][0]["avoid"] == ["cover off the", "off the pump", "the cover off"]
    chosen = held_draft.resolve_patch(source, choices, patch, pooled=True, **options)
    assert (source, patch, choices) == before
    assert [row["text"] for row in chosen["replacements"]] == ["Take the pump cover off.", "Leave the pump uncovered."]
    render_options = {"profile_version": PUBLISHED_REWRITE_PROFILE, "prompt_version": prompt["prompt_version"]}
    candidate = auto.render_auto(source, chosen, **render_options)
    validation = auto.validate_auto(source, candidate, response=chosen, **render_options)
    assert validation.passed
    require_authored_procedure_scope(source, candidate, rewritten_paths=validation.report["changed_prose_slots"])
    score = require_workshop_revision(source, candidate, uuid4())
    assert (score["new_phrases"], score["phrases"]) == (5, 5)


def _shared_phrases():
    source = document(
        "Remove the cover from the pump.", "Remove the cover from the pump.", "Keep the cover off the pump.",
    )
    old = deepcopy(source)
    for block in old["blocks"][:2]:
        block["text"] = "Take the cover off the pump."
    old["blocks"][2]["text"] = "Leave the pump uncovered."
    old["blocks"].insert(0, {
        "block_id": "full-prose:introduction:fixture", "type": "paragraph", "text": "Pump cover removal.",
    })
    return source, old


@pytest.mark.parametrize("profile,key,format_name,original_hash", [
    (PUBLISHED_REWRITE_PROFILE, "publication_patch", PUBLISHED_PASSAGE_FORMAT,
     "ba930fc5e5aeafa3d7658795992e8c7fb517d4ecc0d3dbba8e45bcd283403f6a"),
    (HELD_PATCH_PROFILE, "patch", HELD_PASSAGE_FORMAT,
     "c0737da9a2c3225bb4743f8ea2d354f68bed05c4e18af68b845183c56e648007"),
])
def test_shared_phrases_can_be_recast_together_only_for_new_jobs(profile, key, format_name, original_hash):
    source, old = _shared_phrases()
    patch = held_draft.publication_patch_plan(source, old, {}, publication_scope=True)
    assert patch["targets"] == ["/blocks/0/text", "/blocks/1/text"]
    marker = {key: patch, "draft_format": format_name, "link_labels": {}}
    choices = {"rewrites": [
        {"slot": slot, "candidates": [
            "Install the pump cover.", "Fit the cover on the pump.", "Take the pump cover off.",
        ]} for slot in (1, 2)
    ]}
    before = deepcopy((source, marker, choices))
    legacy = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
    prompt = rewrite.build_rewrite_prompt(source, context=legacy, profile_version=profile)
    assert sha256(prompt.encode()).hexdigest() == original_hash
    assert rewrite.resolve_rewrite_response(source, choices, profile, legacy) == patch["draft"]
    # Each change alone shortens the draft and leaves all three shared phrases.
    for index in (None, 0, 1):
        partial_draft = deepcopy(old)
        if index is not None:
            partial_draft["blocks"][index + 1]["text"] = "Take the pump cover off."
        score = assess_workshop_revision(source, partial_draft, uuid4())
        assert (score["new_phrases"], score["phrases"]) == ((7, 10) if index is None else (6, 9))

    current = {**marker, key: held_draft.bind_selection(patch)}
    context = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": current}, None)
    prompt = rewrite.build_rewrite_prompt(source, context=context, profile_version=profile)
    replay = partial(auto._auto_prompt_version, source, context=context, profile_version=profile)
    assert replay(prompt_hash=original_hash) is None
    version = replay(prompt_hash=sha256(prompt.encode()).hexdigest())
    assert version == json.loads(prompt)["prompt_version"]
    chosen = rewrite.resolve_rewrite_response(source, choices, profile, context)
    assert [row["text"] for row in chosen["replacements"]] == [
        "Take the pump cover off.", "Take the pump cover off.", "Leave the pump uncovered.",
    ]
    candidate = auto.render_auto(source, chosen, profile_version=profile, prompt_version=version)
    validation = auto.validate_auto(source, candidate, response=chosen, profile_version=profile, prompt_version=version)
    assert validation.passed
    require_authored_procedure_scope(source, candidate, rewritten_paths=validation.report["changed_prose_slots"])
    score = require_workshop_revision(source, candidate, uuid4())
    assert (score["new_phrases"], score["phrases"]) == (8, 8)
    assert (source, marker, choices) == before


def test_replay_accepts_earlier_patch_shape_but_rejects_unknown_selectors():
    from autodata_ingestion import published_rewrite

    source, old = _shared_phrases()
    article = {
        "current_source_revision_id": uuid4(), "current_job_id": uuid4(), "current_canonical_revision_id": uuid4(),
        "target_rewrite_profile_version": PROFILE,
    }
    row = {
        "normalized_source_document": source, "canonical_document": old, "link_labels": {}, "links": [], "inline": [],
        "source_observation_id": uuid4(), "normalized_source_hash": "a" * 64, "rewrite_result_hash": "b" * 64,
        "review_status": "UNREVIEWED",
    }
    marker = published_rewrite._binding(article, row, 1, draft_format=PUBLISHED_PASSAGE_FORMAT)
    patch = marker["publication_patch"]
    assert patch["selection"] == "shared-phrases-v1"
    legacy = {key: patch[key] for key in ("draft", "targets")}

    def check(saved, expected):
        published = {**marker, "publication_patch": saved}
        job = {"request_generation": 2, "checkpoint": {"source_bound_rewrite": published}}
        assert published_rewrite._matches_replacement(article, row, job) is expected
        held = {"draft_format": HELD_PASSAGE_FORMAT, "patch": saved}
        job = {"rewrite_profile_version": HELD_PATCH_PROFILE, "checkpoint": {"source_bound_rewrite": held}}
        assert _matches_binding(job, {"patch": patch}) is expected

    check(patch, True)
    check(legacy, True)
    for draft_format in (None, "published-passages-v1", "published-passages-v2"):
        obsolete = dict(marker)
        if draft_format is None:
            del obsolete["draft_format"]
        else:
            obsolete["draft_format"] = draft_format
        job = {"request_generation": 2, "checkpoint": {"source_bound_rewrite": obsolete}}
        assert not published_rewrite._matches_replacement(article, row, job)
    check({**legacy, "targets": legacy["targets"][:1]}, False)
    for invalid in ({**legacy, "selection": None}, {**patch, "selection": "future"}, {**patch, "extra": True}):
        check(invalid, False)
        with pytest.raises(ValueError, match="^HELD_PATCH_INVALID$"):
            held_draft.build_patch_prompt(source, invalid, pooled=True)


@pytest.mark.parametrize("format_fields", [{}, {"draft_format": "held-passages-v2"}])
def test_legacy_held_formats_require_unmarked_selection(format_fields):
    source, old = _shared_phrases()
    legacy = held_draft.publication_patch_plan(source, old, {}, publication_scope=True)
    patch = held_draft.bind_selection(legacy)
    marker = {**format_fields, "patch": legacy}
    job = {"rewrite_profile_version": HELD_PATCH_PROFILE, "checkpoint": {"source_bound_rewrite": marker}}
    assert _matches_binding(job, {"patch": patch})
    marker["patch"] = patch
    assert not _matches_binding(job, {"patch": patch})


def test_pooled_patch_keeps_the_incumbent_on_ties_and_ignores_rejected_actions():
    source = document("Inspect the seal for cracks.")
    patch = held_draft.patch_plan(source, _reply(["Check the seal for cracks."] * 3))
    choices = {"rewrites": [{"slot": 1, "candidates": [
        "Remove the seal.", "Install the seal.", "Check the seal for cracks!",
    ]}]}
    old = json.loads(held_draft.build_patch_prompt(source, patch, publication_scope=True))
    new = json.loads(held_draft.build_patch_prompt(source, patch, publication_scope=True, pooled=True))
    assert old["passages"] == new["passages"] and old["rules"] != new["rules"]
    assert held_draft.resolve_patch(source, choices, patch, publication_scope=True, pooled=True) == patch["draft"]


@pytest.mark.parametrize("components,pumps,guard,recast", [
    (False, False, "full-prose-auto-prompt-v67", auto.recast_short_procedure),
    (True, False, "full-prose-auto-prompt-v72", partial(auto.recast_component_action, pump_actions=False)),
    (True, True, "full-prose-auto-prompt-v76", auto.recast_component_action),
])
def test_fixed_component_rows_follow_the_saved_ordinal_and_patch_prompts(components, pumps, guard, recast):
    first = "Remove the bolts and the fuel pump screen and feed tube."
    second = "Remove the bolts and the fluid pump screen and return tube."
    source = document(first, second, "Inspect the pump seal for cracks.")
    raw = _reply(["Check the pump seal for cracks."] * 3)
    prompt = held_draft.build_held_prompt(
        source, component_actions=components, pump_actions=pumps, phrase_guidance=False,
    )
    historical = {
        "full-prose-auto-prompt-v67": "4e3bfc59e68dadeda6905ea386710e036e7c84cd8111e0967da3b798ea71b5dc",
        "full-prose-auto-prompt-v72": "6a3a54bc4f33f6f888a1fb91bd8564bc36ac695e92ccd19df400d251796114c7",
        "full-prose-auto-prompt-v76": "57e421b0a7254e2f5a08ef431b49d512ef4ca7b9add1852f65820c7e73d5efe8",
    }
    assert sha256(prompt.encode()).hexdigest() == historical[guard]
    assert all("avoid" not in row for row in json.loads(prompt)["passages"])
    version = auto._auto_prompt_version(
        source, context={}, prompt_hash=sha256(prompt.encode()).hexdigest(), profile_version=PROFILE,
    )
    assert version == guard
    options = {"prompt_version": version, "profile_version": PROFILE}
    candidate = auto.render_auto(source, raw, **options)
    assert auto.validate_auto(source, candidate, response=raw, **options).passed
    assert candidate["blocks"][1]["text"] == recast(first)
    if pumps:
        current = held_draft.build_held_prompt(source)
        [passage] = json.loads(current)["passages"]
        assert passage["source"] == source["blocks"][2]["text"] and passage["avoid"]
        assert auto._auto_prompt_version(
            source, context={}, prompt_hash=sha256(current.encode()).hexdigest(), profile_version=PROFILE,
        ) == guard
        assert _run(source, raw)[0].document == candidate
    patch = held_draft.patch_plan(source, raw, prompt_version=version)
    assert patch["targets"] == ["/blocks/2/text"]
    choices = {"rewrites": [{"slot": 1, "candidates": ["Check for cracks in the seal of the pump."] * 3}]}
    for labels in (None, {}):
        settings = {"published_labels": labels, "publication_scope": True, "pooled": True}
        prompt = json.loads(held_draft.build_patch_prompt(source, patch, **settings))
        assert prompt["prompt_version"] == version
        resolved = held_draft.resolve_patch(source, choices, patch, **settings)
        assert [row["text"] for row in resolved["replacements"]] == [
            recast(first), recast(second), "Check for cracks in the seal of the pump.",
        ]
    other = partial(auto.recast_component_action, pump_actions=not pumps)
    patch["draft"]["replacements"][0]["text"] = other(first)
    with pytest.raises(ValueError, match="HELD_PATCH_INVALID"):
        held_draft.build_patch_prompt(source, patch)


def test_published_patch_rechecks_fixed_wording_without_changing_historical_bindings():
    from autodata_ingestion.workshop_quality import fixed_wording_below_minimum

    step = "Remove the bolts and the fuel pump screen and feed tube."
    source = document(step, "Inspect the seal for cracks.", "Remove the cover from the pump.")
    raw = _reply(["Check the seal for cracks."] * 3, ["Take the pump cover off."] * 3)
    version = auto._SHORT_ACTION_PROMPT_VERSION
    old = auto.render_auto(source, raw, prompt_version=version, profile_version=PROFILE)
    original = held_draft.patch_plan(source, raw, prompt_version=version)
    historical = held_draft.publication_patch_plan(source, old, {}, saved_patch=original)
    current = held_draft.publication_patch_plan(source, old, {})
    assert historical == original and historical["targets"] == current["targets"] == ["/blocks/1/text"]
    for patch, blocked in ((historical, True), (current, False)):
        plan = held_draft._patch_plan(source, {}, patch)
        assert fixed_wording_below_minimum(source, plan["slots"], {}) is blocked
        assert held_draft.publication_patch_plan(source, old, {}, saved_patch=patch) == patch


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


def _midpoint_instructions():
    limits = "between the maximum-full point and the minimum allowable level"
    return [
        f"If the brake fluid level is midway {limits}, no brake fluid needs to be removed before proceeding.",
        f"If the brake fluid level is higher than midway {limits}, remove brake fluid to the midway point before proceeding.",
    ]


@pytest.mark.parametrize("reservoir_first,expected_hash", [
    (True, "24668e24d3449577115c88d0e939aefa443ca588f60938f41355420f437d00fb"),
    (False, "17fea4f12c3fb2264da49ab542b4acdf0b8ed873a7326b98f85c3c114495901d"),
])
def test_mixed_brake_feedback_keeps_the_original_midpoint_hash(reservoir_first, expected_hash):
    from autodata_ingestion.article_lifecycle_types import digest_json
    from autodata_ingestion.bankone_brake_recovery import brake_level_alternatives
    from test_procedure_rewrite_recovery import _reservoir_filling_draft

    reservoir, _ = _reservoir_filling_draft("brake", "brake")
    instruction = reservoir["blocks"][0]["items"][0]
    levels = _midpoint_instructions()
    source = document(instruction, *levels) if reservoir_first else document(*levels, instruction)
    paths = [f"/blocks/{index}/text" for index in range(3)]
    reservoir_path = paths[0] if reservoir_first else paths[-1]
    for targets in (paths, list(reversed(paths))):
        choices = brake_level_alternatives(source, iter(targets))
        assert digest_json(choices) == expected_hash
        assert list(choices) == [path for path in targets if path != reservoir_path]


def test_brake_level_feedback_binds_reviewed_choices_to_exact_qualified_targets():
    from autodata_ingestion.article_lifecycle_types import digest_json
    from autodata_ingestion.bankone_brake_recovery import brake_level_alternatives, recast_brake_passage
    from autodata_ingestion.procedure_rewrite_fidelity import brake_fluid_level_facts

    originals = _midpoint_instructions()
    source = document(*originals, "Inspect the seal for damage.")
    old = [recast_brake_passage(text, "REWRITE_ACTION_MUTATION") for text in originals]
    patch = held_draft.patch_plan(source, _reply(*([text] * 3 for text in old), ["Check for damage at the seal."] * 3))
    targets = patch["targets"]
    assert targets == ["/blocks/0/text", "/blocks/1/text"]
    reply = {"rewrites": _reply(*([text] * 3 for text in old))["rewrites"]}
    prior = phrase_edit.feedback_plan(source, patch["draft"], reply, {"publication_patch": patch}, labels={})
    marker = {"publication_patch": prior, "link_labels": {}, "draft_format": PUBLISHED_PASSAGE_FORMAT}
    profile = PUBLISHED_FEEDBACK_PROFILE
    legacy = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
    original_prompt = rewrite.build_rewrite_prompt(source, context=legacy, profile_version=profile)
    assert rewrite.resolve_rewrite_response(source, reply, profile, legacy) == patch["draft"]

    choices = brake_level_alternatives(source, targets)
    assert list(choices) == targets
    assert brake_level_alternatives(source, targets[:1]) == {targets[0]: choices[targets[0]]}
    marker["brake_level_hash"] = digest_json(choices)
    context = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
    saved = deepcopy((marker, reply))
    result = rewrite.rewrite_ordered_document(source, context=context, profile_version=profile, client=Draft(reply))
    assert result.error_code is None and result.raw_response == reply
    assert (marker, reply) == saved
    assert sha256(original_prompt.encode()).hexdigest() == "840fd4ce7f26c5c1384a79a9e0df5455e05bf6b9c5196d2702f37b654866099b"
    assert result.prompt_hash == "0e366199a62d12caf976b0d02a318d9766f51ec7ce92ab4c48cefa709f384340"
    assert auto._auto_prompt_version(source, context=legacy, profile_version=profile, prompt_hash=result.prompt_hash) is None
    expanded = rewrite.resolve_rewrite_response(source, reply, profile, context)
    replacements = expanded["replacements"]
    assert [row["text"] for row in replacements[:2]] == list(choices.values())
    assert replacements[-1] == patch["draft"]["replacements"][-1]
    require_workshop_revision(source, result.document, uuid4())
    for original, alternative in zip(originals, choices.values(), strict=True):
        assert brake_fluid_level_facts(original) == brake_fluid_level_facts(alternative)
        for wrong in (alternative.replace("before proceeding", "after proceeding"),
                      alternative.replace("maximum-full", "maximum-fill"), alternative + " Drain the reservoir."):
            assert brake_fluid_level_facts(wrong) is None
    swapped = deepcopy(expanded)
    swapped["replacements"][0]["text"] = choices[targets[1]]
    assert auto.failed_rewrite_passages(source, swapped, prompt_version=json.loads(original_prompt)["prompt_version"])
    with pytest.raises(ValueError, match="PUBLISHED_REWRITE_STALE"):
        rewrite.resolve_rewrite_response(source, reply, profile, {**context, "brake_level_hash": "0" * 64})
    with pytest.raises(ValueError):
        rewrite.resolve_rewrite_response(source, {"rewrites": reply["rewrites"][:1]}, profile, context)
    for invalid in (originals[0].replace("brake fluid", "clutch fluid"), originals[1] + " Check the cap.",
                    originals[0].replace("maximum-full", "maximum-fill"), originals[1].replace("higher", "lower")):
        assert not brake_level_alternatives(document(invalid), targets[:1])


@pytest.mark.parametrize(("profile", "previous_hash"), [
    (PUBLISHED_FEEDBACK_PROFILE, "2076452204db6125e1d23b07b42c7a9c2edb0856981060bd44dedf80cb126180"),
    (HELD_FEEDBACK_PROFILE, "24c3594892e1dd29bcd41cc28626c6e5ec16418f4b2d26bb641a1ac19731b23f"),
], ids=["published", "held"])
def test_feedback_replays_original_checks_and_guides_rejected_actions_and_qualifiers(profile, previous_hash, monkeypatch):
    source = document("Inspect the seal for cracks.")
    patch = held_draft.patch_plan(source, _reply(["Check the seal for cracks."] * 3))
    reply = {"rewrites": [{"slot": 1, "candidates": [
        "Check the seal for corrosion.", "Remove the seal.", "Check the seal for cracks.",
    ]}]}
    published = profile == PUBLISHED_FEEDBACK_PROFILE
    key = "publication_patch" if published else "patch"
    feedback = phrase_edit.feedback_plan(source, patch["draft"], reply, {key: patch}, labels={} if published else None)
    assert feedback["feedback"] == {"/blocks/0/text": ["REWRITE_ACTION_MUTATION", "REWRITE_QUALIFIER_MUTATION"]}
    marker = {key: feedback, "draft_format": PUBLISHED_PASSAGE_FORMAT if published else HELD_PASSAGE_FORMAT}
    if published:
        marker["link_labels"] = {}
    context = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
    prompt = rewrite.build_rewrite_prompt(source, context=context, profile_version=profile)
    current = json.loads(prompt)
    [passage] = current["passages"]
    checks = passage["previous_checks"]
    assert len(checks) == 2
    assert any("original action verbs" in check for check in checks)
    assert any("inspection" in check and "condition" in check for check in checks)
    assert "corrosion" not in prompt and "Remove the seal." not in prompt
    assert rewrite.resolve_rewrite_response(source, reply, profile, context) == patch["draft"]

    replay = partial(auto._auto_prompt_version, source, context=context, profile_version=profile)
    assert replay(prompt_hash=previous_hash) == current["prompt_version"]
    assert replay(prompt_hash=sha256(prompt.encode()).hexdigest()) == current["prompt_version"]
    partial_context = {**context, "feedback": {"/blocks/0/text": ["REWRITE_ACTION_MUTATION"]}}
    partial_prompt = rewrite.build_rewrite_prompt(source, context=partial_context, profile_version=profile)
    assert replay(prompt_hash=sha256(partial_prompt.encode()).hexdigest()) is None
    hazards = {**context, "feedback": {"/blocks/0/text": ["REWRITE_SAFETY_MUTATION", "REWRITE_TECHNICAL_MUTATION"]}}
    hazard_prompt = rewrite.build_rewrite_prompt(source, context=hazards, profile_version=profile)
    [hazard_passage] = json.loads(hazard_prompt)["passages"]
    guidance = hazard_passage["previous_checks"]
    assert len(guidance) == 2
    assert any("prerequisite" in check and "warning" in check for check in guidance)
    assert any("literals" in check and "order" in check for check in guidance)
    assert replay(prompt_hash=sha256(hazard_prompt.encode()).hexdigest()) is None
    neutral = {**context, "feedback": {"/blocks/0/text": []}}
    baseline = rewrite.build_rewrite_prompt(source, context=neutral, profile_version=profile)
    assert sha256(baseline.encode()).hexdigest() == previous_hash

    monkeypatch.setattr(auto, "_MAX_PROMPT_BYTES", len(prompt.encode()) - 1)
    bounded = rewrite.build_rewrite_prompt(source, context=context, profile_version=profile)
    assert sha256(bounded.encode()).hexdigest() == previous_hash


def test_action_and_qualifier_feedback_does_not_change_the_earlier_rejection_prompt():
    source = document("Inspect the seal for cracks.")
    patch = held_draft.patch_plan(source, _reply(["Check the seal for cracks."] * 3))
    marker = {
        "patch": patch, "draft_format": HELD_PASSAGE_FORMAT, "rejected_paths": patch["targets"],
        "rejection_codes": {"/blocks/0/text": ["REWRITE_ACTION_MUTATION", "REWRITE_QUALIFIER_MUTATION"]},
    }
    context = rewrite.rewrite_prompt_context(HELD_EDIT_PROFILE, {"source_bound_rewrite": marker}, None)
    prompt = rewrite.build_rewrite_prompt(source, context=context, profile_version=HELD_EDIT_PROFILE)
    assert sha256(prompt.encode()).hexdigest() == "ef73efea1a7a9eccdb8553e24a3c0cddabc4a07a597d4b9fec1bea053028b6f1"


def test_held_edit_combines_failed_actions_and_required_wording_edits_in_source_order():
    source = document("Inspect the seal for cracks.", "Tighten the bolts to 25 Nm.", "Remove the cover from the pump.")
    draft = held_draft.patch_plan(source, _reply(
        ["Check the seal for cracks."] * 3, ["Remove the cover from the pump."] * 3,
    ))["draft"]
    repeated, rejected = "/blocks/0/text", "/blocks/2/text"
    marker = {
        "draft_format": HELD_PASSAGE_FORMAT,
        **_rejected_edit_plan(source, draft, {rejected}, {rejected: {"REWRITE_ACTION_MUTATION"}}),
    }
    assert marker["patch"]["targets"] == [repeated, rejected]
    assert marker["wording_paths"] == [repeated]
    assert marker["rejected_paths"] == [rejected]
    assert marker["rejection_codes"] == {rejected: ["REWRITE_ACTION_MUTATION"]}
    checkpoint = {"source_bound_rewrite": marker}
    context = rewrite.rewrite_prompt_context(HELD_EDIT_PROFILE, checkpoint, None)
    prompt = json.loads(rewrite.build_rewrite_prompt(source, context=context, profile_version=HELD_EDIT_PROFILE))
    assert [p["source"] for p in prompt["passages"]] == [source["blocks"][i]["text"] for i in (0, 2)]
    assert "repeated" in prompt["passages"][0]["previous_checks"][0]
    assert "action" in prompt["passages"][1]["previous_checks"][0]
    assert all("draft" not in passage for passage in prompt["passages"])
    choices = _reply(["Check for cracks in the seal."] * 3, ["Take the pump cover off."] * 3)
    del choices["introduction"]
    result = rewrite.rewrite_ordered_document(
        source, client=Draft(choices), context=context, profile_version=HELD_EDIT_PROFILE,
    )
    assert result.error_code is None
    assert not require_workshop_revision(source, result.document, uuid4())["below_minimum"]
    assert result.document["blocks"][2]["text"] == "Tighten the bolts to 25 Nm."
    choices["rewrites"][1]["candidates"] = ["Install the cover on the pump."] * 3
    with pytest.raises(ValueError, match="REWRITE_UNCHANGED"):
        rewrite.resolve_rewrite_response(source, choices, HELD_EDIT_PROFILE, context)

    # Stored narrow edits must keep their ordinal response shape and original proof.
    job = {"rewrite_profile_version": HELD_EDIT_PROFILE, "checkpoint": checkpoint}
    assert _matches_binding(job, marker)
    narrow = deepcopy(marker)
    del narrow["wording_paths"]
    narrow["patch"]["targets"] = [rejected]
    checkpoint["source_bound_rewrite"] = narrow
    assert _matches_binding(job, marker)
    assert _matches_binding(job, {**marker, "patch": held_draft.bind_selection(marker["patch"])})
    old = rewrite.rewrite_prompt_context(HELD_EDIT_PROFILE, checkpoint, None)
    narrow_prompt = rewrite.build_rewrite_prompt(source, context=old, profile_version=HELD_EDIT_PROFILE)
    assert len(json.loads(narrow_prompt)["passages"]) == 1
    narrow["patch"]["targets"] = [repeated]
    assert not _matches_binding(job, marker)
    for altered in ([rejected], [repeated, repeated], [], ["/blocks/1/text"]):
        checkpoint["source_bound_rewrite"] = {**marker, "wording_paths": altered}
        assert not _matches_binding(job, marker)
        with pytest.raises(ValueError, match="HELD_PATCH_INVALID"):
            rewrite.rewrite_prompt_context(HELD_EDIT_PROFILE, checkpoint, None)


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


_REFERRAL = "Install the panel clip as described in Panel Clip Guide."


def _published_scope(wording, *, original="Panel Clip » Install — Panel Clip Guide"):
    source = document(original, "Inspect the seal for cracks.", "Remove the cover from the pump.")
    old = deepcopy(source)
    old["blocks"][0]["text"] = wording
    old["blocks"][1]["text"] = "Check the seal for cracks."
    old["blocks"][2]["text"] = "Take the cover off the pump."
    old["blocks"].insert(0, {
        "block_id": "full-prose:introduction:fixture", "type": "paragraph",
        "text": "Pump cover service includes checking the seal and fitting the panel clip.",
    })
    choices = _reply(
        ["Fit the panel clip.", "Install the clip for the panel.", "The panel clip must be installed."],
        ["Check for cracks in the seal."] * 3,
    )
    del choices["introduction"]
    return source, old, choices


def test_scoped_selection_skips_an_invented_location_and_checks_the_result_again():
    source, old, _ = _published_scope("Fit the panel clip.", original="Install the panel clip.")
    plan = held_draft._plan(source, {})
    path = "/blocks/1/text"
    changed = "Check for cracks in the seal near the pump."
    options = {"/blocks/0/text": ["Fit the panel clip."] * 2, path: [changed, "Check the seal for cracks."],
               "/blocks/2/text": ["Take the cover off the pump."] * 2}
    draft, invalid = held_draft._select(
        source, plan, old["blocks"][0]["text"], options, localize=True, publication_scope=True,
    )
    assert path not in invalid
    assert draft["replacements"][1]["text"] == "Check the seal for cracks."
    old["blocks"][2]["text"] = changed
    with pytest.raises(ValueError, match="REWRITE_DIRECTION_MUTATION"):
        require_authored_procedure_scope(source, old, rewritten_paths=[path])


def test_new_held_patch_preserves_referrals_and_replays_legacy_selection():
    source, old, choices = _published_scope(_REFERRAL)
    patch = held_draft.publication_patch_plan(source, old, {})
    marker = {"patch": patch}
    saved = rewrite.rewrite_prompt_context(HELD_PATCH_PROFILE, {"source_bound_rewrite": marker}, None)
    original = rewrite.build_rewrite_prompt(source, context=saved, profile_version=HELD_PATCH_PROFILE)
    assert saved == patch
    assert rewrite.resolve_rewrite_response(source, choices, HELD_PATCH_PROFILE, saved)["replacements"][0]["text"] != _REFERRAL
    marker["draft_format"] = "held-passages-v2"
    scoped = rewrite.rewrite_prompt_context(HELD_PATCH_PROFILE, {"source_bound_rewrite": marker}, None)
    updated = rewrite.build_rewrite_prompt(source, context=scoped, profile_version=HELD_PATCH_PROFILE)
    assert "procedure title" in json.loads(updated)["passages"][0]["scope"]
    assert original != updated
    result = rewrite.resolve_rewrite_response(source, choices, HELD_PATCH_PROFILE, scoped)
    assert result["replacements"][0]["text"] == _REFERRAL
    assert result["replacements"][1]["text"] == "Check for cracks in the seal."
    marker["draft_format"] = "unknown"
    with pytest.raises(ValueError, match="HELD_PATCH_INVALID"):
        rewrite.rewrite_prompt_context(HELD_PATCH_PROFILE, {"source_bound_rewrite": marker}, None)


def test_scoped_selection_preserves_a_valid_referral_when_all_alternatives_omit_it():
    source, old, choices = _published_scope(_REFERRAL)
    patch = held_draft.publication_patch_plan(source, old, {}, publication_scope=True)
    assert patch["targets"] == ["/blocks/0/text", "/blocks/1/text"]
    options = {"published_labels": {}, "publication_scope": True}
    prompt = json.loads(held_draft.build_patch_prompt(source, patch, **options))
    assert "procedure title" in prompt["passages"][0]["scope"]
    assert "scope" not in prompt["passages"][1]
    before = deepcopy((source, old, patch, choices))
    result = held_draft.resolve_patch(source, choices, patch, **options)
    assert (source, old, patch, choices) == before
    assert [row["text"] for row in result["replacements"]] == [
        _REFERRAL, "Check for cracks in the seal.", "Take the cover off the pump.",
    ]
    render_options = {"profile_version": PUBLISHED_REWRITE_PROFILE, "prompt_version": prompt["prompt_version"]}
    candidate = auto.render_auto(source, result, **render_options)
    validation = auto.validate_auto(source, candidate, response=result, **render_options)
    assert validation.passed
    require_authored_procedure_scope(source, candidate, rewritten_paths=validation.report["changed_prose_slots"])
    score = require_workshop_revision(source, candidate, uuid4())
    assert (score["new_phrases"], score["phrases"]) == (10, 11)


def test_scoped_selection_reopens_missing_referral_and_requires_a_valid_alternative():
    source, old, choices = _published_scope("Fit the panel clip.")
    legacy = held_draft.publication_patch_plan(source, old, {})
    assert legacy["targets"] == ["/blocks/1/text"]
    patch = held_draft.publication_patch_plan(source, old, {}, publication_scope=True)
    assert patch["targets"] == ["/blocks/0/text", "/blocks/1/text"]
    assert patch["draft"]["replacements"][0]["text"] == source["blocks"][0]["text"]
    options = {"published_labels": {}, "publication_scope": True}
    with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
        held_draft.resolve_patch(source, choices, patch, **options)
    before = deepcopy((source, choices, patch))
    localized, invalid = held_draft._select_patch(source, choices, patch, localize=True, **options)
    assert invalid == {"/blocks/0/text"}
    assert [row["text"] for row in localized["replacements"]] == [
        source["blocks"][0]["text"], "Check for cracks in the seal.", "Take the cover off the pump.",
    ]
    assert (source, choices, patch) == before
    choices["rewrites"][0]["candidates"][2] = _REFERRAL
    result = held_draft.resolve_patch(source, choices, patch, **options)
    assert result["replacements"][0]["text"] == _REFERRAL


def test_historical_publication_and_held_prompt_bytes_and_selection_are_preserved():
    source, old, choices = _published_scope(_REFERRAL)
    patch = held_draft.publication_patch_plan(source, old, {})
    published = held_draft.build_patch_prompt(source, patch, published_labels={})
    held = held_draft.build_patch_prompt(source, patch)
    # Byte hashes from before authored-scope selection. Stored attempts bind to the exact prompt.
    assert sha256(published.encode()).hexdigest() == "bcabddad0dad1ef1bdd5cf969b596797f9f1d0fa2df7406f193d3eda66b6fb43"
    assert sha256(held.encode()).hexdigest() == "67d236080a6aafaf9cc1b70572d71750276182355a99e8ace520019ab1d210cc"
    legacy = held_draft.resolve_patch(source, choices, patch, published_labels={})
    assert legacy["replacements"][0]["text"] == "Install the clip for the panel."
    assert legacy == held_draft.resolve_patch(source, choices, patch)
    assert published == held_draft.build_patch_prompt(source, patch, published_labels={}, publication_scope=False)
    assert published != held_draft.build_patch_prompt(source, patch, published_labels={}, publication_scope=True)


def test_publication_scope_binds_a_distinct_prompt_even_without_recognized_procedure_hints():
    source, _, context = _published_passages()
    patch = context["publication_patch"]
    labels = context["link_labels"]
    historical = held_draft.build_patch_prompt(source, patch, published_labels=labels)
    scoped = held_draft.build_patch_prompt(source, patch, published_labels=labels, publication_scope=True)
    assert json.loads(scoped)["passages"] == json.loads(historical)["passages"]
    assert scoped != historical
    correction = held_draft.build_patch_prompt(
        source, patch, published_labels=labels, publication_scope=True, profile_version="fixture-correction",
    )
    assert json.loads(correction) == {**json.loads(scoped), "profile_version": "fixture-correction"}


@pytest.mark.parametrize(("original", "prior", "incomplete", "hint"), [
    (
        "Remove the oil pan-to-bell housing bolt under the starter motor.",
        "Under the starter motor, remove the oil pan-to-bell housing bolt.",
        "Remove the fastener beneath the starter motor.", "oil pan-to-bell housing bolt",
    ),
    (
        "Remove the bolts and the lower RH secondary timing chain guide.",
        "Take out the bolts and remove the lower RH secondary timing chain guide.",
        "Remove the bolts and take off the lower right-hand secondary guide.", "complete guide name",
    ),
])
def test_service_scope_beats_wording_score_for_a_more_precise_prior_step(original, prior, incomplete, hint):
    source, old, choices = _published_scope(prior, original=original)
    patch = held_draft.publication_patch_plan(source, old, {}, publication_scope=True)
    choices["rewrites"][0]["candidates"] = [incomplete] * 3
    options = {"published_labels": {}, "publication_scope": True}
    prompt = json.loads(held_draft.build_patch_prompt(source, patch, **options))
    assert hint in prompt["passages"][0]["scope"]
    legacy = held_draft.resolve_patch(source, choices, patch, published_labels={})
    assert legacy["replacements"][0]["text"] == incomplete
    scoped = held_draft.resolve_patch(source, choices, patch, **options)
    assert scoped["replacements"][0]["text"] == prior
