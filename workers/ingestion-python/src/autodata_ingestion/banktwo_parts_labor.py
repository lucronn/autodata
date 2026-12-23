"""Display strictly bound Banktwo parts lists and labor allowances as reference tables."""

import re
from urllib.parse import parse_qs, urlsplit

from .vehicle_identity import _normalize_model


_RESOURCE = re.compile(r"/v1/content/carids/([0-9]{1,20})/resource")
_COMPONENT = re.compile(r"/api/v1/content/carids/([0-9]{1,20})/components/([0-9]{1,20})/itypes/([0-9]{1,20})")
_NUMBER = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,4})?")
_SCOPE = re.compile(r"(?:Includes: ([^.]+)\. ?)?(?:Does Not Include: ([^.]+)\.)?", re.I)


def _label(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 160
            or not value.isprintable() or re.search(r"[<>:\\]|//|www\.|\(click here\)", value, re.I)):
        raise ValueError("invalid parts or labor label")
    return value.strip()


def _items(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 128 or not all(isinstance(item, dict) for item in value):
        raise ValueError("invalid parts or labor group")
    return value


def _check_identity(resource, context, root):
    descriptor = context.descriptor
    key = context.key
    ref = descriptor.get("resource_ref")
    if (key.provider != "banktwo" or key.vehicle_configuration_id is None
            or resource.metadata.get("source_provider") != key.provider or resource.metadata.get("kind") != "labor"
            or resource.metadata.get("asset_bindings") or resource.metadata.get("article_link_bindings")
            or descriptor.get("asset_resource_refs") or not ref or descriptor.get("labor_resource_ref") != ref
            or descriptor.get("opaque_ref") != key.source_article_ref
            or descriptor.get("category") != "Parts and Labor" or root.get("type") != "InformationType"
            or root.get("title") != descriptor.get("title") or not descriptor.get("title")
            or set(root) - {"id", "title", "type", "car", "_embedded", "_links"}
            or set(root["_embedded"]) != {"ancestors", "data"}):
        raise ValueError("invalid parts and labor document")
    locator = urlsplit(resource.source_uri)
    wrapper = _RESOURCE.fullmatch(locator.path)
    query = parse_qs(locator.query, strict_parsing=True, keep_blank_values=True)
    if (not wrapper or locator.fragment or set(query) - {"path", "sourceQuery"}
            or len(query.get("path", [])) != 1
            or "sourceQuery" in query and query["sourceQuery"] != ["locale=en_US"]):
        raise ValueError("invalid parts and labor resource")
    path = _COMPONENT.fullmatch(query["path"][0])
    car = root["car"]
    component = _items(root["_embedded"]["ancestors"])[-1]
    vehicle = context.vehicle
    if (not path or path[1] != wrapper[1] or not isinstance(car, dict) or path[1] != str(car["id"])
            or path[2] != str(component["id"]) or path[3] != str(root["id"]) or component["type"] != "Component"
            or _label(component["title"]) != descriptor.get("component") or vehicle["region"] != "US"
            or str(car["year"]) != str(vehicle["year"])
            or _label(car["make"]).casefold() != _label(vehicle["make"]).casefold()
            or _normalize_model(_label(car["model"])) != _normalize_model(_label(vehicle["model"]))):
        raise ValueError("wrong applicability")
    engine = _label(car["engine"])
    displacement = vehicle.get("engine_displacement_l")
    if displacement is not None and not re.search(rf"(?<![\d.]){re.escape(str(displacement))}L\b", engine, re.I):
        raise ValueError("wrong applicability")


def _parts(group, component):
    if set(group) != {"name", "part"} or group["name"] != component:
        raise ValueError("unexpected parts group")
    rows = []
    for part in _items(group["part"]):
        # This feed supplies neither currency nor an effective date for prices.
        if (set(part) != {"name", "partnumber", "price", "pricecode"} or part["pricecode"] != ""
                or not _NUMBER.fullmatch(part["price"]) or not re.fullmatch(r"[A-Za-z0-9./ -]+", part["partnumber"])):
            raise ValueError("invalid part")
        rows.append([_label(part["name"]), _label(part["partnumber"])])
    return rows


def _allowances(option):
    labor = option["labor"]
    required = {"standardtime", "warrantytime", "skill"}
    if (set(option) != {"name", "qualifiers", "labor"}
            or set(labor) not in (required, required | {"note"})
            or not _NUMBER.fullmatch(labor["standardtime"]) or not _NUMBER.fullmatch(labor["warrantytime"])
            or not re.fullmatch("[A-Za-z]", labor["skill"])):
        raise ValueError("invalid labor option")
    values = {"Standard time": labor["standardtime"], "Warranty time": labor["warrantytime"],
              "Skill level": labor["skill"]}
    if "note" in labor:
        scope = _SCOPE.fullmatch(labor["note"])
        if not scope or not any(scope.groups()):
            raise ValueError("ambiguous labor scope")
        if scope[1]:
            values["Included"] = _label(scope[1])
        if scope[2]:
            values["Excluded"] = _label(scope[2])

    # A NOTE below an allowance gives a separate increment for this option
    # only. Never fold it into the base time or apply it to sibling columns.
    if option["qualifiers"] != []:
        notes = _items(option["qualifiers"])
        if len(notes) != 1 or set(notes[0]) != {"name", "qualifiers"} or notes[0]["name"] != "NOTE":
            raise ValueError("invalid labor adjustment")
        for extra in _items(notes[0]["qualifiers"]):
            name = _label(extra["name"])
            if (set(extra) != {"name", "labor"} or set(extra["labor"]) != {"standardtime"}
                    or not _NUMBER.fullmatch(extra["labor"]["standardtime"])
                    or not name.casefold().endswith(", add") or name in values):
                raise ValueError("invalid labor adjustment")
            values[name] = extra["labor"]["standardtime"]
    return values


def _labor_tables(group, operation, path):
    if set(group) != {"name", "qualifiers"} or len(path) >= 4:
        raise ValueError("unexpected labor group")
    path = (*path, _label(group["name"]))
    children = _items(group["qualifiers"])
    if not any("labor" in child for child in children):
        for child in children:
            yield from _labor_tables(child, operation, path)
        return

    columns = ["Labor"]
    allowances = []
    for option in children:
        name = _label(option["name"])
        if name in columns:
            raise ValueError("ambiguous labor scope")
        columns.append(name)
        allowances.append(_allowances(option))
    fields = dict.fromkeys(field for values in allowances for field in values)
    rows = [[field, *(values.get(field, "—") for values in allowances)] for field in fields]
    label = " · ".join((*path, operation))
    yield {"kind": "table", "label": label + " (time units unspecified)", "columns": columns, "rows": rows}


def parts_labor_tables(resource, context, root):
    """Keep each allowance under the complete qualifier path of its bound component."""
    _check_identity(resource, context, root)
    content = root["_embedded"]["data"]["partsAndLabor"]
    if set(content) not in ({"labors"}, {"parts", "labors"}) or set(content["labors"]) != {"operations"}:
        raise ValueError("unexpected parts and labor fields")
    blocks = []
    system = None
    if "parts" in content:
        systems = _items(content["parts"]["qualifiers"])
        if (set(content["parts"]) != {"qualifiers"} or len(systems) != 1
                or set(systems[0]) != {"name", "qualifiers"}):
            raise ValueError("ambiguous parts system")
        system = _label(systems[0]["name"])
        components = _items(systems[0]["qualifiers"])
        if len(components) != 1:
            raise ValueError("ambiguous parts component")
        component = context.descriptor["component"]
        blocks.append({"kind": "table", "label": f"{system} · {component}", "columns": ["Part", "Part number"],
                       "rows": _parts(components[0], component)})

    labels = set()
    for operation in _items(content["labors"]["operations"]):
        groups = _items(operation["qualifiers"])
        if set(operation) != {"operation", "qualifiers"}:
            raise ValueError("unexpected labor operation")
        if system is not None and (len(groups) != 1 or groups[0]["name"] != system):
            raise ValueError("ambiguous labor system")
        for group in groups:
            for table in _labor_tables(group, _label(operation["operation"]), ()):
                if table["label"] in labels:
                    raise ValueError("duplicate labor group")
                labels.add(table["label"])
                blocks.append(table)
    return blocks
