"""Synthetic cooling procedures through published feedback selection."""

from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, phrase_edit, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import PUBLISHED_FEEDBACK_PROFILE, PUBLISHED_PASSAGE_FORMAT
from autodata_ingestion.procedure_rewrite_cooling_recovery import recast_cooling_passage
from autodata_ingestion.procedure_rewrite_fidelity import procedure_facts
from autodata_ingestion.workshop_quality import require_workshop_revision, shared_phrase_count, wording_overlaps
from test_procedure_rewrite_full import Draft, document, response


_ORIGINALS = (
    "Start the motor and let it idle until the motor reaches normal operating temperature and the thermostat "
    "is fully open. A fully open thermostat is verified by the fixture fan cycling on at least once.",
    "Install the fixture bottle cap until it contacts the hard stop.",
    "Repeat Steps 2 through 4 a total of 3 times to remove any remaining air trapped in the chamber.",
)
_IDLE = (
    "Start the motor. Keep it idling until the thermostat opens fully and the motor is at its normal operating "
    "temperature. At least one activation of the fixture fan confirms that the thermostat has opened fully."
)
_CAP = "Install the cap on the fixture bottle until it touches its hard stop."
_REPEAT = "Remove any air still trapped within the chamber by repeating steps 2 through 4 a total of 3 times."
_CHOICES = (_IDLE, _CAP, _REPEAT)


def test_published_feedback_selects_the_complete_cooling_instructions():
    source = document(*_ORIGINALS)
    previous = [recast_cooling_passage(text, "REWRITE_ACTION_MUTATION") for text in _ORIGINALS]
    prior = {"rewrites": [{"slot": i, "candidates": [text] * 3} for i, text in enumerate(previous, 1)]}
    patch = held_draft.patch_plan(source, {
        **prior, "introduction": "This article describes the cooling system service procedure.",
    })
    feedback = phrase_edit.feedback_plan(source, patch["draft"], prior, {"publication_patch": patch}, labels={})
    marker = {
        "publication_patch": held_draft.bind_selection(feedback),
        "link_labels": {}, "draft_format": PUBLISHED_PASSAGE_FORMAT,
    }
    profile = PUBLISHED_FEEDBACK_PROFILE
    context = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
    reply = {"rewrites": [
        {"slot": 1, "candidates": [_IDLE.replace("fixture fan", "heater fan"), _IDLE, previous[0]]},
        {"slot": 2, "candidates": [_CAP.replace("fixture bottle", "test bottle"), _CAP, previous[1]]},
        {"slot": 3, "candidates": [_REPEAT.replace("air", "fuel"), _REPEAT, previous[2]]},
    ]}
    client = Draft(reply)
    result = rewrite.rewrite_ordered_document(source, context=context, profile_version=profile, client=client)
    assert result.error_code is None
    assert client.prompt["profile_version"] == profile
    selected = rewrite.resolve_rewrite_response(source, reply, profile, context)
    assert tuple(row["text"] for row in selected["replacements"]) == _CHOICES
    version = client.prompt["prompt_version"]
    assert result.document == auto.render_auto(source, selected, prompt_version=version, profile_version=profile)
    for original, wording, shared in zip(_ORIGINALS, _CHOICES, (3, 1, 1), strict=True):
        assert procedure_facts(original) == procedure_facts(wording) is not None
        assert auto._execution_order(original) == auto._execution_order(wording)
        assert auto._direction_scope(original) == auto._direction_scope(wording)
        assert shared_phrase_count(original, wording) == shared
    assert wording_overlaps(source, selected["replacements"])[:2] == (48, 53)
    auto.require_current_publication_checks(source, result.document, saved_prompt_version=version)
    require_workshop_revision(source, result.document, uuid4())


@pytest.mark.parametrize("index,old,new,error", [
    (0, "Start the motor", "Start the auxiliary motor", "QUALIFIER"),
    (0, "Keep it idling", "Leave it stopped", "ACTION"),
    (0, "opens fully and", "opens fully or", "QUALIFIER"),
    (0, "opens fully", "opens partly", "QUALIFIER"),
    (0, "and the motor", "and the chamber", "QUALIFIER"),
    (0, "normal operating", "operating", "QUALIFIER"),
    (0, "At least one", "Exactly one", "QUALIFIER"),
    (0, "At least one", "At least two", "QUALIFIER"),
    (0, "fixture fan", "heater fan", "QUALIFIER"),
    (0, "activation", "deactivation", "QUALIFIER"),
    (0, "thermostat has", "bypass valve has", "QUALIFIER"),
    (0, "has opened fully", "has started to open", "ACTION"),
    (0, "fully.", "fully. Inspect the seal.", "ACTION"),
    (1, "the cap", "the cover", "QUALIFIER"),
    (1, "fixture bottle", "test bottle", "QUALIFIER"),
    (1, "it touches", "it approaches", "QUALIFIER"),
    (1, "hard stop", "secondary stop", "QUALIFIER"),
    (1, "hard stop.", "hard stop if the fixture is cold.", "QUALIFIER"),
    (1, "Install", "Remove", "ACTION"),
    (2, "air", "coolant", "ACTION"),
    (2, "still trapped", "trapped", "ACTION"),
    (2, "the chamber", "the tank", "ACTION"),
    (2, "2 through 4", "3 through 4", "TECHNICAL"),
    (2, "through 4", "through 5", "TECHNICAL"),
    (2, "3 times", "5 times", "TECHNICAL"),
    (2, "trapped within", "trapped inside", "DIRECTION"),
    (2, "by repeating", "before repeating", "ACTION"),
    (2, "3 times.", "3 times. Discard the residue.", "ACTION"),
])
def test_cooling_guards_reject_changes_to_bound_facts(index, old, new, error):
    original = _ORIGINALS[index]
    wording = _CHOICES[index].replace(old, new)
    assert procedure_facts(original) != procedure_facts(wording)
    source = document(original)
    version = held_draft._plan(source)["prompt_version"]
    assert auto.failed_rewrite_passages(source, response(wording), prompt_version=version) == [
        {"path": "/blocks/0/text", "code": f"REWRITE_{error}_MUTATION"},
    ]
