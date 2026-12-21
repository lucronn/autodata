"""Keep scan-tool labels exact only in a complete, source-backed v55 replay."""

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from autodata_ingestion import held_draft, procedure_rewrite_auto as auto, procedure_rewrite_full as full
from autodata_ingestion import retained_held_patch as repair
from autodata_ingestion.article_lifecycle_types import SOURCE_BOUND_REWRITE_PROFILE
from test_procedure_rewrite_full import document


def _diagnostic_document():
    source = document()
    blocks = source["blocks"]

    def append(kind, **fields):
        number = len(blocks) + 1
        blocks.append({"type": kind, "block_id": f"fixture-{number}", "source_order": number,
                       "evidence_ids": ["fixture"], **fields})

    append("paragraph", text="This fixture uses the following component functional names:")
    append("unordered_list", items=[
        "Vehicle Interface Unit (VIU)", "MockLink® Control Module", "Communication Interface Module",
        "Vehicle Communication Interface Module (VCIM)", "MockLink® Telematics Module",
    ])
    append("paragraph", text="Observe and record the fixture information before calling TAC.")
    append("unordered_list", items=[
        "Electronic Serial Number (ESN)", "Station Identifier (STID)", "GM 8-digit part number",
        "Mobile Identification Number (MIN)", "Mobile Dialed Number (MDN)", "Transceiver ID (Trans ID)",
    ])
    append("paragraph", text="The Tech 2® fixture displays a VCIM test menu.")
    append("paragraph", text="Body/Vehicle Communications Interface Module/Special Functions/ B1000 Data")
    append("unordered_list", items=[f"DPID 11 Byte{n}:" for n in range(1, 5)])
    append("ordered_list", items=[
        "Turn the fixture dial.", "Connect the fixture cable.", "Select the sample vehicle.",
        "Select the sample menu.", "Select the mock data.", "Observe and record the sample information.",
        {"text": "", "blocks": [{
            "type": "ordered_list", "block_id": "fixture-fields", "source_order": 1, "evidence_ids": ["fixture"],
            "items": [
                "End Model Part Number:", "Mobile Equipment Identifier:", "MockLink® Customer Identifier:",
                "Module Generation Identifier:", "Current Transceiver Identifier:", "Mobile Identification Number:",
                "Mobile Directory Number:",
            ],
        }]},
    ])
    append("paragraph", text="Tech 2 is a Registered Trademark of Fixture Works LLC")
    append("paragraph", text="MockLink is a Registered Trademark of FIXTURE, LLC")
    # A non-editable superscript exercises the second publication pass without changing the v55 prompt.
    append("table", rows=[["Fixture", "Area (mm²)"]])
    append("paragraph", text="© 2042 Fixture Works. All rights reserved.")
    return source


_LABELS = [
    *(f"/blocks/1/items/{n}" for n in range(5)),
    *(f"/blocks/3/items/{n}" for n in range(6)),
    "/blocks/5/text",
    *(f"/blocks/6/items/{n}" for n in range(4)),
    *(f"/blocks/7/items/6/blocks/0/items/{n}" for n in range(7)),
    "/blocks/8/text", "/blocks/9/text", "/blocks/11/text",
]
_PROSE = {
    "/blocks/0/text": "These are the component names for this fixture:",
    "/blocks/2/text": "Before calling TAC, observe and record the fixture information.",
    "/blocks/4/text": "A VCIM test menu appears on the Tech 2® fixture.",
    "/blocks/7/items/0": "Turn the dial on the fixture.",
    "/blocks/7/items/1": "Connect the cable for the fixture.",
    "/blocks/7/items/2": "Select the vehicle for the sample.",
    "/blocks/7/items/3": "Select the menu for the sample.",
    "/blocks/7/items/4": "Select the data for the mock test.",
    "/blocks/7/items/5": "Observe and record the information for the sample.",
}
_OPTIONS = {"prompt_version": auto.DIAGNOSTIC_LABEL_GUARD, "profile_version": SOURCE_BOUND_REWRITE_PROFILE}


def _reply(source):
    rows = []
    for slot in full.prose_slots(source, include_cell_blocks=True):
        if slot["path"] in _LABELS:
            rows.append({**slot, "action": "retain", "reason": "Keep the standalone diagnostic label."})
        else:
            rows.append({**slot, "action": "rewrite", "text": _PROSE[slot["path"]], "reason": ""})
    return {"introduction": "Fixture components and diagnostic information.", "replacements": rows}


def test_source_only_diagnostic_replay_keeps_the_historical_plan_and_preserves_exact_labels():
    source = _diagnostic_document()
    saved = deepcopy(source)
    reply = _reply(source)
    assert auto.diagnostic_label_paths(source) == _LABELS
    assert not auto._authored_service_labels(source)
    for profile, digest in (
        (SOURCE_BOUND_REWRITE_PROFILE, "a9a5cf0624ca8ea2d2aa37600a894ab15c713ee365f0fa4ffa2d5cbae823104c"),
        (auto.PROFILE, "6396b1a3f38cd90f4a51a29d143281e85686d3e009a39d6557e129851aafdf52"),
    ):
        prompt = auto.build_auto_prompt(source, context={}, profile_version=profile)
        assert sha256(prompt.encode()).hexdigest() == digest
        assert json.loads(prompt)["prompt_version"] == "full-prose-auto-prompt-v55"
        assert auto._auto_prompt_version(
            source, context={}, prompt_hash=digest, profile_version=profile,
        ) == "full-prose-auto-prompt-v55"
    assert sha256(held_draft.build_held_prompt(source).encode()).hexdigest() == (
        "9f9e7d895d3c1c372d45601b7e1f6721c801cdf1ecd6ca2b6a76b86c85e1f0b1"
    )
    assert auto.failed_rewrite_passages(source, reply, prompt_version=auto._PROSE_PROMPT_VERSION) == [
        {"path": path, "code": "REWRITE_UNCHANGED"} for path in _LABELS
    ]
    with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
        auto.render_auto(source, reply, prompt_version=auto._PROSE_PROMPT_VERSION,
                         profile_version=SOURCE_BOUND_REWRITE_PROFILE)
    candidate = auto.render_auto(source, reply, **_OPTIONS)
    validation = auto.validate_auto(source, candidate, response=reply, **_OPTIONS)
    assert validation.passed
    assert validation.report["validator_version"] == "full-prose-diagnostic-label-replay-validator-v1"
    assert validation.report["retained_paths"] == _LABELS
    assert validation.report["changed_prose_slots"] == list(_PROSE)
    restored = {"blocks": candidate["blocks"][1:]}
    assert all(full._get(restored, path) == full._get(source, path) for path in _LABELS)
    auto.require_current_publication_checks(source, candidate, saved_prompt_version=auto.DIAGNOSTIC_LABEL_GUARD)
    assert source == saved


def test_paths_follow_the_source_groups_and_exclude_matching_text_outside_the_sheet():
    source = _diagnostic_document()
    blocks = source["blocks"]
    blocks[1]["items"][1] = "MockLink® Interface Control Module"
    blocks[3]["items"][5] = "Transceiver Identifier (Trans ID)"
    blocks[5]["text"] = "Body / Vehicle Communications Interface Module / Special Functions / B1000 Data"
    blocks[7]["items"][2:5] = ["Select: fixture", "Select: sample", "Select: data"]
    blocks.insert(0, {
        "type": "paragraph", "block_id": "extra", "text": "Mobile Equipment Identifier:", "evidence_ids": ["fixture"],
    })
    for order, block in enumerate(blocks, 1):
        block["source_order"] = order
    expected = [slot["path"] for slot in full.prose_slots(source) if slot["text"] == "Mobile Equipment Identifier:"]
    assert expected == ["/blocks/0/text", "/blocks/8/items/6/blocks/0/items/1"]
    shifted = []
    for path in _LABELS:
        _, _, index, suffix = path.split("/", 3)
        shifted.append(f"/blocks/{int(index) + 1}/{suffix}")
    assert auto.diagnostic_label_paths(source) == shifted


def test_replay_rejects_each_label_mutation_and_checks_all_surrounding_prose():
    source = _diagnostic_document()
    reply = _reply(source)
    candidate = auto.render_auto(source, reply, **_OPTIONS)
    for path in _LABELS:
        changed = deepcopy(candidate)
        full._set({"blocks": changed["blocks"][1:]}, path, full._get(source, path) + "!")
        with pytest.raises(ValueError, match="^REWRITE_SERVICE_LABEL_MUTATION$"):
            auto.require_current_publication_checks(source, changed, saved_prompt_version=auto.DIAGNOSTIC_LABEL_GUARD)
    changed = deepcopy(reply)
    row = next(row for row in changed["replacements"] if row["path"] == "/blocks/7/items/6/blocks/0/items/1")
    row.update(text="Mobile Device Identifier:", action="rewrite", reason="")
    with pytest.raises(ValueError, match="^REWRITE_SERVICE_LABEL_MUTATION$"):
        auto.render_auto(source, changed, **_OPTIONS)
    for path in _PROSE:
        changed = deepcopy(reply)
        row = next(row for row in changed["replacements"] if row["path"] == path)
        row.update(text=full._get(source, path), action="retain", reason="Unproved retention.")
        with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
            auto.render_auto(source, changed, **_OPTIONS)


@pytest.mark.parametrize("path, value", [
    ("/blocks/0/text", "Component names:"),
    ("/blocks/1/items/0", "Inspect Vehicle Interface Unit (VIU)"),
    ("/blocks/1/items/1", "MockLink® Control Module if present"),
    ("/blocks/1/items/2", "MockLink® Control Module"),
    ("/blocks/1/items/3", "Vehicle Communication Interface Module"),
    ("/blocks/1/items/4", "Other® Telematics Module"),
    ("/blocks/2/text", "Observe the information before calling TAC."),
    ("/blocks/2/text", "Observe and record the information after calling TAC."),
    ("/blocks/3/items/0", "Record Electronic Serial Number (ESN)"),
    ("/blocks/3/items/1", {"text": "Station Identifier (STID)"}),
    ("/blocks/3/items/2", "GM 6-digit part number"),
    ("/blocks/3/items/4", "Mobile Identification Number (MIN)"),
    ("/blocks/3/items/5", "Transceiver ID (Trans ID) if present"),
    ("/blocks/4/text", "Use the Tech 2® fixture."),
    ("/blocks/4/text", "Display the VCIM menu."),
    ("/blocks/5/text", "Select Body/Vehicle Communications Interface Module/Special Functions/ B1000 Data"),
    ("/blocks/6/items/2", "DPID 11 Byte2:"),
    ("/blocks/6/items/3", "DPID 11 Byte4: record value"),
    ("/blocks/7/items/0", "Fixture dial"),
    ("/blocks/7/items/5", "Record the information."),
    ("/blocks/7/items/6/text", "Enter the values."),
    ("/blocks/7/items/6/blocks/0/type", "unordered_list"),
    ("/blocks/7/items/6/blocks/0/protected_text", True),
    ("/blocks/7/items/6/blocks", []),
    ("/blocks/7/items/6/blocks/0/items/0", "End Model Part Number"),
    ("/blocks/7/items/6/blocks/0/items/2", "Other® Customer Identifier:"),
    ("/blocks/7/items/6/blocks/0/items/4", "Record Current Transceiver Identifier:"),
])
def test_partial_or_mixed_diagnostic_groups_cannot_claim_retention(path, value):
    source = _diagnostic_document()
    full._set(source, path, value)
    assert auto.diagnostic_label_paths(source) == []


@pytest.mark.parametrize("index", range(8))
def test_protected_rows_cannot_supply_diagnostic_evidence(index):
    source = _diagnostic_document()
    source["blocks"][index]["protected_text"] = True
    assert auto.diagnostic_label_paths(source) == []


@pytest.mark.parametrize("path", [
    "/blocks/1/items", "/blocks/3/items", "/blocks/6/items", "/blocks/7/items",
    "/blocks/7/items/6/blocks", "/blocks/7/items/6/blocks/0/items",
])
def test_no_partial_or_extended_label_group_is_recognized(path):
    source = _diagnostic_document()
    items = full._get(source, path)
    items.append(deepcopy(items[-1]))
    assert not auto.diagnostic_label_paths(source)
    del items[-2:]
    assert not auto.diagnostic_label_paths(source)


def test_diagnostic_evidence_must_be_complete_and_unique_in_source_order():
    source = _diagnostic_document()
    blocks = source["blocks"]
    blocks[:4] = blocks[2:4] + blocks[:2]
    assert not auto.diagnostic_label_paths(source)
    blocks[:4] = blocks[2:4] + blocks[:2]
    blocks[4:4] = deepcopy(blocks[:2])
    assert not auto.diagnostic_label_paths(source)
    source = _diagnostic_document()
    source["blocks"][1]["items"].pop()
    with pytest.raises(ValueError, match="^REWRITE_SERVICE_LABEL_MUTATION$"):
        auto.render_auto(source, _reply(source), **_OPTIONS)


@pytest.mark.parametrize("index, value", [
    (8, "Tech 2 is a Registered Trademark of Other Company LLC"),
    (9, "Other is a Registered Trademark of FIXTURE, LLC"),
    (9, "MockLink is a Registered Trademark of FIXTURE, LLC. Call for details."),
    (11, "© 2042 Fixture Works. All rights reserved. Inspect the fixture."),
])
def test_trademarks_and_notice_require_a_complete_consistent_footer(index, value):
    source = _diagnostic_document()
    source["blocks"][index]["text"] = value
    assert auto.diagnostic_label_paths(source) == _LABELS[:-3]


def test_reviewed_diagnostic_labels_require_the_complete_ordered_source_paths():
    source = _diagnostic_document()
    evidence = {"guard_version": auto.DIAGNOSTIC_LABEL_GUARD, "retained_diagnostic_paths": _LABELS}
    assert repair.reviewed_labels(source, evidence) == {path: [full._get(source, path)] for path in _LABELS}
    for paths in (_LABELS[:-1], _LABELS[::-1], _LABELS + [next(iter(_PROSE))]):
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            repair.reviewed_labels(source, {**evidence, "retained_diagnostic_paths": paths})

    draft = _reply(source)
    for row in draft["replacements"]:
        if row["path"] in _LABELS:
            row.update(text="Rewritten label", action="rewrite", reason="")
    saved = deepcopy(draft)
    restored = repair._restore_source_rows(source, draft, _LABELS, "Keep the standalone diagnostic label.")
    assert restored == _reply(source) and draft == saved
    full._set(source, "/blocks/3/items/0", "Read the identifier.")
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        repair.reviewed_labels(source, evidence)
