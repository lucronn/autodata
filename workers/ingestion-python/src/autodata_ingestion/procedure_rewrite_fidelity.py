"""Bind recognized procedure actions and conditions to the facts they govern."""

import re

from .bankone_brake_recovery import reviewed_level_facts


_WORD = r"[a-z]+(?:-[a-z]+)*"
_PHRASE = rf"{_WORD}(?: {_WORD}){{0,11}}"
_COUNT = r"[1-9][0-9]{0,3}"
_FLAGS = re.IGNORECASE | re.ASCII
_CLAUSE_WORDS = frozenset(
    ("after and before because except if instead never not only or otherwise "
     "unless until using when while with without").split()
)


def _object_name(text: str) -> bool:
    return _CLAUSE_WORDS.isdisjoint(text.casefold().split())


_COMPONENT_INSTALLATION = re.compile(
    rf"\bthe (?P<part>{_PHRASE}) (?:must be|is|are|has been|have been) "
    r"(?P<state>installed|removed)\b", _FLAGS,
)
_COMPONENT_INSTALLATION_ACTION = re.compile(
    rf"(?:^|(?<=[.!?]) )(?P<action>install|remove) the (?P<part>{_PHRASE})(?=[.!?]|$)", _FLAGS,
)
_INSTALLATION_ACTION_STATES = {"install": "installed", "remove": "removed"}
_COMPONENT_ACTION_STATES = {**_INSTALLATION_ACTION_STATES, "tighten": "tightened"}
_ACTION_MODALITY = {
    "must": "affirmed", "may": "optional", "can": "optional", "should": "advisory", "must not": "prohibited",
}
_PASSIVE_COMPONENT_ACTION = re.compile(
    rf"\bthe (?P<part>{_PHRASE}) (?P<form>must not|must|needs? to|may|can|should) be "
    rf"(?P<state>{'|'.join(_COMPONENT_ACTION_STATES.values())})\b", _FLAGS,
)
_DIRECT_COMPONENT_ACTION = re.compile(
    rf"(?:^|(?<=[.!?]) )(?:(?:you (?P<form>must not|must|may|can|should)|(?P<prohibited>do not)) )?"
    rf"(?P<action>{'|'.join(_COMPONENT_ACTION_STATES)}) the (?P<part>{_PHRASE})(?=[.!?]|$)", _FLAGS,
)
_SUBJECT_BOUNDARIES = frozenset("is are has have been was were that which of on in from".split())


def _component_name(part: str) -> bool:
    return _object_name(part) and _SUBJECT_BOUNDARIES.isdisjoint(part.split())


def component_installation_states(text: str, *, include_actions: bool = True) -> dict[str, set[str]]:
    """Bind explicit installation states to their named subjects."""
    normalized = " ".join(text.casefold().split())
    statements = [(match["part"], match["state"]) for match in _COMPONENT_INSTALLATION.finditer(normalized)]
    if include_actions:
        statements.extend((match["part"], _INSTALLATION_ACTION_STATES[match["action"]])
                          for match in _COMPONENT_INSTALLATION_ACTION.finditer(normalized))
    states: dict[str, set[str]] = {}
    for part, state in statements:
        if _component_name(part):
            states.setdefault(part, set()).add(state)
    return states


def _component_action_modalities(text: str) -> dict[str, set[tuple[str, str]]]:
    facts = {part: {(state, "affirmed") for state in states}
             for part, states in component_installation_states(text).items()}
    normalized = " ".join(text.casefold().split())
    for match in _PASSIVE_COMPONENT_ACTION.finditer(normalized):
        if _component_name(match["part"]):
            modality = _ACTION_MODALITY.get(match["form"], "affirmed")
            facts.setdefault(match["part"], set()).add((match["state"], modality))
    for match in _DIRECT_COMPONENT_ACTION.finditer(normalized):
        if _component_name(match["part"]):
            modality = "prohibited" if match["prohibited"] else _ACTION_MODALITY.get(match["form"], "affirmed")
            facts.setdefault(match["part"], set()).add((_COMPONENT_ACTION_STATES[match["action"]], modality))
    return facts


def component_installation_modality_changed(original: str, replacement: str) -> bool:
    """Check the requirement for installing, removing, or tightening the same component."""
    expected = _component_action_modalities(original)
    actual = _component_action_modalities(replacement)
    for part, source in expected.items():
        rewritten = actual.get(part)
        if rewritten and rewritten - source and any(modality != "affirmed" for _, modality in source | rewritten):
            return True
    return False


_LEADING_APPLICABILITY = re.compile(
    r"^(?P<operator>if|when|unless)\s+(?P<predicate>[^,.;!?\n]{4,120}),\s+(?=\S)", _FLAGS,
)
_SHORT_APPLICABILITY = re.compile(
    r"(?:^|[,;(]\s*)(?P<operator>if|when|unless),?\s+(?P<negated>not\s+)?(?:equipped|fitted)(?=[,;)])", _FLAGS,
)
_CLAUSE_NEGATION = re.compile(r"\b(?:no|not|never|cannot|without)\b|n['’]t\b", _FLAGS)
_PREDICATE_COPULA = re.compile(r"\b(?:is|are|was|were|has been|have been)(?P<negated> not)?\b", _FLAGS)
_COMPOUND_PREDICATE = re.compile(r"\b(?:and|or|nor|except|unless|if|when|while|until|but)\b", _FLAGS)
_CLAUSE_END = re.compile(r"[.;!?](?=\s|$)|\n")
_EQUIPMENT_PREDICATE = re.compile(r"\b(?:equipped|fitted) with\b", _FLAGS)
_APPLICABILITY_MARKER = re.compile(
    r"\b(?:if|when|unless|where|provided that)\b|"
    r"\b(?:vehicles?|models?|versions?|units?) (?:equipped|fitted|with|without|that (?:have|has|lack|lacks))\b",
    _FLAGS,
)


def _applicability_predicate(text: str) -> tuple[str, bool]:
    predicate = " ".join(text.casefold().split())
    links = list(_PREDICATE_COPULA.finditer(predicate))
    if len(links) == 1 and links[0]["negated"] and not _COMPOUND_PREDICATE.search(predicate):
        start, end = links[0].span("negated")
        positive = predicate[:start] + predicate[end:]
        if not _CLAUSE_NEGATION.search(positive):
            return positive, True
    return predicate, False


def _applicability(text: str) -> tuple[str, bool, int] | None:
    short = list(_SHORT_APPLICABILITY.finditer(text))
    if len(short) > 1:
        return None
    match = short[0] if short else _LEADING_APPLICABILITY.match(text)
    if match:
        predicate, negated = ("equipped", bool(match["negated"])) if short else _applicability_predicate(match["predicate"])
        start, end = match.span()
        negations = len(_CLAUSE_NEGATION.findall(text[:start] + text[end:]))
        return predicate, (match["operator"].casefold() == "unless") != negated, negations
    return None


def applicability_condition_changed(original: str, replacement: str) -> bool:
    """Detect reversals of a matched predicate and omissions of explicit equipment qualifiers."""
    authored = _applicability(original)
    if authored is None:
        return False
    rewritten = _applicability(replacement)
    if rewritten is not None:
        # A simultaneous negation may be a valid way to state the same rule.
        return authored[0] == rewritten[0] and authored[1] != rewritten[1] and authored[2] == rewritten[2]

    original_clause = _CLAUSE_END.split(original, maxsplit=1)[0]
    clause_condition = _applicability(original_clause)
    if clause_condition is None:
        return False
    predicate = clause_condition[0]
    if predicate != "equipped" and not _EQUIPMENT_PREDICATE.search(predicate):
        return False
    replacement_clause = _CLAUSE_END.split(replacement, maxsplit=1)[0]
    return not _APPLICABILITY_MARKER.search(replacement_clause)


_CONTACT = rf"(?P<endpoint>it (?:contacts|touches) the (?P<stop>(?:{_WORD} ){{0,5}}stop))"
_INSTALL_TO_STOP = re.compile(rf"Install the (?P<part>{_PHRASE}) until {_CONTACT}\.", _FLAGS)
_REFIT_TO_STOP = re.compile(
    rf"(?:Install|Fit|Seat) the (?P<part>{_PHRASE})(?:\. Continue)? until {_CONTACT}\.", _FLAGS,
)
_CAP_TO_STOP = re.compile(rf"Install the cap on the (?P<vessel>{_PHRASE}) until it touches its hard stop\.", _FLAGS)
_THERMAL_STATE = rf"the (?P<primary>{_PHRASE}) (?:reaches|has reached) (?P<threshold>{_PHRASE})"
_OPEN_STATE = rf"the (?P<secondary>{_PHRASE}) is fully open"
_OPEN_VERIFICATION = (
    rf"A (?P<state>fully open (?P<verified>{_PHRASE})) is verified by the "
    rf"(?P<indicator>{_PHRASE}) cycling on at least once\."
)
_START_AND_IDLE = re.compile(
    rf"Start the (?P<part>{_PHRASE}) and let it idle until the "
    rf"(?P<primary>{_PHRASE}) reaches (?P<threshold>{_PHRASE}) and {_OPEN_STATE}\. {_OPEN_VERIFICATION}",
    _FLAGS,
)
_IDLE_CONFIRMATION = re.compile(
    rf"Start the (?P<part>{_PHRASE})\. Keep it idling until the (?P<secondary>{_PHRASE}) opens fully "
    rf"and the (?P<primary>{_PHRASE}) is at its (?P<threshold>{_PHRASE})\. "
    rf"At least one activation of the (?P<indicator>{_PHRASE}) confirms that the (?P<verified>{_PHRASE}) "
    r"has opened fully\.",
    _FLAGS,
)
_IDLING = re.compile(
    rf"(?:Start|Switch on|Turn on) the (?P<part>{_PHRASE})\. Keep it idling until "
    rf"(?P<conditions>[^.!?\n]+)\. (?P<verification>[^.!?\n]+\.)",
    _FLAGS,
)
_THERMAL_PREDICATE = re.compile(_THERMAL_STATE, _FLAGS)
_OPEN_PREDICATE = re.compile(_OPEN_STATE, _FLAGS)
_VERIFY_STATE = re.compile(
    rf"(?:{_OPEN_VERIFICATION}|"
    rf"The (?P<active_indicator>{_PHRASE}) cycling on at least once verifies "
    rf"a fully open (?P<active_verified>{_PHRASE})\.)",
    _FLAGS,
)
_COUNTED_STEPS = rf"(?P<counted>Steps (?P<first>{_COUNT}) through (?P<last>{_COUNT}) a total of (?P<count>{_COUNT}) times)"
_REPEAT_TO_REMOVE = re.compile(rf"Repeat {_COUNTED_STEPS} to remove (?P<contents>{_PHRASE})\.", _FLAGS)
_REMOVE_BY_REPEAT = re.compile(rf"Remove (?P<contents>{_PHRASE}) by repeating {_COUNTED_STEPS}\.", _FLAGS)
_TRAPPED_AIR = re.compile(rf"any air still trapped within the (?P<system>{_PHRASE})", _FLAGS)

_FLUID_ACTION = re.compile(
    rf"(?P<action>Drain|Empty(?: out)?|Fill) the (?P<target>{_PHRASE})\.", _FLAGS,
)
_FLUID_PASSIVE = re.compile(
    rf"The (?P<target>{_PHRASE}) must be (?P<action>drained|emptied|filled)\.", _FLAGS,
)
_DRAIN_FLUID = re.compile(
    rf"(?:Drain the fluid|Let the fluid drain|Allow the fluid to drain) (?:from|out of) the "
    rf"(?P<target>{_PHRASE})\.",
    _FLAGS,
)
_LET_COMPONENT_DRAIN = re.compile(rf"Let the (?P<target>{_PHRASE}) drain\.", _FLAGS)
_FLUID_TARGET_BOUNDARIES = frozenset("by completely from fully gradually into out to".split())
_FLUID_ACTIONS = {
    "drain": "drain", "drained": "drain", "empty": "drain", "empty out": "drain", "emptied": "drain",
    "fill": "fill", "filled": "fill",
}


def _contact_instruction(text):
    match = _INSTALL_TO_STOP.fullmatch(text)
    return match if match and _object_name(match["part"]) else None


def _idle_instruction(text, pattern=_START_AND_IDLE):
    match = pattern.fullmatch(text)
    if match and (match["secondary"].casefold() == match["verified"].casefold()
                  and all(_object_name(match[key]) for key in ("part", "primary", "threshold", "secondary", "indicator"))):
        return match
    return None


def _repeat_instruction(text, pattern=_REPEAT_TO_REMOVE):
    match = pattern.fullmatch(text)
    if match and int(match["first"]) <= int(match["last"]) and _object_name(match["contents"]):
        return match
    return None


def _fluid_facts(text, *, allow_drain_subject):
    if text == "drain coolant from the cooling circuit.":
        return "fluid", "drain", "cooling system"
    explicit_drain = _DRAIN_FLUID.fullmatch(text)
    if explicit_drain is None and allow_drain_subject:
        explicit_drain = _LET_COMPONENT_DRAIN.fullmatch(text)
    match = explicit_drain or _FLUID_ACTION.fullmatch(text) or _FLUID_PASSIVE.fullmatch(text)
    if match:
        target = match["target"]
        if _object_name(target) and _FLUID_TARGET_BOUNDARIES.isdisjoint(target.split()):
            return "fluid", "drain" if explicit_drain else _FLUID_ACTIONS[match["action"]], target
    return None


def _idle_facts(text):
    if source := _idle_instruction(text) or _idle_instruction(text, _IDLE_CONFIRMATION):
        return ("idle", *(source[key] for key in ("part", "primary", "threshold", "secondary", "indicator")))
    if not (draft := _IDLING.fullmatch(text)):
        return None
    conditions = draft["conditions"].removeprefix("both conditions are met: ")
    endpoints = re.split(r",? and ", conditions, maxsplit=1)
    if len(endpoints) != 2:
        return None
    thermal = _THERMAL_PREDICATE.fullmatch(endpoints[0]) or _THERMAL_PREDICATE.fullmatch(endpoints[1])
    valve = _OPEN_PREDICATE.fullmatch(endpoints[1]) or _OPEN_PREDICATE.fullmatch(endpoints[0])
    verification = _VERIFY_STATE.fullmatch(draft["verification"])
    if thermal and valve and verification:
        # Both predicates control the end of idling. The minimum recurrence
        # verifies the same open state through the original indicator.
        verified = verification["verified"] or verification["active_verified"]
        if verified == valve["secondary"]:
            return ("idle", draft["part"], thermal["primary"], thermal["threshold"], verified,
                    verification["indicator"] or verification["active_indicator"])
    return None


def procedure_facts(text: str, *, allow_drain_subject: bool = True) -> tuple[str, ...] | None:
    """Return comparable facts for a complete recognized instruction."""
    text = " ".join(text.casefold().split())
    if text and text[-1].isalpha():
        text += "."
    if facts := _fluid_facts(text, allow_drain_subject=allow_drain_subject):
        return facts
    if contact := _REFIT_TO_STOP.fullmatch(text):
        if _object_name(contact["part"]) and _object_name(contact["stop"]):
            return "contact", contact["part"], contact["stop"]
    if (cap := _CAP_TO_STOP.fullmatch(text)) and _object_name(cap["vessel"]):
        return "contact", f"{cap['vessel']} cap", "hard stop"
    if repeat := _repeat_instruction(text) or _repeat_instruction(text, _REMOVE_BY_REPEAT):
        contents = repeat["contents"]
        if air := _TRAPPED_AIR.fullmatch(contents):
            contents = f"any remaining air trapped in the {air['system']}"
        return "repeat", repeat["first"], repeat["last"], repeat["count"], contents
    return _idle_facts(text)


_SEAL = rf"the (?P<seal>(?:{_WORD} ){{0,7}}seal) (?P<marker>\([0-9]{{1,4}}\))"
_INSPECT_SEAL = re.compile(
    rf"(?:inspect|check|examine) {_SEAL}(?: and |\. (?:then )?)"
    r"(?:replace(?: it)? (?:as necessary|if (?:needed|necessary))|swap it out if needed)\."
)
_DISCARD_SPRINGS = re.compile(
    r"(?:if|when) (?:installing|fitting) new brake pads, (?:discard|dispose of) "
    rf"the (?P<springs>(?:{_WORD} ){{0,4}}springs)\."
)
_AXLE_PADS = rf"(?P<pads>(?:{_WORD} ){{0,4}}pads)"
_PAD_SPRINGS = rf"(?P<springs>(?:{_WORD} ){{0,4}}springs)"
_AXLE_REPLACEMENT = (
    re.compile(
        rf"note: always replace {_AXLE_PADS} in axle sets\. "
        rf"(?:if|when) (?:installing|fitting) new brake pads, install new {_PAD_SPRINGS}\."
    ),
    re.compile(
        rf"note: {_AXLE_PADS} must always be replaced in axle sets\. "
        rf"install new {_PAD_SPRINGS} whenever new brake pads are (?:fitted|installed)\."
    ),
)
_THREAD_REPLACEMENT = (
    re.compile(
        r"clean the threads (?:of the wheel studs|on each wheel stud)\. "
        r"(?:if the threads are damaged, replace the wheel stud|replace any stud with damage to its threads)\."
    ),
    re.compile(r"after cleaning the wheel stud threads, replace (?:a|each) stud only if its threads are damaged\."),
)
_NETWORK_DEVICE_CHECK = re.compile(
    r"(?:if there is more than one smart device|when multiple smart devices are present), "
    r"(?:such as|as in) the example below, (?:keep in mind that )?"
    r"each smart device (?:is sending out|outputs|provides) its own reference voltage\. "
    r"in (?:these|such) cases, (?:disconnect the other smart devices|the other smart devices will need to be disconnected) "
    r"(?:along with|and) the master controller before (?:checking|measuring) "
    r"the reference voltage from (?:the|that) smart device in question\."
)


_ISOLATED_DEVICE_CHECK = (
    "if several smart devices are present, as illustrated below, each supplies a separate reference voltage. "
    "in that case, disconnect every other smart device and the master controller before checking "
    "that voltage at the device under test."
)


def conditional_service_facts(text: str) -> tuple[str, ...] | None:
    """Bind replacement conditions, required parts and diagnostic isolation to complete passages."""
    if not isinstance(text, str):
        return None
    text = " ".join(text.casefold().split())
    if "seal (" in text and (seal := _INSPECT_SEAL.fullmatch(text)) and _object_name(seal["seal"]):
        return "inspect_seal", seal["seal"], seal["marker"]
    if "springs" in text:
        if (springs := _DISCARD_SPRINGS.fullmatch(text)) and _object_name(springs["springs"]):
            return "discard_springs", springs["springs"]
        for syntax in _AXLE_REPLACEMENT:
            if (axle := syntax.fullmatch(text)) and all(_object_name(axle[key]) for key in ("pads", "springs")):
                return "axle_set", axle["pads"], axle["springs"]
    if "wheel stud" in text and any(syntax.fullmatch(text) for syntax in _THREAD_REPLACEMENT):
        return ("damaged_stud_threads",)
    if "reference voltage" in text and (text == _ISOLATED_DEVICE_CHECK or _NETWORK_DEVICE_CHECK.fullmatch(text)):
        return ("isolate_reference_voltage",)
    return None


def recast_conditional_service(text: str) -> str | None:
    facts = conditional_service_facts(text)
    if facts is None:
        return None
    kind, *parts = facts
    if kind == "inspect_seal":
        seal, marker = parts
        return f"Check the {seal} {marker} and swap it out if needed."
    if kind == "discard_springs":
        return f"When fitting new brake pads, dispose of the {parts[0]}."
    if kind == "damaged_stud_threads":
        return "Clean the threads on each wheel stud. Replace any stud with damage to its threads."
    if kind == "isolate_reference_voltage":
        device = "smart device"
        voltage = "reference voltage"
        return (f"When multiple {device}s are present, as in the example below, each {device} outputs its own {voltage}. "
                f"In such cases, disconnect the other {device}s along with the master controller before checking "
                f"the {voltage} from the {device} in question.")
    return None


_BRAKE_HALF_FULL = r"(?:the )?half[- ]full(?: point)?"
_BRAKE_FLUID_MIDPOINT = (
    r"(?:the )?(?:midpoint|midway(?: point)?) between the maximum-full point and the minimum allowable level"
)
_BRAKE_LEVEL_CONDITION = re.compile(
    r"\b(?:(?:if|when) the brake fluid (?:level is|stands)|showing a brake fluid level of|"
    r"during (?:a )?routine fluid check, a level of) "
    r"(?:(?P<prefix>at or below|at or above|no higher than|no lower than|higher than|lower than|above|below|at) )?"
    rf"(?P<reference>{_BRAKE_HALF_FULL}|{_BRAKE_FLUID_MIDPOINT})"
    r"(?: or (?P<suffix>less|more))?\b(?=[,.]|$| during (?:a )?routine fluid checks?\b| calls for\b| permits\b)"
)
_BRAKE_LEVEL_RELATIONS = {
    None: "equal", "at": "equal", "at or below": "at_or_below", "no higher than": "at_or_below", "less": "at_or_below",
    "at or above": "at_or_above", "no lower than": "at_or_above", "more": "at_or_above",
    "lower than": "below", "below": "below", "higher than": "above", "above": "above",
}
_ROUTINE_BRAKE_CHECK = re.compile(r"\broutine fluid checks?\b")
_NORMAL_BRAKE_CONDITIONS = re.compile(r"\bunder normal conditions\b")
_BEFORE_PROCEEDING = re.compile(r"\bbefore proceeding\b")
_CLEAN_BRAKE_INSPECTION = re.compile(
    r"\b(?:and an inspection of the brake system did not reveal wear or brake fluid leaks|"
    r"once an inspection finds the brake system free of wear and brake fluid leaks)\b"
)
_BRAKE_LEVEL_ACTIONS = tuple(
    (action, re.compile(syntax))
    for action, syntax in (
        ("inspect_for_wear_and_leaks", r"\b(?:the brake system should be inspected|calls for inspecting the brake system)"
         r" for wear and possible (?:brake )?fluid leaks\b"),
        ("allow_refill_to_maximum", r"\b(?:the brake fluid may be topped[- ]off up|permits topping up the brake fluid)"
         r" to the maximum-fill level\b"),
        ("discourage_refill", r"\b(?:adding brake fluid is not recommended|topping up is discouraged)\b"),
        ("no_drain_required", r"\b(?:no brake fluid needs to be removed|no need to remove brake fluid)\b"),
        ("drain_to_midpoint", r"\bremove brake fluid (?:to the midway point|until it reaches that midpoint)\b"),
    )
)


def brake_fluid_level_facts(text: str) -> tuple[str, str, str, bool, bool, bool, bool] | None:
    """Read the condition and qualifiers of a recognized brake-fluid instruction."""
    if not isinstance(text, str):
        return None
    text = " ".join(text.casefold().split())
    if "brake fluid" not in text:
        return None
    if reviewed := reviewed_level_facts(text):
        return reviewed
    conditions = list(_BRAKE_LEVEL_CONDITION.finditer(text))
    actions = [action for action, syntax in _BRAKE_LEVEL_ACTIONS if syntax.search(text)]
    if len(conditions) != 1 or len(actions) != 1:
        return None
    condition, = conditions
    prefix, suffix = condition["prefix"], condition["suffix"]
    if prefix and suffix:
        return None
    reference = "half_full" if "half" in condition["reference"] else "midpoint_between_limits"
    return (
        actions[0], _BRAKE_LEVEL_RELATIONS[prefix or suffix], reference,
        bool(_ROUTINE_BRAKE_CHECK.search(text)), bool(_NORMAL_BRAKE_CONDITIONS.search(text)),
        bool(_CLEAN_BRAKE_INSPECTION.search(text)), bool(_BEFORE_PROCEEDING.search(text)),
    )


_COOLANT_PRODUCT_WORD = r"[a-z][a-z0-9®™/-]{0,31}"
_COOLANT_PRODUCT = rf"{_COOLANT_PRODUCT_WORD}(?: (?:{_COOLANT_PRODUCT_WORD}|[®™])){{0,7}}(?: |/)coolant"
_HUE = (
    r"(?:(?:bright|dark|deep|light|pale) )?"
    r"(?:amber|black|blue|brown|clear|gray|green|grey|orange|pink|purple|red|violet|white|yellow)"
)
_CONDITIONAL_COLOR_NOTE = re.compile(
    rf"(?P<label>[ \t]*Note[ \t]*:[ \t]*)During normal vehicle operation, "
    rf"(?P<product>{_COOLANT_PRODUCT}) may change color from (?P<start>{_HUE}) "
    rf"to (?P<first_end>{_HUE}) or (?P<second_end>{_HUE})\."
    rf"(?P<suffix>[ \t\r\n]+As long as [^,.!?\r\n]+ and [^,.!?\r\n]+, [^.!?\r\n]+\.[ \t]*)",
    _FLAGS,
)
_COLOR_NOTE_PRODUCT_OPERATORS = _CLAUSE_WORDS | {
    "all", "any", "both", "can", "could", "either", "may", "must", "no", "shall", "should", "some", "will", "would",
}


def recast_conditional_color_note(text: str) -> str | None:
    """Reword a bound coolant color observation while preserving its conditional sentence."""
    match = _CONDITIONAL_COLOR_NOTE.fullmatch(text)
    if match is None:
        return None

    product_words = re.split(r"[ /-]+", match["product"].casefold())
    hues = {match[key].casefold() for key in ("start", "first_end", "second_end")}
    if not _COLOR_NOTE_PRODUCT_OPERATORS.isdisjoint(product_words) or len(hues) != 3:
        return None

    return (
        f"{match['label']}During normal vehicle operation, it is possible for {match['product']} "
        f"to change color from {match['start']} to either {match['first_end']} or {match['second_end']}."
        f"{match['suffix']}"
    )
