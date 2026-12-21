"""Synthetic balance shaft tool and pump assembly bindings through Workshop selection."""

from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, procedure_rewrite_auto as auto
from autodata_ingestion.authored_procedure_scope import require_authored_passage_scope
from autodata_ingestion.procedure_rewrite_full import _technical_tokens
from autodata_ingestion.service_procedure_scope import service_procedure_facts
from autodata_ingestion.workshop_quality import require_workshop_revision, shared_phrase_count
from test_procedure_rewrite_full import document


_TOOL = "EN-12345 balance shaft holding tool"
_ORIGINALS = (
    f"Slide the wedge of the {_TOOL} (8) to the balance shaft weights and tighten the "
    f"{_TOOL} thumb screw (9) to hold the balance shafts in position.",
    f"Loosen the {_TOOL} thumb screw (9), then slide the wedge of the {_TOOL} (8) away from the balance shaft weights.",
    "Install the balancer shaft lower housing and oil pump as an assembly (7).",
)
_SECURE = (
    "On EN-12345 (8), the holding tool for both balance shafts, slide its wedge up to the weights on those shafts. "
    "Tighten EN-12345’s thumb screw (9) so both shafts stay in place."
)
_LOOSEN = (
    "On EN-12345, the holding tool for both balance shafts, loosen thumb screw (9). "
    "Next, move the wedge on EN-12345 (8) by sliding it away from those shafts’ weights."
)
_INSTALL = "Fit the oil pump together with the lower balancer shaft housing as a single assembly (7)."


def test_balance_tool_wording_keeps_the_ordered_service_bindings_and_passes_selection():
    alternatives = (_SECURE, _LOOSEN, _INSTALL)
    expected = (
        ("secure balance shafts", None, ("en-12345", "(8)", "en-12345", "(9)")),
        ("loosen balance shaft holding tool", None, ("en-12345", "(9)", "en-12345", "(8)")),
        ("install oil pump assembly", None, ("(7)",)),
    )
    for source, wording, facts in zip(_ORIGINALS, alternatives, expected, strict=True):
        assert service_procedure_facts(source) == service_procedure_facts(wording) == facts
        assert _technical_tokens(source) == _technical_tokens(wording)
        assert shared_phrase_count(source, wording) == 0
        bracketed = wording.replace("EN-12345", "[EN-12345]").replace("(", "[").replace(")", "]").replace("’", "'")
        require_authored_passage_scope(source, bracketed)

    source = document(*_ORIGINALS)
    plan = held_draft._plan(source)
    options = {slot["path"]: [text] for slot, text in zip(plan["slots"], alternatives, strict=True)}
    reply, rejected = held_draft._select(
        source, plan, "This article describes balance shaft and oil pump service.", options, publication_scope=True,
    )
    assert not rejected
    assert tuple(row["text"] for row in reply["replacements"]) == alternatives
    version = plan["prompt_version"]
    candidate = auto.render_auto(source, reply, prompt_version=version)
    assert auto.validate_auto(source, candidate, response=reply, prompt_version=version).passed
    auto.require_current_publication_checks(source, candidate, saved_prompt_version=version)
    score = require_workshop_revision(source, candidate, uuid4())
    assert (score["new_phrases"], score["phrases"]) == (58, 58)


@pytest.mark.parametrize("index,wording,changes", [
    (0, _SECURE, (
        ("On EN-12345", "On EN-67890"), ("holding tool", "turning tool"), ("both balance shafts", "one balance shaft"),
        ("(8)", "(9)"), ("slide its wedge", "slide its pin"), ("up to", "away from"),
        ("weights on those shafts", "weights on the crankshaft"), ("Tighten", "Loosen"),
        ("EN-12345’s", "EN-67890’s"), ("thumb screw", "clamp screw"), ("(9)", "(8)"),
        ("both shafts stay", "one shaft stays"), ("stay in place", "can turn"),
        ("EN-12345 (8), the holding tool for both balance shafts", "EN-12345, the holding tool for both balance shafts (8)"),
    )),
    (1, _LOOSEN, (
        ("On EN-12345", "On EN-67890"), ("holding tool", "lifting tool"), ("both balance shafts", "the crankshaft"),
        ("loosen", "tighten"), ("thumb screw", "cap screw"), ("(9)", "(8)"), ("Next,", "First,"),
        ("the wedge", "the spacer"), ("on EN-12345 (8)", "on EN-67890 (8)"), ("(8)", "(9)"),
        ("by sliding", "by turning"), ("away from", "toward"), ("shafts’ weights", "shafts’ bearings"),
    )),
    (2, _INSTALL, (
        ("Fit", "Remove"), ("oil pump", "water pump"), ("together with", "separately from"),
        ("lower balancer", "upper balancer"), ("housing", "cover"), ("balancer shaft", "camshaft"),
        ("as a single assembly", "as separate assemblies"), ("(7)", "(8)"),
    )),
])
def test_balance_tool_and_pump_guards_reject_changed_or_added_instructions(index, wording, changes):
    source = _ORIGINALS[index]
    mutations = [wording.replace(before, after, 1) for before, after in changes]
    mutations.append(wording + " Remove the tool.")
    if ". " in wording:
        first, second = wording.split(". ")
        mutations.extend([first + ".", second, second + " " + first + "."])
    for changed in mutations:
        assert service_procedure_facts(changed) != service_procedure_facts(source)
        with pytest.raises(ValueError, match="^REWRITE_CLAUSE_MUTATION$"):
            require_authored_passage_scope(source, changed)
