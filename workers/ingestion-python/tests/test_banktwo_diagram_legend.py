"""Only proven diagram legends should skip the prose rewrite step."""

import json
from types import SimpleNamespace

import pytest

from autodata_ingestion.banktwo_diagram_legend import is_diagram_legend


def legend():
    labels = ["(G4) Body Ground", "(BL/WH) Blue White", "(P_2) Pin 2"]
    markup = (
        '<html><body><img type="image/svg+xml" hashyperlinks="true" '
        'src="/api/v1/content/carids/12/svgs/test-1?locale=en_US&amp;region=US">'
        '<br><a class="image">Enlarge</a>'
        + "".join(f"<br><span>{label} </span>" for label in labels)
        + "</body></html>"
    )
    resource = SimpleNamespace(
        media_type="application/hal+json",
        source_uri="https://example.org/v1/content/carids/12/resource?path=/api/v1/content/carids/12/guid/sheet-1",
        payload=json.dumps({"title": "Test circuit", "_embedded": {"data": {"content": markup}}}).encode(),
    )
    image = {"type": "image", "status": "available", "media_type": "image/png", "storage_key": "placed"}
    return resource, {"blocks": [image] + [{"type": "paragraph", "text": label} for label in labels]}


def test_legend_matches_only_the_complete_readable_key():
    resource, document = legend()
    descriptor = {"title": "Test circuit"}
    assert is_diagram_legend(resource, document, descriptor)
    assert not is_diagram_legend(resource, document, {"title": "Other"})
    document["blocks"][0]["status"] = "unavailable"
    assert not is_diagram_legend(resource, document, descriptor)
    document["blocks"][0]["status"] = "available"
    document["blocks"][1]["text"] = "(G3) Body Ground"
    assert not is_diagram_legend(resource, document, descriptor)


@pytest.mark.parametrize(("old", "new"), [
    (b"/carids/12/", b"/carids/13/"),
    (b"svgs/test-1", b"guid/test-1"),
    (b"<span>", b"<span hidden>"),
    (b"Body Ground", b"Check the ground before starting."),
])
def test_other_scopes_and_prose_stay_out_of_legend_path(old, new):
    resource, document = legend()
    resource.payload = resource.payload.replace(old, new)
    if old == b"Body Ground":
        document["blocks"][1]["text"] = "(G4) " + new.decode()
    assert not is_diagram_legend(resource, document, {"title": "Test circuit"})
