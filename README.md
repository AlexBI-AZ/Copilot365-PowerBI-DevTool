# Copilot365 PowerBI DevTool

## Instruction manual

Use this Windows app to edit a saved Power BI Project with Microsoft Copilot. Attach two project exports to Copilot, then bring its changes-only reply back to DevTool for preview and validation.

## Quick walkthrough

Save the project in Power BI Desktop and select its `.pbip` file in DevTool. Choose **Export two files**, then **Copy instructions for Copilot**. Attach both exports in Microsoft Copilot, paste the instructions, and add your request in the same chat. Save the reply as a UTF-8 `.txt` file. Back in DevTool, choose the reply, then **Preview edits**. If the preview matches your request, choose **Apply and open** to validate and open the sibling `-working` copy. Check the result in Power BI Desktop.

## First-time setup

1. Download or clone this repository and keep its files together.
2. Install Python 3.10 or later for Windows with Tcl/Tk and the Python launcher. The app uses Tcl/Tk for its window. [Python for Windows](https://www.python.org/downloads/windows/)
3. Install Power BI Desktop and PowerShell 7. Model validation uses the Analysis Services engine and model libraries installed with Power BI Desktop. [Power BI Desktop](https://learn.microsoft.com/en-us/power-bi/fundamentals/desktop-get-the-desktop) · [PowerShell 7 on Windows](https://learn.microsoft.com/en-us/powershell/scripting/install/install-powershell-on-windows)
4. Install the pbir CLI (command-line tool) and Microsoft's Power BI Report Authoring CLI. The app uses both for local validation. Make `pbir`, `pwsh`, and `powerbi-report-author` available on your Windows PATH, the list of folders Windows searches for programs. [Install pbir](https://github.com/maxanatsko/pbir.tools/blob/main/getting-started.md) · [Install Microsoft's report authoring CLI](https://github.com/microsoft/skills-for-fabric/blob/main/skills/powerbi-report-cli/references/authoring-part-02.md)
5. Double-click `Copilot365 PowerBI DevTool.pyw`. Use the Windows Start menu if you already have a shortcut.

Git is used to check whether a remote repository can recover the saved project. For a nonstandard Power BI Desktop installation, set the `PBIP_ROUNDTRIP_DESKTOP_BIN` environment variable to the Desktop `bin` folder.

## Export the project

1. If Power BI Desktop has edits you want to include, save the project there first.
2. In the app, choose **Choose project...** and select the `.pbip` file for the report you want to edit.
3. Choose **Export two files**. The app opens the result folder in File Explorer.
4. Choose **Copy instructions for Copilot**. If you reopen an export with **Use existing...**, copy the instructions again for that selection.

- `01-report-visuals.txt` contains the report definition, including pages, visuals, field bindings, filters, bookmarks, and resources that can be read as text.
- `02-model-and-project.txt` contains the project entry point and the local semantic model, which defines the tables, measures, queries, and relationships. For a thin report that uses an external model, the file identifies that dependency and explains that its definition is unavailable locally.

The original project supplies binary assets such as images and visual packages during import. The export lists protected values and omitted paths. Review the two files for project-specific confidential information before attaching them.

## Edit in Microsoft Copilot

In Microsoft Copilot, attach `01-report-visuals.txt` and `02-model-and-project.txt` and paste the instructions copied from DevTool. The instructions already contain the selected export ID, the reply version, and the operation format. Add your request after the pasted instructions. For example, copy this request for a report with a page named Summary.

```text
On the Summary page, add a text box that says HELLO WORLD.
Leave the other visuals and pages as they are.
```

For a local semantic model, try this request in a separate chat with the same two exports and copied instructions.

```text
Add a calculated table called Numbers with one whole-number column called
Value containing the numbers 1 through 10. Leave the report as it is.
```

Save or move Copilot's `pbip_changes.txt` into the folder containing the two exports. DevTool's **Open folder** shows that folder, and **Choose replies...** starts there when no reply is selected. If Copilot replies inline, copy from the first `@@PBIP` header through `@@PBIP FINISH` into a plain-text editor and save in UTF-8. Keep the two original exports in their folder. A reply can include edits to both the report and the model.

## Preview and apply

1. Choose **Use existing...** if you need to select the original export folder. Choose **Choose replies...** and select the reply you saved.
2. Choose **Preview edits**. Review the proposed changes by file, any diagnostics, the working folder, and the Git checkpoint result. DevTool shows warnings about overlaps, visual and field counts, and visual filters for review. Schema and reference failures stop the batch.
3. Choose **Apply and open**. The app checks that the reply is the one you reviewed, repeats validation on a temporary copy, and runs the comprehensive `pbir` report check before opening the resulting `-working` project in Power BI Desktop.
4. Check the affected page or model in Power BI Desktop.

Power BI Desktop may ask you to calculate new tables before you can inspect their rows. DevTool validates the model definition during preview and apply. It does not refresh its data sources.

If the `-working` folder already exists, the app asks before relocating it to a sibling backup. If the remote checkpoint is unverified, choose **No** at the checkpoint prompt to pause and create or check a checkpoint. Choose **Yes** to continue using the local files that matched the export.

## Supported edits

- `ADD` creates a file at a new path. `REPLACE` supplies complete new contents for an existing file. Both operations use exact project-relative paths.
- `RENAME` moves a file to a new path and can supply updated contents. `DELETE` removes a file. Include changes to every dependent file in the same reply, such as a page index or a bookmark that refers to a renamed visual. Files with protected values must stay at their original paths.
- The report scope covers report settings, report measure extensions, pages, visuals, and bookmarks in the enhanced Power BI Report (PBIR) definition. Model edits cover the local Tabular Model Definition Language (TMDL) definition. For a thin report that uses an external model, changes to field references require a local TMDL model for validation.
- Older-format projects can be exported for inspection. Project settings such as the model connection and existing resources are carried over from the source.

## If a step stops

- **Saved project changed since export.** Export the saved project again and ask Copilot to use the new pair.
- **Reply changed after preview.** Preview the latest saved reply before applying.
- **Incomplete block or mixed export ID.** Return the reply to Copilot with the matching originals and ask for complete blocks.
- **Unsupported edit.** Read the named file or property in Preview and activity, then revise the requested change.
- **Missing reference.** Use the file path in Preview and activity to ask Copilot for the dependent edit, then preview the updated reply. A validation error stops the whole batch.
- **Report schema unavailable.** During Apply, DevTool asks `pbir` to fetch published schemas if a new fallback warning appears. If the warning still blocks the batch, check connectivity and confirm that the reply uses the schema version declared in the export.
- **Missing tool.** Complete first-time setup and reopen the app so it sees the updated Windows PATH.
- **Power BI Desktop could not open the copy.** Choose **Open working copy** to retry or open the validated project at the path shown in Preview and activity.

Exports are stored under `%LOCALAPPDATA%\Copilot365 PowerBI DevTool\Exports`. Use **Open folder** to find them. The app remembers your last project and the selected original export folder.

[About Copilot365 PowerBI DevTool](ABOUT.md)
