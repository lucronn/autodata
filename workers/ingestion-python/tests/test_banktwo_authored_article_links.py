"""Circuit links require an unambiguous authored token in one immutable table cell."""

from copy import deepcopy
from hashlib import sha256

import pytest

from autodata_ingestion.banktwo_authored_article_links import banktwo_inline_article_links


def digest(text):
    return sha256(text.encode()).hexdigest()


def path(number):
    return f"/api/v1/content/carids/17/guid/circuit-{number}"


def binding(number):
    return {"source_id_sha256": digest(path(number)), "target_ref_sha256": digest(f"target-{number}")}


def anchor(number):
    return f'<a href="{path(number)}">{number}</a>'


NUMBERS = range(101, 114)
LINKED = [n for n in NUMBERS if n != 107]
TEXT = ", ".join(map(str, NUMBERS))
CONTENTS = ", ".join(anchor(n) if n in LINKED else str(n) for n in NUMBERS)
HTML = (
    "<table><tbody><tr><th>Part</th><th>Circuits</th></tr>"
    f"<tr><td>Fuse</td><td>{CONTENTS}</td></tr></tbody></table>"
)
TABLE = {"type": "table", "block_id": "fuses", "rows": [["Part", "Circuits"], ["Fuse", TEXT]]}
SOURCE = {"blocks": [TABLE, {"type": "image", "block_id": "drawing"}]}
BINDINGS = [binding(n) for n in LINKED]


def test_each_authorized_circuit_binds_to_the_exact_cell_without_changing_it():
    original = deepcopy(SOURCE)
    reader = deepcopy(SOURCE)
    reader["blocks"][0]["rows"][1] = {"cells": ["Fuse", {"text": TEXT}]}
    slots = banktwo_inline_article_links(HTML, BINDINGS, SOURCE, reader)
    assert SOURCE == original
    assert len(slots) == 12
    assert sorted(slots, key=lambda slot: slot["label"]) == [
        {
            "block_id": "fuses", "table_row": 1, "item_index": 1,
            "label": str(n), "label_sha256": digest(str(n)), "cell_sha256": digest(TEXT),
            "authored_id_sha256": digest(path(n)), "target_ref_sha256": digest(f"target-{n}"),
        }
        for n in LINKED
    ]
    selected = banktwo_inline_article_links(HTML, [binding(102), binding(107)], reader, SOURCE)
    assert selected == [slot for slot in slots if slot["label"] == "102"]
    plain_span = HTML.replace(", 107,", ", <span>107</span>,")
    assert banktwo_inline_article_links(plain_span, BINDINGS, SOURCE, reader) == slots
    assert not banktwo_inline_article_links(HTML, [], SOURCE, reader)
    conflict = {**binding(101), "target_ref_sha256": digest("different")}
    assert not banktwo_inline_article_links(HTML, [*BINDINGS, conflict], SOURCE, reader)


@pytest.mark.parametrize("change", [
    {"rows": [["Fuse", TEXT]]},
    {"rows": [TABLE["rows"][0], [TEXT, "Fuse"]]},
    {"rows": [*TABLE["rows"], ["Relay", TEXT]]},
    {"block_id": "other-table"},
    {"rows": [TABLE["rows"][0], ["Fuse", TEXT.replace("102", "987")]]},
    {"rows": [TABLE["rows"][0], ["Fuse", TEXT.replace("107", "908")]]},
    {"rows": [TABLE["rows"][0], ["Fuse", TEXT.replace(", ", ",")]]},
    {"rows": [TABLE["rows"][0], ["Fuse", {"text": TEXT, "table_header": True}]]},
    {"rows": [TABLE["rows"][0], ["Fuse", {"text": TEXT, "images": [{"type": "image"}]}]]},
])
def test_cell_must_be_unique_and_identical_at_the_same_source_and_reader_location(change):
    changed = {"blocks": [{**TABLE, **change}]}
    assert not banktwo_inline_article_links(HTML, BINDINGS, SOURCE, changed)
    assert not banktwo_inline_article_links(HTML, BINDINGS, changed, SOURCE)


@pytest.mark.parametrize("invalid", [
    HTML * 2,
    HTML.replace(path(102), path(101)),
    HTML.replace(path(101), "/unsupported"),
    HTML.replace("<a ", "<a hidden ", 1),
    HTML.replace("<a ", '<a href="/other" ', 1),
    HTML.replace(anchor(101), f"<b>{anchor(101)}</b>"),
    HTML.replace(anchor(101), f"<span>{anchor(101)}</span>"),
    HTML.replace(">101</a>", "><span>101</span></a>"),
    HTML.replace(">101</a>", ">10</a>1"),
    HTML.replace(f"{anchor(101)}, {anchor(102)}", f'<a href="{path(101)}">101, 102</a>'),
    HTML.replace(f"<td>{CONTENTS}</td>", f"<th>{CONTENTS}</th>"),
    HTML.replace(">101</a>", ">111</a>"),
])
def test_ambiguous_or_changed_markup_leaves_the_entire_cell_as_plain_text(invalid):
    assert not banktwo_inline_article_links(invalid, BINDINGS, SOURCE, SOURCE)


def test_mixed_width_circuit_numbers_bind_only_to_whole_authored_tokens():
    text = "10, 101, 102"
    document = {"blocks": [{**TABLE, "rows": [["Fuse", text]]}]}
    html = f"<table><tr><td>Fuse</td><td>{anchor(10)}, {anchor(101)}, 102</td></tr></table>"
    targets = [binding(10), binding(101)]
    links = banktwo_inline_article_links(html, targets, document, document)
    assert {link["label"] for link in links} == {"10", "101"}
    partial = html.replace(anchor(10), "10").replace(anchor(101), anchor(10) + "1")
    assert not banktwo_inline_article_links(partial, targets, document, document)


def test_duplicate_circuit_tokens_are_rejected_even_if_the_whole_cell_matches():
    duplicate = TEXT.replace("107", "101")
    source = {"blocks": [{**TABLE, "rows": [["Fuse", duplicate]]}]}
    assert not banktwo_inline_article_links(HTML.replace("107", "101"), BINDINGS, source, source)


def test_existing_paragraph_slots_have_no_table_fields():
    source = {"blocks": [{"type": "paragraph", "block_id": "p", "text": "See 101."}, TABLE]}
    slots = banktwo_inline_article_links(f"<p>See {anchor(101)}.</p>" + HTML, [binding(101)], source, source)
    assert len(slots) == 2
    assert next(slot for slot in slots if slot["block_id"] == "p") == {
        "block_id": "p", "item_index": -1, "label": "101", "label_sha256": digest("101"),
        "authored_id_sha256": digest(path(101)), "target_ref_sha256": digest("target-101"),
    }
