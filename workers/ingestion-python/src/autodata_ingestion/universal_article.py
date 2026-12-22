"""Project the two providers' ordered documents onto the Workshop article schema.

Classify using the source, fill fields from the corresponding approved draft.
Unrepresentable structures stay in the ordered reader rather than flattening a
decision table, losing a diagram, or assigning a warning to the wrong step.
"""
import re

from .article_document import walk_ordered_list_items


_UNSUPPORTED = "ARTICLE_SCHEMA_UNSUPPORTED"
_INTRO = "full-prose:introduction:"
_DTC = re.compile(r"\b[PBCU][0-3][A-F0-9]{3}(?:[-:][A-F0-9]{2})?\b")
_BULLETIN = re.compile(
    r"\b(?:TSB|Bulletin|Recall)(?:\s+(?:No\.?|Number|ID))?[\s:#]+"
    r"((?=[A-Z0-9./-]*\d)[A-Z0-9]+(?:[./-][A-Z0-9]+)*)\b", re.I,
)
_ADMIN_LINE = re.compile(
    r"(?:follow (?:the )?normal SI diagnostics?|document (?:id|number)\s*[:#]\s*\d+|page \d+ of \d+|"
    r"(?:revision|version|change) (?:history|log)|(?:©|\(c\)|copyright) \d{4} [\w ,.&-]+all rights reserved|"
    r"no part of this (?:document|publication) may be reproduced[^.!?]*|all rights reserved)[.:]?", re.I,
)
_INSTRUCTION = re.compile(
    r"^(?:remove|install|inspect|disconnect|reconnect|connect|attach|detach|secure|unplug|isolate|"
    r"verify|measure|check|probe|test|repeat|tighten|loosen|replace|position|raise|lower|bleed|drain|"
    r"fill|refill|adjust|clean|lubricate|clear|cycle|start|stop|open|close)\s+\S", re.I,
)
_PHASE = re.compile(r"\b(removal|disassembly|inspection|installation|adjustment|bleeding)\b", re.I)
_SEVERITY = re.compile(r"^(danger|warning|caution|note)\s*[:\-–—]\s*", re.I)
_FIGURE = re.compile(r"\bfig(?:ure)?\.?\s+(\d{1,5}[A-Za-z]?)\b", re.I)
_TORQUE = r"(?:N\s*[·.-]?\s*m|(?:lb[ ·-](?:ft|in)|(?:ft|in)[ ·-]lb))"
_ELECTRICAL = r"(?:m?V|volts?|m?A|amps?|Ω|ohms?|k?Hz)"
_MEASURE = re.compile(
    rf"(?<!\w)[<>≤≥±~+-]?\d+(?:[.,/]\d+)?(?:\s*[-–]\s*\d+(?:[.,/]\d+)?)?\s*"
    rf"(?:{_TORQUE}|{_ELECTRICAL}|mm|cm|in|ft|kg|kPa|psi|rpm|ms|mL|L|qt|°[CF]?|degrees?|%)(?!\w)", re.I,
)

# Only classify explicit labels. A sentence mentioning a tool or battery is
# not evidence that the article calls for a particular tool or prerequisite.
_SECTIONS = {
    "prerequisites": r"prerequisites?|preparation|before (?:you begin|starting)|preliminary (?:steps|procedures?)",
    "post_service_verification": r"post[- ]service verification|repair verification|after repair|final checks?",
    "special_tools": r"special (?:service )?tools?(?: required)?|service tools?",
    "standard_tools": r"(?:required |standard )?tools?(?: required)?",
    "consumables": r"consumables|materials(?: required)?",
    "one_time_use_parts": r"(?:one[- ]time[- ]use|single[- ]use) parts",
    "summary": r"summary|abstract",
    "customer_concern": r"customer (?:concern|complaint)|symptoms?|condition",
    "root_cause": r"(?:root )?cause",
    "years": r"(?:model )?years?",
    "makes_models": r"makes?(?: and |/| )models?|models?(?: affected)?|affected models",
    "engines": r"engines?",
    "transmissions": r"transmissions?",
    "drivetrains": r"drivetrains?",
    "vin_ranges": r"vin(?: ranges?)?",
    "exclusions": r"exclusions?",
    "setup": r"(?:test )?setup|test conditions",
    "expected_normal": r"expected(?: normal| result| value)?|normal (?:result|reading)",
    "if_abnormal": r"if abnormal|abnormal (?:result|reading)",
    "decision_notes": r"decision notes?|diagnostic aids?",
    "theory": r"system (?:theory|overview|operation)|theory of operation|description and operation|overview",
    "diagnostic": r"diagnos(?:is|tics?|tic (?:procedure|steps|tests?))|troubleshooting|testing|circuit testing",
    "procedure": r"service(?: procedure)?|repair(?: procedure)?|procedures?|correction|instructions|"
                 rf"{_PHASE.pattern}(?: procedures?| instructions| steps)?",
    "specification": r"(?:torque |electrical |fluid |mechanical )?specifications?|capacities|fluids?",
}
_SECTION = re.compile("|".join(f"(?P<{key}>{pattern})" for key, pattern in _SECTIONS.items()), re.I)


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _section(text):
    match = _SECTION.fullmatch(text.rstrip(": ").strip())
    return match.lastgroup if match else None


def _cells(row):
    return row.get("cells", []) if isinstance(row, dict) else row


def _cell_text(cell):
    if not isinstance(cell, dict):
        return _text(cell)
    if any(cell.get(key) for key in ("rowspan", "colspan", "images")):
        raise ValueError(_UNSUPPORTED)
    pieces = [_text(cell.get("text"))]
    for child in cell.get("blocks", []):
        if child["type"] != "paragraph" or child.get("images"):
            raise ValueError(_UNSUPPORTED)
        pieces.append(_text(child.get("text")))
    return "\n".join(filter(None, pieces))


def _administrative(block):
    if block.get("images"):
        return False
    if block["type"] in ("paragraph", "heading"):
        return bool(_ADMIN_LINE.fullmatch(_text(block.get("text"))))
    if block["type"] != "table":
        return False
    columns = block.get("columns") or _cells(next(iter(block.get("rows", [])), []))
    headers = {_cell_text(c).casefold() for c in columns}
    return bool(
        headers & {"version", "revision", "rev", "rev."}
        and headers & {"date", "release date", "revision date", "changes", "change description"}
        and headers <= {"version", "revision", "rev", "rev.", "date", "release date", "revision date",
                        "changes", "change description", "description", "author", "modified by", "change"}
    )


def _service_indexes(blocks):
    # The bulletin reader omits a trailing search vocabulary. A value, DTC,
    # sentence, condition or directive cannot qualify as a keyword list.
    skip = set()
    for i, block in enumerate(blocks):
        if block.get("text") != "Additional SI Keywords" or not 0 < i < len(blocks) - 1:
            continue
        terms = blocks[i + 1]
        if (i + 2 < len(blocks) and blocks[i + 2]["type"] != "table") or any(
            item["type"] != "paragraph" or item.get("href") or item.get("images")
            for item in (block, terms)
        ):
            continue
        text = _text(terms.get("text"))
        if re.fullmatch(r"[A-Za-z]+(?: [A-Za-z]+){7,}", text) and not re.search(
            r"\b(?:if|when|before|after|unless|never|must|should|only|danger|warning|"
            r"caution|notice|avoid|do|the|be|not|install|remove|test|inspect)\b", text, re.I,
        ):
            skip.update((i, i + 1))
    return [i for i, block in enumerate(blocks) if i not in skip and not _administrative(block)]


def service_blocks(document):
    """Return original blocks in order, excluding only identified non-service content."""
    return [document["blocks"][i] for i in _service_indexes(document["blocks"])]


def _doc_type(kind, title, blocks):
    headings = " ".join(b.get("text", "") for b in blocks if b["type"] == "heading")
    primary = f"{kind} {title}".replace("_", " ")
    if re.search(r"\b(?:tsb|bulletin|recall)\b", primary, re.I) or any(
        _BULLETIN.match(b.get("text", "")) for b in blocks
    ):
        return "tsb"
    for label, pattern in (
        ("maintenance", r"maintenance|service schedule|service intervals?"),
        ("diagnostic", r"diagnos\w*|troubleshooting|dtcs?|pinouts?|pinpoint tests?"),
        ("specification", r"specifications?|specs?|capacities|fluid levels?|lifting|hoisting|torque chart"),
        ("theory", r"theory|overview|description and operation|system operation"),
        ("procedure", r"procedures?|replacement|removal|installation|r&r|repair"),
    ):
        if re.search(rf"\b(?:{pattern})\b", primary, re.I):
            return label
    if _DTC.search(title) or re.search(r"\b(?:diagnos\w*|testing|troubleshooting)\b", headings, re.I):
        return "diagnostic"
    if _PHASE.search(headings) or any(b["type"] in ("step", "ordered_list") for b in blocks):
        return "procedure"
    if re.search(r"\b(?:specifications?|capacities)\b", headings, re.I):
        return "specification"
    return "theory"


def _new_article(title, doc_type, category, component):
    return {
        "schema_version": "1.0", "doc_type": doc_type, "title": title, "summary": None,
        "applicability": {
            "years": None, "makes_models": [], "engines": [], "transmissions": [],
            "drivetrains": [], "vin_ranges": [], "exclusions": None,
        },
        "identifiers": {
            "dtcs": [], "bulletin_number": None, "system_category": _text(category) or None,
            "subsystems": [_text(component)] if _text(component) else [],
        },
        "safety_and_alerts": [], "prerequisites": [],
        "tools_and_materials": {"special_tools": [], "standard_tools": [], "consumables": [], "one_time_use_parts": []},
        "specifications": {"torque": [], "electrical_and_testing": [], "mechanical_and_fluids": []},
        "tsb_context": {"customer_concern": None, "root_cause": None, "affected_parts": []},
        "system_theory": [], "diagnostic_workflows": [], "pinouts_and_circuits": [],
        "service_procedures": [], "post_service_verification": [], "media": [],
    }


def _vehicle_scope(applicability, context):
    # Explicit article applicability takes precedence over a selected vehicle.
    if not context or any(applicability.values()):
        return
    year = context.get("year") or context.get("model_year")
    if re.fullmatch(r"(?:19|20)\d{2}", str(year)):
        applicability["years"] = str(year)
    make, model = _text(context.get("make")), _text(context.get("model"))
    if make and model:
        applicability["makes_models"].append(f"{make} {model}")
    size = context.get("engine_displacement_l")
    displacement = f"{size} L" if type(size) in (float, int) and 0 < size < 100 else ""
    engine = _text(context.get("engine")) or " ".join(filter(None, [displacement, _text(context.get("engine_variant"))]))
    for key, value in (("engines", engine), ("drivetrains", context.get("drivetrain")),
                       ("transmissions", context.get("transmission"))):
        if _text(value):
            applicability[key].append(_text(value))


def _spec(article, parameter, value, *, source_value, conditions=None, angle=None, notes=None, torque=False):
    specs = article["specifications"]
    if torque or re.search(rf"\d\s*{_TORQUE}\b", source_value, re.I):
        specs["torque"].append({
            "fastener": parameter, "value": value, "sequence_or_angle": angle,
            "notes": "\n".join(filter(None, (conditions, notes))) or None,
        })
        return
    conditions = "\n".join(filter(None, (conditions, notes))) or None
    if re.search(rf"\d\s*{_ELECTRICAL}\b", source_value, re.I):
        specs["electrical_and_testing"].append({
            "parameter": parameter, "expected_value": value, "conditions": conditions,
        })
    else:
        specs["mechanical_and_fluids"].append({"parameter": parameter, "value": value, "conditions": conditions})


_COLUMNS = {
    "tool_id": ("tool id", "tool number", "tool no", "tool #"),
    "name": ("tool name", "name", "tool"),
    "purpose": ("purpose", "use"),
    "pin": ("pin", "pin no", "terminal", "cavity"),
    "wire_color": ("wire color", "color", "colour"),
    "circuit": ("circuit", "circuit name", "circuit description", "signal"),
    "expected_reading": ("expected reading", "expected voltage", "reading"),
    "old_part_number": ("old part number", "old part no", "old p/n", "previous part number"),
    "new_part_number": ("new part number", "new part no", "new p/n", "updated part number"),
    "description": ("description", "part description"),
    "fastener": ("fastener", "bolt", "fastener name"),
    "parameter": ("parameter", "item", "application", "component", "fluid", "measurement"),
    "value": ("value", "expected value", "specification", "capacity", "torque", "tightening torque"),
    "sequence_or_angle": ("sequence", "angle", "sequence or angle", "sequence/angle"),
    "conditions": ("conditions", "condition", "test conditions"),
    "notes": ("notes", "note"),
}
_KEYS = {header: key for key, headers in _COLUMNS.items() for header in headers}


def _table(article, block, heading, conservative, *, origins, block_path):
    """Only project recognized tables with a complete one-to-one column map."""
    rows = iter(block.get("rows", []))
    columns = block.get("columns") or _cells(next(rows, []))
    headers = [_cell_text(c) for c in columns]
    keys = [_KEYS.get(h.casefold().rstrip(".")) for h in headers]
    if not keys or None in keys or len(set(keys)) != len(keys):
        raise ValueError(_UNSUPPORTED)
    # An authored table name may sit below a vehicle or equipment qualifier.
    # A symptom or cause heading already belongs to the bulletin prose.
    prior = _section(heading or "")
    if prior in ("customer_concern", "root_cause") and article["tsb_context"][prior]:
        heading = None
    labels = [text for text in (heading, _text(block.get("label")), _text(block.get("caption"))) if text]
    if not conservative:
        labels = list(dict.fromkeys(labels))
    context = "\n".join(labels) or None
    qualifier = "\n".join(text for text in labels if conservative or _section(text) != "specification")
    columns = set(keys)
    # v1 has no per-row qualifier for tools or affected parts. Never flatten
    # a variant-specific list into a recommendation for every vehicle.
    for text in labels:
        if text == article["title"]:
            continue
        if "tool_id" in columns and _section(text) not in ("special_tools", "standard_tools"):
            raise ValueError(_UNSUPPORTED)
        if columns & {"old_part_number", "new_part_number"} and not re.fullmatch(
            r"(?:(?:affected|replacement) )?parts(?: information| required)?|part numbers", text.rstrip(":"), re.I,
        ):
            raise ValueError(_UNSUPPORTED)
    pins = []
    projected = False
    for row_index, row in enumerate(rows, start=0 if block.get("columns") else 1):
        values = [_cell_text(c) or None for c in _cells(row)]
        if len(values) != len(keys) or not any(values):
            raise ValueError(_UNSUPPORTED)
        projected = True
        data = dict(zip(keys, values))
        if "pin" in data and columns <= {"pin", "wire_color", "circuit", "expected_reading"}:
            pins.append({"wire_color": None, "circuit": None, "expected_reading": None, **data})
        elif "tool_id" in data and columns <= {"tool_id", "name", "purpose", "description"}:
            if "description" in data:
                if "name" in data:
                    raise ValueError(_UNSUPPORTED)
                data["name"] = data.pop("description")
            article["tools_and_materials"]["special_tools"].append({"name": None, "purpose": None, **data})
        elif (article["doc_type"] == "tsb" and columns & {"old_part_number", "new_part_number"}
              and columns <= {"old_part_number", "new_part_number", "description"}):
            parts = article["tsb_context"]["affected_parts"]
            if origins is not None and data.get("description"):
                column = keys.index("description")
                cell = _cells(row)[column]
                if isinstance(cell, dict):
                    prefix = f"{block_path}/rows/{row_index}" + ("/cells" if isinstance(row, dict) else "")
                    origins[f"tsb_context/affected_parts/{len(parts)}/description"] = {
                        f"{prefix}/{column}/blocks/{i}/text" for i, _ in enumerate(cell.get("blocks", []))
                    }
            parts.append({
                "old_part_number": None, "new_part_number": None, "description": None, **data,
            })
        elif (columns <= {"fastener", "parameter", "value", "conditions", "sequence_or_angle", "notes"}
              and len(columns & {"fastener", "parameter"}) == 1 and data.get("value")):
            parameter = data.get("fastener") or data.get("parameter")
            if not parameter:
                raise ValueError(_UNSUPPORTED)
            torque = "fastener" in data or "torque" in headers[keys.index("value")].casefold()
            if not torque and data.get("sequence_or_angle"):
                raise ValueError(_UNSUPPORTED)
            conditions = "\n".join(filter(None, (qualifier, data.get("conditions")))) or None
            _spec(article, parameter, data["value"], source_value=data["value"], conditions=conditions,
                  angle=data.get("sequence_or_angle"), notes=data.get("notes"), torque=torque)
        else:
            raise ValueError(_UNSUPPORTED)
    if not projected:
        raise ValueError(_UNSUPPORTED)
    if pins:
        article["pinouts_and_circuits"].append({"connector_name": context, "pins": pins})


def _media(block, conservative):
    ref = _text(block.get("block_id"))
    if not ref or block.get("status") == "unavailable":
        raise ValueError(_UNSUPPORTED)
    alt, caption = _text(block.get("alt")), _text(block.get("caption"))
    if conservative and alt and alt not in (caption, "Article illustration"):
        caption = "\n".join(filter(None, (caption, alt)))
    caption = caption or alt or None
    media_type = block.get("media_type")
    if media_type not in ("scope_capture", "schematic", "exploded_view", "location_photo", "table"):
        media_type = None
        for pattern, key in ((r"schematic|wiring diagram", "schematic"), (r"exploded view", "exploded_view"),
                             (r"scope (?:trace|capture)|waveform", "scope_capture"), (r"location photo", "location_photo")):
            if re.search(rf"\b(?:{pattern})\b", caption or "", re.I):
                media_type = key
                break
    callouts = []
    for label in block.get("figure_layout", {}).get("labels", []):
        text = "\n".join(label["lines"])
        key, sep, description = text.partition(": ")
        callouts.append({"label": key if sep else None, "description": description if sep else text})
    return {"ref_id": ref, "media_type": media_type, "caption": caption, "callouts": callouts}


def _references(article):
    by_number = {}
    for media in article["media"]:
        match = _FIGURE.search(media["caption"] or "")
        if match:
            key = match[1].upper()
            by_number[key] = None if key in by_number else media["ref_id"]
    tools = [tool["tool_id"] for tool in article["tools_and_materials"]["special_tools"] if tool["tool_id"]]
    groups = article["service_procedures"] + article["diagnostic_workflows"]
    steps = [step for group in groups for step in group["steps"]]
    explicit = {number.upper() for step in steps for number in _FIGURE.findall(step["action"])}
    reserved = {by_number[number] for number in explicit if number in by_number}
    for step in steps:
        text = step["action"]
        figures = {number.upper() for number in _FIGURE.findall(text)}
        if len(figures) == 1:
            step["media_ref"] = by_number.get(next(iter(figures)))
        elif step["media_ref"] in reserved:
            step["media_ref"] = None
        if "tool_refs" in step:
            step["tool_refs"] = [t for t in tools if re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", text)]


def _append(fields, key, text):
    if isinstance(fields[key], list):
        fields[key].append(text)
    else:
        fields[key] = "\n".join(filter(None, (fields[key], text)))


def _tool(tools, text):
    match = re.match(r"^([A-Z][A-Z0-9./-]{0,32}\d[A-Z0-9./-]{0,16})\s*(?:[:–—]\s*|\s+)(.+)$", text)
    if match:
        tools["special_tools"].append({"tool_id": match[1], "name": match[2], "purpose": None})
    else:
        tools["special_tools"].append({"tool_id": None, "name": text, "purpose": None})


class _Extractor:
    def __init__(self, article, conservative, origins):
        self.origins = origins
        self.article = article
        self.conservative = conservative
        self.heading = None
        self.phase = None
        self.role = None
        self.group = None
        self.pending = False
        self.adjacent_step = None
        self.first_media = None
        self.first_alert = None
        self.codes = {}
        self.identify(article["title"] or "")

    def record(self, field, path):
        # A summary or bulletin field may combine multiple source passages.
        if self.origins is not None and field:
            self.origins.setdefault(field, set()).add(path)

    def identify(self, text):
        for code in _DTC.findall(text):
            self.codes[code] = None
        ids = self.article["identifiers"]
        if not ids["bulletin_number"] and (match := _BULLETIN.search(text)):
            ids["bulletin_number"] = match[1]

    def finish_section(self, following=None):
        # Keep heading chains such as a variant, a connector number, and a
        # test together. An illustration-only section needs its own caption.
        if not self.pending:
            return following
        if self.first_media or self.first_alert:
            target, key = (self.first_media, "caption") if self.first_media else (self.first_alert, "text")
            existing = target[key] or ""
            if self.heading not in existing:
                target[key] = "\n".join(filter(None, (self.heading, existing)))
            elif re.search(r"\d", self.heading):
                # Separate repeated numeric labels cannot be folded into one.
                raise ValueError(_UNSUPPORTED)
            return following
        if not following or len(self.heading) + len(following) > 1024:
            raise ValueError(_UNSUPPORTED)
        return self.heading + "\n" + following

    def start_section(self, heading, role, *, original=None):
        if not heading:
            raise ValueError(_UNSUPPORTED)
        if role not in {"expected_normal", "if_abnormal", "decision_notes", "setup"}:
            self.heading = self.finish_section(heading)
            self.pending = self.heading != self.article["title"]
            self.group = None
            self.first_media = None
            self.first_alert = None
            phases = set(_PHASE.findall((original or heading).casefold()))
            self.phase = next(iter(phases)) if len(phases) == 1 else None
        self.role = role or ("procedure" if self.phase else None)

    def require_before(self, *later_sections):
        # The reader groups procedural content by module. Once a later module
        # has started, adding an earlier one would reverse the instructions.
        if any(self.article[key] for key in later_sections):
            raise ValueError(_UNSUPPORTED)

    def workflow(self):
        self.require_before("service_procedures", "post_service_verification")
        self.pending = False
        if not self.group or "decision_notes" not in self.group:
            self.group = {"heading": self.heading, "setup": None, "steps": [], "decision_notes": []}
            self.article["diagnostic_workflows"].append(self.group)
        return self.group

    def service(self):
        self.require_before("post_service_verification")
        self.pending = False
        if not self.group or "phase" not in self.group:
            self.group = {"heading": self.heading, "phase": self.phase, "steps": []}
            self.article["service_procedures"].append(self.group)
        return self.group

    def theory(self, text):
        self.require_before("diagnostic_workflows", "service_procedures", "post_service_verification")
        self.pending = False
        if not self.group or "points" not in self.group:
            self.group = {"topic": self.heading, "points": []}
            self.article["system_theory"].append(self.group)
        points = self.group["points"]
        points.append(text)
        return f"system_theory/{len(self.article['system_theory']) - 1}/points/{len(points) - 1}"

    def alert(self, severity, text):
        scope = self.phase if self.phase in ("removal", "installation") else "global"
        if self.role == "diagnostic" or self.article["doc_type"] == "diagnostic" and not self.phase:
            scope = "testing"
        if not text:
            raise ValueError(_UNSUPPORTED)
        alert = {"severity": severity, "scope": scope, "text": text}
        self.first_alert = self.first_alert or alert
        alerts = self.article["safety_and_alerts"]
        alerts.append(alert)
        return f"safety_and_alerts/{len(alerts) - 1}/text"

    def step(self, text, number, diagnostic):
        group = self.workflow() if diagnostic else self.service()
        # Decision notes appear after the final step in their test.
        if group.get("decision_notes"):
            raise ValueError(_UNSUPPORTED)
        steps = group["steps"]
        if number is None:
            number = steps[-1]["step"] + 1 if steps else 1
        if type(number) is not int or not 1 <= number < 2**31:
            raise ValueError(_UNSUPPORTED)
        entry = {"step": number, "action": text, "media_ref": None}
        if diagnostic:
            entry.update(expected_normal=None, if_abnormal=None)
        else:
            entry.update(inline_specs=_MEASURE.findall(text), tool_refs=[], caution=None)
        steps.append(entry)
        self.adjacent_step = entry
        key = "diagnostic_workflows" if diagnostic else "service_procedures"
        return f"{key}/{len(self.article[key]) - 1}/steps/{len(steps) - 1}/action"

    def line(self, original, text, *, number=None, instruction=False):
        self.adjacent_step = None
        if not text:
            raise ValueError(_UNSUPPORTED)
        self.identify(text)
        if match := _SEVERITY.match(original):
            return self.alert(match[1].casefold(), _SEVERITY.sub("", text, count=1) or text)
        article = self.article
        role = self.role
        if instruction and role in ("setup", "decision_notes", "expected_normal", "if_abnormal"):
            self.role = role = "diagnostic"
        source_key, marker, source_tail = original.partition(":")
        inline = _section(source_key) if marker and source_tail.strip() else None
        if inline in ("customer_concern", "root_cause") and article["doc_type"] != "tsb":
            inline = None
        if inline and inline not in ("diagnostic", "procedure", "specification", "theory"):
            role = inline
            key, _, tail = text.partition(":")
            if _section(key) == role and tail.strip():
                text = tail.strip()
        if not role and article["doc_type"] != "theory" and not marker and _INSTRUCTION.match(original):
            instruction = True
        if self.pending and role == self.role and self.heading and _section(self.heading) == role:
            self.pending = False
        tools = article["tools_and_materials"]
        if role in ("prerequisites", "post_service_verification", "summary"):
            if role == "prerequisites":
                self.require_before("diagnostic_workflows", "service_procedures", "post_service_verification")
            _append(article, role, text)
            if role == "summary":
                return role
        elif role == "special_tools":
            _tool(tools, text)
        elif role in tools:
            _append(tools, role, text)
        elif role in article["applicability"]:
            _append(article["applicability"], role, text)
        elif role in ("customer_concern", "root_cause") and article["doc_type"] == "tsb":
            _append(article["tsb_context"], role, text)
            return f"tsb_context/{role}"
        elif role in ("expected_normal", "if_abnormal"):
            steps = self.workflow()["steps"]
            if not steps:
                raise ValueError(_UNSUPPORTED)
            _append(steps[-1], role, text)
        elif role in ("setup", "decision_notes"):
            group = self.workflow()
            if role == "setup" and (group["steps"] or group["decision_notes"]):
                raise ValueError(_UNSUPPORTED)
            _append(group, role, text)
        elif role == "theory":
            return self.theory(text)
        elif role == "diagnostic" or (role != "procedure" and article["doc_type"] == "diagnostic" and instruction):
            return self.step(text, number, True)
        elif instruction or role == "procedure":
            return self.step(text, number, False)
        elif marker and source_key.strip() and source_tail.strip() and (
            role == "specification" or article["doc_type"] == "specification" or _MEASURE.search(source_tail)
        ):
            parameter, _, value = text.partition(":")
            if not parameter.strip() or not value.strip():
                raise ValueError(_UNSUPPORTED)
            qualifier = self.heading if self.heading and _section(self.heading) != "specification" else None
            self.pending = False
            _spec(article, parameter.strip(), value.strip(), source_value=source_tail, conditions=qualifier)
        else:
            return self.theory(text)

    def visit(self, source, block, path):
        kind = block["type"]
        adjacent_step = self.adjacent_step
        self.adjacent_step = None
        if block.get("images") or kind in ("unknown", "link"):
            raise ValueError(_UNSUPPORTED)
        original, text = _text(source.get("text")), _text(block.get("text"))
        label = _text(block.get("label"))
        if kind == "heading" or (kind == "paragraph" and _section(original)):
            self.identify(text)
            self.start_section(text, _section(original), original=original)
        elif kind == "callout":
            label_match = re.match(r"^(danger|warning|caution|note)\b", label, re.I)
            prefix = _SEVERITY.match(original)
            severities = {match[1].casefold() for match in (label_match, prefix) if match}
            severity = next((s for s in ("danger", "warning", "caution") if s in severities), "note")
            if label_match:
                label = label[label_match.end():].lstrip(" :-–—")
            if prefix:
                text = _SEVERITY.sub("", text, count=1) or text
            if label:
                text = f"{label}: {text}"
            self.identify(text)
            self.record(self.alert(severity, text), path + "/text")
        elif kind == "image":
            media = _media(block, self.conservative)
            self.identify(media["caption"] or "")
            self.first_media = self.first_media or media
            if adjacent_step and not _FIGURE.search(adjacent_step["action"]):
                adjacent_step["media_ref"] = media["ref_id"]
            self.article["media"].append(media)
        elif kind == "table":
            _table(self.article, block, self.heading, self.conservative, origins=self.origins, block_path=path)
            self.identify(label)
            for row in block["rows"]:
                for cell in _cells(row):
                    self.identify(_cell_text(cell))
            self.pending = False
        elif kind in ("ordered_list", "unordered_list"):
            if label:
                self.identify(label)
                self.start_section(label, _section(label))
            if len(source["items"]) != len(block["items"]):
                raise ValueError(_UNSUPPORTED)
            for index, (item, number) in enumerate(walk_ordered_list_items(block)):
                before = source["items"][index]
                if isinstance(item, dict) and item.get("blocks"):
                    raise ValueError(_UNSUPPORTED)
                field = self.line(_cell_text(before), _cell_text(item), number=number, instruction=kind == "ordered_list")
                self.record(field, f"{path}/items/{index}" + ("/text" if isinstance(item, dict) else ""))
        elif kind in ("paragraph", "step"):
            if kind == "step" and (self.role in self.article["tools_and_materials"]
                                   or self.role in self.article["applicability"]):
                self.finish_section()
                self.heading = self.group = self.role = None
                self.pending = False
            if label:
                original, text = f"{label}: {original}", f"{label}: {text}"
            field = self.line(original, text, number=block.get("number"), instruction=kind == "step")
            self.record(field, path + "/text")
        elif kind != "break":
            raise ValueError(_UNSUPPORTED)


def _split_intro(document):
    blocks = document["blocks"]
    if blocks and blocks[0].get("block_id", "").startswith(_INTRO):
        return blocks[0]["text"], blocks[1:]
    return None, blocks


def extract_article(document, *, title="", kind="", component="", category="", context=None,
                    source_document=None, conservative=False, origins=None, single_use_lists=True):
    """Return a schema 1.0 record for a source or its validated ordered rewrite.

    A retry can retain supplementary labels that contained additional values.
    Unknown or ambiguous bindings always fail closed to the ordered reader.
    """
    summary, body = _split_intro(document)
    _, originals = _split_intro(source_document if source_document is not None else document)
    if len(originals) != len(body):
        raise ValueError(_UNSUPPORTED)
    for source, block in zip(originals, body):
        if source.get("block_id") != block.get("block_id") or source["type"] != block["type"]:
            raise ValueError(_UNSUPPORTED)
    indexes = _service_indexes(originals)
    blocks = [originals[i] for i in indexes]
    title = _text(title) or next((_text(b.get("text")) for b in blocks if b["type"] == "heading"), None)
    doc_type = _doc_type(_text(kind), title or "", blocks)
    article = _new_article(title, doc_type, category, component)
    article["summary"] = summary
    reader = _Extractor(article, conservative, origins)
    labels = set()
    if single_use_lists:
        from .procedure_rewrite_auto import single_use_part_slots

        _, labels = single_use_part_slots({"blocks": originals})
    for i in indexes:
        path = f"/blocks/{i}"
        # Only the list of verified names is material. The preceding instruction
        # and every subsequent service line still receive their own prose checks.
        if labels and f"{path}/items/0" in labels and not originals[i].get("label"):
            if body[i].get("items") != originals[i]["items"]:
                raise ValueError("ARTICLE_EXTRACTION_PROSE_MISMATCH")
            role = reader.role
            reader.role = "one_time_use_parts"
            reader.visit(originals[i], body[i], path)
            reader.role = role
        else:
            reader.visit(originals[i], body[i], path)
    reader.finish_section()
    content = ("system_theory", "service_procedures", "diagnostic_workflows", "safety_and_alerts", "media",
               "prerequisites", "post_service_verification", "pinouts_and_circuits")
    if not (article["summary"] or any(article[key] for key in content)
            or any(any(article[key].values()) for key in ("tools_and_materials", "specifications", "tsb_context"))):
        raise ValueError(_UNSUPPORTED)
    article["identifiers"]["dtcs"] = list(reader.codes)
    _vehicle_scope(article["applicability"], context)
    _references(article)
    return article
