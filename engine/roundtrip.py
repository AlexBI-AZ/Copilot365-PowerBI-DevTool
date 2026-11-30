"""Export, preview, and apply local Power BI project edits."""

import argparse
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

sys.dont_write_bytecode = True

from project_text import (
    Project, RoundtripError, SECTIONS, SENSITIVE_TEXT, export_id, full_text,
    hash_bytes, is_reparse, json_text, load_json, parse_response,
)

POSITION_OPTIONS = {"x": "--x", "y": "--y", "width": "--width", "height": "--height",
                    "z": "--z", "tabOrder": "--tab-order"}
VISUAL_PATH = re.compile(r"definition/pages/([A-Za-z0-9_-]+)/visuals/([A-Za-z0-9_-]+)/visual\.json")
SCRIPTS = Path(__file__).resolve().parent


def command(name):
    if os.name == "nt":
        exe = shutil.which(name + ".exe")
        if exe:
            return [exe]
        wrapper = next((Path(folder) / (name + ".ps1")
                        for folder in os.get_exec_path()
                        if folder and (Path(folder) / (name + ".ps1")).is_file()), None)
        if wrapper:
            return [*command("pwsh"), "-NoProfile", "-File", wrapper]
    else:
        executable = shutil.which(name)
        if executable:
            return [executable]
    raise RoundtripError(f"The required {name} command is unavailable.")


def run(name, args, cwd, timeout=120):
    try:
        return subprocess.run(
            [*command(name), *map(str, args)], cwd=cwd, capture_output=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
                 "NO_COLOR": "1", "PYTHONUTF8": "1"},
        )
    except subprocess.TimeoutExpired:
        raise RoundtripError(f"{name} did not finish in {timeout} seconds.") from None


def tool_json(name, args, cwd, label):
    response = run(name, args, cwd)
    try:
        result = load_json(response.stdout.lstrip("\ufeff"), label)
    except RoundtripError:
        raise RoundtripError(f"{label} did not return structured results (exit {response.returncode}).") from None
    if not isinstance(result, dict):
        raise RoundtripError(f"{label} returned an unexpected result.")
    return result, response.returncode


def do_export(project, destination):
    destination = destination.absolute()
    child_of = destination.resolve(strict=False).parents
    for folder in (project.report, project.model):
        if folder and (destination.resolve(strict=False) == folder or folder in child_of):
            raise RoundtripError("Put the export folder outside the report and model folders.")
    if destination.exists() or destination.is_symlink():
        raise RoundtripError("Choose a new export folder for the two text files.")
    indexes = project.snapshot()
    identifier = export_id(indexes)
    destination.mkdir()
    try:
        for section, filename in SECTIONS.items():
            (destination / filename).write_text(
                full_text(project, section, indexes[section], identifier), encoding="utf-8", newline="\n",
            )
    except OSError:
        for filename in SECTIONS.values():
            (destination / filename).unlink(missing_ok=True)
        destination.rmdir()
        raise
    print(f"Exported exactly two UTF-8 files to {destination}. Export ID {identifier}.")
    for key in ("reportFormat", "modelFormat", "modelDependency"):
        print(project.info[key])
    for section, index in indexes.items():
        for path, item in index["files"].items():
            if item["kind"] == "binary":
                print(f"Inventory only. {path} ({item['size']} bytes).")
            if item["protected"]:
                print(f"Protected {item['protected']} value(s) in {path}.")
        for path, reason in sorted(index["omitted"].items()):
            print(f"Omitted {path} ({reason}).")
    print("Unrelated neighboring files were excluded. Review the text for project-specific confidential literals before sharing.")


def check_full(response, index, label):
    if response.index != index:
        raise RoundtripError(f"The full response changed the index in {label}.")
    expected = {path for path, item in index["files"].items() if item["kind"] == "text"}
    deleted = {item[1] for item in response.operations}
    missing = expected - response.blocks.keys() - deleted
    extra = response.blocks.keys() - expected
    if missing:
        raise RoundtripError(f"Truncated full response in {label}. Missing {list_names(missing)}.")
    if extra:
        raise RoundtripError(f"Unexpected file in {label}. {list_names(extra)}.")


def list_names(values):
    entries = sorted(values)
    suffix = f" and {len(entries) - 8} more" if len(entries) > 8 else ""
    return ", ".join(entries[:8]) + suffix


def load_changes(project, exports, responses):
    originals = {section: parse_response(exports / filename) for section, filename in SECTIONS.items()}
    for section, response in originals.items():
        if response.header["mode"] != "full" or response.header["section"] != section or response.operations:
            raise RoundtripError(f"The original {SECTIONS[section]} must be an unedited full export.")
    indexes = {key: response.index for key, response in originals.items()}
    identifier = export_id(indexes)
    if any(response.header["id"] != identifier for response in originals.values()):
        raise RoundtripError("The original export files have mixed IDs or an altered index.")
    current = project.snapshot()
    stale = set()
    protected = set()
    for section, index in indexes.items():
        now = current[section]
        if index["project"] != now["project"]:
            stale.add(project.entry.name)
        for path in index["files"].keys() | now["files"].keys():
            earlier = index["files"].get(path)
            later = now["files"].get(path)
            if (not isinstance(earlier, dict) or later is None
                    or (earlier.get("sha256"), earlier.get("size")) != (later["sha256"], later["size"])):
                stale.add(path)
            elif earlier != later:
                protected.add(path)
    if stale:
        raise RoundtripError(f"The local project changed since export. Re-export before applying. Changed paths: {list_names(stale)}.")
    if protected:
        raise RoundtripError(f"The export inventory uses different text protection rules. Export again for {list_names(protected)}.")
    for section, response in originals.items():
        check_full(response, indexes[section], SECTIONS[section])
        for path, body in response.blocks.items():
            if body != project.files[section][path].text:
                raise RoundtripError(f"The original export block for {path} was edited. Use the original export directory.")

    changes = {}
    issues = []
    seen = set()
    for response_path in responses:
        response = parse_response(response_path)
        section = response.header["section"]
        if response.header["id"] != identifier:
            raise RoundtripError(f"Mixed export ID in {response_path.name}.")
        if section in seen:
            raise RoundtripError(f"More than one response was supplied for the {section} section.")
        seen.add(section)
        if response.header["mode"] == "full":
            check_full(response, indexes[section], response_path.name)
        for op in response.operations:
            issues.append(f"Unsupported {op[0].lower()} operation for {' to '.join(op[1:])}.")
        for path, body in response.blocks.items():
            item = project.files[section].get(path)
            if item is None or item.text is None:
                issues.append(f"Unknown or inventory-only {section} path {path}.")
            elif body != item.text:
                changes[path] = item.restore(body, path)
    return changes, issues


def git_info(project, disposable):
    if disposable:
        return "Disposable project explicitly selected. Git checkpoint checks waived.", True
    try:
        root = run("git", ["rev-parse", "--show-toplevel"], project.root, timeout=15)
    except RoundtripError:
        return "Git is unavailable. Remote recovery could not be verified.", False
    if root.returncode:
        return "The source is outside a Git checkout. No current commit or remote checkpoint.", False
    commit = run("git", ["rev-parse", "--verify", "HEAD"], project.root, timeout=15).stdout.strip()
    paths = [project.entry.name, project.info["report"]]
    if project.model:
        paths.append(project.info["model"])
    status = run("git", ["--literal-pathspecs", "status", "--porcelain=v1", "--untracked-files=all", "--", *paths],
                 project.root, timeout=20)
    tracked = run("git", ["--literal-pathspecs", "ls-files", "-z", "--", *paths], project.root, timeout=20)
    expected = set().union(*(items.keys() for items in project.files.values()))
    clean = status.returncode == tracked.returncode == 0 and not status.stdout and expected <= set(tracked.stdout.split("\0"))
    reachable = False
    if re.fullmatch(r"[0-9a-f]{40,64}", commit):
        remotes = run("git", ["remote"], project.root, timeout=15).stdout.splitlines()
        branch_remote = run("git", ["config", "--get", "branch." + run(
            "git", ["branch", "--show-current"], project.root, timeout=15,
        ).stdout.strip() + ".remote"], project.root, timeout=15).stdout.strip()
        remote = branch_remote if branch_remote in remotes else "origin" if "origin" in remotes else (
            remotes[0] if len(remotes) == 1 else None
        )
        if remote:
            try:
                advertised = run("git", ["ls-remote", "--heads", "--", remote], project.root, timeout=15)
            except RoundtripError:
                advertised = None
            if advertised and advertised.returncode == 0:
                for line in advertised.stdout.splitlines():
                    ref = line.split("\t", 1)[0]
                    if re.fullmatch(r"[0-9a-f]{40,64}", ref) and (ref == commit or run(
                        "git", ["merge-base", "--is-ancestor", commit, ref], project.root, timeout=15,
                    ).returncode == 0):
                        reachable = True
                        break
    return (
        f"Git project status is {'clean and fully tracked' if clean else 'dirty, partly untracked, or unavailable'}. "
        f"Current commit {commit or 'unavailable'}. "
        f"Remote availability {'verified' if reachable else 'unverified'}.",
        clean and reachable,
    )


def differences(before, after, path=()):
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            if key not in before or key not in after:
                yield (*path, key)
            else:
                yield from differences(before[key], after[key], (*path, key))
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for i, (left, right) in enumerate(zip(before, after)):
            yield from differences(left, right, (*path, str(i)))
    elif before != after or type(before) != type(after):
        yield path


@dataclass
class VisualEdit:
    path: str
    page: str
    visual: str
    label: str
    position: dict
    requested: dict

    @property
    def summary(self):
        values = ", ".join(f"{key} = {value}" for key, value in self.position.items())
        return f"Set the position or size of {self.label} to {values}."


def classify(project, changes, issues):
    visuals, model = [], {}
    report_prefix = project.info["report"] + "/"
    model_prefix = (project.info["model"] + "/definition/") if project.model else ""
    for path, text in changes.items():
        if path.startswith(report_prefix):
            source = project.files["report"][path]
            if project.info["reportFormat"] != "PBIR":
                issues.append(f"{project.info['reportFormat']} edit in {path}. The installed pbir workflow requires enhanced PBIR.")
                continue
            relative = path.removeprefix(report_prefix)
            match = VISUAL_PATH.fullmatch(relative)
            if not match:
                if Path(path).suffix.lower() in {".json", ".pbir"}:
                    before = load_json(source.restore(source.text, path), path)
                    after = load_json(text, path)
                    properties = [".".join(item) or "(document root)" for item in differences(before, after)]
                    if properties:
                        issues.append(f"No supported report command for {path} properties {list_names(properties)}.")
                else:
                    issues.append(f"No supported report command for content in {path}.")
                continue
            before = load_json(source.restore(source.text, path), path)
            after = load_json(text, path)
            page_id, visual_id = match.groups()
            page_json = f"{report_prefix}definition/pages/{page_id}/page.json"
            page = load_json(project.files["report"][page_json].text, page_json) if page_json in project.files["report"] else {}
            title = None
            try:
                title = before["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"]
            except (TypeError, KeyError, IndexError):
                pass
            name = title.strip("'") if isinstance(title, str) and not SENSITIVE_TEXT.search(title) else visual_id
            label = f"visual {name!r} ({visual_id}) on page {page.get('displayName', page_id)!r}"
            position = {}
            for prop in differences(before, after):
                if (len(prop) == 2 and prop[0] == "position" and prop[1] in POSITION_OPTIONS
                        and prop[1] in before["position"] and prop[1] in after["position"]
                        and type(after["position"][prop[1]]) is int):
                    position[prop[1]] = after["position"][prop[1]]
                else:
                    issues.append(f"No supported pbir change for {label}, property {'.'.join(prop) or '(document root)'}, in {path}.")
            if position:
                visuals.append(VisualEdit(path, page_id, visual_id, label, position, after))
        elif (project.info["modelFormat"] == "TMDL" and path.startswith(model_prefix)
              and path.endswith(".tmdl")):
            model[path] = text
        else:
            issues.append(f"No supported import for {path} in {project.info['modelFormat']} project metadata.")
    return visuals, model


def copy_project(project, destination):
    for files in project.files.values():
        for path, item in files.items():
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item.raw)


def validator(report, base, which, mode=""):
    if which == "author":
        label = "powerbi-report-author validate"
        result, status = tool_json("powerbi-report-author", ["validate", report, "--format", "json"], base, label)
        data = result.get("data", {})
        if not isinstance(data, dict) or not isinstance(data.get("diagnostics"), dict):
            raise RoundtripError(f"{label} did not validate this report format.")
        entries = ((code, item) for code, group in data["diagnostics"].items() for item in group["items"])
    else:
        label = "pbir validate" + (f" {mode}" if mode else "")
        args = ["validate", report, "--json"]
        if mode:
            args.append(mode)
        result, status = tool_json("pbir", args, base, label)
        if "schema_valid" not in result or "errors" not in result or "warnings" not in result:
            raise RoundtripError(f"{label} did not validate this report format.")
        entries = ((item["code"], item) for kind in ("errors", "warnings") for item in result[kind])
        if not mode and (status or not result["schema_valid"] or result["errors"]):
            codes = sorted({item.get("code", "UNKNOWN") for item in result["errors"]})
            raise RoundtripError(f"{label} failed. Diagnostic codes: {', '.join(codes) or 'unavailable'}.")
    def relative_message(value):
        value = str(value).replace("\\", "/")
        return re.sub(re.escape(base.as_posix()), "<project>", value, flags=re.I)

    diagnostics = Counter(
        (code, relative_message(item.get("file", item.get("location", ""))),
         relative_message(item.get("path", "")), relative_message(item.get("message", "")))
        for code, item in entries
    )
    if status and not diagnostics:
        raise RoundtripError(f"{label} failed without diagnostics.")
    return diagnostics, result


def require_no_new(label, baseline, finished):
    added = finished - baseline
    if added:
        codes = list_names({key[0] for key in added})
        raise RoundtripError(f"{label} reported {sum(added.values())} new diagnostic(s). Codes: {codes}.")
    print(f"{label} added no diagnostics ({sum(baseline.values())} baseline, {sum(finished.values())} after).")


def model_plan(project, work, support, changes):
    native = support / "native"
    request = support / "requested"
    original = work / project.info["model"] / "definition"
    shutil.copytree(original, request)
    relative_directory = project.info["model"] + "/definition/"
    for path, contents in changes.items():
        (request / path.removeprefix(relative_directory)).write_text(contents, encoding="utf-8", newline="\n")
    args = ["-NoProfile", "-File", SCRIPTS / "model_roundtrip.ps1", "-Mode", "Plan",
            "-Original", original, "-Proposed", request, "-Output", native]
    result, code = tool_json("pwsh", args, support, "Microsoft Tabular Object Model validation")
    if code or "error" in result:
        raise RoundtripError(result.get("error", "The model tool could not validate the requested changes."))
    changed = set(result["files"])
    requested = {path.removeprefix(relative_directory) for path in changes}
    if changed - requested:
        raise RoundtripError(f"Model serialization maps edits to unexpected paths: {list_names(changed - requested)}.")
    for edit in result["edits"]:
        print(f"Change the expression of measure {edit['measure']!r} in table {edit['table']!r}.")
    for filename in sorted(changed):
        (original / filename).write_bytes((native / filename).read_bytes())
    args = ["-NoProfile", "-File", SCRIPTS / "model_roundtrip.ps1", "-Mode", "Verify",
            "-Original", original, "-Proposed", request]
    verified, code = tool_json("pwsh", args, support, "Microsoft Tabular Object Model reload")
    if code or verified.get("verified") is not True:
        raise RoundtripError(verified.get("error", "Reloaded TMDL differs from the requested model."))
    print(f"Reloaded and compared the complete TMDL model. Validated {len(result['edits'])} measure expression edit(s).")
    return {relative_directory + filename for filename in changed}


def stage_changes(project, visuals, model, work, support):
    copy_project(project, work)
    report = work / project.info["report"]
    report_before = validator(report, work, "author")[0]
    all_before, all_before_data = validator(report, work, "pbir", "--all")
    validator(report, work, "pbir")
    expected = model_plan(project, work, support, model) if model else set()
    for edit in visuals:
        cli_path = f"{project.info['report']}/{edit.page}.Page/{edit.visual}.Visual"
        options = [argument for key, value in edit.position.items() for argument in (POSITION_OPTIONS[key], value)]
        result = run("pbir", ["visuals", "position", cli_path, *options], work)
        if result.returncode:
            raise RoundtripError(f"pbir visuals position exited {result.returncode} for {edit.label} in {edit.path}.")
        validator(report, work, "pbir")
        saved = load_json((work / edit.path).read_text(encoding="utf-8-sig"), edit.path)
        mismatch = [".".join(prop) or "(document root)" for prop in differences(edit.requested, saved)]
        if mismatch:
            raise RoundtripError(f"pbir output differs from the requested {edit.label}. Properties: {list_names(mismatch)}.")
        expected.add(edit.path)
    require_no_new("powerbi-report-author validate", report_before, validator(report, work, "author")[0])
    all_after, all_after_data = validator(report, work, "pbir", "--all")
    require_no_new("pbir validate --all", all_before, all_after)
    if project.model and (model or visuals) and not all_after_data.get("model_loaded"):
        raise RoundtripError("pbir validate --all could not load the local model to verify report bindings.")
    if all_after_data.get("fields_checked", 0) != all_before_data.get("fields_checked", 0):
        raise RoundtripError("The number of checked report bindings changed.")
    if all_after_data.get("model_loaded"):
        print(f"pbir checked {all_after_data.get('fields_checked', 0)} report field references.")
    if visuals and not project.model:
        print("External report bindings were preserved. The external model was unavailable for local binding validation.")
    after = Project(work / project.entry.name)
    actual = set()
    for section, files in project.files.items():
        if files.keys() != after.files[section].keys():
            raise RoundtripError("Tool output added or removed a project file.")
        actual.update(path for path, obj in files.items() if obj.raw != after.files[section][path].raw)
    if expected != actual:
        raise RoundtripError(f"Unexpected byte changes in {list_names(actual ^ expected)}.")
    print(f"Verified {len(actual)} changed files and {sum(len(files) for files in project.files.values()) - len(actual)} byte-identical files.")


def working_identity(working):
    try:
        info = working.lstat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_ctime_ns)


def promote(staging, working, previous_identity):
    if working_identity(working) != previous_identity:
        raise RoundtripError(f"The working directory changed during staging at {working}.")
    if previous_identity is None:
        staging.rename(working)
        return
    if is_reparse(working) or not working.is_dir():
        raise RoundtripError(f"A working copy already exists at {working}. Confirm how to handle it.")
    backup = working.with_name(f"{working.name}-backup-{uuid.uuid4().hex[:12]}")
    working.rename(backup)
    try:
        staging.rename(working)
    except OSError:
        backup.rename(working)
        raise
    print(f"Preserved the previous working copy at {backup}.")


def do_import(project, args):
    change_set, issues = load_changes(project, args.exports, args.response)
    print("The local project files match the export fingerprints.")
    visuals, model = classify(project, change_set, issues)
    print(f"Report format {project.info['reportFormat']}. {project.info['modelDependency']} Model format {project.info['modelFormat']}.")
    if not project.root.name:
        raise RoundtripError("A project at the filesystem root has no sibling working directory.")
    working = project.root.with_name(project.root.name + "-working")
    previous_identity = working_identity(working)
    print(f"Source directory {project.root}")
    print(f"Working directory {working}")
    status, recoverable = git_info(project, args.disposable)
    print(status)
    if os.environ.get("PBIP_DEVTOOL_EVENTS") == "1":
        print("@@DEVTOOL " + json_text({
            "working_entry": str(working / project.entry.name),
            "checkpoint_required": not recoverable,
        }))
    for edit in visuals:
        print(edit.summary)
    if issues:
        raise RoundtripError("\n".join(issues))
    if not visuals and not model:
        print("There are no supported definition changes to apply.")
    if args.action == "apply":
        if previous_identity is not None and not args.replace_working:
            raise RoundtripError("A sibling working copy already exists. Ask the user whether to use it.")
        if not recoverable and not args.checkpoint_reviewed:
            raise RoundtripError("Remote recovery is unverified. Ask whether to create and push a checkpoint before applying.")
    else:
        if previous_identity is not None:
            print("A sibling working copy already exists and requires a decision before apply.")
        if not recoverable:
            print("Remote recovery is unverified. A checkpoint decision is required before apply.")
    if project.info["reportFormat"] != "PBIR":
        raise RoundtripError(f"The installed validators cannot validate this {project.info['reportFormat']} project for handoff.")
    original_indexes = project.snapshot()
    with tempfile.TemporaryDirectory(prefix="pbip-roundtrip-") as support_path:
        support = Path(support_path)
        if args.action == "preview":
            work = support / "project"
            work.mkdir()
            stage_changes(project, visuals, model, work, support)
            print("Preview succeeded. The installed tools applied the change set in a temporary project.")
        else:
            with tempfile.TemporaryDirectory(prefix=".pbip-roundtrip-", dir=working.parent) as transaction:
                work = Path(transaction) / "project"
                work.mkdir()
                stage_changes(project, visuals, model, work, support)
                if export_id(Project(project.entry).snapshot()) != export_id(original_indexes):
                    raise RoundtripError("The source changed during staging. No working copy was promoted.")
                promote(work, working, previous_identity)
            print(f"Validated working entry point {working / project.entry.name}")
            if visuals:
                print(f"Render these page IDs through the Power BI Desktop Bridge before handoff: {list_names({edit.page for edit in visuals})}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    export = sub.add_parser("export")
    export.add_argument("project", type=Path)
    export.add_argument("--out", type=Path, required=True)
    for action in ("preview", "apply"):
        cmd = sub.add_parser(action)
        cmd.add_argument("project", type=Path)
        cmd.add_argument("--exports", type=Path, required=True, help="Directory containing the two original files.")
        cmd.add_argument("--response", action="append", type=Path, default=[], help="One full or changes-only response per section.")
        cmd.add_argument("--disposable", action="store_true", help="The user explicitly identified this test project as disposable.")
        if action == "apply":
            cmd.add_argument("--checkpoint-reviewed", action="store_true",
                             help="The user explicitly resolved the checkpoint decision.")
            cmd.add_argument("--replace-working", action="store_true",
                             help="The user explicitly approved replacing the existing working copy with a retained backup.")
    args = parser.parse_args()
    try:
        project = Project(args.project)
        if args.action == "export":
            do_export(project, args.out)
        else:
            do_import(project, args)
        return 0
    except RoundtripError as error:
        print(f"Stopped. {error}", file=sys.stderr)
    except (OSError, UnicodeError) as error:
        print(f"Stopped. Could not read or write the project or a tool file ({type(error).__name__}).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
