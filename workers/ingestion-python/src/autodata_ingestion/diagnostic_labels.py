"""Source-only scan-tool labels for replay of an archived diagnostic procedure."""

import re


_MODULE = re.compile(
    r"(?:(?P<brand>[A-Z][a-zA-Z]+)® )?"
    r"(?:(?:(?:Vehicle|Telematics) )?(?:Communication )?(?:Interface )?(?:Control )?Module"
    r"|Vehicle Communication Interface Module \(VCIM\)|Vehicle Interface Unit \(VIU\))"
)
_IDENTIFIERS = [
    "Electronic Serial Number (ESN)", "Station Identifier (STID)", "GM 8-digit part number",
    "Mobile Identification Number (MIN)", "Mobile Dialed Number (MDN)",
]
_MENU = ["Body", "Vehicle Communications Interface Module", "Special Functions", "B1000 Data"]
_BYTES = [f"DPID 11 Byte{number}:" for number in range(1, 5)]
_RECORD = re.compile(r"\bobserve\b.*\brecord\b.*\binformation\b", re.I)
_CALL = re.compile(r"\bbefore calling TAC\b", re.I)


def _paragraph(block):
    if block["type"] == "paragraph" and not block.get("protected_text"):
        return block["text"]
    return ""


def _module_brand(items):
    if len(items) != 5 or not all(isinstance(item, str) for item in items) or len(set(items)) != 5:
        return None
    brands = set()
    for item in items:
        match = _MODULE.fullmatch(item)
        if not match or item == "Module":
            return None
        if match["brand"]:
            brands.add(match["brand"])
    if (len(brands) == 1 and any(item.endswith(" (VCIM)") for item in items)
            and any(item.endswith(" (VIU)") for item in items)):
        return brands.pop()
    return None


def _record_sheet(items, brand):
    actions = ("Turn", "Connect", "Select", "Select", "Select")
    if not all(item.startswith((action + " ", action + ": ")) for item, action in zip(items[:5], actions, strict=True)):
        return False
    sheet = items[6]
    if (not isinstance(sheet, dict) or set(sheet) != {"text", "blocks"} or sheet["text"] != ""
            or len(sheet["blocks"]) != 1):
        return False
    fields = sheet["blocks"][0]
    return fields["type"] == "ordered_list" and not fields.get("protected_text") and fields["items"] == [
        "End Model Part Number:", "Mobile Equipment Identifier:", f"{brand}® Customer Identifier:",
        "Module Generation Identifier:", "Current Transceiver Identifier:", "Mobile Identification Number:",
        "Mobile Directory Number:",
    ]


def _footer_paths(blocks, brand):
    tool, service, table, notice = blocks[-4:]
    owner = re.fullmatch(r"Tech 2 is a Registered Trademark of ([A-Z][a-z]+ [A-Z][a-z]+) LLC", _paragraph(tool))
    if (not owner or table["type"] != "table" or not any(table["rows"])
            or not re.fullmatch(rf"{brand} is a Registered Trademark of [A-Z]+, LLC", _paragraph(service))
            or not re.fullmatch(rf"© [0-9]{{4}} {owner[1]}\. All rights reserved\.", _paragraph(notice))):
        return []
    return [f"/blocks/{len(blocks) - offset}/text" for offset in (4, 3, 1)]


def diagnostic_label_paths(document):
    """Require one complete, ordered sequence of label groups and return only the label leaves."""
    blocks = document["blocks"]
    groups, paths = [], []
    brand = None
    for index, block in enumerate(blocks):
        if block["type"] not in ("unordered_list", "ordered_list") or block.get("protected_text"):
            continue
        lead = _paragraph(blocks[index - 1]) if index else ""
        items = block["items"]
        path = f"/blocks/{index}/items"
        if block["type"] == "ordered_list":
            if (len(items) != 7 or not all(isinstance(item, str) for item in items[:6])
                    or not _RECORD.search(items[5])):
                continue
            if not brand or not _record_sheet(items, brand):
                return []
            groups.append("sheet")
            path += "/6/blocks/0/items"
        elif re.search(r"\bcomponent functional names:$", lead, re.I):
            brand = _module_brand(items)
            if not brand:
                return []
            groups.append("names")
        elif (record := _RECORD.search(lead)) and _CALL.search(lead, record.end()):
            if (items[:5] != _IDENTIFIERS or len(items) != 6
                    or items[5] not in ("Transceiver ID (Trans ID)", "Transceiver Identifier (Trans ID)")):
                return []
            groups.append("identifiers")
        elif re.split(r" ?/ ?", lead) == _MENU:
            context = _paragraph(blocks[index - 2]) if index >= 2 else ""
            if "Tech 2®" not in context or not re.search(r"\bVCIM\b", context) or items != _BYTES:
                return []
            groups.append("menu")
            paths.append(f"/blocks/{index - 1}/text")
        else:
            continue
        paths.extend(f"{path}/{offset}" for offset in range(len(items)))
    if groups != ["names", "identifiers", "menu", "sheet"]:
        return []
    return paths + _footer_paths(blocks, brand)
