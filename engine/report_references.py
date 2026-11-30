"""Check report references against the files and model in the staged project."""

from collections import Counter
from pathlib import PurePosixPath
import re

from edit_reply import REPORT_FILE
from project_text import RoundtripError, SENSITIVE_TEXT, decode_text, load_json


PAGE = re.compile(r"definition/pages/([^/]+)/page\.json")
VISUAL = re.compile(r"definition/pages/([^/]+)/visuals/([^/]+)/visual\.json")
BOOKMARK = re.compile(r"definition/bookmarks/([^/]+)\.bookmark\.json")
EXTENSIONS = "definition/reportExtensions.json"
FIELD_KINDS = {"Column": "columns", "Measure": "measures", "Hierarchy": "hierarchies"}


def shown(value):
    return "[protected value]" if SENSITIVE_TEXT.search(str(value)) else repr(value)


def field_parameter_overflows(visual):
    query_state = visual
    for name in ("visual", "query", "queryState"):
        query_state = query_state.get(name)
        if not isinstance(query_state, dict):
            return set()
    overflows = set()
    for role, binding in query_state.items():
        if not isinstance(binding, dict):
            continue
        parameters = binding.get("fieldParameters", [])
        projections = binding.get("projections", [])
        if not isinstance(parameters, list) or not isinstance(projections, list):
            continue
        lengths = [item.get("length", 0) if isinstance(item, dict) else None for item in parameters]
        if any(type(length) not in (int, float) for length in lengths):
            continue
        total = sum(lengths)
        if total > len(projections):
            overflows.add((role, total, len(projections)))
    return overflows


def check_visual_field_parameters(project, edits):
    report = project.info["report"] + "/"
    failures = []
    for edit in edits:
        path = edit.destination or edit.path
        if edit.section != "report" or edit.text is None or not VISUAL.fullmatch(path.removeprefix(report)):
            continue
        proposed = field_parameter_overflows(load_json(edit.text, path))
        if not proposed:
            continue
        original = project.files["report"].get(path)
        if original is not None:
            original_text = decode_text(original.raw, path)
            proposed -= field_parameter_overflows(load_json(original_text, path))
        for role, total, count in sorted(proposed):
            failures.append(f"{path}: Field parameters in role {shown(role)} declare {total} projections, "
                            f"but the role contains {count}.")
    if failures:
        raise RoundtripError("Visual field parameter validation failed. Update the parameter lengths to match the projections.\n"
                             + "\n".join(failures))


def objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for item in value:
            yield from objects(item)


def source_entity(value, aliases):
    if not isinstance(value, dict):
        return None
    source_ref = value.get("SourceRef")
    if not isinstance(source_ref, dict):
        return None
    return source_ref.get("Entity") or aliases.get(source_ref.get("Source"))


def field_references(value, aliases=None):
    if aliases is None:
        aliases = {}
    if isinstance(value, list):
        for child in value:
            yield from field_references(child, aliases)
        return
    if not isinstance(value, dict):
        return
    if isinstance(value.get("From"), list):
        aliases = aliases | {entry["Name"]: entry["Entity"] for entry in value["From"]
                             if isinstance(entry, dict) and isinstance(entry.get("Name"), str)
                             and isinstance(entry.get("Entity"), str)}
    for kind in FIELD_KINDS:
        reference = value.get(kind)
        if not isinstance(reference, dict):
            continue
        field = reference.get("Property" if kind != "Hierarchy" else "Hierarchy")
        entity = source_entity(reference.get("Expression"), aliases)
        if isinstance(entity, str) and isinstance(field, str):
            yield kind, entity, field, None
    level = value.get("HierarchyLevel")
    if isinstance(level, dict) and isinstance(level.get("Level"), str):
        for kind, entity, field, _ in field_references(level.get("Expression"), aliases):
            if kind == "Hierarchy":
                yield "HierarchyLevel", entity, field, level["Level"]
    source = source_entity(value, aliases)
    if isinstance(source, str):
        yield "Table", source, None, None
    elif isinstance(value.get("SourceRef"), dict) and isinstance(value["SourceRef"].get("Source"), str):
        yield "UnresolvedAlias", value["SourceRef"]["Source"], None, None
    for child in value.values():
        yield from field_references(child, aliases)


def literal(value):
    if not isinstance(value, dict):
        return None
    node = value.get("expr", {}).get("Literal", {})
    text = node.get("Value")
    return text[1:-1].replace("''", "'") if isinstance(text, str) and text[:1] == text[-1:] == "'" else None


def check_target(issues, path, kind, target, valid):
    if isinstance(target, str) and target and target not in valid:
        issues[path, f"Missing {kind} {shown(target)}."] += 1


def report_state(project):
    report = project.info["report"] + "/"
    documents = {}
    for path, item in project.files["report"].items():
        relative = path.removeprefix(report)
        if REPORT_FILE.fullmatch(relative):
            text = decode_text(item.raw, path)
            if text is None:
                raise RoundtripError(f"Unreadable report definition {path}.")
            definition = load_json(text, path)
            if not isinstance(definition, dict):
                raise RoundtripError(f"Expected a report definition object in {path}.")
            documents[relative] = definition
    return report, documents


def layout_issues(documents, files, report):
    issues = Counter()
    pages, visuals, bookmarks, groups = {}, {}, set(), set()
    for path, body in documents.items():
        if match := PAGE.fullmatch(path):
            name = body.get("name")
            if isinstance(name, str):
                if name in pages.values():
                    issues[path, f"Duplicate page ID {shown(name)}."] += 1
                pages[match[1]] = name
        elif match := VISUAL.fullmatch(path):
            name = body.get("name")
            if isinstance(name, str):
                local = visuals.setdefault(match[1], {})
                if name in local:
                    issues[path, f"Duplicate visual ID {shown(name)}."] += 1
                local[name] = body
        elif BOOKMARK.fullmatch(path) and isinstance(body.get("name"), str):
            if body["name"] in bookmarks:
                issues[path, f"Duplicate bookmark ID {shown(body['name'])}."] += 1
            bookmarks.add(body["name"])
    page_names = set(pages.values())
    by_page = {name: visuals.get(folder, {}) for folder, name in pages.items()}
    index = "definition/pages/pages.json"
    page_index = documents.get(index, {})
    for name in page_index.get("pageOrder", []):
        check_target(issues, index, "page in page order", name, page_names)
    check_target(issues, index, "active page", page_index.get("activePageName"), page_names)
    for name in page_names - set(page_index.get("pageOrder", [])):
        issues[index, f"Missing page-order entry for {shown(name)}."] += 1

    index = "definition/bookmarks/bookmarks.json"
    for entry in documents.get(index, {}).get("items", []):
        if "children" in entry:
            groups.add(entry.get("name"))
            for name in entry["children"]:
                check_target(issues, index, "bookmark in group", name, bookmarks)
        else:
            check_target(issues, index, "bookmark in bookmark order", entry.get("name"), bookmarks)

    resources = set()
    path = "definition/report.json"
    for package in documents.get(path, {}).get("resourcePackages", []):
        name = package.get("name")
        for item in package.get("items", []):
            item_name, item_path = item.get("name"), item.get("path")
            resources.add((name, item_name))
            if isinstance(name, str) and isinstance(item_path, str):
                resource = f"{report}StaticResources/{name}/{PurePosixPath(item_path.replace(chr(92), '/'))}"
                check_target(issues, path, "resource file", resource, files)

    for path, body in documents.items():
        if match := VISUAL.fullmatch(path):
            check_target(issues, path, "page for visual", match[1], pages)
            group_names = {name for name, visual in visuals.get(match[1], {}).items() if "visualGroup" in visual}
            check_target(issues, path, "parent visual group", body.get("parentGroupName"), group_names)
        if match := PAGE.fullmatch(path):
            for interaction in body.get("visualInteractions", []):
                local = visuals.get(match[1], {})
                for key in ("source", "target"):
                    check_target(issues, path, "visual in page interaction", interaction.get(key), local)
        if BOOKMARK.fullmatch(path):
            state = body.get("explorationState", {})
            active = state.get("activeSection")
            check_target(issues, path, "active bookmark page", active, page_names)
            for page, section in state.get("sections", {}).items():
                check_target(issues, path, "page in bookmark", page, page_names)
                for key in ("visualContainers", "visualContainerGroups"):
                    for name in section.get(key, {}):
                        check_target(issues, path, "visual in bookmark", name, by_page.get(page, {}))
            for name in body.get("options", {}).get("targetVisualNames", []):
                check_target(issues, path, "bookmark target visual", name, by_page.get(active, {}))
        for obj in objects(body):
            resource = obj.get("ResourcePackageItem")
            if isinstance(resource, dict):
                key = resource.get("PackageName"), resource.get("ItemName")
                if key not in resources:
                    issues[path, f"Missing resource package item {shown(key)}."] += 1
            for action in obj.get("visualLink", []) if isinstance(obj.get("visualLink"), list) else []:
                props = action.get("properties", {})
                check_target(issues, path, "navigation page", literal(props.get("navigationSection")), page_names)
                check_target(issues, path, "navigation bookmark", literal(props.get("bookmark")), bookmarks)
            for key, kind, valid in (("tooltipPage", "tooltip page", page_names),
                                     ("bookmarkGroup", "bookmark group", groups)):
                check_target(issues, path, kind, literal(obj.get(key)), valid)
    return issues


def extension_measures(documents):
    for entity in documents.get(EXTENSIONS, {}).get("entities", []):
        for measure in entity.get("measures", []):
            yield entity["name"], measure


def model_issues(documents, fields, known_extensions):
    inventory = None if fields is None else {
        table["name"].casefold(): {
            "columns": {name.casefold() for name in table["columns"]},
            "measures": {name.casefold() for name in table["measures"]},
            "hierarchies": {item["name"].casefold(): {level.casefold() for level in item["levels"]}
                            for item in table["hierarchies"]},
        } for table in fields
    }
    issues = Counter()
    extensions = {}
    measures = {name for table in (inventory or {}).values() for name in table["measures"]}
    for entity, measure in extension_measures(documents):
        entity_key, measure_key = entity.casefold(), measure["name"].casefold()
        if inventory is not None and entity_key not in inventory:
            issues[EXTENSIONS, f"Missing model table {shown(entity)} for a report extension measure."] += 1
        if measure_key in measures:
            issues[EXTENSIONS, f"Duplicate measure name {shown(measure['name'])} in report extensions."] += 1
        measures.add(measure_key)
        extensions.setdefault(entity_key, set()).add(measure_key)
    extension_name = documents.get(EXTENSIONS, {}).get("name")
    for _, measure in extension_measures(documents):
        for reference in measure.get("references", {}).get("measures", []):
            table, name = reference.get("entity"), reference.get("name")
            if not isinstance(table, str) or not isinstance(name, str):
                continue
            table_key, name_key = table.casefold(), name.casefold()
            schema = reference.get("schema")
            if schema:
                exists = schema == extension_name and name_key in extensions.get(table_key, ())
            elif inventory is not None:
                exists = name_key in inventory.get(table_key, {}).get("measures", ())
            else:
                continue
            if not exists:
                issues[EXTENSIONS, f"Missing referenced measure {shown(table)}[{shown(name)}]."] += 1
    for path, body in documents.items():
        for kind, entity, name, level in set(field_references(body)):
            if kind == "UnresolvedAlias":
                issues[path, f"Unresolved report query source {shown(entity)}."] += 1
                continue
            field = shown(entity) if name is None else f"{shown(entity)}[{shown(name)}]"
            if level is not None:
                field += f" level {shown(level)}"
            if inventory is None:
                if kind == "Measure" and (entity.casefold(), name.casefold()) in known_extensions:
                    if name.casefold() not in extensions.get(entity.casefold(), ()):
                        issues[path, f"Missing report extension measure {field}."] += 1
                    continue
                issues[path, f"Cannot verify {kind.lower()} {field} without a local TMDL model."] += 1
                continue
            table = inventory.get(entity.casefold(), {})
            table_extension = extensions.get(entity.casefold(), set())
            if kind == "Table":
                exists = bool(table) or bool(table_extension)
            elif kind == "HierarchyLevel":
                exists = level.casefold() in table.get("hierarchies", {}).get(name.casefold(), ())
            else:
                exists = name.casefold() in table.get(FIELD_KINDS[kind], ())
                if kind == "Measure":
                    exists = exists or name.casefold() in table_extension
            if not exists:
                issues[path, f"Missing model {kind.lower()} {field}."] += 1
    return issues


def compare_references(before, after, original_fields, finished_fields):
    report, original = report_state(before)
    _, staged = report_state(after)
    known_extensions = {(entity.casefold(), item["name"].casefold())
                        for docs in (original, staged) for entity, item in extension_measures(docs)}
    if finished_fields is None:
        old_measures = {(entity, item["name"], item.get("expression")) for entity, item in extension_measures(original)}
        new_measures = {(entity, item["name"], item.get("expression")) for entity, item in extension_measures(staged)}
        if new_measures - old_measures:
            raise RoundtripError(f"{report}{EXTENSIONS}: Cannot verify new or edited extension measures without a local TMDL model.")
    old = layout_issues(original, before.files["report"], report) + model_issues(original, original_fields, known_extensions)
    new = layout_issues(staged, after.files["report"], report) + model_issues(staged, finished_fields, known_extensions)
    failures = sorted((new - old).keys())
    if failures:
        raise RoundtripError("Project reference validation failed.\n" + "\n".join(
            f"{report}{path}: {message}" for path, message in failures
        ))
