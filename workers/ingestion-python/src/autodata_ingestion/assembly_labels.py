"""Source-only tool and component labels for an archived shaft assembly procedure."""

import re


_SHAFTS = {"Mainshaft": 4, "Input Shaft": 2}
_TOOL = re.compile(
    r"- J ([0-9]+(?:-[0-9]+)?) (?:(?:1st/2nd|3rd/4th) )?"
    r"(?:Press Tube(?: Adapter)?|Synchronizer Installer|Mainshaft Bearing Installer|Bearing Race Installer)"
)
_SYNCHRONIZER = r"(?:inner cone|friction cone|blocking ring)"
# Match the authored identifiers, including the absent 4.2. An unnumbered
# continuation, a different component or a directive is outside these groups.
_GROUPS = {
    4: ((1, 3, 4, 5, 6), re.compile(rf"The (?:3rd speed gear(?: {_SYNCHRONIZER})?|thrust washer)")),
    5: ((1, 2, 3, 4, 5), re.compile(
        rf"(?:4th gear (?:{_SYNCHRONIZER}|thrust washer)|3rd/4th synchronizer retainer ring)"
    )),
    9: ((1, 2, 3, 4), re.compile(rf"The 2nd speed gear(?: {_SYNCHRONIZER})?")),
    10: ((1, 2, 3, 4), re.compile(rf"The (?:retainer ring|{_SYNCHRONIZER})")),
    11: ((1, 2, 3), re.compile(r"The 1st speed gear(?: caged needle bearing)?")),
}


def _tool_sections(blocks):
    sections = [(index, block["text"]) for index, block in enumerate(blocks) if block.get("text") in _SHAFTS]
    if [name for _, name in sections] != list(_SHAFTS):
        return []
    indices = []
    identifiers = set()
    for start, name in sections:
        image = start + 2 + _SHAFTS[name]
        if (image >= len(blocks) or blocks[image]["type"] != "image" or blocks[image].get("status") != "available"
                or any(row["type"] != "paragraph" or row.get("protected_text") for row in blocks[start:image])
                or blocks[start + 1]["text"] != "^ Tools Required"):
            return []
        for row in blocks[start + 2:image]:
            tool = _TOOL.fullmatch(row["text"])
            if not tool or tool[1] in identifiers:
                return []
            identifiers.add(tool[1])
        indices.extend(range(start, image))
    return indices


def _component_group(blocks, start, number):
    parent = blocks[start]["text"]
    if not parent.startswith("Install "):
        return []
    if number in (4, 9):
        if not (re.search(r"\bpress:$", parent) and re.search(r"\border\b", parent)
                and re.search(r"\bJ[ -]?[0-9]+", parent)):
            return []
    elif not re.search(r"\border:$", parent):
        return []

    ordinals, component = _GROUPS[number]
    end = start + 1 + len(ordinals)
    if end >= len(blocks):
        return []
    following = blocks[end]
    if number in (5, 10):
        if following["type"] != "image":
            return []
    elif following["type"] != "paragraph" or not following["text"].startswith(f"{number}.{ordinals[-1] + 1}. "):
        return []

    names = set()
    for ordinal, row in zip(ordinals, blocks[start + 1:end], strict=True):
        if number == 11 and ordinal == 1:
            # The archived normalizer stored the first 11.x prefix across a
            # second step number and its text. Keep both fields exactly.
            if (row["type"] != "step" or type(row.get("number")) is not int or row["number"] != number
                    or row.get("protected_text") or row["text"] != "1.The 1st speed gear bearing spacer"):
                return []
            continue
        if row["type"] != "paragraph" or row.get("protected_text"):
            return []
        prefix = f"{number}.{ordinal}. "
        name = row["text"][len(prefix):]
        if not row["text"].startswith(prefix) or not component.fullmatch(name) or name in names:
            return []
        names.add(name)
    return range(start + 1, end)


def assembly_label_paths(document):
    """Return the exact source paths available to the v55 shaft-label successor."""
    blocks = document["blocks"]
    indices = _tool_sections(blocks)
    if not indices:
        return []
    groups = []
    for index in range(indices[0], len(blocks)):
        row = blocks[index]
        number = row.get("number")
        if row["type"] != "step" or type(number) is not int or number not in _GROUPS:
            continue
        group = _component_group(blocks, index, number)
        if group:
            groups.append(number)
            indices.extend(group)
    if groups != list(_GROUPS):
        return []
    return [f"/blocks/{index}/text" for index in sorted(indices)]
