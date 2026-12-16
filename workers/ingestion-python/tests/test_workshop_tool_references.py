from copy import deepcopy
from unittest.mock import Mock

import pytest

from autodata_ingestion.workshop_tool_evidence import index_tool_evidence, tool_evidence
from autodata_ingestion.workshop_tool_references import (
    socket_edit_slots,
    socket_phrase,
    socket_references,
)


def _requests(document, title):
    return {(block_id, index): target for block_id, index, target, _ in socket_edit_slots(document, title)}


def _steps(*texts):
    return {"blocks": [
        {"type": "step", "block_id": f"s{index}", "text": text}
        for index, text in enumerate(texts)
    ]}


@pytest.mark.parametrize("phrase", [
    "the proper size socket", "the proper socket size", "a properly sized socket",
    "the correct-size socket", "an appropriate socket", "a suitable socket",
])
def test_matches_only_vague_phrase(phrase):
    text = f"Using {phrase} and a torque wrench, tighten the wheel nuts to 170 N·m."
    match = socket_phrase(text)
    assert match.group() == phrase
    assert text[match.end():] == " and a torque wrench, tighten the wheel nuts to 170 N·m."
    assert list(socket_edit_slots(_steps(text), "Wheel service")) == [("s0", -1, "wheel nut", phrase)]


def test_keeps_evidence_scoped_and_preserves_conflicts():
    document = _steps(
        "Fit a 19 mm socket on the lug nuts. Use a 21-mm deep socket on the wheel nuts.",
        "Remove the front brake caliper guide pin bolts with a 15mm socket.",
        "Use a 13 mm 6-point socket for the rear brake caliper guide pin bolt.",
        "Use a 27 mm deep socket wrench on the air conditioner pressure sensor.",
        'Loosen the spark plugs using a 5/8" spark plug socket.',
        "Use a 5/8-inch socket to install the spark plug.",
        "Use a 1-1/4 in. socket on the axle nut.",
    )
    assert socket_references(document) == {
        "wheel nut": {"19 mm", "21 mm"},
        "front brake caliper guide pin bolt": {"15 mm"},
        "rear brake caliper guide pin bolt": {"13 mm"},
        "air conditioner pressure sensor": {"27 mm"},
        "spark plug": {"5/8 in"},
        "axle nut": {"1 1/4 in"},
    }


def test_nested_lists_and_table_evidence():
    document = {"blocks": [
        {"type": "ordered_list", "block_id": "l", "items": [
            "Use the appropriate socket to remove the wheel lug nuts.",
            {"text": "Remove the oil drain plug with the correct socket.", "blocks": [
                {"type": "unordered_list", "block_id": "n", "items": [
                    "Loosen the front wheel bolts with a properly sized socket.",
                    {"text": "Remove the spark plugs with a 16 mm socket."},
                ]},
            ]},
        ]},
        {"type": "table", "block_id": "t", "columns": ["Fastener", "Socket size"], "rows": [
            ["Oil drain plug", "13 mm"],
            {"cells": [{"text": "Wheel nuts"}, {"text": "19 mm"}]},
            ["Axle nut", "33"],
            ["Oxygen sensor", {"blocks": [
                {"type": "paragraph", "block_id": "p", "text": "Use a 22 mm socket for the oxygen sensor."},
            ]}],
        ]},
    ]}
    assert _requests(document, "Maintenance") == {
        ("l", 0): "wheel nut", ("l", 1): "oil drain plug", ("n", 0): "front wheel bolt",
    }
    assert socket_references(document) == {
        "spark plug": {"16 mm"}, "oil drain plug": {"13 mm"},
        "wheel nut": {"19 mm"}, "oxygen sensor": {"22 mm"},
    }


@pytest.mark.parametrize("text", [
    "Use a 3/8-inch drive socket to remove the spark plugs.",
    "Tighten the wheel nuts to 135 N·m using the proper socket.",
    "Remove the 14 mm wheel nuts using the socket.",
    "Remove the M14 x 1.5 lug nut using a socket.",
    "Tighten both bolts using a 10 mm socket.",
    "Use a 22 mm socket to remove the lug nut and axle nut.",
    "Use a 22 mm socket to remove the wheel nuts and bolts.",
    "Use a 22 mm socket for the locking wheel nuts.",
    "Do not use a 22 mm socket for the wheel nuts.",
    "Use a 22 mm socket for the wheel nuts if fitted.",
    "The wheel nuts may require a 19 or 21 mm socket.",
    "Wheel nuts require a 19–21 mm socket.",
    "Use the 15 mm socket head screw near the brake caliper bolt.",
    "Use a 10 mm socket for the bracket. Remove the spark plug.",
    "Remove the 12 mm socket from the light bulb connector.",
    "Use a 3/2 in socket on the lug nuts.",
    "Use a 10 mm socket on the wheel nut covers.",
    "Use a 12 mm socket on the bracket then remove the wheel nuts.",
    "Use a 15 mm socket on the valve and remove the spark plugs.",
    "Use a 5/8 in socket on the spark plug boots.",
    "Wheel nuts: 17 to 19 mm socket.",
    "Use a 20 mm socket on the wheel nuts (rear only).",
])
def test_does_not_infer_socket_size(text):
    assert socket_references(_steps(text)) == {}


def test_vague_instruction_requires_an_unambiguous_target():
    standalone = "Use the proper socket size."
    assert _requests(_steps(standalone), "Spark Plug Replacement") == {("s0", -1): "spark plug"}
    assert _requests(_steps("Loosen the lug nuts.", standalone), "Wheel service") == {
        ("s1", -1): "wheel nut",
    }
    assert _requests(_steps(standalone, "Remove the wheel nuts."), "Wheel service") == {
        ("s0", -1): "wheel nut",
    }
    assert _requests(_steps("Loosen the lug nuts.", standalone, "Remove the axle nut."), "") == {}
    assert _requests(_steps("Loosen the bolts.", standalone), "Spark Plug Replacement") == {}
    assert _requests(_steps("Loosen the lug nuts.", standalone), "Axle nut removal") == {}
    assert _requests(_steps(standalone), "Maintenance") == {}
    assert _requests(_steps("If present, loosen the wheel nuts.", standalone), "") == {}
    assert _requests(_steps(standalone, "Do not loosen the wheel nuts."), "Wheel nut replacement") == {}


@pytest.mark.parametrize("text", [
    "Use the proper socket to remove the bolt.",
    "Remove both the wheel nuts and the axle nut with the proper socket.",
    "Do not use the proper size socket on the wheel nuts.",
    "Remove the appropriate socket from the bulb.",
    "Use the correct socket extension for the wheel nuts.",
    "Use a suitable socket and then another suitable socket for the wheel nuts.",
])
def test_does_not_assign_unrelated_or_ambiguous_edits(text):
    assert _requests(_steps(text), "Wheel nut removal") == {}


def test_ignores_uneditable_text_and_respects_section_boundaries():
    text = "Use the proper socket for the lug nuts."
    document = {"blocks": [
        {"type": "heading", "block_id": "a", "text": text},
        {"type": "paragraph", "block_id": "b", "protected_text": True, "text": text},
        {"type": "callout", "block_id": "c", "text": text},
        {"type": "paragraph", "block_id": "d", "text": "Use the proper socket size."},
        {"type": "heading", "block_id": "e", "text": "Installation"},
        {"type": "step", "text": text},
        {"type": "table", "block_id": "f", "columns": ["Fastener", "Thread size"],
         "rows": [["Wheel nuts", "15 mm"], [text, ""]]},
    ]}
    assert _requests(document, "") == {}
    assert socket_references(document) == {}


def test_protected_items_and_cells_do_not_supply_edit_slots():
    text = "Use the Correct-Size socket to loosen the axle nuts."
    nested = {"blocks": [{"type": "paragraph", "block_id": "inner", "text": text}]}
    document = {"blocks": [
        {"type": "ordered_list", "block_id": "l", "items": [
            {"text": text, "protected_text": True, **nested},
        ]},
        {"type": "table", "block_id": "t", "rows": [
            [text, {"text": text, "protected_text": True, **nested}],
            [{"text": "", **nested}],
        ]},
    ]}
    assert list(socket_edit_slots(document, "")) == [("inner", -1, "axle nut", "the Correct-Size socket")]


def test_empty_and_malformed_members_do_not_raise_or_trigger_edits():
    document = {"blocks": [
        None,
        {"type": "table", "columns": None, "rows": [None, {"cells": None}]},
        {"type": "step", "text": "Use an appropriate socket on the wheel nuts."},
        {"type": "ordered_list", "items": None},
    ]}
    assert _requests(document, "") == {}
    assert socket_references(document) == {}


_TERRAIN = {"region": "US", "model_year": 2015, "make": "GMC", "model": "Terrain"}


def test_reviewed_size_is_indexed_privately_for_the_exact_ordered_list_item():
    document = {"blocks": [{
        "type": "ordered_list", "block_id": "mount", "items": [
            "Seat the wheel.",
            "Using the proper size socket and the torque wrench, tighten the wheel nuts "
            "in a star pattern to 174 N⋅m (128 lb ft).",
        ],
    }]}
    original = deepcopy(document)
    cursor = Mock()
    vehicle = {"region": "us", "year": "2015", "make": "Gmc", "model": "TERRAIN"}
    assert index_tool_evidence(cursor, "revision", "article", document, "Mounting a wheel", vehicle) == 1
    cursor.execute.assert_called_once()
    revision, article, component, sizes, slots, sources = cursor.execute.call_args.args[1]
    assert (revision, article, component, sizes) == ("revision", "article", "wheel nut", ["22 mm"])
    assert slots.obj == [{"block_id": "mount", "item_index": 1, "phrase": "the proper size socket"}]
    assert sources and all(source.startswith("https://") for source in sources)
    assert document == original


@pytest.mark.parametrize("override", [
    {"region": "CA"}, {"region": None}, {"model_year": 2016, "year": 2015},
    {"make": "Chevrolet"}, {"model": "Acadia"},
])
def test_other_vehicles_retain_the_request_without_a_reviewed_size(override):
    document = _steps("Loosen the lug nuts using the proper socket.")
    assert list(tool_evidence(document, "", {**_TERRAIN, **override})) == [
        ("wheel nut", [], [{"block_id": "s0", "item_index": -1, "phrase": "the proper socket"}], []),
    ]


def test_generic_and_unrelated_instructions_do_not_receive_a_wheel_nut_size():
    assert not list(tool_evidence(_steps("Use the proper socket size."), "Maintenance", _TERRAIN))
    document = _steps("Use the proper socket size to loosen the axle nut.")
    assert list(tool_evidence(document, "", _TERRAIN)) == [
        ("axle nut", [], [{"block_id": "s0", "item_index": -1, "phrase": "the proper socket size"}], []),
    ]


def test_conflicting_source_sizes_survive_both_same_article_and_peer_indexing():
    explicit = "Loosen the wheel nuts with a 19 mm socket."
    request = "Use the correct socket to install the wheel nuts."
    assert list(tool_evidence(_steps(explicit), "", _TERRAIN)) == [("wheel nut", ["19 mm"], [], [])]
    combined, = tool_evidence(_steps(explicit, request), "", _TERRAIN)
    assert combined[:2] == ("wheel nut", ["19 mm", "22 mm"])
    assert combined[2] == [{"block_id": "s1", "item_index": -1, "phrase": "the correct socket"}]
    assert combined[3]


@pytest.mark.parametrize("scope", ["aftermarket only", "locking type", "non-OEM", "keyed"])
def test_nonstandard_hardware_cannot_receive_or_supply_a_factory_size(scope):
    request = "Use the proper socket to remove the wheel nuts"
    explicit = "Use a 17 mm socket to remove the wheel nuts"
    assert not list(tool_evidence(_steps(f"{request} ({scope}).", f"{explicit} ({scope})."), "", _TERRAIN))
    document = _steps(request + ".", explicit + ".")
    title = f"Wheel nuts ({scope})"
    assert not list(tool_evidence(document, title, _TERRAIN))
    document["blocks"].insert(0, {"type": "heading", "text": title})
    assert not list(tool_evidence(document, "", _TERRAIN))


def test_unqualified_caliper_bolts_cannot_cross_axles():
    generic = _steps("Use the proper socket on the brake caliper bolts.",
                     "Use a 13 mm socket for the brake caliper bolts.")
    request, = tool_evidence(generic, "Front brakes", _TERRAIN)
    assert request[:2] == ("brake caliper bolt", [])
    explicit = _steps("Use the proper socket on the front brake caliper bolts.",
                      "Use a 13 mm socket for the rear brake caliper bolts.")
    front, rear = tool_evidence(explicit, "Brakes", _TERRAIN)
    assert front[:2] == ("front brake caliper bolt", [])
    assert rear[:2] == ("rear brake caliper bolt", ["13 mm"])
