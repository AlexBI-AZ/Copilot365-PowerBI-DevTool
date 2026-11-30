[CmdletBinding()]
param([Parameter(Mandatory)] [string] $Folder)

$ErrorActionPreference = 'Stop'
$bin = $env:PBIP_ROUNDTRIP_DESKTOP_BIN
if (-not $bin) { $bin = Join-Path $env:ProgramFiles 'Microsoft Power BI Desktop/bin' }
[void][Reflection.Assembly]::LoadFrom((Join-Path $bin 'Microsoft.PowerBI.Tabular.dll'))
$database = [Microsoft.AnalysisServices.Tabular.Database]@{Name='Fixture'; ID='Fixture'; CompatibilityLevel=1604}
$database.Model = [Microsoft.AnalysisServices.Tabular.Model]@{
    Name='Model'; Culture='en-US'; DefaultPowerBIDataSourceVersion='PowerBI_V3'
}
$table = [Microsoft.AnalysisServices.Tabular.Table]@{Name='Seed'}
$table.Columns.Add([Microsoft.AnalysisServices.Tabular.CalculatedTableColumn]@{
    Name='Value'; DataType='Int64'; SourceColumn='[Value]'
})
$table.Partitions.Add([Microsoft.AnalysisServices.Tabular.Partition]@{
    Name='Seed'; Mode='Import'; Source=[Microsoft.AnalysisServices.Tabular.CalculatedPartitionSource]@{
        Expression='SELECTCOLUMNS({ 1 }, "Value", [Value])'
    }
})
$database.Model.Tables.Add($table)
$definition = Join-Path $Folder 'definition'
[Microsoft.AnalysisServices.Tabular.TmdlSerializer]::SerializeDatabaseToFolder($database, $definition)
'{"$schema":"https://developer.microsoft.com/json-schemas/fabric/item/semanticModel/definitionProperties/1.0.0/schema.json","version":"4.0","settings":{}}' |
    Set-Content -LiteralPath (Join-Path $Folder 'definition.pbism') -Encoding utf8
