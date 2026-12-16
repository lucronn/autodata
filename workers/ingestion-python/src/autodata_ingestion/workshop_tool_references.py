"""Find explicit socket sizes and matching editing slots in ordered repair documents."""

import re
from collections.abc import Iterator


# Never match a trailing "nut" or "bolt" alone. Keep position and component
# qualifiers in the key so nearby parts cannot silently exchange specifications.
_TARGET = re.compile(
    r"\b(?:(?:front|rear|left|right|upper|lower|inner|outer|driver side|passenger side) )*"
    r"(?:wheel lug nut|wheel nut|lug nut|wheel bolt|wheel hub nut|axle nut|"
    r"spark plug|glow plug|oil drain plug|oil pan drain plug|oil filter (?:housing )?cap|"
    r"brake caliper (?:(?:guide pin|slide pin|bracket|mounting) )?bolt|"
    r"brake bleeder screw|crankshaft pulley bolt|oxygen sensor|air conditioner pressure sensor)s?\b"
)
_OTHER_PART = re.compile(
    r"\b(?:nuts?|bolts?|studs?|plugs?|screws?|sensors?|fasteners?|caps?|"
    r"connectors?|bulbs?|lamps?|wires?|terminals?|fuses?|boots?|covers?|washers?|"
    r"clips?|retainers?|locks?|brackets?|seals?|housings?|front|rear|upper|lower)\b"
)
# Require a direct relationship between tool and part. A second object in
# between ("use a 10 mm socket on the bracket, then remove the lug nuts")
# would otherwise ascribe the bracket's size to the lug nuts.
_CONNECTING_WORDS = frozenset("""
    use using with requires require needs need takes take a an the and torque wrench
    to for on from all both each these two three four five six eight
    remove loosen tighten install replace fit check unscrew secure
""".split())
_NONSTANDARD = re.compile(
    r"\b(?:aftermarket|custom|non[- ]?(?:factory|standard|oem)|locking|keyed|"
    r"tamper[- ]resistant|anti[- ]theft|wheel locks?)\b", re.I
)
_UNCERTAIN = re.compile(
    r"\b(?:not|never|avoid|except|without|instead|rather|wrong|incorrect|or|if|unless|"
    r"may|might|could|usually|typically|depending|approx(?:imately)?|optional|varies|"
    r"possibly|where fitted|as equipped|torx|allen|hex bit|ball joint)\b|n['’]t\b", re.I
)
_SOCKET = r"\bsocket\b(?=\s*(?:$|[.,:;)]|(?:wrench|and|with|on|to|for|then|before|when|while|in|from)\b))"
_VAGUE = re.compile(
    r"\b(?:(?:an?|the)\s+)?"
    r"(?:(?:proper|correct|appropriate|suitable|right|specified|required)(?:[\s-]+sized?)?|"
    r"(?:properly|correctly|appropriately|suitably)[\s-]+sized)\s+"
    r"(?:socket\s+size\b|" + _SOCKET + ")", re.I
)
_SIZE = (
    r"(?<![\w./-])(?:(?P<mm>[1-9]\d?(?:\.5)?)[\s-]*mm|"
    r"(?P<inch>(?:1[ -])?[1-9]\d?/(?:2|4|8|16|32)|[12])[\s-]*(?:in(?:ch(?:es)?)?\.?|[″”\"]))"
)
_SIZED = re.compile(
    _SIZE + r"\s+(?:(?:deep|impact|thin[- ]wall|spark plug|(?:6|six|12|twelve)[- ]point)\s+)*"
    + _SOCKET, re.I
)


def _certain(text):
    return (
        "socket" in text.lower()
        and not _NONSTANDARD.search(text)
        and not _UNCERTAIN.search(text)
        and len(re.findall(r"\bsockets?\b", text, re.I)) == 1
    )


def socket_phrase(text: str) -> re.Match | None:
    """Return just the replaceable vague phrase, including its determiner."""
    if _certain(text):
        return _VAGUE.search(text)
    return None


def _target(text, tool=None):
    if tool:
        text = text[:tool.start()] + " socket " + text[tool.end():]
    text = " ".join(text.lower().replace("-", " ").split())
    match = _TARGET.search(text)
    if not match:
        return None
    before, after = text[:match.start()], text[match.end():]
    if _OTHER_PART.search(before + " " + after):
        return None
    # Unrecognized modifiers (e.g. "locking lug nut") change the tool needed.
    if re.search(r"\w$", before.rstrip()) and not re.search(
        r"\b(?:the|an?|all|both|each|these|on|for|to|from|of|remove|loosen|tighten|"
        r"install|replace|fit|check|torque|[1-9]|two|three|four|five|six|eight)\s+$",
        before,
    ):
        return None
    if tool:
        between = before.rpartition("socket")[2] if "socket" in before else after.partition("socket")[0]
        if not set(re.findall(r"[a-z]+", between)) <= _CONNECTING_WORDS:
            return None
    name = match.group().removesuffix("s")
    return re.sub(r"(?:wheel )?lug nut$", "wheel nut", name)


def _size(match):
    if match["mm"]:
        return match["mm"] + " mm"
    inches = match["inch"].replace("-", " ")
    if "/" in inches:
        numerator, denominator = inches.split()[-1].split("/")
        if int(numerator) >= int(denominator):
            return None
    return inches + " in"


def _text(item):
    if isinstance(item, dict) and item.get("protected_text"):
        return ""
    value = item.get("text") if isinstance(item, dict) else item
    return value if isinstance(value, str) else ""


def _table_rows(block):
    columns = block.get("columns")
    rows = block.get("rows")
    if not isinstance(rows, list):
        return
    columns = [_text(cell).lower().strip() for cell in columns] if isinstance(columns, list) else []
    socket_table = (len(columns) == 2 and columns[0] in ("fastener", "component", "part")
                    and columns[1] in ("socket", "socket size"))
    for row in rows:
        cells = row.get("cells") if isinstance(row, dict) else row
        if not isinstance(cells, list):
            continue
        if socket_table and len(cells) == 2:
            # Only an explicit socket header supplies a missing tool name.
            size = _text(cells[1]).strip()
            if re.fullmatch(_SIZE, size, re.I):
                size += " socket"
            if _SIZED.fullmatch(size):
                yield [(None, f"{_text(cells[0])}: {size}")]
        for cell in cells:
            if isinstance(cell, dict) and cell.get("protected_text"):
                continue
            yield [(None, _text(cell))]
            if isinstance(cell, dict):
                yield from _groups(cell.get("blocks"), _text(cell))


def _groups(blocks, title=""):
    """Keep adjacent prose in its own scope. Direct table cells supply evidence only."""
    if not isinstance(blocks, list) or _NONSTANDARD.search(title or ""):
        return
    group = []
    special_section = False
    for block in blocks:
        if not isinstance(block, dict) or block.get("protected_text"):
            block = {}
        kind = block.get("type")
        if kind == "heading":
            special_section = bool(_NONSTANDARD.search(_text(block)))
        if special_section:
            kind = None
        block_id = block.get("block_id")
        if kind in ("step", "paragraph"):
            group.append(((block_id, -1), _text(block)))
            continue
        if group:
            yield group
            group = []
        if kind in ("ordered_list", "unordered_list"):
            items = block.get("items", [])
            if isinstance(items, list):
                yield [((block_id, index), _text(item)) for index, item in enumerate(items)]
                for item in items:
                    if isinstance(item, dict) and not item.get("protected_text"):
                        yield from _groups(item.get("blocks"), _text(item))
        elif kind == "table":
            yield from _table_rows(block)
    if group:
        yield group


def socket_references(document: dict, title: str = "") -> dict[str, set[str]]:
    """Collect every explicit size for a named part, retaining conflicts for review."""
    references = {}
    for group in _groups(document.get("blocks"), title):
        for _, text in group:
            if "socket" not in text.lower():
                continue
            for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text):
                match = _SIZED.search(sentence)
                if not match or not _certain(sentence):
                    continue
                prefix = sentence[:match.start()].rstrip()
                if re.search(r"\d(?:\s*(?:mm|in))?(?:\s*(?:[-–—,/]|to|and))?$", prefix, re.I):
                    continue
                target = _target(sentence, match)
                size = _size(match)
                if target and size:
                    references.setdefault(target, set()).add(size)
    return references


def _standalone_target(text, phrase, title, neighbors):
    if not re.fullmatch(r"\s*(?:use|choose|select|fit)\s+", text[:phrase.start()], re.I):
        return None
    if not re.fullmatch(r"(?:\s+wrench)?[.!]?\s*", text[phrase.end():], re.I):
        return None
    targets = set()
    for context in [title or "", *neighbors]:
        if _UNCERTAIN.search(context) or _NONSTANDARD.search(context):
            return None
        target = _target(context)
        if target:
            targets.add(target)
        elif _OTHER_PART.search(context.lower()):
            return None
    return targets.pop() if len(targets) == 1 else None


def socket_edit_slots(document: dict, title: str) -> Iterator[tuple[str, int, str, str]]:
    """Yield block ID, item index (-1 for prose), named part, and exact source phrase."""
    for group in _groups(document.get("blocks"), title):
        for index, (slot, text) in enumerate(group):
            if not slot or not isinstance(slot[0], str) or not slot[0]:
                continue
            phrase = socket_phrase(text)
            if not phrase:
                continue
            target = _target(text, phrase)
            if not target:
                neighbors = [item[1] for item in group[max(0, index - 1):index + 2]]
                target = _standalone_target(text, phrase, title, neighbors)
            if target:
                yield slot[0], slot[1], target, phrase.group()
