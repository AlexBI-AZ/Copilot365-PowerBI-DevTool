"""Export, preview, and apply local Power BI project edits."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from difflib import unified_diff
import os
import ntpath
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
    is_reparse, json_text, load_json,
)
from edit_reply import check_source, instructions, list_names, load_edits, read_exports
from report_references import compare_references

SCRIPTS = Path(__file__).resolve().parent
REPORT_QUALITY_ADVISORIES = frozenset({
    "TOO_MANY_FIELDS", "TOO_MANY_VISUALS", "VISUAL_LEVEL_FILTERS", "VISUAL_OVERLAP",
})
PREVIEW_REPORT_CHECKS = "--fields --qa"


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
    arguments = [*command(name), *map(str, args)]
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
           "NO_COLOR": "1", "PYTHONUTF8": "1"}
    # File-backed output lets a timeout return even if a child inherited the tool's handles.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        with subprocess.Popen(arguments, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output,
                              stderr=errors, creationflags=hidden, env=env) as process:
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if os.name == "nt" and process.poll() is None:
                    taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
                    try:
                        subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=hidden, timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                if process.poll() is None:
                    process.kill()
                raise RoundtripError(f"{name} did not finish in {timeout} seconds.") from None
        output.seek(0)
        errors.seek(0)
        return subprocess.CompletedProcess(arguments, code, output.read().decode("utf-8", "replace"),
                                           errors.read().decode("utf-8", "replace"))


def tool_json(name, args, cwd, label):
    response = run(name, args, cwd)
    try:
        result = load_json(response.stdout.lstrip("\ufeff"), label)
    except RoundtripError:
        raise RoundtripError(f"{label} did not return structured results (exit {response.returncode}).") from None
    if not isinstance(result, dict):
        raise RoundtripError(f"{label} returned an unexpected result.")
    return result, response.returncode


def progress(message):
    if os.environ.get("PBIP_DEVTOOL_EVENTS") == "1":
        print("@@DEVTOOL " + json_text({"status": message}), flush=True)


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
    if os.environ.get("PBIP_DEVTOOL_EVENTS") == "1":
        print("@@DEVTOOL " + json_text({"instructions": instructions(identifier)}))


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


def copy_project(project, destination):
    for files in project.files.values():
        for path, item in files.items():
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item.raw)


def project_bytes(project):
    return {path: item.raw for files in project.files.values() for path, item in files.items()}


def validator(report, base, which, mode="", *, download_schemas=False):
    report_relative = report.relative_to(base).as_posix()
    if which == "author":
        label = "powerbi-report-author validate"
        result, status = tool_json("powerbi-report-author", ["validate", report, "--format", "json"], base, label)
        data = result.get("data", {})
        if not isinstance(data, dict) or not isinstance(data.get("diagnostics"), dict):
            raise RoundtripError(f"{label} did not validate this report format.")
        entries = ((code, item) for code, group in data["diagnostics"].items() for item in group["items"])
    else:
        label = "pbir validate" + (f" {mode}" if mode else "")
        args = ["validate", report, "--json", *mode.split()]
        if download_schemas:
            args.append("--allow-download-schemas")
        result, status = tool_json("pbir", args, base, label)
        if "schema_valid" not in result or "errors" not in result or "warnings" not in result:
            raise RoundtripError(f"{label} did not validate this report format.")
        entries = ((item["code"], item) for kind in ("errors", "warnings") for item in result[kind])
    def relative_message(value):
        value = str(value).replace("\\", "/")
        return re.sub(re.escape(base.as_posix()), "<project>", value, flags=re.I)

    def location(item):
        loc = relative_message(item.get("file", item.get("location", "")))
        if not loc:
            return report_relative
        if loc.startswith(("<project>/", report_relative + "/")):
            return ntpath.normpath(loc.removeprefix("<project>/")).replace("\\", "/")
        if loc in {"report.json", "reportExtensions.json", "version.json"}:
            return f"{report_relative}/definition/{loc}"
        if loc == "bookmarks.json":
            return f"{report_relative}/definition/bookmarks/{loc}"
        if loc == "pages.json":
            return f"{report_relative}/definition/pages/{loc}"
        if loc.startswith(("pages/", "bookmarks/")):
            return f"{report_relative}/definition/{loc}"
        if loc.startswith(("definition/", "StaticResources/")) or "/" not in loc:
            return f"{report_relative}/{loc}"
        parts = loc.split("/")
        if len(parts) == 3 and parts[-1] == "visual.json":
            return f"{report_relative}/definition/pages/{parts[0]}/visuals/{parts[1]}/visual.json"
        return f"{report_relative}/definition/pages/{loc}"

    diagnostics = Counter((code, location(item), str(item.get("path", "")),
                           relative_message(item.get("message", ""))) for code, item in entries)
    if mode and which == "pbir" and (status or not result["schema_valid"] or result["errors"]):
        # A failed comprehensive check can include diagnostics from field or quality checks.
        # Isolate the required schema and structure gate before comparing those diagnostics.
        validator(report, base, "pbir", download_schemas=download_schemas)
    if which == "pbir" and not mode and (status or not result["schema_valid"] or result["errors"]):
        errors = Counter((item.get("code", "UNKNOWN"), location(item), str(item.get("path", "")), "")
                         for item in result["errors"])
        raise RoundtripError(f"{label} failed.\n{diagnostic_lines(errors) or report_relative}")
    if status and not diagnostics:
        raise RoundtripError(f"{label} failed without diagnostics.")
    return diagnostics, result


def diagnostic_lines(issues):
    return "\n".join(f"{file}: {code}" + (f" at {key}" if key and not SENSITIVE_TEXT.search(key) else "")
                     for code, file, key in sorted({issue[:3] for issue in issues}))


def require_no_new(label, baseline, finished, *, advisory_codes=()):
    added = finished - baseline
    advisories = Counter({issue: count for issue, count in added.items() if issue[0] in advisory_codes})
    if advisories:
        print(f"{label} reported {sum(advisories.values())} layout or presentation advisory warning(s) for review.\n"
              f"{diagnostic_lines(advisories)}")
        added -= advisories
    if added:
        raise RoundtripError(f"{label} reported {sum(added.values())} new diagnostic(s).\n{diagnostic_lines(added)}")
    if not advisories:
        print(f"{label} added no diagnostics ({sum(baseline.values())} baseline, {sum(finished.values())} after).")


def target_path(root, relative):
    target = root
    parts = relative.split("/")
    for index, part in enumerate(parts):
        if not target.is_dir() or is_reparse(target):
            raise RoundtripError(f"A staging path has a linked or non-directory parent in {relative}.")
        # The inventory excludes empty directories. Inspect actual stage entries before writing.
        matches = [item for item in target.iterdir() if item.name.casefold() == part.casefold()]
        if matches and (len(matches) != 1 or matches[0].name != part or is_reparse(matches[0])):
            raise RoundtripError(f"A staging path has a case collision or link in {relative}.")
        target /= part
        if not matches and (target.exists() or target.is_symlink()):
            raise RoundtripError(f"A staging path uses a filesystem alias in {relative}.")
        if not target.exists() and index < len(parts) - 1:
            target.mkdir()
    return target


def write_edits(root, edits, native=None):
    expected = {}
    removed_parents = set()
    for edit in edits:
        source = target_path(root, edit.path)
        if edit.operation in ("DELETE", "RENAME"):
            if native is not None and (native / edit.path).exists():
                raise RoundtripError(f"Microsoft's model serializer retained {edit.path}. Update the model references in the batch.")
            if not source.is_file():
                raise RoundtripError(f"Missing staging source {edit.path}.")
            source.unlink()
            expected[edit.path] = None
            removed_parents.add(source.parent)
        if edit.text is None:
            continue
        relative = edit.destination or edit.path
        target = target_path(root, relative)
        if native is None:
            body = edit.text.encode("utf-8")
        else:
            serialized = native / relative
            if not serialized.is_file() or is_reparse(serialized):
                raise RoundtripError(f"Microsoft's model serializer did not produce {relative}. Check the definition path and model references.")
            body = serialized.read_bytes()
        mode = "wb" if edit.operation == "REPLACE" else "xb"
        if mode == "wb" and not target.is_file():
            raise RoundtripError(f"Missing staging file {relative} for REPLACE.")
        try:
            with target.open(mode) as output:
                output.write(body)
        except OSError:
            raise RoundtripError(f"Could not stage {edit.operation} for {relative}.") from None
        expected[relative] = body
    for parent in sorted(removed_parents, key=lambda path: len(path.parts), reverse=True):
        while parent != root and parent.name != "definition" and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    return expected


def model_tool(mode, original, support, proposed=None, native=None, paths=(), extensions=(None, None)):
    args = ["-NoProfile", "-File", SCRIPTS / "model_roundtrip.ps1", "-Mode", mode, "-Original", original]
    if proposed is not None:
        args.extend(("-Proposed", proposed))
    if native is not None:
        args.extend(("-Output", native))
    for option, path in zip(("-OriginalExtensions", "-ProposedExtensions"), extensions):
        if path is not None:
            args.extend((option, path))
    result, code = tool_json("pwsh", args, support, "Microsoft Tabular Object Model validation")
    if code or "error" in result or not isinstance(result.get("fields"), list):
        locations = ", ".join(paths) if paths else original.parent.name + "/definition"
        raise RoundtripError(f"{locations}: {result.get('error', 'The model tool could not load the model.')}")
    return result


def stage_model(project, edits, work, support):
    if not project.model or project.info["modelFormat"] != "TMDL":
        return None, None, {}
    relative = Path(project.info["model"]) / "definition"
    original = work / relative
    extension_path = project.info["report"] + "/definition/reportExtensions.json"
    extension = project.files["report"].get(extension_path)
    staged_extension = work / extension_path
    old, new = None, staged_extension if staged_extension.is_file() else None
    paths = [edit.destination or edit.path for edit in edits]
    if (extension is not None or new is not None) and (
            edits or extension is None or new is None or new.read_bytes() != extension.raw):
        paths.append(extension_path)
        if extension is not None:
            old = support / "original-extensions.json"
            old.write_bytes(extension.raw)
    else:
        new = None
    if not edits:
        fields = model_tool("Inspect", original, support, native=support / "validation",
                            paths=paths, extensions=(old, new))["fields"]
        return fields, fields, {}
    request = support / "request"
    native = support / "native"
    shutil.copytree(original, request / relative)
    write_edits(request, edits)
    before = model_tool("Plan", original, support, request / relative, native / relative, paths, (old, new))
    expected = write_edits(work, edits, native)
    after = model_tool("Verify", original, support, request / relative, paths=paths)
    if not after.get("verified"):
        raise RoundtripError("The staged model differs from the complete proposed model.")
    print("Microsoft's model tooling validated and reloaded the full model definition.")
    return before["fields"], after["fields"], expected


def stage_changes(project, edits, work, support, *, comprehensive):
    baseline = support / "baseline"
    copy_project(project, baseline)
    copy_project(project, work)
    report_folder = project.info["report"]
    report = work / report_folder
    saved_report = baseline / report_folder
    pbir_mode = "--all" if comprehensive else PREVIEW_REPORT_CHECKS
    progress("Validating the saved report and staging the proposed edits...")
    report_edits = write_edits(work, [edit for edit in edits if edit.section == "report"])
    for name in ("version.json", "report.json", "pages/pages.json"):
        path = report / "definition" / name
        if not path.is_file():
            raise RoundtripError(f"Missing required report definition {path.relative_to(work).as_posix()}.")
    with ThreadPoolExecutor(max_workers=4) as validators:
        saved_author = validators.submit(validator, saved_report, baseline, "author")
        saved_pbir = validators.submit(validator, saved_report, baseline, "pbir", pbir_mode)
        model_edits = [edit for edit in edits if edit.section == "model"]
        original_fields, finished_fields, expected = stage_model(project, model_edits, work, support)
        expected.update(report_edits)
        progress("Running comprehensive report checks..." if comprehensive else
                 "Checking the proposed report and field bindings...")
        staged_author = validators.submit(validator, report, work, "author")
        staged_pbir = validators.submit(validator, report, work, "pbir", pbir_mode)
        report_before, _ = saved_author.result()
        pbir_before, _ = saved_pbir.result()
        report_after, _ = staged_author.result()
        pbir_after, pbir_data = staged_pbir.result()
    if comprehensive and any(issue[0] == "SCHEMA_DEGRADED" for issue in pbir_after - pbir_before):
        progress("Downloading exact report schemas for the new diagnostics...")
        pbir_before, _ = validator(saved_report, baseline, "pbir", pbir_mode, download_schemas=True)
        pbir_after, pbir_data = validator(report, work, "pbir", pbir_mode, download_schemas=True)
    after = Project(work / project.entry.name, include_text=False)
    compare_references(project, after, original_fields, finished_fields)
    require_no_new("powerbi-report-author validate", report_before, report_after)
    error_codes = {item["code"] for item in pbir_data["errors"]}
    require_no_new(f"pbir validate {pbir_mode}", pbir_before, pbir_after,
                   advisory_codes=REPORT_QUALITY_ADVISORIES - error_codes)
    if pbir_data.get("model_loaded"):
        print(f"pbir checked {pbir_data.get('fields_checked', 0)} report field references.")
    if finished_fields is None:
        print("The original report bindings were preserved. A local TMDL model was unavailable for binding validation.")
    starting = project_bytes(project)
    actual = project_bytes(after)
    intended = starting.copy()
    for path, body in expected.items():
        if body is None:
            intended.pop(path)
        else:
            intended[path] = body
    mismatch = {path for path in intended.keys() | actual.keys() if intended.get(path) != actual.get(path)}
    if mismatch:
        raise RoundtripError(f"Unexpected staging state in {list_names(mismatch)}.")
    print(f"Verified {len(edits)} file operation(s) and {len(starting.keys() - expected.keys())} byte-identical files.")


def preview_edit(edit):
    location = f"{edit.path} to {edit.destination}" if edit.destination else edit.path
    print(f"{edit.operation} {location}")
    if edit.before == edit.after:
        return
    lines = unified_diff((edit.before or "").splitlines(), (edit.after or "").splitlines(), n=1, lineterm="")
    for index, line in enumerate(lines):
        if index == 62:
            print("    Additional diff lines omitted. Review the complete file in the reply.")
            break
        if index >= 2:
            sanitized = "[protected value]" if SENSITIVE_TEXT.search(line) else line
            print("    " + sanitized[:400])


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
    progress("Comparing the reply with the original exports...")
    exports = read_exports(args.exports)
    edits, review = load_edits(project, exports, args.response)
    print("The local project files match the export fingerprints.")
    print(f"Report format {project.info['reportFormat']}. {project.info['modelDependency']} Model format {project.info['modelFormat']}.")
    if not project.root.name:
        raise RoundtripError("A project at the filesystem root has no sibling working directory.")
    working = project.root.with_name(project.root.name + "-working")
    previous_identity = working_identity(working)
    print(f"Source directory {project.root}")
    print(f"Working directory {working}")
    if args.action == "apply":
        if args.review_token != review:
            raise RoundtripError("The Copilot replies or original exports changed after preview. Preview them again before applying.")
        if previous_identity is not None and not args.replace_working:
            raise RoundtripError("A sibling working copy already exists. Ask the user whether to use it.")
        progress("Checking the source Git checkpoint...")
        status, recoverable = git_info(project, args.disposable)
        print(status)
        if not recoverable and not args.checkpoint_reviewed:
            raise RoundtripError("Remote recovery is unverified. Ask whether to create and push a checkpoint before applying.")
    elif previous_identity is not None:
        print("A sibling working copy already exists and requires a decision before apply.")
    if not edits and args.action == "apply":
        raise RoundtripError("The replies contain no definition changes to apply.")
    if project.info["reportFormat"] != "PBIR":
        raise RoundtripError(f"The installed validators cannot validate this {project.info['reportFormat']} project for handoff.")
    for edit in edits:
        preview_edit(edit)
    with tempfile.TemporaryDirectory(prefix="pbip-roundtrip-") as support_path:
        support = Path(support_path)
        if args.action == "preview":
            work = support / "project"
            work.mkdir()
            with ThreadPoolExecutor(max_workers=1) as checks:
                checkpoint = checks.submit(git_info, project, args.disposable)
                stage_changes(project, edits, work, support, comprehensive=False)
                if not checkpoint.done():
                    progress("Checking the source Git checkpoint...")
                status, recoverable = checkpoint.result()
            print(status)
            if not recoverable:
                print("Remote recovery is unverified. A checkpoint decision is required before apply.")
            print("Preview succeeded. The installed tools validated the complete change set in a temporary project.")
        else:
            with tempfile.TemporaryDirectory(prefix=".pbip-roundtrip-", dir=working.parent) as transaction:
                work = Path(transaction) / "project"
                work.mkdir()
                stage_changes(project, edits, work, support, comprehensive=True)
                current = Project(project.entry, include_text=False)
                if current.info != project.info or project_bytes(current) != project_bytes(project):
                    raise RoundtripError("The source changed during staging. No working copy was promoted.")
                promote(work, working, previous_identity)
            print(f"Validated working entry point {working / project.entry.name}")
    if os.environ.get("PBIP_DEVTOOL_EVENTS") == "1":
        print("@@DEVTOOL " + json_text({"working_entry": str(working / project.entry.name),
                                         "checkpoint_required": not recoverable, "review_token": review}))
    elif args.action == "preview":
        print(f"Review token {review}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    export = sub.add_parser("export")
    export.add_argument("project", type=Path)
    export.add_argument("--out", type=Path, required=True)
    prompt = sub.add_parser("instructions", help="Print the instructions for a matching original export pair.")
    prompt.add_argument("project", type=Path)
    prompt.add_argument("--exports", type=Path, required=True)
    for action in ("preview", "apply"):
        cmd = sub.add_parser(action)
        cmd.add_argument("project", type=Path)
        cmd.add_argument("--exports", type=Path, required=True, help="Directory containing the two original files.")
        cmd.add_argument("--response", action="append", type=Path, default=[], help="A changes-only reply or a legacy section reply.")
        cmd.add_argument("--disposable", action="store_true", help="The user explicitly identified this test project as disposable.")
        if action == "apply":
            cmd.add_argument("--review-token", required=True, help="The token from the successful preview of these replies.")
            cmd.add_argument("--checkpoint-reviewed", action="store_true",
                             help="The user explicitly resolved the checkpoint decision.")
            cmd.add_argument("--replace-working", action="store_true",
                             help="The user explicitly approved replacing the existing working copy with a retained backup.")
    args = parser.parse_args()
    try:
        project = Project(args.project)
        if args.action == "export":
            do_export(project, args.out)
        elif args.action == "instructions":
            exports = read_exports(args.exports)
            check_source(project, exports)
            prompt_text = instructions(exports.identifier)
            if os.environ.get("PBIP_DEVTOOL_EVENTS") == "1":
                print("@@DEVTOOL " + json_text({"instructions": prompt_text}))
            else:
                print(prompt_text, end="")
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
