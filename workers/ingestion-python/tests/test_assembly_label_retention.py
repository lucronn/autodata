"""Retain shaft labels only after replay of an archived v55 draft."""

from copy import deepcopy
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, procedure_rewrite_auto as auto, procedure_rewrite_full as full
from autodata_ingestion.article_lifecycle_types import SOURCE_BOUND_REWRITE_PROFILE
from autodata_ingestion.retained_held_patch import _check_recovered_document
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW, require_workshop_revision
from test_procedure_rewrite_full import document


def _shaft_document():
    source = document()
    blocks = source["blocks"]
    labels, prose = [], {}

    def append(text, *, replacement=None, number=None):
        index = len(blocks)
        path = f"/blocks/{index}/text"
        row = {"block_id": f"fixture-{index}", "source_order": index + 1, "evidence_ids": ["synthetic"]}
        if text is None:
            row.update(type="image", storage_key=f"fixture/{index}.png", content_sha256="a" * 64, status="available")
        else:
            row.update(type="paragraph", text=text)
            if number is not None:
                row.update(type="step", number=number)
            if replacement is None:
                labels.append(path)
            else:
                prose[path] = replacement
        blocks.append(row)

    def tools(section, entries):
        append(section)
        append("^ Tools Required")
        for name in entries:
            append(f"- J {name}")
        append(None)

    def parts(number, names):
        if number in (4, 9):
            append("Install the parts in order using J 70819 on the press:", number=number,
                   replacement="Fit the components in sequence with J 70819 on the press:")
        else:
            append("Install the parts in this order:", number=number, replacement="Fit the components in sequence:")
        for ordinal, name in names.items():
            append(f"{number}.{ordinal}. {name}")

    tools("Mainshaft", [
        "70819 Press Tube", "70819-01 Press Tube Adapter",
        "78531 3rd/4th Synchronizer Installer", "70822 Mainshaft Bearing Installer",
    ])
    parts(4, {
        1: "The 3rd speed gear", 3: "The thrust washer", 4: "The 3rd speed gear inner cone",
        5: "The 3rd speed gear friction cone", 6: "The 3rd speed gear blocking ring",
    })
    append("4.7. Inspect the seal for cracks.", replacement="4.7. Check for cracks in the seal.")
    parts(5, {
        1: "4th gear blocking ring", 2: "4th gear friction cone", 3: "4th gear inner cone",
        4: "4th gear thrust washer", 5: "3rd/4th synchronizer retainer ring",
    })
    append(None)
    parts(9, {
        1: "The 2nd speed gear", 2: "The 2nd speed gear inner cone", 3: "The 2nd speed gear friction cone",
        4: "The 2nd speed gear blocking ring",
    })
    append("9.5. Remove the cover from the pump.", replacement="9.5. Take the pump cover off.")
    parts(10, {1: "The retainer ring", 2: "The blocking ring", 3: "The friction cone", 4: "The inner cone"})
    append(None)
    parts(11, {})
    append("1.The 1st speed gear bearing spacer", number=11)
    append("11.2. The 1st speed gear caged needle bearing")
    append("11.3. The 1st speed gear")
    append("11.4. The large bearing and O-ring", replacement="11.4. Both the O-ring and large bearing")
    tools("Input Shaft", ["71022 1st/2nd Synchronizer Installer", "76173 Bearing Race Installer"])
    return source, labels, prose


def _reply(source, labels, prose):
    replacements = []
    for slot in full.prose_slots(source, include_cell_blocks=True):
        if slot["path"] in labels:
            row = {**slot, "action": "retain", "reason": "Preserve the authored shaft and component labels."}
        else:
            row = {**slot, "action": "rewrite", "text": prose[slot["path"]], "reason": ""}
        replacements.append(row)
    return {"introduction": "Shaft components and tool identification.", "replacements": replacements}


def test_shaft_labels_use_a_successor_guard_and_leave_the_historical_plan_intact():
    source, labels, prose = _shaft_document()
    saved = deepcopy(source)
    assert len(labels) == 31 and auto.assembly_label_paths(source) == labels
    assert not auto._authored_service_labels(source)
    assert len(prose) == 8
    reply = _reply(source, labels, prose)

    # Both full prompts and the ordinal held prompt predate these retentions.
    for profile, digest in (
        (SOURCE_BOUND_REWRITE_PROFILE, "a0b19d426ac607838e8f0f91ee1f962abc4dab536b34bd4f5d2bfd0f232071e0"),
        (auto.PROFILE, "ad18fbed20f58491332c57e1c035573b42f471540fea1b5c3e4fb9b810e7ab2b"),
    ):
        prompt = auto.build_auto_prompt(source, context={}, profile_version=profile)
        assert sha256(prompt.encode()).hexdigest() == digest
        assert json.loads(prompt)["prompt_version"] == auto._PROSE_PROMPT_VERSION
        assert auto._auto_prompt_version(
            source, context={}, prompt_hash=digest, profile_version=profile,
        ) == "full-prose-auto-prompt-v55"
    assert sha256(held_draft.build_held_prompt(source).encode()).hexdigest() == (
        "ee66ff7375e96776418513f6869adf40a7c1fa6fb5e76d494282e1d3f7138439"
    )
    assert auto.failed_rewrite_passages(source, reply, prompt_version=auto._PROSE_PROMPT_VERSION) == [
        {"path": path, "code": "REWRITE_UNCHANGED"} for path in labels
    ]
    with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
        auto.render_auto(source, reply, prompt_version=auto._PROSE_PROMPT_VERSION,
                         profile_version=SOURCE_BOUND_REWRITE_PROFILE)

    options = {"prompt_version": auto.ASSEMBLY_LABEL_GUARD, "profile_version": SOURCE_BOUND_REWRITE_PROFILE}
    candidate = auto.render_auto(source, reply, **options)
    validation = auto.validate_auto(source, candidate, response=reply, **options)
    assert validation.passed
    assert validation.report["validator_version"] == "full-prose-assembly-label-replay-validator-v1"
    assert validation.report["retained_paths"] == labels
    assert validation.report["changed_prose_slots"] == list(prose)
    restored = {"blocks": candidate["blocks"][1:]}
    assert restored["blocks"][34]["number"] == 11
    assert all(full._get(restored, path) == full._get(source, path) for path in labels)
    assert all(full._get(restored, path) == wording for path, wording in prose.items())
    with pytest.raises(QualityHold, match=WORDING_LOW):
        require_workshop_revision(source, candidate, uuid4())
    score = _check_recovered_document(
        source, candidate, validation, auto.ASSEMBLY_LABEL_GUARD, uuid4(),
        retained_labels={path: [full._get(source, path)] for path in labels},
    )
    assert (score["new_phrases"], score["phrases"]) == (31, 33)
    assert source == saved


@pytest.mark.parametrize("index, changes", [
    (0, {"type": "heading", "level": 2}),
    (1, {"text": "Tools Required"}),
    (2, {"text": "- J 70819 Remove Press Tube"}),
    (3, {"text": "- J 70819-01-2 Press Tube Adapter"}),
    (4, {"text": "- J 78531 Synchronizer Installer if required"}),
    (5, {"protected_text": True}),
    (6, {"status": "unavailable"}),
    (38, {"text": "Mainshaft"}),
    (40, {"text": "- J 70819 1st/2nd Synchronizer Installer"}),
    (41, {"text": "- K 76173 Bearing Race Installer"}),
    (42, {"type": "paragraph", "text": "See diagram."}),
])
def test_assembly_requires_the_complete_illustrated_tool_sections(index, changes):
    source, _, _ = _shaft_document()
    source["blocks"][index].update(changes)
    assert not auto.assembly_label_paths(source)


@pytest.mark.parametrize("index, changes", [
    (7, {"number": "4"}),
    (7, {"text": "Install the parts in order using J 70819 to suppress:"}),
    (7, {"text": "Install the parts on the press:"}),
    (9, {"text": "4.2. The thrust washer"}),
    (10, {"text": "4.4. The 3rd speed gear inner cone must sit flush"}),
    (11, {"text": "4.5. The 3rd speed gear inner cone"}),
    (13, {"text": "5.7. Inspect the seal."}),
    (14, {"text": "Remove these components in order:"}),
    (16, {"protected_text": True}),
    (20, {"type": "paragraph", "text": "See the figure."}),
    (21, {"text": "Install the components in this order:"}),
    (23, {"text": "9.2. The 4th speed gear inner cone"}),
    (30, {"text": "10.3. Fit the friction cone"}),
    (34, {"number": 1}),
    (34, {"text": "1.The 1st speed gear"}),
    (34, {"number": 11.0}),
    (34, {"text": "1. The 1st speed gear bearing spacer"}),
    (35, {"text": "11.2. The 1st speed gear caged needle bearing and spacer"}),
])
def test_incomplete_component_sequences_cannot_claim_retention(index, changes):
    source, _, _ = _shaft_document()
    source["blocks"][index].update(changes)
    assert not auto.assembly_label_paths(source)


def test_assembly_guard_requires_the_five_complete_groups_in_authored_order():
    source, labels, prose = _shaft_document()
    blocks = source["blocks"]
    blocks[7:21] = blocks[14:21] + blocks[7:14]
    assert not auto.assembly_label_paths(source)

    source, labels, prose = _shaft_document()
    source["blocks"][9]["text"] = "4.3. Install the thrust washer."
    reply = _reply(source, labels, prose)
    with pytest.raises(ValueError, match="^REWRITE_SERVICE_LABEL_MUTATION$"):
        auto.render_auto(source, reply, prompt_version=auto.ASSEMBLY_LABEL_GUARD)


def test_full_assembly_guard_rejects_label_mutations_and_still_checks_instructions():
    source, labels, prose = _shaft_document()
    reply = _reply(source, labels, prose)
    options = {"prompt_version": auto.ASSEMBLY_LABEL_GUARD, "profile_version": SOURCE_BOUND_REWRITE_PROFILE}
    candidate = auto.render_auto(source, reply, **options)
    for path in labels:
        changed = deepcopy(candidate)
        full._set({"blocks": changed["blocks"][1:]}, path, full._get(source, path) + "!")
        with pytest.raises(ValueError, match="^REWRITE_SERVICE_LABEL_MUTATION$"):
            auto.require_current_publication_checks(source, changed, saved_prompt_version=auto.ASSEMBLY_LABEL_GUARD)

    # These mutations keep the old literal tokens while changing the label.
    for path, text in (("/blocks/2/text", "- K 70819 Press Tube"), ("/blocks/9/text", "4.3. A guide sleeve")):
        assert full._technical_tokens(text) == full._technical_tokens(full._get(source, path))
        changed = deepcopy(reply)
        row = next(row for row in changed["replacements"] if row["path"] == path)
        row.update(text=text, action="rewrite", reason="")
        with pytest.raises(ValueError, match="^REWRITE_SERVICE_LABEL_MUTATION$"):
            auto.render_auto(source, changed, **options)

    for path in prose:
        changed = deepcopy(reply)
        row = next(row for row in changed["replacements"] if row["path"] == path)
        row.update(text=full._get(source, path), action="retain", reason="Unproved retention.")
        with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
            auto.render_auto(source, changed, **options)

    instruction = next(row for row in reply["replacements"] if row["path"] == "/blocks/26/text")
    instruction["text"] = "9.5. Install the pump cover."
    with pytest.raises(ValueError, match="^REWRITE_ACTION_MUTATION$"):
        auto.render_auto(source, reply, **options)
