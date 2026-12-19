from hashlib import sha256
from unittest.mock import Mock
from uuid import uuid4

import pytest

from autodata_ingestion.article_lifecycle_store import persist_figure_labels
from autodata_ingestion.article_lifecycle_types import digest_json
from autodata_ingestion.figure_references import bankone_figure_labels
from autodata_ingestion.source_article_capture import capture_source_article
from test_bankone_graphic_positions import ASSET, GraphicReceipts
from test_source_article_capture import capture_fixture


def graphic(graphic_id, caption):
    return (f'<image width="600" src="api/source/MOTOR/graphic/{graphic_id}"></image>'
            f' <b>{caption}</b>').encode()


def receipt(graphic_id, digest):
    locator = sha256(f'{{"kind":"graphic","id":"{graphic_id}"}}'.encode()).hexdigest()[:24]
    return {"provider": "bankone", "role": "asset", "locator": "bankone:asset:" + locator,
            "sha256": digest, "media_type": "image/png"}


def test_figure_codes_use_displayed_bytes_even_when_receipts_are_reversed():
    first, second = receipt("12345678", "a" * 64), receipt("72", "b" * 64)
    svg = {**first, "role": "asset_original", "media_type": "image/svg+xml", "sha256": "c" * 64}
    first["derived_from_sha256"] = svg["sha256"]
    payload = graphic("12345678", "Fig. AB12ABC123456789.") + graphic("72", "Figure&nbsp;2")
    assert bankone_figure_labels(payload, [second, svg, first]) == {
        first["sha256"]: "AB12ABC123456789",
        second["sha256"]: "2",
    }


@pytest.mark.parametrize("markup", [
    b"<p>See Fig. 2.</p>",
    graphic("71", "See Fig. 2."),
    graphic("71", "Fig. 2-4"),
    graphic("71", "Fig. AB12ABC12345678."),
    graphic("71", "Fig. 2.").replace(b"<b>", b"<p>Other text</p><b>"),
    graphic("71", "Fig. 2.").replace(b"src=", b'src="extra" src='),
    graphic("71", "Fig. 2.").replace(b"api/", b"https://example.org/api/"),
    b"<template>" + graphic("71", "Fig. 2.") + b"</template>",
    b'<div style="display:none">' + graphic("71", "Fig. 2.") + b"</div>",
    b"<!--" + graphic("71", "Fig. 2.") + b"-->",
    b"\xff" + graphic("71", "Fig. 2."),
])
def test_only_explicit_adjacent_visible_captions_count(markup):
    assert bankone_figure_labels(markup, [receipt("71", "d" * 64)]) == {}


def test_ambiguous_graphics_do_not_borrow_a_label_from_another_image():
    first, second = receipt("71", "a" * 64), receipt("72", "b" * 64)
    caption = graphic("71", "Fig. 1.")
    assert bankone_figure_labels(caption, [second]) == {}
    assert bankone_figure_labels(caption, [{**first, "provider": "banktwo"}]) == {}
    assert bankone_figure_labels(caption, [{**first, "role": "asset_original"}]) == {}
    assert bankone_figure_labels(caption, [first, receipt("71", "c" * 64)]) == {}
    assert bankone_figure_labels(caption + graphic("72", "Fig. 1."), [first, second]) == {}
    assert bankone_figure_labels(caption + graphic("72", "Fig. 2."), [first, receipt("72", first["sha256"])]) == {}
    payload = caption + graphic("71", "Fig. 3.") + graphic("72", "Fig. 2.")
    assert bankone_figure_labels(payload, [first, second]) == {second["sha256"]: "2"}


def test_capture_attaches_labels_separately_from_the_source_projection(capture_fixture):
    payload = b"<p>Check the alignment marks.</p>" + graphic("71", "Fig. 2.")
    png = b"fixture-authorized-png"
    capture_fixture.body("bankone", payload, assets=[ASSET])
    capture_fixture.body("bankone", png, "image/png", ref=ASSET, kind="asset")
    captured = capture_source_article(
        capture_fixture.context("bankone"),
        registry={"bankone": GraphicReceipts(capture_fixture.registry["bankone"])},
        object_store=capture_fixture.objects,
    )
    digest = sha256(png).hexdigest()
    assert captured.figure_labels == {digest: "2"}
    assert [block["image_id"] for block in captured.source_document["blocks"] if block["type"] == "image"] == [digest]
    assert "Fig. 2." in captured.source_body
    assert "workshop_figure_labels" not in captured.resource_manifest[0]
    assert captured.source_fingerprint == digest_json({
        "provider": "bankone", "body_ref": "body", "body_sha256": sha256(payload).hexdigest(),
        "body_media_type": "text/html", "resource_manifest": captured.resource_manifest,
    })


def test_persist_figure_labels_limits_metadata_to_bound_digests_and_bare_labels():
    cur, snapshot = Mock(), uuid4()
    persist_figure_labels(cur, snapshot, {})
    for invalid in ({"bad": "1"}, {"a" * 64: "Fig. 2."}, {"a" * 64: "1a", "b" * 64: "1A"}):
        with pytest.raises(ValueError, match="invalid Workshop figure labels"):
            persist_figure_labels(cur, snapshot, invalid)
    cur.execute.assert_not_called()
    labels = {"a" * 64: "2", "b" * 64: "12345a"}
    persist_figure_labels(cur, snapshot, labels)
    cur.execute.assert_called_once()
    query, params = cur.execute.call_args.args
    assert "'text/html'" in query and "'application/hal+json'" in query
    assert params[1] == snapshot and params[0].obj == labels
