# About Copilot365 PowerBI DevTool

Copilot365 PowerBI DevTool is a Windows utility that lets report authors use Microsoft Copilot to propose edits to saved Power BI Projects. The app exports a two-file description, previews returned edits, and applies supported changes to a validated local working copy.

## How it works

- A reply can add, replace, rename, or delete supported Power BI Report (PBIR) and Tabular Model Definition Language (TMDL) files. DevTool assembles the operations in a temporary copy and checks project references before applying them.
- The pbir command-line tool and Microsoft's report authoring tool validate the report. Microsoft's Tabular Object Model loads and serializes the full local model. A private local Analysis Services engine validates model metadata without refreshing data.
- DevTool applies the reviewed reply as a unit and verifies other project files byte for byte before opening the working project.

## Files and privacy

The app stores exports locally. You choose the files to attach in Microsoft Copilot. Binary assets and recognized credentials and connection values stay in the local project. Review the exported content before sharing it.

[Instruction manual](README.md) · [GitHub repository](https://github.com/AlexBI-AZ/Copilot365-PowerBI-DevTool)
