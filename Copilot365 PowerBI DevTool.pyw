"""Windows interface for a local Power BI text round trip."""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser


APP_NAME = "Copilot365 PowerBI DevTool"
APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP_NAME
APP_FOLDER = Path(__file__).resolve().parent
ENGINE = APP_FOLDER / "engine" / "roundtrip.py"
EXPORT_NAMES = ("01-report-visuals.txt", "02-model-and-project.txt")
EVENT_MARKER = "@@DEVTOOL "
DOCUMENTS = {"README.md": "Instruction manual", "ABOUT.md": "About"}
INLINE_MARKDOWN = re.compile(
    r"\[([^\]]+)\]\((https://[^)\s]+|README\.md|ABOUT\.md)\)|"
    r"`([^`]+)`|\*\*([^*]+)\*\*",
)

CANVAS = "#EAF0F4"
PAPER = "#FFFFFF"
INK = "#142D3D"
MUTED = "#496173"
BORDER = "#CEDBE3"
TEAL = "#08796F"
TEAL_ACTIVE = "#05665E"
ERROR = "#9A2C29"
BODY = ("Segoe UI", 10)
SMALL = ("Segoe UI", 9)
CONTROL = ("Segoe UI Semibold", 10)
HEADING = ("Segoe UI Semibold", 12)
DISPLAY = ("Segoe UI Semibold", 24)
MONO = ("Consolas", 10)


@dataclass(frozen=True)
class Job:
    action: str
    project: Path
    exports: Path
    replies: tuple[Path, ...] = ()
    confirmations: tuple[str, ...] = ()
    reviewed_fingerprints: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Result:
    ok: bool
    working: Path | None
    checkpoint_required: bool
    reply_fingerprints: tuple[str, ...]
    review_token: str | None
    instructions: str | None


class ReplyChanged(Exception):
    pass


def execute(job, events):
    working = None
    checkpoint = False
    fingerprints = ()
    review_token = instructions = None
    ok = False
    try:
        executable = Path(sys.executable)
        if executable.name.lower() == "pythonw.exe":
            executable = executable.with_name("python.exe")
        action = "instructions" if job.action in ("select", "copy") else job.action
        arguments = [str(executable), "-u", str(ENGINE), action, str(job.project)]
        with TemporaryDirectory(prefix="pbip-devtool-") as scratch:
            if job.action == "export":
                job.exports.parent.mkdir(parents=True, exist_ok=True)
                arguments.extend(("--out", str(job.exports)))
            else:
                arguments.extend(("--exports", str(job.exports)))
                signatures = []
                for index, reply in enumerate(job.replies):
                    contents = reply.read_bytes()
                    signatures.append(sha256(contents).hexdigest())
                    snapshot = Path(scratch) / str(index) / reply.name
                    snapshot.parent.mkdir()
                    snapshot.write_bytes(contents)
                    arguments.extend(("--response", str(snapshot)))
                fingerprints = tuple(signatures)
                if job.reviewed_fingerprints is not None and fingerprints != job.reviewed_fingerprints:
                    raise ReplyChanged("A Copilot reply changed after preview. Preview the current replies before applying.")
                arguments.extend(job.confirmations)
            env = {**os.environ, "PYTHONUTF8": "1", "PBIP_DEVTOOL_EVENTS": "1",
                   "PYTHONIOENCODING": "utf-8", "NoDefaultCurrentDirectoryInExePath": "1"}
            with subprocess.Popen(
                arguments, cwd=ENGINE.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                for line in process.stdout:
                    line = line.rstrip("\r\n")
                    if line.startswith(EVENT_MARKER):
                        event = json.loads(line.removeprefix(EVENT_MARKER))
                        if "working_entry" in event:
                            working = Path(event["working_entry"])
                            checkpoint = event["checkpoint_required"]
                            review_token = event["review_token"]
                        if "instructions" in event:
                            instructions = event["instructions"]
                        if "status" in event:
                            events.put(("status", event["status"]))
                    else:
                        events.put(("line", line))
                ok = process.wait() == 0
    except ReplyChanged as error:
        events.put(("line", str(error)))
    except OSError as error:
        reason = error.strerror or type(error).__name__
        events.put(("line", f"Windows could not read a selected file or start the local helper. {reason}"))
    except (UnicodeError, ValueError, KeyError, TypeError):
        events.put(("line", "The local helper returned unreadable results. Reopen the app and preview again."))
    finally:
        events.put(("done", (job, Result(ok, working, checkpoint, fingerprints, review_token, instructions))))


def open_path(path):
    if path.suffix.lower() == ".pbip" and path.is_file():
        configured = os.environ.get("PBIP_ROUNDTRIP_DESKTOP_BIN")
        desktop_bin = Path(configured) if configured else (
            Path(os.environ["ProgramFiles"]) / "Microsoft Power BI Desktop" / "bin"
        )
        desktop = desktop_bin / "PBIDesktop.exe"
        if desktop.is_file():
            subprocess.Popen([str(desktop), str(path)], cwd=path.parent)
            return
    os.startfile(str(path))


def export_pair(folder):
    return folder is not None and all((folder / name).is_file() for name in EXPORT_NAMES)


class DevTool:
    def __init__(self, root, app_data=APP_DATA, opener=open_path):
        self.root = root
        self.app_data = app_data
        self.open_path = opener
        self.events = Queue()
        self.project = None
        self.exports = None
        self.export_valid = False
        self.replies = ()
        self.review = None
        self.working = None
        self.running = False
        self.project_text = tk.StringVar(value="Select a saved Power BI Project (.pbip).")
        self.export_text = tk.StringVar(value="Attach the two exported files to Copilot.")
        self.reply_text = tk.StringVar(value="Select the .txt files returned by Copilot.")
        self.status_text = tk.StringVar(value="Choose a project to get started.")
        self.load_settings()
        if self.project:
            self.status_text.set("Select the Copilot replies when they are ready." if self.exports
                                 else "Ready to export the saved project files.")
        self.build()
        self.refresh_controls()
        self.root.after(75, self.drain_events)
        if self.exports:
            self.start(Job("select", self.project, self.exports), "Checking the saved export selection...")

    def load_settings(self):
        try:
            settings = json.loads((self.app_data / "settings.json").read_text(encoding="utf-8"))
            project = Path(settings["project"])
            export_path = settings.get("exports")
            if project.is_file() and project.suffix.lower() == ".pbip":
                self.project = project
                if export_path and export_pair(Path(export_path)):
                    self.exports = Path(export_path)
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def save_settings(self):
        try:
            self.app_data.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.app_data) as folder:
                staged = Path(folder) / "settings.json"
                staged.write_text(json.dumps({
                    "project": str(self.project),
                    "exports": str(self.exports) if self.exports else None,
                }, ensure_ascii=False), encoding="utf-8")
                staged.replace(self.app_data / "settings.json")
        except OSError:
            self.write_log("Windows could not save the last project selection.")

    def build(self):
        self.root.title(APP_NAME)
        self.root.configure(background=CANVAS)
        self.root.geometry("1010x705")
        self.root.minsize(870, 620)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        style = ttk.Style(self.root)
        style.theme_use("clam")
        styles = (
            ("Action.TButton", TEAL, "#FFFFFF", TEAL_ACTIVE),
            ("Quiet.TButton", PAPER, INK, "#E5F2F3"),
        )
        for name, background, foreground, hover in styles:
            style.configure(name, background=background, foreground=foreground, font=CONTROL,
                            padding=(11, 7), relief="flat", borderwidth=1,
                            bordercolor=BORDER, focusthickness=2, focuscolor="#138F87")
            style.map(name, background=[("disabled", "#E6EDF1"), ("pressed", hover), ("active", hover)],
                      foreground=[("disabled", "#617888")])
        style.configure("Run.Horizontal.TProgressbar", background=TEAL, troughcolor="#D9E4EA",
                        bordercolor="#D9E4EA", lightcolor=TEAL, darkcolor=TEAL)
        style.configure("Header.TButton", background=INK, foreground=PAPER, font=CONTROL,
                        padding=(10, 6), relief="flat", borderwidth=1,
                        bordercolor="#587181", focusthickness=2, focuscolor="#7AD7CD")
        style.map("Header.TButton", background=[("pressed", "#25495D"), ("active", "#25495D")])

        band = tk.Frame(self.root, background=INK)
        band.grid(row=0, column=0, sticky="ew")
        tk.Frame(band, width=7, background=TEAL).pack(side="left", fill="y")
        identity = tk.Frame(band, background=INK)
        identity.pack(side="left", fill="x", padx=25, pady=(19, 20))
        tk.Label(identity, text=APP_NAME, font=DISPLAY, bg=INK, fg=PAPER, anchor="w").pack(fill="x")
        tk.Label(identity, text="Export a project and apply Copilot’s edits.", font=BODY,
                 bg=INK, fg="#C7D8E4", anchor="w").pack(fill="x", pady=(4, 0))
        help_actions = tk.Frame(band, background=INK)
        help_actions.pack(side="right", padx=24)
        self.manual_button = ttk.Button(help_actions, text="Manual", style="Header.TButton",
                                        command=lambda: self.show_document("README.md"))
        self.manual_button.pack(side="left", padx=(0, 8))
        self.about_button = ttk.Button(help_actions, text="About", style="Header.TButton",
                                       command=lambda: self.show_document("ABOUT.md"))
        self.about_button.pack(side="left")

        body = tk.Frame(self.root, background=CANVAS)
        body.grid(row=1, column=0, sticky="nsew", padx=24, pady=18)
        body.columnconfigure(0, weight=1, uniform="columns")
        body.columnconfigure(1, weight=1, uniform="columns")
        body.rowconfigure(2, weight=1)

        project = self.panel(body)
        project.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        project.columnconfigure(0, weight=1)
        self.heading(project, "Power BI project").grid(row=0, column=0, sticky="w", padx=15, pady=(10, 3))
        self.detail(project, self.project_text, 650).grid(row=1, column=0, sticky="w", padx=15, pady=(0, 10))
        self.project_button = self.button(project, "Choose project...", self.choose_project)
        self.project_button.grid(row=0, column=1, rowspan=2, padx=14, pady=10, sticky="e")

        outgoing = self.panel(body, accent=TEAL)
        outgoing.grid(row=1, column=0, sticky="nsew", padx=(0, 6), pady=(0, 12))
        incoming = self.panel(body, accent="#508295")
        incoming.grid(row=1, column=1, sticky="nsew", padx=(6, 0), pady=(0, 12))
        for panel in (outgoing, incoming):
            panel.columnconfigure(0, weight=1)
            panel.rowconfigure(1, weight=1)
        self.heading(outgoing, "Export to Copilot").grid(row=0, column=0, sticky="w", padx=15, pady=(10, 2))
        self.detail(outgoing, self.export_text, 385).grid(row=1, column=0, sticky="nw", padx=15, pady=(0, 8))
        self.heading(incoming, "Copilot replies").grid(row=0, column=0, sticky="w", padx=15, pady=(10, 2))
        self.detail(incoming, self.reply_text, 385).grid(row=1, column=0, sticky="nw", padx=15, pady=(0, 8))

        out_actions = tk.Frame(outgoing, background=PAPER)
        out_actions.grid(row=2, column=0, sticky="w", padx=13, pady=(0, 11))
        self.export_button = self.button(out_actions, "Export two files", self.export_project, primary=True)
        self.export_button.pack(side="left", padx=(0, 6))
        self.load_button = self.button(out_actions, "Use existing...", self.choose_export)
        self.load_button.pack(side="left", padx=(0, 6))
        self.folder_button = self.button(out_actions, "Open folder", self.open_export)
        self.folder_button.pack(side="left")
        self.instructions_button = self.button(outgoing, "Copy instructions for Copilot", self.copy_instructions)
        self.instructions_button.grid(row=3, column=0, sticky="w", padx=13, pady=(0, 11))

        in_actions = tk.Frame(incoming, background=PAPER)
        in_actions.grid(row=2, column=0, sticky="w", padx=13, pady=(0, 11))
        self.reply_button = self.button(in_actions, "Choose replies...", self.choose_replies)
        self.reply_button.pack(side="left", padx=(0, 6))
        self.preview_button = self.button(in_actions, "Preview edits", self.preview, primary=True)
        self.preview_button.pack(side="left")

        activity = self.panel(body)
        activity.grid(row=2, column=0, columnspan=2, sticky="nsew")
        activity.columnconfigure(0, weight=1)
        activity.rowconfigure(1, weight=1)
        self.heading(activity, "Preview and activity").grid(row=0, column=0, sticky="w", padx=15, pady=(9, 5))
        self.log = tk.Text(activity, bg="#F5F9FB", fg=INK, font=MONO, height=7, wrap="word",
                           padx=10, pady=7, borderwidth=0, highlightthickness=1,
                           highlightbackground=BORDER, highlightcolor=TEAL, state="disabled")
        self.log.grid(row=1, column=0, sticky="nsew", padx=(14, 0), pady=(0, 13))
        scrollbar = ttk.Scrollbar(activity, orient="vertical", command=self.log.yview)
        scrollbar.grid(row=1, column=1, sticky="ns", padx=(3, 13), pady=(0, 13))
        self.log.configure(yscrollcommand=scrollbar.set)
        self.log.tag_configure("error", foreground=ERROR)
        self.log.tag_configure("change", foreground=TEAL, font=("Consolas", 10, "bold"))

        footer = tk.Frame(body, background=CANVAS)
        footer.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        footer.columnconfigure(0, weight=1)
        self.detail(footer, self.status_text, 570, CANVAS).grid(row=0, column=0, sticky="w")
        self.open_button = self.button(footer, "Open working copy", self.open_working)
        self.open_button.grid(row=0, column=1, padx=(5, 7))
        self.apply_button = self.button(footer, "Apply and open", self.apply_edits, primary=True)
        self.apply_button.grid(row=0, column=2, sticky="e")
        self.progress = ttk.Progressbar(footer, mode="indeterminate", style="Run.Horizontal.TProgressbar")
        self.progress.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.progress.grid_remove()

    def show_document(self, filename):
        title = DOCUMENTS[filename]
        try:
            document = (APP_FOLDER / filename).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            messagebox.showerror(title, f"Windows could not read {filename} from the app folder.", parent=self.root)
            return
        dialog = tk.Toplevel(self.root, background=CANVAS)
        dialog.title(f"{title} | {APP_NAME}")
        dialog.transient(self.root)
        dialog.geometry("770x610")
        dialog.minsize(480, 390)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        content = tk.Text(dialog, wrap="word", font=BODY, bg=PAPER, fg=INK, padx=22, pady=15,
                          borderwidth=0, highlightthickness=1, highlightbackground=BORDER)
        content.grid(row=0, column=0, sticky="nsew", padx=(14, 3), pady=(14, 0))
        scrollbar = ttk.Scrollbar(dialog, orient="vertical", command=content.yview)
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 14), pady=(14, 0))
        content.configure(yscrollcommand=scrollbar.set)
        content.tag_configure("title", font=DISPLAY, spacing1=4, spacing3=8)
        content.tag_configure("heading", font=HEADING, spacing1=7, spacing3=4)
        content.tag_configure("strong", font=CONTROL)
        content.tag_configure("code", font=MONO, background="#EAF2F5")
        content.tag_configure("link", foreground=TEAL_ACTIVE, underline=True)
        self.render_document(content, document)
        content.configure(state="disabled")
        ttk.Button(dialog, text="Close", style="Quiet.TButton", command=dialog.destroy).grid(
            row=1, column=0, columnspan=2, sticky="e", padx=14, pady=(9, 12),
        )
        dialog.bind("<Escape>", lambda _event: dialog.destroy())

    def render_document(self, content, document):
        code_block = False
        for line_number, line in enumerate(document.splitlines()):
            if line.startswith("```"):
                code_block = not code_block
            elif code_block:
                content.insert("end", line + "\n", "code")
            elif line.startswith("# "):
                content.insert("end", line[2:] + "\n", "title")
            elif line.startswith(("## ", "### ")):
                content.insert("end", line.split(" ", 1)[1] + "\n", "heading")
            else:
                cursor = 0
                for match in INLINE_MARKDOWN.finditer(line):
                    content.insert("end", line[cursor:match.start()])
                    label, target, code, strong = match.groups()
                    if target:
                        tag = f"link-{line_number}-{match.start()}"
                        content.insert("end", label, ("link", tag))
                        content.tag_bind(tag, "<Enter>", lambda _event: content.configure(cursor="hand2"))
                        content.tag_bind(tag, "<Leave>", lambda _event: content.configure(cursor="xterm"))
                        content.tag_bind(tag, "<Button-1>",
                                         lambda _event, destination=target: self.open_document_link(destination))
                    else:
                        content.insert("end", code or strong, "code" if code else "strong")
                    cursor = match.end()
                content.insert("end", line[cursor:] + "\n")

    def open_document_link(self, destination):
        if destination in DOCUMENTS:
            self.show_document(destination)
        else:
            webbrowser.open(destination)

    @staticmethod
    def panel(parent, accent=BORDER):
        frame = tk.Frame(parent, background=PAPER, highlightthickness=1, highlightbackground=BORDER)
        tk.Frame(frame, height=3, bg=accent).place(relwidth=1, x=0, y=0)
        return frame

    @staticmethod
    def heading(parent, text):
        return tk.Label(parent, text=text, bg=PAPER, fg=INK, font=HEADING, justify="left")

    @staticmethod
    def detail(parent, value, width, background=PAPER):
        return tk.Label(parent, textvariable=value, bg=background, fg=MUTED, font=SMALL,
                        wraplength=width, anchor="w", justify="left")

    @staticmethod
    def button(parent, text, callback, primary=False):
        return ttk.Button(parent, text=text, command=callback,
                          style="Action.TButton" if primary else "Quiet.TButton")

    def refresh_controls(self):
        project = self.project is not None
        usable_export = self.export_valid and export_pair(self.exports)
        if project:
            self.project_text.set(str(self.project))
        self.export_text.set(str(self.exports) if usable_export else "Creates two files to attach to Copilot.")
        self.reply_text.set("\n".join(reply.name for reply in self.replies)
                            if self.replies else "Select the .txt reply saved from Copilot.")
        for button, enabled in (
            (self.project_button, True), (self.export_button, project), (self.load_button, project),
            (self.folder_button, usable_export), (self.reply_button, project),
            (self.instructions_button, usable_export),
            (self.preview_button, usable_export and bool(self.replies)),
            (self.apply_button, self.review is not None),
            (self.open_button, self.working is not None),
        ):
            button.state(["!disabled"] if enabled and not self.running else ["disabled"])

    def choose_project(self):
        selected = filedialog.askopenfilename(parent=self.root, title="Choose a Power BI Project",
                                              initialdir=self.project.parent if self.project else None,
                                              filetypes=[("Power BI projects", "*.pbip")])
        if not selected:
            return
        project = Path(selected)
        if project != self.project:
            self.project = project
            self.exports = self.review = self.working = None
            self.export_valid = False
            self.replies = ()
            self.clear_log()
            self.save_settings()
            self.status_text.set("Ready to export the saved project files.")
            self.refresh_controls()

    def choose_export(self):
        folder = filedialog.askdirectory(parent=self.root, title="Choose the folder with the two original exports",
                                         initialdir=self.exports or self.project.parent, mustexist=True)
        if not folder:
            return
        candidate = Path(folder)
        if not export_pair(candidate):
            messagebox.showerror("Choose the original export folder",
                                 "Select the folder containing 01-report-visuals.txt and 02-model-and-project.txt.",
                                 parent=self.root)
            return
        self.start(Job("select", self.project, candidate), "Checking the two original exports...")

    def copy_instructions(self):
        self.start(Job("copy", self.project, self.exports), "Preparing instructions for the selected export...")

    def choose_replies(self):
        initial = self.replies[0].parent if self.replies else self.exports
        choices = filedialog.askopenfilenames(parent=self.root, title="Choose replies from Copilot",
                                              initialdir=initial, filetypes=[("Text files", "*.txt")])
        if not choices:
            return
        self.replies = tuple(map(Path, choices))
        self.review = None
        self.status_text.set("Replies selected. Preview them to see the proposed edits.")
        self.refresh_controls()

    def open_export(self):
        self.try_open(self.exports, "export folder")

    def open_working(self):
        self.try_open(self.working, "working project")

    def try_open(self, path, description):
        if path is None:
            return False
        try:
            self.open_path(path)
            return True
        except OSError:
            self.write_log(f"Windows could not open the {description}. {path}", error=True)
            return False

    def export_project(self):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        exports = self.app_data / "Exports" / f"{self.project.stem}-{stamp}"
        self.review = None
        self.start(Job("export", self.project, exports), "Exporting the project...")

    def preview(self):
        self.review = None
        self.start(Job("preview", self.project, self.exports, self.replies), "Checking the replies against the saved project...")

    def apply_edits(self):
        review = self.review
        if review is None:
            return
        working_folder = review.working.parent
        flags = []
        if working_folder.exists() or working_folder.is_symlink():
            if not messagebox.askyesno(
                "Replace the existing working copy?",
                f"{working_folder}\n\nThe app will move the existing folder to a sibling backup before opening the new copy.",
                parent=self.root, default=messagebox.NO,
            ):
                return
            flags.append("--replace-working")
        if review.checkpoint_required:
            if not messagebox.askyesno(
                "Apply using the local snapshot?",
                "A recoverable Git checkpoint could not be verified. Choose No to create or check a checkpoint and preview again. "
                "Choose Yes to apply using the local files that matched the export.",
                parent=self.root, default=messagebox.NO,
            ):
                return
            flags.append("--checkpoint-reviewed")
        flags.extend(("--review-token", review.review_token))
        self.review = None
        self.start(Job("apply", self.project, self.exports, self.replies, tuple(flags), review.reply_fingerprints),
                   "Validating and preparing the working copy...")

    def start(self, job, status):
        if self.running:
            return
        self.running = True
        if job.action != "copy":
            self.clear_log()
        self.status_text.set(status)
        self.progress.grid()
        self.progress.start(16)
        self.refresh_controls()
        Thread(target=execute, args=(job, self.events), daemon=True).start()

    def drain_events(self):
        try:
            for _ in range(80):
                kind, data = self.events.get_nowait()
                if kind == "line":
                    self.write_log(data, error=data.startswith("Stopped."),
                                   change=data.startswith(("ADD ", "REPLACE ", "RENAME ", "DELETE ")))
                elif kind == "status":
                    self.status_text.set(data)
                else:
                    self.finish(*data)
        except Empty:
            pass
        self.root.after(75, self.drain_events)

    def finish(self, job, result):
        self.running = False
        self.progress.stop()
        self.progress.grid_remove()
        if not result.ok:
            self.status_text.set({"export": "Export stopped.", "preview": "Preview stopped.",
                                  "apply": "Apply stopped. Run a new preview to retry.",
                                  "select": "Select a matching export pair or export the saved project again.",
                                  "copy": "Could not copy instructions. Check the selected export."}[job.action])
            if job.action in ("select", "copy") and self.exports == job.exports:
                self.export_valid = False
                self.review = None
        elif job.action == "export":
            self.exports = job.exports
            self.export_valid = bool(result.instructions)
            self.replies = ()
            self.save_settings()
            opened = self.try_open(self.exports, "export folder")
            self.status_text.set("Two files exported. Attach both and copy the instructions for Copilot." if opened
                                 else "Two files exported. Use Open folder to find them.")
        elif job.action == "select":
            self.exports = job.exports
            self.export_valid = bool(result.instructions)
            self.review = None
            self.replies = ()
            self.save_settings()
            self.status_text.set("Original export folder selected.")
        elif job.action == "copy":
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(result.instructions)
                self.status_text.set("Instructions copied. Paste them into Microsoft Copilot.")
            except tk.TclError:
                self.status_text.set("Windows could not write to the clipboard. Try copying again.")
        elif job.action == "preview":
            if result.working is not None and result.review_token:
                self.review = result
                self.log.see("1.0")
                self.status_text.set("Preview ready. Review the proposed edits before applying.")
            else:
                self.write_log("The helper did not provide a validated working location.", error=True)
                self.status_text.set("Preview incomplete.")
        elif result.working is not None:
            self.working = result.working
            opened = self.try_open(self.working, "working project")
            self.status_text.set("Validated and opened the working project." if opened
                                 else "Working copy validated. Use Open working copy to retry.")
        self.refresh_controls()

    def clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def write_log(self, line, error=False, change=False):
        self.log.configure(state="normal")
        self.log.insert("end", line + "\n", "error" if error else "change" if change else ())
        self.log.see("end")
        self.log.configure(state="disabled")

    def close(self):
        if self.running:
            messagebox.showinfo(APP_NAME, "Wait for the current operation to finish before closing the app.",
                                parent=self.root)
        else:
            self.root.destroy()


def main():
    window = tk.Tk()
    DevTool(window)
    window.mainloop()


if __name__ == "__main__":
    main()
