"""Inventory a selected Power BI project and encode its two editable text files."""

import hashlib
import json
import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
from dataclasses import dataclass

VERSION = 1
TAG = "@@PBIP "
SECTIONS = {"report": "01-report-visuals.txt", "model": "02-model-and-project.txt"}
INSTRUCTIONS = (
    "Power BI project editing instructions",
    "In DevTool, use Copy instructions for Copilot to get the changes-only reply format.",
    "Keep the export ID, protected tokens and exact project-relative paths.",
    "Leave omitted paths and resources unchanged.",
    r'Escape a content line starting with "@@PBIP " (including the space), optionally preceded by backslashes, by adding one backslash.',
    "",
)
TEXT_SUFFIXES = frozenset({
    ".json", ".xml", ".svg", ".tmdl", ".dax", ".m", ".txt", ".pbir", ".pbip",
    ".pbism", ".bim", ".css", ".js", ".html", ".yaml", ".yml",
})
OMIT_DIRS = frozenset({".git", ".pbi", ".vs", "__pycache__"})
DATA_SUFFIXES = frozenset({
    ".abf", ".pbix", ".pbit", ".csv", ".tsv", ".parquet", ".xlsx", ".xls", ".db", ".sqlite", ".feather",
})
PROTECTION_WORD = "__PBIP_PROTECTED_"
PROTECTION_TOKEN = re.compile(r"__PBIP_PROTECTED_\d{4,}__")
ESCAPED_CONTROL = re.compile(r"\\*@@PBIP ")
JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
JSON_COLON = re.compile(r"\s*:\s*")
SENSITIVE_KEY = re.compile(
    r"(?:byconnection|connectionstring|connectiondetails|connectionproperties|"
    r"credential(?:s|details)?|password|passwd|pwd|user(?:id|name)|"
    r"authorization|accountkey|storageaccountkey|sharedaccesssignature|"
    r"access(?:token|key)|refreshToken|token|apikey|clientsecret|privatekey|secret)",
    re.I,
)
SENSITIVE_TEXT = re.compile(
    r"\b(?:password|passwd|pwd|credential(?:s|details)?|user\s*id|username|connection\s*string|authorization|"
    r"access[-_ ]?token|refresh[-_ ]?token|api[-_ ]?key|client[-_ ]?secret|account[-_ ]?key|"
    r"sharedaccesssignature|private[-_ ]?key|data\s+source|initial\s+catalog|server|"
    r"provider|driver|dsn)\s*(?:[=:]|&quot;\s*:|\x22\s*[,=:])|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|[?&](?:sig|token|password|key)=|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]+|://[^/\s:@]+:[^/\s@]+@|"
    r"\b(?:powerbi|asazure|odbc|jdbc)://|data:[^;\s]+;base64,|"
    r"(?:Sql|Oracle|PostgreSQL|MySQL|Snowflake|SapHana|AnalysisServices|Databricks|Odbc|OleDb|"
    r"Web|OData|SharePoint|AzureStorage|File|Folder|GoogleBigQuery|Value)\."
    r"(?:Database|Databases|Contents|Files|DataSource|Query|NativeQuery|Feed|Tables|Blobs)\s*\(|"
    r"(?<!\w)(?:#table|Table\.FromRows|Binary\.FromText)\s*\(",
    re.I,
)
TMDL_SOURCE = re.compile(
    r"^\s*(?:source|expression\s+.+?|credential\w*|connection(?:String|Details))\s*[:=]", re.I,
)
SAFE_ID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
RESERVED_WINDOWS_PATH = getattr(ntpath, "isreserved", lambda part: PureWindowsPath(part).is_reserved())


class RoundtripError(Exception):
    pass


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def load_json(text, label):
    def unique_object(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate JSON key")
        return value

    def reject_constant(_value):
        raise ValueError("non-finite JSON number")

    try:
        return json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        line = f" at line {exc.lineno}" if isinstance(exc, json.JSONDecodeError) else ""
        raise RoundtripError(f"Invalid JSON in {label}{line}.") from None


def hash_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def path_key(value):
    if not isinstance(value, str) or not value or "\\" in value:
        raise RoundtripError("Paths must use the exact project-relative names from the index.")
    parts = value.split("/")
    if any(
        not part or part in {".", ".."} or part.endswith((" ", "."))
        or re.search(r'[:<>"|?*\x00-\x1f]', part) or RESERVED_WINDOWS_PATH(part)
        for part in parts
    ):
        raise RoundtripError("A path is outside the project or uses an unsafe path component.")
    return value.casefold()


def is_reparse(path):
    return bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) or path.is_symlink()


def read_project_file(path):
    if is_reparse(path) or not path.is_file():
        raise RoundtripError(f"Expected a regular project file at {path.name}.")
    return path.read_bytes()


def read_config(path):
    try:
        return load_json(read_project_file(path).decode("utf-8-sig"), path.name)
    except UnicodeError:
        raise RoundtripError(f"The project reference {path.name} must be UTF-8.") from None


def directory_reference(root, parent, reference, label):
    if not isinstance(reference, str) or not reference:
        raise RoundtripError(f"Missing directory path in {label}.")
    reference = reference.replace("\\", "/")
    if PurePosixPath(reference).is_absolute() or PureWindowsPath(reference).drive:
        raise RoundtripError(f"{label} must reference a folder inside the selected project.")
    parts = list(parent.relative_to(root).parts)
    for part in reference.split("/"):
        if part == "..":
            if not parts:
                raise RoundtripError(f"{label} points outside the selected project.")
            parts.pop()
        elif part not in {"", "."}:
            path_key(part)
            parts.append(part)
    folder = root
    if not parts:
        raise RoundtripError(f"{label} must reference a project subfolder.")
    for part in parts:
        folder /= part
        if not folder.is_dir() or is_reparse(folder):
            raise RoundtripError(f"{label} points to a missing or linked folder.")
    return folder


def decode_text(raw, name):
    if Path(name).suffix.lower() not in TEXT_SUFFIXES and Path(name).name != ".platform":
        return None
    encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    try:
        value = raw.decode(encoding)
    except UnicodeError:
        return None
    return None if "\x00" in value else value.replace("\r\n", "\n").replace("\r", "\n")


def json_protection(text):
    """Locate entire sensitive values and leave surrounding JSON formatting intact."""
    spans = []
    decoder = json.JSONDecoder()
    covered_until = 0
    for match in JSON_STRING.finditer(text):
        if match.start() < covered_until:
            continue
        after = JSON_COLON.match(text, match.end())
        value = json.loads(match[0])
        if after is None:
            if SENSITIVE_TEXT.search(value):
                spans.append((match.start(), match.end(), True))
            continue
        start = after.end()
        normalized_key = re.sub(r"[^a-z0-9]", "", value.lower())
        if SENSITIVE_KEY.fullmatch(normalized_key):
            _, end = decoder.raw_decode(text, start)
            spans.append((start, end, True))
            covered_until = end
            continue
        if (text[start:start + 1] != '"'
                and normalized_key not in {"expression", "query", "source", "value", "connection"}):
            continue
        try:
            decoded, end = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if (isinstance(decoded, str) and SENSITIVE_TEXT.search(decoded)) or (
            normalized_key in {"expression", "query", "source", "value", "connection"}
            and SENSITIVE_TEXT.search(text[start:end].replace(r'\"', '"'))
        ):
            spans.append((start, end, True))
            covered_until = end
    return spans


def tmdl_protection(text):
    lines = text.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    indents = [len(line) - len(line.lstrip()) for line in lines]
    spans = []
    cursor = 0
    while cursor < len(lines):
        end = cursor + 1
        if TMDL_SOURCE.match(lines[cursor]):
            if lines[cursor].rstrip().endswith(chr(96) * 3):
                while end < len(lines) and lines[end].strip() != chr(96) * 3:
                    end += 1
                end = min(end + 1, len(lines))
            else:
                while end < len(lines) and (not lines[end].strip() or indents[end] > indents[cursor]):
                    end += 1
            if SENSITIVE_TEXT.search("\n".join(lines[cursor:end])):
                spans.append((offsets[cursor], offsets[end] - 1, False))
                cursor = end
                continue
        if SENSITIVE_TEXT.search(lines[cursor]):
            spans.append((offsets[cursor], offsets[cursor + 1] - 1, False))
        cursor += 1
    return spans


def protect(text, name):
    if PROTECTION_WORD in text:
        raise RoundtripError(f"{name} contains reserved protected-token text.")
    suffix = Path(name).suffix.lower()
    if suffix in {".json", ".pbir", ".pbip", ".pbism", ".bim"} or Path(name).name == ".platform":
        try:
            json.loads(text)
        except ValueError:
            spans = [(0, len(text), False)] if SENSITIVE_TEXT.search(text) else []
        else:
            spans = json_protection(text)
    elif suffix == ".tmdl":
        spans = tmdl_protection(text)
    else:
        spans = [(0, len(text), False)] if SENSITIVE_TEXT.search(text) else []
    pieces = []
    originals = {}
    last = 0
    for start, end, quoted in spans:
        token = f"{PROTECTION_WORD}{len(originals) + 1:04d}__"
        replacement = json_text(token) if quoted else token
        originals[replacement] = text[start:end]
        pieces.extend((text[last:start], replacement))
        last = end
    pieces.append(text[last:])
    return "".join(pieces), originals


@dataclass
class ProjectFile:
    raw: bytes
    text: str | None
    protected: dict

    def restore(self, proposed, path):
        if (PROTECTION_TOKEN.findall(proposed) != PROTECTION_TOKEN.findall(self.text)
                or proposed.count(PROTECTION_WORD) != self.text.count(PROTECTION_WORD)):
            raise RoundtripError(f"A protected placeholder was changed in {path}.")
        for token, original in self.protected.items():
            if proposed.count(token) != 1:
                raise RoundtripError(f"A protected placeholder was changed in {path}.")
            if token.startswith('"'):
                proposed = proposed.replace(token, original, 1)
            else:
                if not re.search(r"(?m)^" + re.escape(token) + r"$", proposed):
                    raise RoundtripError(f"A protected line was moved or altered in {path}.")
                proposed = proposed.replace(token, original, 1)
        return proposed


class Project:
    def __init__(self, entry, *, include_text=True):
        entry = entry.absolute()
        if entry.suffix.lower() != ".pbip":
            raise RoundtripError("Select a .pbip entry point.")
        self.root = entry.parent.resolve(strict=True)
        self.entry = self.root / entry.name
        config = read_config(self.entry)
        artifacts = config.get("artifacts", []) if isinstance(config, dict) else []
        if not isinstance(artifacts, list):
            raise RoundtripError("The .pbip artifacts property must be an array.")
        reports = [item["report"].get("path") for item in artifacts
                   if isinstance(item, dict) and isinstance(item.get("report"), dict)]
        if len(reports) != 1:
            raise RoundtripError("The selected .pbip must reference exactly one report.")
        self.report = directory_reference(self.root, self.root, reports[0], self.entry.name)
        pbir_file = self.report / "definition.pbir"
        pbir = read_config(pbir_file)
        reference = pbir.get("datasetReference", {}) if isinstance(pbir, dict) else {}
        if not isinstance(reference, dict):
            raise RoundtripError("Invalid datasetReference in definition.pbir.")
        local, external = reference.get("byPath"), reference.get("byConnection")
        if local is not None and external is not None:
            raise RoundtripError("definition.pbir contains both a local and an external model reference.")
        if local is not None and not isinstance(local, dict):
            raise RoundtripError("Invalid byPath reference in definition.pbir.")
        if external is not None and not isinstance(external, dict):
            raise RoundtripError("Invalid byConnection reference in definition.pbir.")
        self.model = (directory_reference(self.root, self.report, local.get("path"), "definition.pbir")
                      if local is not None else None)
        if self.model and (
            self.report == self.model or self.report in self.model.parents or self.model in self.report.parents
        ):
            raise RoundtripError("The report and model must use separate project folders.")
        report_format = ("PBIR" if (self.report / "definition").is_dir()
                         else "PBIR-Legacy" if (self.report / "report.json").is_file() else "unknown")
        if self.model:
            model_format = ("TMDL" if (self.model / "definition/database.tmdl").is_file()
                            else "TMSL (model.bim)" if (self.model / "model.bim").is_file()
                            else "unknown local format")
            dependency = "Local semantic model."
        else:
            model_format = "External" if external is not None else "Unbound"
            dependency = ("External semantic model. The model definition is unavailable locally."
                          if external is not None else "No semantic model reference in definition.pbir.")
            if external:
                for key in ("pbiModelDatabaseName", "pbiServiceModelId", "datasetId"):
                    val = external.get(key)
                    if isinstance(val, str) and SAFE_ID.fullmatch(val):
                        dependency += f" Model ID {val}."
                        break
                else:
                    connection = external.get("connectionString")
                    if isinstance(connection, str):
                        catalog = re.search(r"(?:^|;)\s*Initial Catalog\s*=\s*([^;]+)", connection, re.I)
                        identifier = catalog[1].strip(" \"'") if catalog else ""
                        if SAFE_ID.fullmatch(identifier):
                            dependency += f" Model ID {identifier}."
        self.info = {
            "entry": self.entry.name,
            "report": self.relative(self.report),
            "reportFormat": report_format,
            "definitionPbirVersion": pbir.get("version") if isinstance(pbir, dict) else None,
            "model": self.relative(self.model) if self.model else None,
            "modelFormat": model_format,
            "modelDependency": dependency,
        }
        self.files = {"report": {}, "model": {}}
        self.omitted = {"report": {}, "model": {}}
        self.include_text = include_text
        self.add_file("model", self.entry)
        self.inventory("report", self.report)
        if self.model:
            self.inventory("model", self.model)

    def relative(self, path):
        return path.relative_to(self.root).as_posix()

    def add_file(self, section, path, inventory_only=False):
        name = self.relative(path)
        path_key(name)
        raw = read_project_file(path)
        text = decode_text(raw, name) if self.include_text and not inventory_only else None
        original_values = {}
        if text is not None:
            text, original_values = protect(text, name)
        self.files[section][name] = ProjectFile(raw, text, original_values)

    def inventory(self, section, folder):
        def fail(error):
            raise error

        used = set()
        for location, dirs, files in os.walk(folder, onerror=fail):
            location = Path(location)
            for name in sorted(dirs):
                path = location / name
                if name.casefold() in OMIT_DIRS:
                    self.omitted[section][self.relative(path) + "/"] = "local cache or Git internals"
                    dirs.remove(name)
                elif is_reparse(path):
                    raise RoundtripError(f"Linked project folder {self.relative(path)}.")
            for name in sorted(files):
                path = location / name
                relative = self.relative(path)
                key = path_key(relative)
                if key in used:
                    raise RoundtripError(f"Duplicate project path {relative}.")
                used.add(key)
                package = section == "report" and path.relative_to(folder).parts[0].casefold() in {
                    "staticresources", "customvisuals",
                }
                local_data = path.suffix.casefold() in DATA_SUFFIXES
                if name.casefold() == ".git" or (local_data and not package):
                    self.omitted[section][relative] = "local data or Git internals"
                else:
                    self.add_file(section, path, inventory_only=local_data)

    def index(self, section):
        if not self.include_text:
            raise ValueError("An export index requires text and protection metadata.")
        return {
            "project": self.info,
            "files": {
                path: {"sha256": hash_bytes(item.raw), "size": len(item.raw),
                       "kind": "binary" if item.text is None else "text",
                       "protected": len(item.protected)}
                for path, item in sorted(self.files[section].items())
            },
            "omitted": self.omitted[section],
        }

    def snapshot(self):
        return {section: self.index(section) for section in SECTIONS}


def export_id(indexes):
    return hash_bytes(json_text({"version": VERSION, "indexes": {
        section: {k: v for k, v in index.items() if k != "omitted"}
        for section, index in indexes.items()
    }}).encode("utf-8"))


def full_text(project, section, index, identifier):
    header = {"version": VERSION, "id": identifier, "section": section, "mode": "full"}
    lines = [*INSTRUCTIONS, TAG + json_text(header), TAG + "INDEX", json_text(index), TAG + "BLOCKS"]
    for path, item in sorted(project.files[section].items()):
        if item.text is None:
            continue
        lines.append(TAG + "REPLACE " + json_text(path))
        lines.extend("\\" + line if ESCAPED_CONTROL.match(line) else line for line in item.text.split("\n"))
        lines.append(TAG + "END")
    lines.append(TAG + "FINISH")
    return "\n".join(lines) + "\n"


@dataclass
class Response:
    header: dict
    index: dict | None
    blocks: dict
    operations: list


def skip_blank_lines(lines, cursor):
    while cursor < len(lines) and not lines[cursor].strip():
        cursor += 1
    return cursor


def parse_response(path, *, patch_version=None, raw=None):
    try:
        if raw is None:
            raw = read_project_file(path)
        lines = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    except UnicodeError:
        raise RoundtripError(f"{path.name} must be UTF-8.") from None
    if lines and lines[-1] == "":
        lines.pop()
    first = 0
    if lines and lines[0] == INSTRUCTIONS[0]:
        first = next((i for i, line in enumerate(lines[:25]) if line.startswith(TAG)), len(lines))
    if first >= len(lines) or not lines[first].startswith(TAG + "{"):
        raise RoundtripError(f"Missing round-trip header in {path.name}.")
    header = load_json(lines[first][len(TAG):], path.name)
    if (not isinstance(header, dict) or type(header.get("version")) is not int
            or not isinstance(header.get("id"), str) or not re.fullmatch(r"[a-f0-9]{64}", header["id"])):
        raise RoundtripError(f"Invalid round-trip header in {path.name}.")
    patch = patch_version is not None and header["version"] == patch_version
    if patch:
        valid = set(header) == {"version", "id", "mode"} and header["mode"] == "changes" and first == 0
    else:
        valid = (set(header) == {"version", "id", "section", "mode"} and header["version"] == VERSION
                 and header["section"] in tuple(SECTIONS) and header["mode"] in ("full", "changes"))
    if not valid:
        raise RoundtripError(f"Invalid round-trip header in {path.name}.")
    cursor = first + 1
    index = None
    if header["mode"] == "full":
        if len(lines) < cursor + 3 or lines[cursor] != TAG + "INDEX" or lines[cursor + 2] != TAG + "BLOCKS":
            raise RoundtripError(f"Missing full-file index or block marker in {path.name}.")
        index = load_json(lines[cursor + 1], path.name)
        if not isinstance(index, dict) or set(index) != {"project", "files", "omitted"} or any(
            not isinstance(index[key], dict) for key in index
        ):
            raise RoundtripError(f"Invalid index in {path.name}.")
        cursor += 3
    blocks, operations, seen = {}, [], set()
    while cursor < len(lines):
        if patch:
            cursor = skip_blank_lines(lines, cursor)
            if cursor == len(lines):
                break
        directive = lines[cursor]
        cursor += 1
        if directive == TAG + "FINISH":
            remaining = skip_blank_lines(lines, cursor) if patch else cursor
            if remaining == len(lines):
                return Response(header, index, blocks, operations)
            raise RoundtripError(f"Unexpected content after @@PBIP FINISH in {path.name} at line {remaining + 1}.")
        if not directive.startswith(TAG):
            raise RoundtripError(f"Expected an @@PBIP file operation or FINISH in {path.name} at line {cursor}. "
                                 "Save the changes-only text from Copilot.")
        op, _, argument = directive[len(TAG):].partition(" ")
        if op not in ({"ADD", "REPLACE", "DELETE", "RENAME"} if patch else {"REPLACE", "DELETE", "RENAME"}):
            raise RoundtripError(f"Invalid block directive in {path.name} at line {cursor}.")
        decoded = load_json(argument, path.name)
        names = decoded if op == "RENAME" else [decoded]
        if not isinstance(names, list) or len(names) != (2 if op == "RENAME" else 1):
            raise RoundtripError(f"Invalid {op} paths in {path.name}.")
        for name in names:
            try:
                key = path_key(name)
            except RoundtripError as error:
                raise RoundtripError(f"{path.name} line {cursor}: {error} Path {name!r}.") from None
            if key in seen:
                raise RoundtripError(f"Duplicate path {name} in {path.name}.")
            seen.add(key)
        if patch or op != "REPLACE":
            operations.append((op, *names))
        rename_body = False
        if patch and op == "RENAME":
            next_line = skip_blank_lines(lines, cursor)
            rename_body = next_line < len(lines) and not lines[next_line].startswith(TAG)
        if op not in {"ADD", "REPLACE"} and not rename_body:
            continue
        body = []
        while cursor < len(lines) and lines[cursor] != TAG + "END":
            line = lines[cursor]
            if line.startswith(TAG):
                raise RoundtripError(f"Truncated or unescaped block for {names[0]}.")
            body.append(line[1:] if line.startswith("\\") and ESCAPED_CONTROL.match(line) else line)
            cursor += 1
        if cursor >= len(lines) or not body:
            raise RoundtripError(f"Missing or truncated {op} block for {names[0]}.")
        blocks[names[-1]] = "\n".join(body)
        cursor += 1
    raise RoundtripError(f"Missing FINISH marker in {path.name}.")
