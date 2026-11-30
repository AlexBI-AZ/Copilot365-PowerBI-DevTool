# Copilot365 PowerBI DevTool

## Instruction manual

Use this Windows app to edit a saved Power BI Project through two text files. Export the project, attach the files in Microsoft Copilot, and return the edited files to the app for preview and validation.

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

- `01-report-visuals.txt` contains the report definition, including pages, visuals, field bindings, filters, bookmarks, and resources that can be read as text.
- `02-model-and-project.txt` contains the project entry point and the local semantic model, which defines the tables, measures, queries, and relationships. For a thin report that uses an external model, the file identifies that dependency and explains that its definition is unavailable locally.

The original project supplies binary assets such as images and visual packages during import. The export lists protected values and omitted paths. Review the two files for project-specific confidential information before attaching them.

## Edit in Microsoft Copilot

1. Attach the two exported files and describe the change you want. For example, ask to move a visual or update the expression of an existing measure.
2. Ask Copilot to follow the editing instructions at the top of each file and return a **changes-only** reply with a complete replacement block for every file it edits. A complete edited copy of an export also works.
3. Save the replies as one or two separate `.txt` files. Keep the two original exports in their folder.

Example request

```text
Move the Revenue card on the Overview page to x = 220, y = 145.
Follow the header instructions and return a changes-only reply
containing the complete replacement block for the card's file.
```

## Preview and apply

1. Choose **Choose replies...** and select the text files Copilot returned. Choose **Use existing...** to reopen the folder with the two original exports if needed.
2. Choose **Preview edits**. Review the proposed changes, whether the source still matches the export, the working folder, and the Git checkpoint result.
3. Choose **Apply and open**. The app repeats validation on a staged copy and opens the resulting `-working` project in Power BI Desktop.
4. Check the rendered page in Power BI Desktop when the edit changes its layout.

If the `-working` folder already exists, the app asks before relocating it to a sibling backup. If the remote checkpoint is unverified, choose **No** at the checkpoint prompt to pause and create or check a checkpoint. Choose **Yes** to continue using the local files that matched the export.

## Supported edits

- Change the position, size, layer order, or tab order of an existing visual. Use whole numbers. The report must use the enhanced Power BI Report format (PBIR).
- Change the expression of an existing measure in a local Tabular Model Definition Language (TMDL) model.
- Export thin and older-format projects for inspection. Preview reports unsupported edits. Validation of an external model's field bindings requires access to that model.

## If a step stops

- **Saved project changed since export.** Export the saved project again and ask Copilot to use the new pair.
- **Reply changed after preview.** Preview the latest saved reply before applying.
- **Incomplete block or mixed export ID.** Return the reply to Copilot with the matching originals and ask for complete blocks.
- **Unsupported edit.** Read the named file or property in Preview and activity, then revise the requested change.
- **Missing tool.** Complete first-time setup and reopen the app so it sees the updated Windows PATH.
- **Power BI Desktop could not open the copy.** Choose **Open working copy** to retry or open the validated project at the path shown in Preview and activity.

Exports are stored under `%LOCALAPPDATA%\Copilot365 PowerBI DevTool\Exports`. Use **Open folder** to find them. The app remembers your last project and the selected original export folder.

[About Copilot365 PowerBI DevTool](ABOUT.md)
