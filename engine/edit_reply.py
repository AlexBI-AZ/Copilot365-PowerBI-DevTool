"""Read reviewed file operations independently of the export's packaging."""

from dataclasses import dataclass
from pathlib import Path
import re

from project_text import (
    PROTECTION_WORD, SECTIONS, RoundtripError, export_id, hash_bytes, json_text, load_json,
    parse_response, path_key, protect, read_project_file,
)

REPLY_VERSION = 2
REPORT_FILE = re.compile(
    r"definition/(?:version\.json|report\.json|reportExtensions\.json|pages/pages\.json|"
    r"pages/[^/]+/(?:page\.json|visuals/[^/]+/visual\.json)|"
    r"bookmarks/(?:bookmarks\.json|[^/]+\.bookmark\.json))"
)
REPORT_SCHEMA = {
    "version.json": "versionMetadata", "report.json": "report", "reportExtensions.json": "reportExtension",
    "pages.json": "pagesMetadata", "page.json": "page", "visual.json": "visualContainer",
    "bookmarks.json": "bookmarksMetadata",
}
SCHEMA_ROOT = "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/"
TMDL_OWNER = re.compile(
    r"^(?:table|partition|column|measure|expression|dataSource|role|relationship|culture|"
    r"calculationItem|hierarchy|level|tablePermission|queryGroup|function|model|database)\s+", re.I,
)


@dataclass(frozen=True)
class OriginalExports:
    identifier: str
    documents: dict
    fingerprints: tuple


@dataclass(frozen=True)
class Edit:
    operation: str
    path: str
    destination: str | None
    section: str
    text: str | None
    before: str | None
    after: str | None


def list_names(values):
    entries = sorted(values)
    suffix = f" and {len(entries) - 8} more" if len(entries) > 8 else ""
    return ", ".join(entries[:8]) + suffix


def check_full(response, index, label):
    if response.index != index:
        raise RoundtripError(f"The full response changed the index in {label}.")
    expected = {path for path, item in index["files"].items() if item["kind"] == "text"}
    missing = expected - response.blocks.keys()
    extra = response.blocks.keys() - expected
    if missing:
        raise RoundtripError(f"Truncated full response in {label}. Missing {list_names(missing)}.")
    if extra:
        raise RoundtripError(f"Unexpected file in {label}. {list_names(extra)}.")


def read_exports(folder):
    if folder is None:
        raise RoundtripError("Select the folder containing the original exports.")
    documents, fingerprints, paths = {}, [], set()
    for section, filename in SECTIONS.items():
        path = folder / filename
        raw = document_bytes(path)
        response = parse_response(path, raw=raw)
        if response.header["mode"] != "full" or response.header["section"] != section or response.operations:
            raise RoundtripError(f"The original {filename} must be an unedited full export.")
        for name, item in response.index["files"].items():
            key = path_key(name)
            if key in paths:
                raise RoundtripError(f"Duplicate path {name} in the original exports.")
            paths.add(key)
            if (not isinstance(item, dict) or set(item) != {"sha256", "size", "kind", "protected"}
                    or not isinstance(item["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])
                    or type(item["size"]) is not int or item["size"] < 0
                    or item["kind"] not in ("text", "binary")
                    or type(item["protected"]) is not int or item["protected"] < 0):
                raise RoundtripError(f"Invalid export index entry for {name} in {filename}.")
        check_full(response, response.index, filename)
        documents[section] = response
        fingerprints.append(hash_bytes(raw))
    identifier = export_id({section: doc.index for section, doc in documents.items()})
    if (any(doc.header["id"] != identifier for doc in documents.values())
            or documents["report"].index["project"] != documents["model"].index["project"]):
        raise RoundtripError("The original export files have mixed IDs or an altered index.")
    return OriginalExports(identifier, documents, tuple(fingerprints))


def document_bytes(path):
    try:
        return read_project_file(path)
    except OSError:
        raise RoundtripError(f"Could not read {path.name}.") from None


def check_source(project, exports):
    current = project.snapshot()
    stale, incompatible = set(), set()
    for section, response in exports.documents.items():
        index, now = response.index, current[section]
        if index["project"] != now["project"]:
            stale.add(project.entry.name)
        for path in index["files"].keys() | now["files"].keys():
            earlier, later = index["files"].get(path), now["files"].get(path)
            if earlier is None or later is None or (earlier["sha256"], earlier["size"]) != (later["sha256"], later["size"]):
                stale.add(path)
            elif earlier != later:
                incompatible.add(path)
    if stale:
        raise RoundtripError(f"The local project changed since export. Re-export before applying. Changed paths: {list_names(stale)}.")
    if incompatible:
        raise RoundtripError(f"The export uses different protection rules. Export again for {list_names(incompatible)}.")
    for section, response in exports.documents.items():
        for path, body in response.blocks.items():
            if body != project.files[section][path].text:
                raise RoundtripError(f"The original export block for {path} was edited. Use the original export directory.")


def instructions(identifier):
    template = Path(__file__).with_name("copilot_instructions.txt").read_text(encoding="utf-8")
    header = {"version": REPLY_VERSION, "id": identifier, "mode": "changes"}
    return template.format(header="@@PBIP " + json_text(header), report=SECTIONS["report"], model=SECTIONS["model"])


def section_for(project, path):
    report_prefix = project.info["report"] + "/"
    if (project.info["reportFormat"] == "PBIR" and path.startswith(report_prefix)
            and REPORT_FILE.fullmatch(path.removeprefix(report_prefix))):
        return "report"
    if (project.model and project.info["modelFormat"] == "TMDL"
            and path.startswith(project.info["model"] + "/definition/") and path.endswith(".tmdl")):
        return "model"
    raise RoundtripError(f"Unsupported definition path {path}.")


def json_token_locations(value, field=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from json_token_locations(item, (*field, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from json_token_locations(item, (*field, index))
    elif isinstance(value, str) and PROTECTION_WORD in value:
        yield value, field


def tmdl_token_owners(text):
    owners = []
    for line in text.splitlines():
        if line.startswith(PROTECTION_WORD):
            yield line, tuple(owner for _, owner in owners)
        elif TMDL_OWNER.match(line.lstrip()):
            indentation = len(line) - len(line.lstrip())
            while owners and owners[-1][0] >= indentation:
                owners.pop()
            owners.append((indentation, line.strip().split(" =", 1)[0]))


def restore_content(item, body, path, section):
    if section == "report":
        proposed = load_json(body, path)
        if not isinstance(proposed, dict):
            raise RoundtripError(f"A report definition must contain a JSON object in {path}.")
        family = REPORT_SCHEMA.get(Path(path).name, "bookmark")
        schema = proposed.get("$schema")
        root = SCHEMA_ROOT + family + "/"
        if (not isinstance(schema, str) or not schema.startswith(root)
                or not re.fullmatch(r"\d+\.\d+\.\d+/schema\.json", schema.removeprefix(root))):
            raise RoundtripError(f"Expected a Microsoft {family} $schema in {path}.")
    if item is not None and item.protected:
        if section == "report":
            original = load_json(item.text, path)
            unchanged = dict(json_token_locations(original)) == dict(json_token_locations(proposed))
        else:
            unchanged = tuple(tmdl_token_owners(item.text)) == tuple(tmdl_token_owners(body))
        if not unchanged:
            raise RoundtripError(f"A protected value moved to a different owner or property in {path}.")
    restored = item.restore(body, path) if item is not None else body
    redacted, values = protect(restored, path)
    if redacted != body or values != (item.protected if item is not None else {}):
        raise RoundtripError(f"A protected value was introduced or altered in {path}.")
    return restored


def load_edits(project, exports, reply_paths):
    check_source(project, exports)
    inventory = {path_key(path): path for files in project.files.values() for path in files}
    edits, seen, legacy_sections, fingerprints = [], set(), set(), []
    for response_path in reply_paths:
        raw = document_bytes(response_path)
        fingerprints.append(hash_bytes(raw))
        response = parse_response(response_path, patch_version=REPLY_VERSION, raw=raw)
        header = response.header
        if header["id"] != exports.identifier:
            raise RoundtripError(f"Mixed export ID in {response_path.name}.")
        legacy = header["version"] != REPLY_VERSION
        legacy_section = header.get("section")
        operations = response.operations
        if legacy:
            if legacy_section in legacy_sections:
                raise RoundtripError(f"More than one legacy response was supplied for the {legacy_section} section.")
            legacy_sections.add(legacy_section)
            if operations:
                raise RoundtripError(f"Use a version {REPLY_VERSION} reply for {operations[0][0]} in {response_path.name}.")
            if header["mode"] == "full":
                check_full(response, exports.documents[legacy_section].index, response_path.name)
            operations = []
            for path, body in response.blocks.items():
                item = project.files[legacy_section].get(path)
                if item is None or item.text is None:
                    raise RoundtripError(f"Unknown or inventory-only {legacy_section} path {path}.")
                if body != item.text:
                    operations.append(("REPLACE", path))
        for operation, path, *destinations in operations:
            destination = destinations[0] if destinations else None
            for name in (path, *destinations):
                key = path_key(name)
                if key in seen:
                    raise RoundtripError(f"Duplicate path {name} in the reply batch.")
                seen.add(key)
            section = section_for(project, path)
            if legacy and section != legacy_section:
                raise RoundtripError(f"Path {path} belongs to the {section} export.")
            existing = inventory.get(path_key(path))
            item = project.files[section].get(path)
            if operation == "ADD":
                if existing is not None:
                    raise RoundtripError(f"ADD requires a new path. {existing} already exists.")
            elif existing != path or item is None or item.text is None:
                raise RoundtripError(f"{operation} requires an exact existing text definition path. Check {path}.")
            if destination:
                if section_for(project, destination) != section:
                    raise RoundtripError(f"RENAME must stay within the same definition. Check {path} and {destination}.")
                if path_key(destination) in inventory:
                    raise RoundtripError(f"RENAME destination {destination} already exists.")
            if item is not None and item.protected and operation in {"RENAME", "DELETE"}:
                raise RoundtripError(f"{operation} would move or remove protected values in {path}.")
            before = item.text if item is not None else None
            after = None if operation == "DELETE" else response.blocks.get(destination or path, before)
            if operation == "REPLACE" and before == after:
                continue
            text = restore_content(item, after, destination or path, section) if after is not None else None
            edits.append(Edit(operation, path, destination, section, text, before, after))
    review = hash_bytes(json_text({"export": exports.identifier, "originals": exports.fingerprints,
                                  "replies": fingerprints}).encode("utf-8"))
    return edits, review
