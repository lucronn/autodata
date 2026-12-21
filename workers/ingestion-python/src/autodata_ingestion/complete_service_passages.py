"""Closed sentence grammars for two previously partial service prescriptions."""
import re


_REMOVE_FILTER = re.compile(
    r"Remove (?:the )?old (?:oil )?filter by turning (?:it )?counterclockwise\.", re.I,
)
_ADAPTER = r"(?:the )?engine (?:has|is equipped with) an? adapter base"
_FASTENER = r"(?:the )?threaded nipple or bolt"
_VERIFY_BASE = re.compile(
    rf"If {_ADAPTER},? (?:make sure|ensure) (?:that )?{_FASTENER} is properly tightened\.", re.I,
)
_CONTACT = r"(?:the )?oil filter gasket contacts (?:the )?oil filter mounting surface"
_TIGHTEN = re.compile(
    rf"After {_CONTACT},? tighten (?:the )?(?:filter )?(?:an additional )?3/4 to 1 full turn\.", re.I,
)
_CAP = r"(?:a )?cap[- ]type wrench"
_STRAP = r"(?:a )?strap[- ]type wrench with (?:a )?swivel handle"
_WRENCH = re.compile(
    rf"When necessary,? use {_CAP},? or {_STRAP} to (?:insure|ensure) proper installation\.", re.I,
)
_LEVEL = r"(?:the )?engine oil level at (?:the )?proper level"
_RUN = r"run (?:the )?engine (?:for )?(?P<duration>(?:three|3) minutes)"
_LEAKS = r"thoroughly check (?:the )?filter area for leaks"
_CHECK_FILTER = re.compile(rf"With {_LEVEL},? {_RUN},? and {_LEAKS}\.", re.I)


def filter_service(sentences, cleaning, lubrication):
    """The inherited gasket and oil matches must occupy their original positions."""
    if not (cleaning and lubrication and _REMOVE_FILTER.fullmatch(sentences[0])
            and _VERIFY_BASE.fullmatch(sentences[2]) and _TIGHTEN.fullmatch(sentences[4])
            and _WRENCH.fullmatch(sentences[5]) and (check := _CHECK_FILTER.fullmatch(sentences[6]))):
        return None
    part = "engine’s oil filter" if cleaning["surface"].lower().startswith("engine ") else "oil filter"
    return (
        "Turn the old filter counterclockwise to remove it. "
        f"Clean the gasket contact area on the mounting face for the {part}. "
        "If an adapter base is fitted to the engine, check that its threaded nipple or its bolt is tightened correctly. "
        f"Spread a thin film of {lubrication['oil'].lower()} over the gasket. Fit the filter. "
        "Once its gasket touches the filter’s mounting surface, give the filter another "
        "3/4 to 1 full turn to tighten it. If needed for correct installation, use either a cap wrench "
        "or a strap wrench fitted with a swiveling handle. With the oil in the engine at the correct level, "
        f"let the engine run for {check['duration']}. Check thoroughly for leaks around the filter."
    )


_IGNITION = r"(?:when the ignition is turned on|when you switch on the ignition)"
_CONTROLLER = r"the master controller"
_DEVICE = r"the smart device"
_BUS = r"the LIN bus"
_WAKE = re.compile(
    rf"(?:In most cases|Usually),? {_IGNITION},? {_CONTROLLER} will wake up "
    rf"{_DEVICE}(?:\(s\)|s) (?:via|over) {_BUS}\.", re.I,
)
_FAILURE = rf"If {_DEVICE} does not wake up"
_CODE = rf"{_CONTROLLER} will set a DTC for that device"
_RETRY = rf"will continue to try (?:and|to) wake up {_DEVICE}"
_FAILED_WAKE = re.compile(rf"{_FAILURE},? {_CODE} and {_RETRY}\.", re.I)


def lin_wake(sentences, observation):
    if not (observation and observation["instrument"] == "toggling voltage" and observation["location"] == "LIN bus"
            and _WAKE.fullmatch(sentences[0]) and _FAILED_WAKE.fullmatch(sentences[1])):
        return None
    return (
        "Typically, switching the ignition on prompts the master controller to use the LIN bus to wake "
        "one or more smart devices. If a smart device fails to wake, that controller sets a DTC identifying "
        "the affected device and keeps trying to wake it. You can observe this behavior as the bus voltage toggles."
    )
