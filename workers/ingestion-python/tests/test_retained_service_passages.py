"""Verify exact replacement and reversal of an archived service prescription."""
from copy import deepcopy
from hashlib import sha256

import pytest

from autodata_ingestion import procedure_rewrite_auto as auto
from autodata_ingestion import retained_note_label_repair as notes
from autodata_ingestion.article_lifecycle_types import SOURCE_BOUND_CORRECTION_PROFILE
from test_procedure_rewrite_full import document, response


_FIRST = "/blocks/0/text"
_SECOND = "/blocks/1/text"
_PRIOR = "Take off the cover from the pump."
_REVISED = "Take the pump cover off."
_GUARD = "full-prose-auto-prompt-v61"


def _prior():
    source = document("Remove the cover from the pump.", "Inspect the seal for visible signs of damage.")
    reply = response(_PRIOR, "Check the seal for visible signs of damage.")
    published = auto.render_auto(source, reply, prompt_version=_GUARD, profile_version=SOURCE_BOUND_CORRECTION_PROFILE)
    return source, deepcopy(source), published, reply


def _restore(inputs, edits=None, prescriptions=None):
    return notes._restore_service_passages(
        *inputs, prompt_version=_GUARD, profile_version=SOURCE_BOUND_CORRECTION_PROFILE,
        prescriptions={_FIRST: (_PRIOR, _REVISED)} if prescriptions is None else prescriptions, wording_edits=edits,
    )


def _edit(inputs, path, text):
    source, _, _, old_reply = inputs
    index = int(path.split("/")[2])
    return {
        "source_sha256": sha256(source["blocks"][index]["text"].encode()).hexdigest(),
        "prior_sha256": sha256(old_reply["replacements"][index]["text"].encode()).hexdigest(),
        "text": text,
    }


def test_recast_preserves_original_selection_and_all_other_content():
    inputs = _prior()
    before = deepcopy(inputs)
    article, validation, reply, paths = _restore(inputs)
    assert validation.passed and paths == [_FIRST]
    assert inputs == before
    assert article["blocks"][1]["text"] == reply["replacements"][0]["text"] == _REVISED
    article["blocks"][1]["text"] = _PRIOR
    assert article == inputs[2]


@pytest.mark.parametrize("part", ["retained", "published", "draft", "unset", "extra", "override"])
def test_service_recast_requires_the_entire_archived_prescription(part):
    inputs = _prior()
    _, retained, published, reply = inputs
    edits = None
    prescriptions = {_FIRST: (_PRIOR, _REVISED)}
    if part == "retained":
        retained["blocks"][0]["text"] += " Also remove the pump."
    elif part == "published":
        published["blocks"][1]["text"] = _REVISED
    elif part == "draft":
        reply["replacements"][0]["text"] = _REVISED
    elif part == "unset":
        prescriptions.clear()
    elif part == "extra":
        prescriptions["/blocks/2/text"] = (_PRIOR, _REVISED)
    else:
        edits = {_FIRST: _edit(inputs, _FIRST, "Take off the pump cover.")}
        edits[_FIRST]["prior_sha256"] = sha256(_REVISED.encode()).hexdigest()
    with pytest.raises(ValueError, match="RETAINED_SERVICE_WORDING_REPAIR_INVALID"):
        _restore(inputs, edits, prescriptions)


def test_review_of_remaining_overlap_binds_both_source_and_selected_text():
    inputs = _prior()
    edit = _edit(inputs, _SECOND, "Check for visible damage to the seal.")
    _, validation, reply, paths = _restore(inputs, {_SECOND: edit})
    assert validation.passed and paths == [_FIRST, _SECOND]
    assert reply["replacements"][1]["text"] == edit["text"]
    for field in ("source_sha256", "prior_sha256"):
        with pytest.raises(ValueError, match="RETAINED_SERVICE_WORDING_REPAIR_INVALID"):
            _restore(inputs, {_SECOND: {**edit, field: "0" * 64}})
