# About Copilot365 PowerBI DevTool

Copilot365 PowerBI DevTool is a Windows utility that lets report authors use Microsoft Copilot to propose edits to saved Power BI Projects. The app exports a two-file description, previews returned edits, and applies supported changes to a validated local working copy.

## How it works

- Power BI Report (PBIR) edits are made through the pbir command-line tool. Microsoft's report authoring tool checks diagnostics before and after.
- Measure expressions in Tabular Model Definition Language (TMDL) are applied through Microsoft's Tabular Object Model. A private local Analysis Services engine checks expression dependencies.
- The app compares the result with the requested edits and verifies the bytes of other included files before opening the working project.

## Files and privacy

The app stores exports locally. You choose the files to attach in Microsoft Copilot. Binary assets and recognized credentials and connection values stay in the local project. Review the exported content before sharing it.

[Instruction manual](README.md) · [GitHub repository](https://github.com/AlexBI-AZ/Copilot365-PowerBI-DevTool)
