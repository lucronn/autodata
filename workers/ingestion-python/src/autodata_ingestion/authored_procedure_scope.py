"""Preserve authored location markers, procedure referrals and explicit checks."""

import re

from .procedure_rewrite_auto import require_coolant_condition, require_proximity_scope
from .procedure_rewrite_diagnostic_recovery import diagnostic_answer_labels, recast_unit_referral
from .procedure_rewrite_full import _get
from .retained_inline_article_links import INLINE_LINKS_FIELD, inline_article_link_labels
from .service_procedure_scope import service_procedure_facts


_ACTION = re.compile(r"(remove|install|open|close)(?:\s*—\s*(\S.*))?", re.I)
_LOCATED_PART = re.compile(r"(.+?)\s*\((\d+)\)\s*@\s*(.+?)\s*\((\d+)\)")
_NUMBERED_PART = re.compile(r"(.+?)\s*(\(\d+\))")
_VERIFY_FIRST = re.compile(
    r"(?:when|once)\s+(?:you are\s+)?(?:sure|certain)\s+(?:that\s+)?([^,]+),\s*(\S.*)", re.I,
)
_TEMPORAL_CLAUSE = re.compile(r"(?:when|once|after)\s+([^,]+),\s*(\S.*)", re.I)
_VERIFICATION = re.compile(
    r"^(?:before\s+[^,]+,\s*)?(?:(?:first|when|once|after)\b[ ,]+)?(?:you\s+(?:are|have)\s+)?"
    r"(?:make\s+)?(?:sure|certain|verify|verified|verifying|confirm|confirmed|confirming|ensure|ensuring|check|checking)\b",
    re.I,
)
_TIMING_MARK = re.compile(
    r"(?:(?P<guide>using (?:the|this) (?:illustration|diagram) as a guide), )?"
    r"mark the (?:(?:timing )?chain link|link in the timing chain) "
    r"(?:that (?:aligns|lines up) with|(?:that is )?(?:aligned|in line) with) "
    r"the timing mark (?:on|of) the "
    r"(?P<side>lh|rh|left(?:[ -]hand)?|right(?:[ -]hand)?) (?P<cam>intake|exhaust) vct assembly"
    r"(?P<shown>,? as (?:shown|illustrated))?\.?"
)
_LIN_WIRE = re.compile(r"the lin bus (?:is|uses|communicates (?:on|over)) (?:a single|one) wire\b")
_LIN_FAILURES = re.compile(
    r"\b(?:opens|open circuits), high resistance, shorts? to ground(?:/| or )power, "
    r"poor terminal drag, (?:(?:or|and) )?connectors (?:that are )?not fully seated\b"
)
_CHECK_FAILURES = r"(?:inspect|check) for (?:these (?:types? of )?|such |the (?:listed|above) )(?:faults|failures)"
_TERMINAL_PROBES = r"(?:the )?proper terminal test probes"
_LIN_PROBE_CHECK = re.compile(
    rf"(?:us(?:e|ing) {_TERMINAL_PROBES},? (?:to )?{_CHECK_FAILURES}"
    rf"|{_CHECK_FAILURES} (?:with|using) {_TERMINAL_PROBES})\.?"
)
_LIN_REFERENCE_CHECK = re.compile(
    r"test(?:ing)?(?:/| or )monitor(?:ing)? (?:the )?"
    r"(?:lin bus reference voltage|reference voltage (?:on|of) the lin bus)"
    r"(?:\. (?:the result|this))? can help (?:determine|identify) "
    r"(?:(?:what|which) type of |which |the type of )(?:failure|fault) to (?:inspect|check) for\.?"
)
_COOLANT_CONCENTRATION = re.compile(
    r"for (?:all |any )?other (?:target )?concentrations?, "
    r"(?:use|adjust the mixture with) (?P<coolant>[^,]+?)"
    r"(?: and/or distilled water (?:to|t) (?:get to|achieve) the desired concentration|, distilled water, or both)"
    r"\. (?:refer to|see) (?P<reference>[^.]+)\.?"
)


def _words(text):
    return " ".join(text.casefold().split())


def _callout(number):
    return rf"\s*(?:\({number}\)|\[{number}\])"


def _keeps_location(wording, part, part_number, location, location_number):
    relation = r"\s*(?:@\s*|(?:at|in|on|to|from|into|onto|off(?: of)?|out of)\s+(?:the\s+)?)"
    return re.search(
        re.escape(_words(part)) + _callout(part_number) + relation
        + re.escape(_words(location)) + _callout(location_number),
        _words(wording),
    ) is not None


def _component_action(original):
    component, separator, operation = original.partition("»")
    action = _ACTION.fullmatch(operation.strip()) if separator else None
    component = component.strip()
    return component, action, _LOCATED_PART.fullmatch(component) if action else None


def authored_replacement_title(original):
    """Recognize a service title only when the source names the same component."""
    component, action, _ = _component_action(original)
    if not action or action[1] not in ("Remove", "Install") or not action[2]:
        return None
    numbered = _NUMBERED_PART.fullmatch(component)
    part = numbered[1].strip() if numbered else component
    match = re.fullmatch(r"([A-Z][A-Za-z0-9-]*(?: [A-Z][A-Za-z0-9-]*)+)( - (?:Right|Left) Side)?", part)
    if not match:
        return None
    name, side = match.groups()
    title = name + " Replacement"
    sides = (side,) if side else (" - Right Side", " - Left Side")
    if action[2] == title or any(action[2] == title + suffix for suffix in sides):
        return action[2]
    return None


_COOLANT = "Engine Coolant"
_BLEED = f"{_COOLANT} Air Bleed"
_PUMP = "Water Pump"
_HOSE_AT_PUMP = re.compile(rf"{_BLEED} Hose\s*\(([1-9][0-9]*)\)\s*@\s*{_PUMP}")
_PIPE_TITLE = f"{_BLEED} Pipe Replacement"
_HOUSING_PIPE = f"{_COOLANT} Thermostat Housing Pipe"
_PIPE_ROUTES = (
    (f"{_COOLANT} Flow Control Valve", _HOUSING_PIPE),
    ("Engine Radiator", "Radiator Surge Tank", _HOUSING_PIPE),
    (_PUMP, "Water Inlet Pipe"),
)
_ROUTE_DESCRIPTIONS = (
    "One runs from the valve that controls the flow of engine coolant to the pipe on the thermostat housing. "
    "Another runs from the engine radiator through its surge tank and ends at that same pipe. "
    "The third runs from the water pump to the pipe at the water inlet."
)


def recast_coolant_hose_routes(original):
    """Share one heading only for the general reference and all three ordered routes."""
    component, action, _ = _component_action(original)
    if not action or action[1] not in ("Remove", "Install") or not action[2]:
        return None
    hose = _HOSE_AT_PUMP.fullmatch(component)
    if not hose:
        return None
    routes = [f"{_PIPE_TITLE} ({' to '.join(parts)})" for parts in _PIPE_ROUTES]
    references = ", ".join((_PIPE_TITLE, *routes[:-1], "or " + routes[-1]))
    if action[2] != references:
        return None
    relation = "from" if action[1] == "Remove" else "at"
    return (
        f"{action[1]} the hose ({hose[1]}) {relation} the water pump. This hose bleeds air from the engine’s coolant. "
        f"See {_PIPE_TITLE}. Use the general procedure or the version for your route. {_ROUTE_DESCRIPTIONS}"
    )


def correct_authored_procedure_step(original, wording):
    """Return a recast only for a supported source instruction that lost scope."""
    verify = _VERIFY_FIRST.fullmatch(original.strip())
    if verify and not _VERIFICATION.match(wording.strip()):
        rewritten_clause = _TEMPORAL_CLAUSE.fullmatch(wording.strip())
        condition, instruction = (rewritten_clause or verify).groups()
        return f"Verify that {condition.strip()}. Then {instruction}"

    component, action, location = _component_action(original)
    if action is None:
        return None
    verb, reference = action.groups()
    location_lost = location and not _keeps_location(wording, *location.groups())
    reference_lost = reference and _words(reference) not in _words(wording)
    if not (location_lost or reference_lost):
        return None
    if reference_lost and wording == recast_coolant_hose_routes(original):
        return None

    if location:
        part, part_number, position, position_number = location.groups()
        preposition = "from" if verb.casefold() == "remove" else "at"
        target = f"{part} ({part_number}) {preposition} the {position} ({position_number})"
    else:
        target = component
        numbered = _NUMBERED_PART.fullmatch(target)
        if reference and numbered and _words(reference).startswith(_words(numbered[1]) + " "):
            target = f"component identified by {numbered[2]}"
    follow = " as described in " + reference.rstrip(".") if reference else ""
    return f"{verb.capitalize()} the {target}{follow}."


def _timing_mark_target(text):
    match = _TIMING_MARK.fullmatch(text)
    if match is None:
        return None
    side = "lh" if match["side"].startswith("l") else "rh"
    return side, match["cam"], bool(match["guide"] or match["shown"])


def _checks_lin_wiring(text):
    return (
        _LIN_WIRE.match(text) is not None
        and _LIN_FAILURES.search(text) is not None
        and _LIN_PROBE_CHECK.fullmatch(text.rsplit(". ", 1)[-1]) is not None
    )


def _coolant_concentration(text):
    match = _COOLANT_CONCENTRATION.fullmatch(text)
    return (match["coolant"], match["reference"]) if match else None


_SERVICE_HINTS = {
    "cold coolant fill": (
        "Start with 'With a cold system, add'. Keep the coolant mixture and the fill line on the radiator surge tank."
    ),
    "remove timing guide": (
        "Keep the complete guide name verbatim. Try 'Take out the bolts and remove the' followed by that name."
    ),
    "install timing guide": (
        "Keep the complete guide name verbatim. Try 'Fit the' followed by that name and 'and install its bolts'."
    ),
    "install oil pump assembly": (
        "Keep the balancer shaft lower housing and oil pump together as a single assembly with its callout."
    ),
    "secure balance shafts": (
        "Slide the named wedge to the balance shaft weights, then tighten the named thumb screw to hold the shafts."
    ),
    "loosen balance shaft holding tool": (
        "Loosen the thumb screw first. Slide the wedge away from the balance shaft weights. Repeat both tool names."
    ),
    "warranty labor operation": (
        "Keep the full coverage name and market, labor operation instruction and exact warranty lookup reference."
    ),
    "set code for non-communicating LIN device": (
        "Keep the loss of serial data communication and the master control module setting a no communication code "
        "for the affected LIN device."
    ),
    "remove bolt below starter": (
        "Keep 'oil pan-to-bell housing bolt' intact and place 'under the starter motor' first or last."
    ),
    "remove oil pan at illustrated pads": (
        "Keep the LH rear and RH comparison. Apply the pry tool at the illustrated pry pads to remove the oil pan."
    ),
    "lubricate pilot hole at flange contact": (
        "Keep the small amount, pilot hole callout, inner diameter and wheel bearing/hub flange contact surface."
    ),
}


def authored_procedure_hint(original):
    """Give the model the specific constraints recognized in the source step."""
    if _VERIFY_FIRST.fullmatch(original.strip()):
        return "Begin by explicitly verifying the condition before the next action."
    _, action, location = _component_action(original)
    if action:
        hints = []
        if location:
            hints.append("Pair the numbered part with its numbered location using 'from' or 'at'.")
        if action[2]:
            hints.append("Repeat the full procedure title following the dash verbatim.")
        return " ".join(hints) or None
    text = _words(original)
    if _timing_mark_target(text):
        return (
            "Mark the link that lines up with the timing mark. Keep the side, intake or exhaust VCT assembly "
            "and any illustration reference."
        )
    if _checks_lin_wiring(text):
        return "Keep the single wire and all listed faults. End with the check using proper terminal test probes."
    if _LIN_REFERENCE_CHECK.fullmatch(text):
        return "Keep testing or monitoring LIN bus reference voltage as a way to identify which fault to inspect for."
    if _coolant_concentration(text):
        return (
            "Begin with 'For other concentrations'. Keep the exact coolant name, distilled water or both. "
            "End with the full service reference."
        )
    if service := service_procedure_facts(text):
        return _SERVICE_HINTS.get(service[0])
    return None


def require_authored_passage_scope(original, wording):
    """Apply the same authored-scope checks to a proposed passage and to the final article."""
    require_proximity_scope(original, wording)
    if _ROUTE_DESCRIPTIONS in wording and wording != recast_coolant_hose_routes(original):
        raise ValueError("REWRITE_CLAUSE_MUTATION")
    if correct_authored_procedure_step(original, wording) is not None:
        raise ValueError("REWRITE_CLAUSE_MUTATION")
    original, wording = _words(original), _words(wording)
    if (target := _timing_mark_target(original)) is not None and _timing_mark_target(wording) != target:
        raise ValueError("REWRITE_CLAUSE_MUTATION")
    if _checks_lin_wiring(original) and not _checks_lin_wiring(wording):
        raise ValueError("REWRITE_CLAUSE_MUTATION")
    if _LIN_REFERENCE_CHECK.fullmatch(original) and not _LIN_REFERENCE_CHECK.fullmatch(wording):
        raise ValueError("REWRITE_CLAUSE_MUTATION")
    if (mixture := _coolant_concentration(original)) is not None and _coolant_concentration(wording) != mixture:
        raise ValueError("REWRITE_CLAUSE_MUTATION")
    if (service := service_procedure_facts(original)) is not None and service_procedure_facts(wording) != service:
        raise ValueError("REWRITE_CLAUSE_MUTATION")
    require_coolant_condition(original, wording)


def require_authored_procedure_scope(source, document, *, rewritten_paths):
    """Check new publications without changing validation of historical replies."""
    candidate = {"blocks": document["blocks"][1:]}
    labels = diagnostic_answer_labels(source)
    for path in rewritten_paths:
        original, wording = _get(source, path), _get(candidate, path)
        require_authored_passage_scope(original, wording)
        if (_ROUTE_DESCRIPTIONS in wording and INLINE_LINKS_FIELD in source
                and path in inline_article_link_labels(source)):
            raise ValueError("REWRITE_INLINE_ARTICLE_LINK_MUTATION")
        required = labels.get(path) or recast_unit_referral(original)
        if required and wording != required:
            raise ValueError("REWRITE_CLAUSE_MUTATION")
