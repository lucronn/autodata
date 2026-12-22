"""Originality checks run after the independent technical validators."""
from copy import deepcopy
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from autodata_ingestion import procedure_rewrite as rewrite
from autodata_ingestion import procedure_rewrite_auto as auto
from autodata_ingestion import workshop_quality as quality
from autodata_ingestion.article_lifecycle_types import PUBLISHED_REWRITE_PROFILE, SOURCE_BOUND_REWRITE_PROFILE
from autodata_ingestion.retained_held_patch import reviewed_labels
from autodata_ingestion.retained_inline_article_links import INLINE_LINKS_FIELD
from test_procedure_rewrite_full import Draft, document, response


def pair(shared=1, unformatted=1, total=10):
    source = document(*(["Inspect the housing."] * total))
    for block in source["blocks"][total - unformatted:]:
        block.update(type="break")
        del block["text"]
    draft = deepcopy(source)
    for block in draft["blocks"][shared:]:
        if block["type"] == "paragraph":
            block["text"] = "Check the housing."
    return source, draft


def test_thresholds_are_independent_and_inclusive():
    source, draft = pair(shared=1, unformatted=0)
    revision = uuid4()
    report = quality.require_workshop_revision(source, draft, revision)
    assert report["new_phrases"] == 9 and report["phrases"] == 10
    assert report["formatted"] == 10 and report["revision_id"] == str(revision)
    assert not report["below_minimum"]
    boundary = quality.require_workshop_revision(*pair(shared=0, unformatted=1), revision)
    assert boundary["formatted"] == 9 and boundary["blocks"] == 10
    for shared, unformatted, code in [(1, 1, quality.WORDING_LOW), (0, 2, quality.LAYOUT_LOW)]:
        with pytest.raises(quality.QualityHold, match=code) as caught:
            quality.require_workshop_revision(*pair(shared, unformatted), revision)
        assert caught.value.report["below_minimum"]
        assert "housing" not in json.dumps(caught.value.report)


def test_ordered_passage_hold_does_not_change_historical_scores_or_expose_text():
    source, draft = pair(shared=1, unformatted=0)
    revision = uuid4()
    original = quality.assess_workshop_revision(source, draft, revision)
    assert "passages_below_minimum" not in original and not original["below_minimum"]
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW) as caught:
        quality.require_workshop_revision(source, draft, revision, check_passages=True)
    report = caught.value.report
    assert report["new_phrases"] == 9 and report["phrases"] == 10 and report["below_minimum"]
    assert report["passages_below_minimum"] == ["/blocks/0/text"]
    assert "housing" not in json.dumps(report)
    draft["blocks"][0]["text"] = "Check the housing."
    passed = quality.require_workshop_revision(source, draft, revision, check_passages=True)
    assert passed["passages_below_minimum"] == [] and not passed["below_minimum"]


def test_ordered_passages_keep_table_locations_and_ignore_specs():
    source = document("Inspect the seal for cracks.", "Bolt torque: 24 N·m.")
    instruction = source["blocks"][0]
    source["blocks"][0] = {
        "block_id": "table", "type": "table", "source_order": 1, "evidence_ids": ["fixture"],
        "rows": [{"cells": [{"text": "", "blocks": [instruction]}]}],
    }
    draft = deepcopy(source)
    path = "/blocks/0/rows/0/cells/0/blocks/0/text"
    quality.full._set(draft, path, "Check the seal for cracks.")
    report = quality.assess_workshop_revision(source, draft, uuid4(), check_passages=True)
    assert report["passages_below_minimum"] == [path]
    quality.full._set(draft, path, "Check for cracks in the seal.")
    passed = quality.require_workshop_revision(source, draft, uuid4(), check_passages=True)
    assert passed["passages_below_minimum"] == []


def test_individual_passage_checks_keep_the_pooled_check_for_moved_phrases():
    source = document("Inspect the housing.", "Remove the cover.")
    draft = document("Remove the cover.", "Inspect the housing.")
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW) as caught:
        quality.require_workshop_revision(source, draft, uuid4(), check_passages=True)
    assert caught.value.report["passages_below_minimum"] == []
    assert caught.value.report["new_phrases"] == 0


def test_reopening_failed_passages_only_adds_wording_targets_when_even_perfect_edits_fall_short():
    # The two fixed rows have no local matches, but swap each other's wording.
    fixed = ("Inspect the housing.", "Remove the cover.")
    for free in (17, 18):
        texts = [*fixed, *(["Inspect the seal."] * free)]
        rows = response(*fixed[::-1], *texts[2:])["replacements"]
        reopening = {row["path"] for row in rows[2:]}
        original = deepcopy(rows)
        extra = quality.wording_correction_paths(document(*texts), rows, reopening=reopening)
        assert extra == ({"/blocks/0/text", "/blocks/1/text"} if free == 17 else set())
        assert rows == original
        assert quality.wording_correction_paths(document(*texts), rows) == {row["path"] for row in rows}


def test_intro_padding_case_punctuation_and_moved_text_do_not_earn_credit():
    source = document("Inspect the housing.", "Remove the cover.")
    draft = document("REMOVE the cover, carefully.", "Inspect THE housing!")
    draft["blocks"].insert(0, {"block_id": "full-prose:introduction:fixture", "type": "paragraph",
                               "text": "New summary words " * 100})
    report = quality.assess_workshop_revision(source, draft, uuid4())
    assert report["new_phrases"] == 0 and report["phrases"] == 2
    assert report["layout"] == ["summary", "reading", "reading"]
    assert report["blocks"] == 2


def test_short_commands_and_repeated_source_phrases_use_counts():
    source = document("Inspect housing.", "Inspect housing.", "Inspect housing.")
    draft = document("Inspect housing.", "Check housing.", "Check housing.")
    report = quality.assess_workshop_revision(source, draft, uuid4())
    assert (report["new_phrases"], report["phrases"]) == (2, 3)


def test_joint_selection_keeps_the_existing_draft_if_grouped_changes_tie():
    source = document(
        "Remove the cover from the pump.", "Remove the cover from the pump.",
        "Take the cover off.", "Inspect this pump cover.", "Inspect this pump cover.",
    )
    rows = response(
        "Take the cover off.", "Take the cover off.", "Remove the cover.",
        "Check the cover on this pump.", "Check the cover on this pump.",
    )["replacements"]
    # Two copies of two shared phrases or one shared phrase that occurs twice
    # both count as two matches under the actual publication rules.
    alternative = "Remove this pump cover."
    changes = [{**row, "text": alternative} for row in rows[:2]]
    approved = {
        row["path"]: {row["text"]: row, alternative: changed}
        for row, changed in zip(rows[:2], changes, strict=True)
    }
    for draft in (rows, [*changes, *rows[2:]]):
        assert quality.wording_overlaps(source, draft)[:2] == (6, 9)
    assert quality.select_pooled_wording(source, rows, approved, retained_labels={}, joint=True) == rows


def test_nested_editable_text_counts_but_protected_warning_and_literals_do_not():
    source = document("Never lift the vehicle by the axle.", "Grid")
    source["blocks"][1].update(type="table", rows=[[
        {"text": "", "blocks": [{"type": "ordered_list", "block_id": "nested",
                                 "source_order": 1, "evidence_ids": ["nested-fixture"],
                                 "items": ["Remove the 2 clips holding the cable."]}]}
    ]])
    draft = deepcopy(source)
    draft["blocks"][1]["rows"][0][0]["blocks"][0]["items"][0] = "Take off the 2 clips that hold the cable."
    report = quality.require_workshop_revision(source, draft, uuid4())
    assert report["new_phrases"] == report["phrases"] == 3
    assert report["layout"] == ["reading", "grid"]
    assert draft["blocks"][0] == source["blocks"][0]


@pytest.mark.parametrize("original, changed", [
    ("The panel displays “Service mode available” during diagnostics.",
     "During diagnostic activity, the panel shows “Service mode available”."),
    ("The button labeled 'Set cabin temperature' adjusts heating.",
     "Adjust heating with the button marked 'Set cabin temperature'."),
])
def test_protected_labels_leave_only_the_surrounding_prose_to_score(original, changed):
    source = document(original)
    report = quality.require_workshop_revision(source, document(changed), uuid4())
    assert report["phrases"] == report["new_phrases"] == 3
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW):
        quality.require_workshop_revision(source, document(original), uuid4())


@pytest.mark.parametrize("action, side, title_side", [
    ("Install", " - Right Side", " - Right Side"),
    ("Remove", " - Left Side", ""),
    ("Install", "", " - Right Side"),
])
def test_required_replacement_title_is_scored_separately_from_the_action(action, side, title_side):
    title = f"Rear Door Trim Plate Replacement{title_side}"
    original = f"Rear Door Trim Plate{side} (1) » {action} — {title}"
    rewritten = f"{action} the plate (1) for the rear door as directed in {title}."
    source = document(original)
    label_paths = {"paths": ["/blocks/0/text"], "rollout": {}}
    labels = reviewed_labels(source, label_paths)
    assert labels == {"/blocks/0/text": [title]}
    assert reviewed_labels(source, {"paths": label_paths["paths"]}) == {}
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW):
        quality.require_workshop_revision(source, document(rewritten), uuid4())
    report = quality.require_workshop_revision(
        source, document(rewritten), uuid4(), retained_labels=labels, check_passages=True,
    )
    assert report["passages_below_minimum"] == []
    assert report["phrases"] == report["new_phrases"] > 0
    assert quality.wording_overlaps(source, response(rewritten)["replacements"], retained_labels=labels) == (
        report["new_phrases"], report["phrases"], {},
    )
    copied = f"{action} the Rear Door Trim Plate{side} (1) per {title}."
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW):
        quality.require_workshop_revision(source, document(copied), uuid4(), retained_labels=labels)


@pytest.mark.parametrize("source_step, title, suffix", [
    ("Inspect — ", "Rear Door Trim Plate Replacement", ""),
    ("Remove — ", "Side Door Trim Plate Replacement", ""),
    ("Remove — ", "Rear Door Trim Plate Replacement - Left Side", ""),
    ("Install — ", "Rear Door Trim Plate Replacement. Save the clips", ""),
    ("Remove — ", "Rear Door Trim Plate Replacement", "s"),
    ("Remove — ", "Rear Door Trim Plate Replacement", ". See Rear Door Trim Plate Replacement"),
])
def test_unbound_or_duplicated_reference_does_not_exempt_prose(source_step, title, suffix):
    original = f"Rear Door Trim Plate - Right Side (1) » {source_step}{title}"
    draft = f"Detach the plate following {title}{suffix}."
    labels = reviewed_labels(document(original), {"paths": ["/blocks/0/text"], "rollout": {}})
    terms = labels.get("/blocks/0/text", ())
    assert quality._editable_words(original, draft, terms) == (quality._words(original), quality._words(draft))


def test_an_ordinary_quotation_cannot_mask_copied_prose():
    source = document("The bulletin describes this as “ready for the next step”.")
    draft = document("The report calls the status “ready for the next step”.")
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW):
        quality.require_workshop_revision(source, draft, uuid4())


def test_a_repeated_unbound_quotation_still_counts_as_copied_prose():
    source = document("The screen reads “Ready for service”. Record “Ready for service”.")
    draft = document("Write down “Ready for service” when the panel shows “Ready for service”.")
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW):
        quality.require_workshop_revision(source, draft, uuid4())


def test_an_authored_article_title_is_protected_only_in_its_bound_slot():
    title = "Tire and Wheel Removal and Installation"
    source = document(f"Before fitting the cover, consult {title}.")
    draft = document(f"Refer to {title} before installing the cover.")
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW):
        quality.require_workshop_revision(source, draft, uuid4())
    source[INLINE_LINKS_FIELD] = [{
        "block_id": "p0", "item_index": -1, "label": title, "label_sha256": sha256(title.encode()).hexdigest(),
        "authored_id_sha256": "a" * 64, "target_ref_sha256": "b" * 64,
    }]
    draft[INLINE_LINKS_FIELD] = deepcopy(source[INLINE_LINKS_FIELD])
    report = quality.require_workshop_revision(source, draft, uuid4())
    assert report["new_phrases"] == report["phrases"] == 3
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW):
        quality.require_workshop_revision(source, source, uuid4())


def test_unmeasurable_words_and_unmatched_blocks_cannot_be_published():
    source = document("Service data")
    source["blocks"][0]["type"] = "heading"
    with pytest.raises(quality.QualityHold, match=quality.WORDING_UNSCORABLE) as caught:
        quality.require_workshop_revision(source, source, uuid4())
    assert caught.value.report["phrases"] == 0
    with pytest.raises(ValueError, match="REWRITE_PROTECTED_MUTATION"):
        quality.require_workshop_revision(source, document(), uuid4())


@pytest.mark.parametrize("profile", [auto.PROFILE, SOURCE_BOUND_REWRITE_PROFILE])
def test_new_prose_guidance_preserves_saved_prompt_identity(profile):
    source = document("Inspect the housing.")
    base = auto._base_auto_prompt(source, context={}, profile_version=profile, include_unique_tokens=True)
    previous = auto._with_workshop_style(base)
    previous_originality = auto._with_workshop_style(base, originality=True)
    current = rewrite.build_rewrite_prompt(source, context={}, profile_version=profile)
    assert "90%" in current and len(current.encode()) < len(previous_originality.encode()) // 2
    assert json.loads(current)["slots"] == json.loads(base)["slots"]
    for text in (base, previous, previous_originality, current):
        assert auto._auto_prompt_version(
            source, context={}, prompt_hash=sha256(text.encode()).hexdigest(), profile_version=profile,
        ) == json.loads(base)["prompt_version"]


@pytest.mark.parametrize("profile", [auto.PROFILE, SOURCE_BOUND_REWRITE_PROFILE])
def test_first_draft_hints_match_scored_words_and_exclude_protected_slots(profile, monkeypatch):
    source = document(
        "Inspection", "Fuel pump", "Remove the 2 clips holding the cable.",
        "Never lift the vehicle by the axle.", "Tighten bolts to 20 Nm.", "25 Nm",
        "The panel displays “Service mode available” during diagnostics.",
        "Inspect the housing, cover, mounting bracket, oil seal and pump shaft for bending, cracks or "
        "other visible damage before fitting the new gasket.",
    )
    prompt = rewrite.build_rewrite_prompt(source, context={}, profile_version=profile)
    payload = json.loads(prompt)
    hints = payload["avoid_phrases_by_path"]
    assert set(hints) == {f"/blocks/{index}/text" for index in (0, 1, 2, 6, 7)}
    assert hints["/blocks/0/text"] == ["inspection"]
    assert hints["/blocks/1/text"] == ["fuel pump"]
    assert hints["/blocks/2/text"] == ["holding the cable", "remove the holding", "the holding the"]
    assert hints["/blocks/6/text"] == ["displays during diagnostics", "panel displays during", "the panel displays"]
    assert len(hints["/blocks/7/text"]) == 12
    assert any("short labels" in rule and "ordinary words" in rule for rule in payload["rules"])

    # A one-byte overflow drops only the optional phrase list and its instructions.
    monkeypatch.setattr(auto, "_MAX_PROMPT_BYTES", len(prompt.encode()) - 1)
    payload.pop("avoid_phrases_by_path")
    payload["rules"].remove(auto._PHRASE_GUIDANCE)
    assert json.loads(rewrite.build_rewrite_prompt(source, context={}, profile_version=profile)) == payload


@pytest.mark.parametrize("profile,prior_hash", [
    (auto.PROFILE, "dc08cbed8e1e745608410b78f4707867db2a961379b8088b140956310be10846"),
    (SOURCE_BOUND_REWRITE_PROFILE, "0f63961ac0a69fdf88bff21dfd90d4cce5cfc718101dadc439215b1fc7c9ce26"),
])
def test_first_draft_hints_preserve_pump_prompt_hashes_and_fixed_wording(profile, prior_hash):
    source = document("Remove the bolts and the fluid pump screen and return tube.", "Inspect hose.")
    prompt = rewrite.build_rewrite_prompt(source, context={}, profile_version=profile)
    assert json.loads(prompt)["avoid_phrases_by_path"] == {"/blocks/1/text": ["inspect hose"]}
    for digest in (prior_hash, sha256(prompt.encode()).hexdigest()):
        assert auto._auto_prompt_version(
            source, context={}, prompt_hash=digest, profile_version=profile,
        ) == "full-prose-auto-prompt-v76"


@pytest.mark.parametrize("profile", [auto.PROFILE, SOURCE_BOUND_REWRITE_PROFILE])
def test_workshop_examples_and_references_survive_a_complete_rewrite(profile):
    title = "Seal Replacement"
    source = document(
        "Inspect the seal for cracks.", "Remove the cover from the pump.",
        "Remove the 2 clips holding the cable.", "Inspect the seal shown in figure 2.",
        "Before fitting the cover, consult Seal Replacement.", "Tighten the bolts to 25 Nm.",
        "Figure 2. Position of the cable clip.",
    )
    source[INLINE_LINKS_FIELD] = [{
        "block_id": "p4", "item_index": -1, "label": title, "label_sha256": sha256(title.encode()).hexdigest(),
        "authored_id_sha256": "a" * 64, "target_ref_sha256": "b" * 64,
    }]
    image = {
        "block_id": "img", "source_order": 8, "type": "image", "alt": "Figure from page 4", "status": "available",
        "storage_key": "fixture", "content_sha256": "c" * 64, "evidence_ids": ["fixture-evidence"],
    }
    source["blocks"].append(image)
    before = deepcopy(source)
    payload = response(
        "Check for cracks in the seal.", "Take the cover off the pump.",
        "Take off the 2 clips that hold the cable.", "Check the seal in Fig. 2.",
        "Refer to Seal Replacement before installing the cover.", "Tighten the bolts to 25 Nm.",
        "Figure 2. Cable clip location.", introduction="Pump cover removal includes a check for seal damage.",
    )
    payload["replacements"][5].update(action="retain", reason="Keep the torque specification.")
    client = Draft(payload)
    result = rewrite.rewrite_ordered_document(source, client=client, context={}, profile_version=profile)
    assert result.error_code is None and client.calls == 1 and source == before
    assert client.prompt["technical_tokens_by_path"] == {
        "/blocks/2/text": ["2 clips"], "/blocks/3/text": ["2"], "/blocks/6/text": ["2"],
    }
    assert client.prompt["figure_references_by_path"] == {
        "/blocks/3/text": ["figure 2"], "/blocks/6/text": ["Figure 2"],
    }
    assert client.prompt["authored_link_labels_by_path"] == {"/blocks/4/text": [title]}
    assert all("seal" not in phrase for phrase in client.prompt["avoid_phrases_by_path"]["/blocks/4/text"])
    assert INLINE_LINKS_FIELD not in client.prompt["document"] and "b" * 64 not in json.dumps(client.prompt)
    assert result.document[INLINE_LINKS_FIELD] == source[INLINE_LINKS_FIELD]
    assert result.document["blocks"][-1] == {**image, "source_order": 9}
    report = quality.require_workshop_revision(source, result.document, uuid4())
    # The two words in the bound title are mandatory in both versions.
    assert report["new_phrases"] == report["phrases"] == 18
    assert report["formatted"] == report["blocks"] == 8

    payload["replacements"][4]["text"] = "Read the seal renewal procedure before installing the cover."
    result = rewrite.rewrite_ordered_document(source, client=Draft(payload), context={}, profile_version=profile)
    assert result.error_code == "REWRITE_INLINE_ARTICLE_LINK_MUTATION" and result.document == source


@pytest.mark.parametrize("profile", [auto.PROFILE, SOURCE_BOUND_REWRITE_PROFILE, PUBLISHED_REWRITE_PROFILE])
def test_figure_punctuation_guidance_preserves_numeric_tokens_and_prior_prompts(profile, monkeypatch):
    source = document("Check the pump harness routing in Figure 7.")
    context = {"link_labels": {}} if profile == PUBLISHED_REWRITE_PROFILE else {}
    prompt = rewrite.build_rewrite_prompt(source, context=context, profile_version=profile)
    instructions = json.loads(prompt)
    assert instructions["technical_tokens_by_path"] == {"/blocks/0/text": ["7"]}
    assert instructions["figure_references_by_path"] == {"/blocks/0/text": ["Figure 7"]}
    assert any("punctuation immediately after" in rule for rule in instructions["rules"])

    base = auto._base_auto_prompt(source, context=context, profile_version=profile, include_unique_tokens=True)
    assert any("descriptive sentence" in rule and "three ordinary words" in rule for rule in instructions["rules"])
    assert instructions["actions_by_path"] == {"/blocks/0/text": ["inspect"]}
    assert ("avoid_phrases_by_path" in instructions) == (profile != PUBLISHED_REWRITE_PROFILE)
    actions = auto._workshop_prompt(base)
    checked = auto._workshop_prompt(base, action_hints=False)
    punctuated = auto._workshop_prompt(base, draft_check=False, action_hints=False)
    prior = auto._workshop_prompt(base, figure_punctuation=False, draft_check=False, action_hints=False)
    assert prior != punctuated != checked != prompt
    for saved in (prior, punctuated, checked, actions, prompt):
        with monkeypatch.context() as limited:
            limited.setattr(auto, "_MAX_PROMPT_BYTES", len(saved.encode()))
            assert rewrite.build_rewrite_prompt(source, context=context, profile_version=profile) == saved
        assert auto._auto_prompt_version(
            source, context=context, prompt_hash=sha256(saved.encode()).hexdigest(), profile_version=profile,
        ) == instructions["prompt_version"]

    payload = response("Inspect how the harness for the pump is routed in Fig. 7.")
    result = rewrite.rewrite_ordered_document(source, client=Draft(payload), context=context, profile_version=profile)
    assert result.error_code is None
    quality.require_workshop_revision(source, result.document, uuid4())
    payload = response("Use Fig. 7 to check how the harness for the pump is routed.")
    result = rewrite.rewrite_ordered_document(source, client=Draft(payload), context=context, profile_version=profile)
    assert result.error_code == "REWRITE_TECHNICAL_MUTATION" and result.document == source


@pytest.mark.parametrize("original,draft", [
    ("Inspect the seal shown in figure 2.", "Check the seal in step 2."),
    ("Check the seal in Fig. AB12ABC123456789.", "Inspect the seal in step AB12ABC123456789."),
    ("Figure 1. Position of the cable clip.", "The cable clip is shown in Figure 1."),
    ("Inspect the seal shown in step 2.", "Check the seal in Fig. 2."),
])
def test_draft_and_publication_reject_changed_figure_targets_even_with_the_same_number(original, draft):
    source = document(original)
    payload = response(draft)
    result = rewrite.rewrite_ordered_document(source, client=Draft(payload), context={}, profile_version=auto.PROFILE)
    assert result.error_code == "REWRITE_FIGURE_REFERENCE_MUTATION" and result.document == source
    assert result.raw_response == payload
    with pytest.raises(ValueError, match="REWRITE_FIGURE_REFERENCE_MUTATION"):
        quality.require_workshop_revision(source, document(draft), uuid4())


def test_pump_recast_removes_the_last_unavoidable_overlap():
    source = document("Remove the bolts and the oil pump screen and pickup tube.")
    prompt = json.loads(rewrite.build_rewrite_prompt(
        source, context={}, profile_version=PUBLISHED_REWRITE_PROFILE,
    ))
    [slot] = prompt["slots"]
    fixed = document(slot["required_text"])
    score = quality.assess_workshop_revision(source, fixed, uuid4())
    assert not score["below_minimum"] and score["new_phrases"] == score["phrases"] == 9
    assert not quality.fixed_wording_below_minimum(source, [slot], {})
    previous = {**slot, "required_text": auto.recast_component_action(slot["text"], pump_actions=False)}
    assert quality.fixed_wording_below_minimum(source, [previous], {})


def test_wording_limit_allows_an_exact_ninety_percent_and_honors_retained_titles():
    source, _ = pair(unformatted=0)
    slots = json.loads(rewrite.build_rewrite_prompt(
        source, context={}, profile_version=PUBLISHED_REWRITE_PROFILE,
    ))["slots"]
    assert not quality.fixed_wording_below_minimum(source, slots, {})
    slots[0]["required_text"] = slots[0]["text"]
    assert not quality.fixed_wording_below_minimum(source, slots, {})
    slots[1]["required_text"] = slots[1]["text"]
    assert quality.fixed_wording_below_minimum(source, slots, {})
    labels = {s["path"]: [s["text"]] for s in slots[:2]}
    assert not quality.fixed_wording_below_minimum(source, slots, labels)
