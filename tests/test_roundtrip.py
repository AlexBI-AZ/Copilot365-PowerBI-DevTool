import base64
from collections import Counter
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


APP = Path(__file__).resolve().parents[1]
ENGINE = APP / "engine"
sys.path.insert(0, str(ENGINE))

from edit_reply import read_exports, restore_content
from project_text import ProjectFile, RoundtripError, json_text, parse_response, protect
from report_references import field_parameter_overflows, layout_issues
from roundtrip import REPORT_QUALITY_ADVISORIES, command, require_no_new, run, validator


MODEL = "Fixture.SemanticModel/definition/"
REPORT = "Fixture.Report/definition/"
RESOURCE = "Fixture.Report/StaticResources/RegisteredResources/reference.png"
NUMBERS = ('table Numbers\n\n\tcolumn Value\n\t\tdataType: int64\n\t\tsourceColumn: [Value]\n\n'
           '\tpartition Numbers = calculated\n\t\tmode: import\n\t\tsource = GENERATESERIES(1, 10, 1)\n')
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lWkAAAAASUVORK5CYII=")


def invoke(arguments, project):
    env = {**os.environ, "PYTHONUTF8": "1", "NO_COLOR": "1"}
    env.pop("PBIP_DEVTOOL_EVENTS", None)
    return subprocess.run([str(arg) for arg in arguments], cwd=project, env=env, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=240)


def output(result):
    return result.stdout + result.stderr


def ok(result):
    if result.returncode:
        raise AssertionError(output(result))
    return result.stdout


def tool(project, action, *args):
    return invoke([sys.executable, ENGINE / "roundtrip.py", action, project / "Fixture.pbip", *args], project)


def snapshot(project):
    return {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}


def reply(target, identifier, operations, section=None):
    header = {"version": 2, "id": identifier, "mode": "changes"}
    if section:
        header.update(version=1, section=section)
    lines = ["@@PBIP " + json_text(header)]
    for operation, path, body in operations:
        lines.append(f"@@PBIP {operation} {json_text(path)}")
        if body is not None:
            lines.extend((body, "@@PBIP END"))
    lines.extend(("@@PBIP FINISH", ""))
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


class SafetyTests(unittest.TestCase):
    def test_field_parameter_lengths_are_combined_per_role(self):
        values = {"projections": [{}, {}, {}], "fieldParameters": [{"length": 2}, {"length": 2}]}
        rows = {"projections": [{}], "fieldParameters": [{}]}
        visual = {"visual": {"query": {"queryState": {"Values": values, "Rows": rows}}}}
        self.assertEqual(field_parameter_overflows(visual), {("Values", 4, 3)})
        values["fieldParameters"].pop()
        self.assertEqual(field_parameter_overflows(visual), set())

    @unittest.skipUnless(os.name == 'nt', 'The inherited-output timeout occurs on Windows.')
    def test_tool_timeout_returns_when_a_child_inherits_output(self):
        script = ('import subprocess, sys, time; '
                  'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]); '
                  'time.sleep(30)')
        started = time.monotonic()
        with patch('roundtrip.command', return_value=[sys.executable, '-c', script]):
            with self.assertRaisesRegex(RoundtripError, 'did not finish in 2 seconds'):
                run('test wrapper', [], Path.cwd(), timeout=2)
        self.assertLess(time.monotonic() - started, 10)

    def test_review_advisories_preserve_the_schema_validation_gate(self):
        qa = ('VISUAL_OVERLAP', 'Fixture.Report/definition/pages/id/page.json', '', '')
        field_count = ('TOO_MANY_FIELDS', 'Fixture.Report/definition/pages/id/visuals/v/visual.json', '', '')
        schema = ('SCHEMA_DEGRADED', 'Fixture.Report/definition/pages/id/visuals/v/visual.json', '', '')
        with redirect_stdout(StringIO()) as log:
            require_no_new('pbir validate --all', Counter(), Counter([qa, field_count]),
                           advisory_codes=REPORT_QUALITY_ADVISORIES)
            with self.assertRaisesRegex(RoundtripError, 'SCHEMA_DEGRADED'):
                require_no_new('pbir validate --all', Counter(), Counter([qa, schema]),
                               advisory_codes=REPORT_QUALITY_ADVISORIES)
            with self.assertRaisesRegex(RoundtripError, 'VISUAL_OVERLAP'):
                require_no_new('pbir validate --all', Counter(), Counter([qa]))
        self.assertIn('VISUAL_OVERLAP', log.getvalue())
        self.assertIn('TOO_MANY_FIELDS', log.getvalue())

    def test_pbir_validation_requests_exact_schemas_and_reports_visual_path(self):
        base = Path('fixture')
        report = base / 'Fixture.Report'
        warning = {'code': 'SCHEMA_DEGRADED', 'location': 'p/v/visual.json', 'message': 'fallback'}
        with patch('roundtrip.tool_json', return_value=({'schema_valid': True, 'warnings': [warning], 'errors': []}, 0)) as cli:
            diagnostics, _ = validator(report, base, 'pbir', '--all', download_schemas=True)
        cli.assert_called_once()
        self.assertIn('--allow-download-schemas', cli.call_args.args[1])
        self.assertIn(('SCHEMA_DEGRADED', 'Fixture.Report/definition/pages/p/visuals/v/visual.json', '', 'fallback'), diagnostics)

    def test_pbir_rechecks_schema_when_comprehensive_validation_fails(self):
        base = Path('fixture')
        report = base / 'Fixture.Report'
        error = {'code': 'SCHEMA_ERROR', 'location': 'report.json', 'message': 'invalid schema'}
        failed = {'schema_valid': False, 'warnings': [], 'errors': [error]}
        with patch('roundtrip.tool_json', return_value=(failed, 1)) as cli:
            with self.assertRaisesRegex(RoundtripError, 'Fixture.Report/definition/report.json: SCHEMA_ERROR'):
                validator(report, base, 'pbir', '--all')
        self.assertEqual(cli.call_count, 2)
        self.assertIn('--all', cli.call_args_list[0].args[1])
        self.assertNotIn('--all', cli.call_args_list[1].args[1])

    def test_reply_accepts_blank_lines_between_operations(self):
        header = '@@PBIP ' + json_text({'id': 'a' * 64, 'mode': 'changes', 'version': 2})
        body = '\n  first line\n\n  second line\n'
        raw = '\r\n'.join((header, '', ' \t', '@@PBIP REPLACE "existing.tmdl"', *body.split('\n'),
                           '@@PBIP END', '', '@@PBIP RENAME ["old.json","new.json"]', '',
                           '@@PBIP DELETE "unused.json"', '', '@@PBIP FINISH', ' \t', ''))
        response = parse_response(Path('pbip_changes.txt'), patch_version=2, raw=raw.encode('utf-8'))
        self.assertEqual(response.blocks, {'existing.tmdl': body})
        self.assertEqual(response.operations, [('REPLACE', 'existing.tmdl'), ('RENAME', 'old.json', 'new.json'),
                                               ('DELETE', 'unused.json')])

    def test_rename_preserves_blank_lines_in_replacement_body(self):
        header = '@@PBIP ' + json_text({'id': 'a' * 64, 'mode': 'changes', 'version': 2})
        raw = f'{header}\n\n@@PBIP RENAME ["old.json","new.json"]\n\n{{}}\n\n@@PBIP END\n\n@@PBIP FINISH\n'
        response = parse_response(Path('pbip_changes.txt'), patch_version=2, raw=raw.encode('utf-8'))
        self.assertEqual(response.blocks, {'new.json': '\n{}\n'})
        with self.assertRaisesRegex(RoundtripError, 'Unexpected content after @@PBIP FINISH'):
            parse_response(Path('pbip_changes.txt'), patch_version=2, raw=(raw + '\nA summary\n').encode('utf-8'))

    def test_protected_value_must_stay_in_the_same_json_property(self):
        path = REPORT + "pages/id/visuals/id/visual.json"
        contents = {"$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.13.0/schema.json",
                    "text": "password=fixture-only", "label": "Label"}
        body, values = protect(json_text(contents), path)
        item = ProjectFile(json_text(contents).encode("utf-8"), body, values)
        updated = json.loads(body)
        updated["label"] = "New label"
        self.assertEqual(json.loads(restore_content(item, json_text(updated), path, "report"))["text"], contents["text"])
        updated["label"], updated["text"] = updated["text"], updated["label"]
        with self.assertRaisesRegex(RoundtripError, "different owner or property"):
            restore_content(item, json_text(updated), path, "report")

    def test_renamed_visual_reports_bookmark_and_interaction_references(self):
        page = "definition/pages/a/page.json"
        bookmark = "definition/bookmarks/example.bookmark.json"
        documents = {
            page: {"name": "a", "visualInteractions": [{"source": "before", "target": "current"}]},
            "definition/pages/pages.json": {"pageOrder": ["a"], "activePageName": "a"},
            "definition/pages/a/visuals/current/visual.json": {"name": "current"},
            bookmark: {"name": "example", "explorationState": {"activeSection": "a", "sections": {
                "a": {"visualContainers": {"before": {}}},
            }}},
        }
        problems = layout_issues(documents, {}, "Fixture.Report/")
        self.assertIn((page, "Missing visual in page interaction 'before'."), problems)
        self.assertIn((bookmark, "Missing visual in bookmark 'before'."), problems)


@unittest.skipUnless(os.name == "nt", "The integration fixture requires Windows and Power BI Desktop.")
class RoundTripTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory(prefix="devtool-tests-")
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name)
        cls.base = cls.root / "base"
        cls.base.mkdir()
        ok(invoke([*command("pbir"), "new", "report", "Fixture.Report", "--thick", "--no-title"], cls.base))
        page_order = json.loads((cls.base / REPORT / "pages/pages.json").read_text(encoding="utf-8"))
        cls.page_id = page_order["activePageName"]
        cls.page = f"{REPORT}pages/{cls.page_id}/"
        cls.cli_page = f"Fixture.Report/{cls.page_id}.Page"
        ok(invoke([*command("pbir"), "set", cls.cli_page + ".display_name", "--value", "Summary"], cls.base))
        ok(invoke([*command("pwsh"), "-NoProfile", "-File", APP / "tests/create_fixture_model.ps1",
                   "-Folder", cls.base / "Fixture.SemanticModel"], cls.base))
        ok(invoke([*command("pbir"), "report", "rebind", "Fixture.Report", "--local", "../Fixture.SemanticModel"], cls.base))
        ok(invoke([*command("pbir"), "model", "Fixture.Report", "-d"], cls.base))
        (cls.base / RESOURCE).write_bytes(PNG)
        cls.donor = cls.root / "donor"
        shutil.copytree(cls.base, cls.donor)
        ok(invoke([*command("pbir"), "add", "title", cls.cli_page, "HELLO WORLD", "--width", "400"], cls.donor))
        ok(invoke([*command("pbir"), "add", "visual", "tableEx", cls.cli_page, "--x", "450", "--y", "20",
                   "--width", "400", "--height", "300", "--data", "Values:Seed.Value"], cls.donor))
        for path in (cls.donor / cls.page).rglob("visual.json"):
            visual = json.loads(path.read_text(encoding="utf-8"))
            operation = ("ADD", cls.page + f"visuals/{visual['name']}/visual.json", json.dumps(visual, indent=2))
            if visual["visual"]["visualType"] == "textbox":
                cls.title_operation = operation
            else:
                cls.table_operation = operation

    def setUp(self):
        self.case = self.root / self._testMethodName
        self.case.mkdir()
        self.project = self.case / "source"
        shutil.copytree(self.base, self.project)
        self.working = self.case / "source-working"
        self.exports = self.case / "exports"
        self.new_export(self.exports)
        self.id = read_exports(self.exports).identifier

    def new_export(self, dest):
        ok(tool(self.project, "export", "--out", dest))
        self.assertEqual({path.name for path in dest.iterdir()}, {"01-report-visuals.txt", "02-model-and-project.txt"})

    def response(self, *operations, name="reply.txt", section=None):
        return reply(self.case / name, self.id, operations, section)

    def preview(self, *files):
        return self.import_reply("preview", files)

    def apply(self, files, token, *flags):
        return self.import_reply("apply", files, "--review-token", token, *flags)

    def import_reply(self, action, files, *flags):
        replies = [argument for file in files for argument in ("--response", file)]
        return tool(self.project, action, "--exports", self.exports, *replies, *flags)

    def token(self, preview):
        return ok(preview).split("Review token ")[1].splitlines()[0]

    def numbers_operations(self):
        model = (self.project / MODEL / "model.tmdl").read_text(encoding="utf-8-sig")
        return ("ADD", MODEL + "tables/Numbers.tmdl", NUMBERS), ("REPLACE", MODEL + "model.tmdl", model + "ref table Numbers\n")

    def test_report_add_preserves_binary_and_original(self):
        before = snapshot(self.project)
        answer = self.response(self.title_operation)
        log = ok(self.apply((answer,), self.token(self.preview(answer))))
        self.assertIn("1 file operation(s)", log)
        self.assertIn("HELLO WORLD", (self.working / self.title_operation[1]).read_text(encoding="utf-8"))
        self.assertEqual((self.working / RESOURCE).read_bytes(), PNG)
        self.assertEqual(snapshot(self.project), before)

    def test_model_add_and_report_binding_in_same_reply(self):
        op, path, body = self.table_operation
        answer = self.response(*self.numbers_operations(), (op, path, body.replace("Seed", "Numbers")))
        log = ok(self.apply((answer,), self.token(self.preview(answer))))
        self.assertIn("3 file operation(s)", log)
        self.assertIn("GENERATESERIES(1, 10, 1)", (self.working / MODEL / "tables/Numbers.tmdl").read_text(encoding="utf-8"))

    def test_model_only_add_then_delete(self):
        answer = self.response(*self.numbers_operations())
        ok(self.apply((answer,), self.token(self.preview(answer))))
        self.project = self.case / "with-numbers"
        shutil.copytree(self.working, self.project)
        self.working = self.project.with_name(self.project.name + "-working")
        self.exports = self.case / "numbers-exports"
        self.new_export(self.exports)
        self.id = read_exports(self.exports).identifier
        model_path = MODEL + "model.tmdl"
        path = MODEL + "tables/Numbers.tmdl"
        model = (self.project / model_path).read_text(encoding="utf-8-sig")
        answer = self.response(("DELETE", path, None), ("REPLACE", model_path, model.replace("ref table Numbers\n", "")))
        ok(self.apply((answer,), self.token(self.preview(answer))))
        self.assertFalse((self.working / path).exists())
        self.assertTrue((self.project / path).is_file())

    def test_model_dependency_error_rejects_batch(self):
        new_table, model = self.numbers_operations()
        op, path, body = new_table
        invalid = body.replace("GENERATESERIES(1, 10, 1)", 'SELECTCOLUMNS(Seed, "Value", Seed[Missing])')
        answer = self.response(self.title_operation, (op, path, invalid), model)
        result = self.preview(answer)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(path, output(result))
        self.assertIn("engine rejected", output(result))
        self.assertFalse(self.working.exists())

    def test_extension_measure_uses_staged_model_for_validation(self):
        path = REPORT + "reportExtensions.json"
        data = {"$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/reportExtension/1.0.0/schema.json",
                "name": "extension", "entities": [{"name": "Seed", "measures": [{
                    "name": "Sum of values", "dataType": "Integer", "expression": "SUM(Seed[Missing])",
                }]}]}
        result = self.preview(self.response(("ADD", path, json_text(data))))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(path, output(result))
        self.assertIn("engine rejected", output(result))
        data["entities"][0]["measures"][0]["expression"] = "SUM(Seed[Value])"
        answer = self.response(("ADD", path, json_text(data)))
        ok(self.apply((answer,), self.token(self.preview(answer))))
        self.assertIn("SUM(Seed[Value])", (self.working / path).read_text(encoding="utf-8"))

    def test_missing_field_rejects_batch_without_promotion(self):
        before = snapshot(self.project)
        self.working.mkdir()
        sentinel = self.working / "existing.txt"
        sentinel.write_bytes(b"existing working copy")
        op, path, body = self.table_operation
        missing = body.replace('"Property": "Value"', '"Property": "Missing"')
        self.assertNotEqual(missing, body)
        answer = self.response(self.title_operation, (op, path, missing))
        result = self.preview(answer)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(path, output(result))
        self.assertIn("Missing model column", output(result))
        self.assertEqual(snapshot(self.working), {Path("existing.txt"): b"existing working copy"})
        self.assertEqual(snapshot(self.project), before)

    def test_cannot_delete_required_report_definition(self):
        path = REPORT + "report.json"
        result = self.preview(self.response(("DELETE", path, None)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"Missing required report definition {path}.", output(result))
        self.assertFalse(self.working.exists())

    def test_preview_blocks_invalid_visual_schema(self):
        operation, path, body = self.title_operation
        visual = json.loads(body)
        visual['position']['x'] = 'wrong type'
        result = self.preview(self.response((operation, path, json_text(visual))))
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('Review token', result.stdout)
        self.assertFalse(self.working.exists())

    def test_preview_blocks_field_parameter_overflow(self):
        operation, path, body = self.table_operation
        visual = json.loads(body)
        binding = visual["visual"]["query"]["queryState"]["Values"]
        binding["fieldParameters"] = [{"parameterExpr": binding["projections"][0]["field"],
                                       "index": 0, "length": 2}]
        result = self.preview(self.response((operation, path, json_text(visual))))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(path, result.stderr)
        self.assertIn("Field parameters in role 'Values' declare 2 projections, but the role contains 1", result.stderr)
        self.assertNotIn("Review token", result.stdout)
        self.assertFalse(self.working.exists())

    def test_stale_source_and_reply_after_preview(self):
        answer = self.response(self.title_operation)
        token = self.token(self.preview(answer))
        answer.write_bytes(answer.read_bytes().replace(b"HELLO WORLD", b"CHANGED"))
        result = self.apply((answer,), token)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changed after preview", output(result))
        (self.project / RESOURCE).write_bytes(PNG + b"changed")
        result = self.preview(answer)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changed since export", output(result))
        self.assertIn(RESOURCE, output(result))
        self.assertFalse(self.working.exists())

    def test_invalid_operations_and_export(self):
        op, path, body = self.title_operation
        existing = self.page + "page.json"
        existing_text = (self.project / existing).read_text(encoding="utf-8")
        examples = (
            ((op, path, body), (op, path.upper(), body), "Duplicate path"),
            ((op, "../outside.json", body), "outside the project"),
            ((op, existing, existing_text), "already exists"),
            (("REPLACE", path, body), "exact existing"),
            (("DELETE", RESOURCE, None), "Unsupported definition path"),
            (("ADD", path, body.replace("HELLO WORLD", "__PBIP_PROTECTED_0001__")), "reserved protected-token"),
        )
        for *operations, expected in examples:
            with self.subTest(expected=expected):
                result = self.preview(self.response(*operations))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, output(result))
        result = self.preview(self.response(self.title_operation, name="first.txt"), self.response(self.title_operation))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Duplicate path", output(result))
        mismatched = reply(self.case / "bad-id.txt", "0" * 64, (self.title_operation,))
        result = self.preview(mismatched)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Mixed export ID", output(result))
        (self.project / RESOURCE).write_bytes(PNG + b"second export")
        second_export = self.case / "second-exports"
        self.new_export(second_export)
        filename = "02-model-and-project.txt"
        shutil.copyfile(second_export / filename, self.exports / filename)
        result = self.preview(self.response(self.title_operation))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("original export files have mixed IDs", output(result))

    def test_rename_and_delete_with_dependencies(self):
        _, _, visual = self.title_operation
        parent = self.case / "seeded"
        shutil.copytree(self.donor, parent)
        old_visual = next(path.relative_to(parent).as_posix() for path in (parent / self.page).rglob("visual.json")
                          if json.loads(path.read_text(encoding="utf-8"))["visual"]["visualType"] == "textbox")
        shutil.copytree(parent, self.project, dirs_exist_ok=True)
        renamed = self.page + "visuals/1234567890abcdef/visual.json"
        renamed_body = json.loads(visual)
        renamed_body["name"] = "1234567890abcdef"
        self.exports = self.case / "seeded-exports"
        self.new_export(self.exports)
        self.id = read_exports(self.exports).identifier
        path = MODEL + "tables/Seed.tmdl"
        seed = (self.project / path).read_text(encoding="utf-8-sig")
        replacement = (self.project / MODEL / "model.tmdl").read_text(encoding="utf-8-sig").replace("ref table Seed", "ref table Starter")
        rename_model = ("RENAME", [path, MODEL + "tables/Starter.tmdl"], seed.replace("Seed", "Starter"))
        replace_model = ("REPLACE", MODEL + "model.tmdl", replacement)
        result = self.preview(self.response(rename_model, replace_model))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing model column", output(result))
        old_table = next(item for item in (parent / self.page).rglob("visual.json") if item.relative_to(parent).as_posix() != old_visual)
        answer = self.response(("RENAME", [old_visual, renamed], json.dumps(renamed_body, indent=2)),
                               ("DELETE", old_table.relative_to(parent).as_posix(), None), rename_model, replace_model)
        ok(self.apply((answer,), self.token(self.preview(answer))))
        self.assertFalse((self.working / old_visual).exists())
        self.assertTrue((self.working / renamed).is_file())
        self.assertFalse((self.working / path).exists())
        self.assertTrue((self.working / MODEL / "tables/Starter.tmdl").is_file())

    def test_legacy_section_reply(self):
        path = self.page + "page.json"
        page = json.loads((self.project / path).read_text(encoding="utf-8"))
        page["displayName"] = "Updated summary"
        answer = self.response(("REPLACE", path, json_text(page)), section="report")
        ok(self.apply((answer,), self.token(self.preview(answer))))
        self.assertIn("Updated summary", (self.working / path).read_text(encoding="utf-8"))

    def test_windows_clipboard_and_reviewed_apply(self):
        name = "devtool_window_test"
        source = SourceFileLoader(name, str(APP / "Copilot365 PowerBI DevTool.pyw"))
        spec = spec_from_loader(name, source)
        app = module_from_spec(spec)
        sys.modules[name] = app
        source.exec_module(app)
        root = app.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        previous = None
        try:
            previous = root.clipboard_get()
        except app.tk.TclError:
            pass
        opened = []
        window = app.DevTool(root, self.case / "settings", opener=opened.append)

        def wait():
            deadline = time.monotonic() + 72
            while window.running and time.monotonic() < deadline:
                root.update()
                time.sleep(0.03)
            self.assertFalse(window.running, window.status_text.get())

        def check_copy(identifier):
            self.assertFalse(window.instructions_button.instate(["disabled"]))
            window.instructions_button.invoke()
            wait()
            copied = root.clipboard_get()
            header = next(line for line in copied.splitlines() if line.startswith("@@PBIP {"))
            self.assertEqual(json.loads(header.removeprefix("@@PBIP ")), {"version": 2, "mode": "changes", "id": identifier})
            for value in ("01-report-visuals.txt", "02-model-and-project.txt", "@@PBIP ADD", "@@PBIP REPLACE",
                          "@@PBIP RENAME", "@@PBIP DELETE", "@@PBIP FINISH", "fieldParameters"):
                self.assertIn(value, copied)

        try:
            self.assertTrue(window.instructions_button.instate(["disabled"]))
            with patch.object(app.filedialog, "askopenfilename", return_value=str(self.project / "Fixture.pbip")):
                window.choose_project()
            window.export_button.invoke()
            wait()
            first = window.exports
            check_copy(self.id)
            (self.project / RESOURCE).write_bytes(PNG + b"different export")
            window.export_button.invoke()
            wait()
            other_id = read_exports(window.exports).identifier
            self.assertNotEqual(self.id, other_id)
            check_copy(other_id)
            (self.project / RESOURCE).write_bytes(PNG)
            with patch.object(app.filedialog, "askdirectory", return_value=str(first)):
                window.load_button.invoke()
                wait()
            check_copy(self.id)

            answer = self.response(self.title_operation)
            with patch.object(app.filedialog, "askopenfilenames", return_value=(str(answer),)):
                window.reply_button.invoke()
            window.preview_button.invoke()
            wait()
            self.assertIsNotNone(window.review, window.log.get("1.0", "end"))
            with patch.object(app.messagebox, "askyesno", return_value=True) as ask:
                window.apply_button.invoke()
                ask.assert_not_called()
            wait()
            self.assertEqual(window.working, self.working / "Fixture.pbip", window.log.get("1.0", "end"))
            self.assertEqual(opened[-1], window.working)

            marker = self.working / "previous-copy.txt"
            marker.write_text("Keep this with the previous copy.", encoding="utf-8")
            window.preview_button.invoke()
            wait()
            self.assertIsNotNone(window.review, window.log.get("1.0", "end"))
            with patch.object(app.messagebox, "askyesno", return_value=False) as ask:
                window.apply_button.invoke()
                ask.assert_called_once()
                self.assertEqual(ask.call_args.args[0], "Replace the existing working copy?")
            self.assertFalse(window.running)
            self.assertTrue(marker.is_file())
            with patch.object(app.messagebox, "askyesno", return_value=True) as ask:
                window.apply_button.invoke()
                ask.assert_called_once()
                self.assertEqual(ask.call_args.args[0], "Replace the existing working copy?")
            wait()
            backups = list(self.case.glob("source-working-backup-*"))
            self.assertEqual(len(backups), 1, window.log.get("1.0", "end"))
            self.assertTrue((backups[0] / marker.name).is_file())
            self.assertFalse(marker.exists())
        finally:
            root.clipboard_clear()
            if previous is not None:
                root.clipboard_append(previous)
            root.update()


if __name__ == "__main__":
    unittest.main()
