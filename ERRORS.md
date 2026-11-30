# DevTool development notes

## 2026-11-30 - The private model engine reported that MSCOREE was not loaded

The standalone Desktop engine started and accepted a local connection, but failed to save the disposable project's unchanged Power BI model metadata. Changing the server mode or choosing a different metadata command did not resolve it. Testing the matching Desktop engine settings in a private process isolated `Feature/DataSourceReferenceEnabled=2` as the required setting. Keep that setting in the private configuration in `engine/model_roundtrip.ps1` and run the calculated-table and invalid-expression tests when changing the validator.
