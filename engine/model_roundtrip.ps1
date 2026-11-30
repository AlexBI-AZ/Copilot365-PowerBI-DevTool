param(
    [Parameter(Mandatory)] [ValidateSet('Inspect', 'Plan', 'Verify')] [string] $Mode,
    [Parameter(Mandatory)] [string] $Original,
    [string] $Proposed,
    [string] $Output,
    [string] $OriginalExtensions,
    [string] $ProposedExtensions
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

function Write-Result($Result) {
    $Result | ConvertTo-Json -Depth 8 -Compress
}

function Import-Model([string] $Path, [string] $Label) {
    try {
        [Microsoft.AnalysisServices.Tabular.TmdlSerializer]::DeserializeDatabaseFromFolder($Path)
    } catch {
        # Native exceptions can contain source expressions or credentials.
        $detail = $_.Exception
        $location = ''
        while ($detail) {
            foreach ($property in 'Document', 'DocumentName', 'FileName', 'FilePath') {
                $name = $detail.$property
                if ($name -is [string] -and $name -match '^[\p{L}\p{N} _.,()''/\\:\-]+\.tmdl$') {
                    if ([IO.Path]::IsPathRooted($name)) { $name = [IO.Path]::GetRelativePath($Path, $name) }
                    if ($name -notmatch '(^|[/\\])\.\.([/\\]|$)') {
                        $location = ' in ' + $name.Replace('\', '/')
                        break
                    }
                }
            }
            if ($detail.LineNumber -is [int]) { $location += ' at line ' + $detail.LineNumber }
            if ($location -or -not $detail.InnerException) { break }
            $detail = $detail.InnerException
        }
        throw [ArgumentException]::new("Microsoft's TMDL parser rejected the $Label model$location ($($detail.GetType().Name)).")
    }
}

function Get-FieldInventory($Database) {
    foreach ($table in $Database.Model.Tables) {
        @{
            name = $table.Name
            columns = @($table.Columns | ForEach-Object Name)
            measures = @($table.Measures | ForEach-Object Name)
            hierarchies = @($table.Hierarchies | ForEach-Object {
                @{ name = $_.Name; levels = @($_.Levels | ForEach-Object Name) }
            })
        }
    }
}

function Get-ValidationModel($Database, [string] $Extensions) {
    if (-not $Extensions) { return $Database }
    $copy = $Database.Clone()
    $existing = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($table in $copy.Model.Tables) {
        foreach ($measure in $table.Measures) { [void]$existing.Add($measure.Name) }
    }
    $definition = Get-Content -LiteralPath $Extensions -Raw -Encoding utf8 | ConvertFrom-Json
    foreach ($entity in $definition.entities) {
        $table = $copy.Model.Tables.Find($entity.name)
        if (-not $table) { continue }
        foreach ($item in $entity.measures) {
            if ($item.name -isnot [string] -or $item.expression -isnot [string] -or -not $existing.Add($item.name)) {
                continue
            }
            $measure = [Microsoft.AnalysisServices.Tabular.Measure]@{Name=$item.name; Expression=$item.expression}
            [void]$table.Measures.Add($measure)
        }
    }
    return $copy
}

function Get-ModelObjects($Database) {
    foreach ($table in $Database.Model.Tables) {
        foreach ($kind in 'Measures', 'Columns', 'Partitions') {
            foreach ($item in $table.$kind) {
                $expression = if ($kind -eq 'Partitions') { $item.Source.Expression } else { $item.Expression }
                $key = ConvertTo-Json -Compress -InputObject @($table.Name, $kind, $item.Name)
                @{ Key = $key; Object = $item; Expression = $expression }
            }
        }
        foreach ($item in $table.CalculationGroup.CalculationItems) {
            $key = ConvertTo-Json -Compress -InputObject @($table.Name, 'CalculationItems', $item.Name)
            @{ Key = $key; Object = $item; Expression = $item.Expression }
        }
    }
    foreach ($kind in 'Functions', 'Relationships') {
        foreach ($item in $Database.Model.$kind) {
            $key = ConvertTo-Json -Compress -InputObject @('', $kind, $item.Name)
            @{ Key = $key; Object = $item; Expression = $item.Expression }
        }
    }
}

function Get-ModelErrors($Server, $Database, [string] $Label) {
    # The isolated engine saves metadata without running queries or refreshing data.
    $copy = $Database.Clone()
    $copy.Name = $copy.ID = $Label
    [void]$Server.Databases.Add($copy)
    try {
        [void]$copy.Update('ExpandFull')
        [void]$Server.Refresh()
    } catch {
        throw [ArgumentException]::new("The local Analysis Services engine rejected the $Label model metadata. Check model dependencies and compatibility.")
    }
    $issues = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::Ordinal)
    foreach ($entry in Get-ModelObjects $Server.Databases[$Label]) {
        $item = $entry.Object
        if ($item.ErrorMessage -or ($item.State -and $item.State.ToString().EndsWith('Error'))) {
            $issues.Add($entry.Key, "$($item.State):$($item.ErrorMessage)")
        }
    }
    return ,$issues
}

function Test-ModelDependencies($Before, $After, [string] $Bin, [string] $Folder) {
    [void](New-Item -ItemType Directory -Path $Folder)
    $escaped = [Security.SecurityElement]::Escape($Folder)
    # Match Desktop's data-source-reference mode for Power BI model metadata.
    @"
<ConfigurationSettings>
<DataDir>$escaped</DataDir><TempDir>$escaped</TempDir><LogDir>$escaped</LogDir><BackupDir>$escaped</BackupDir>
<DeploymentMode>1</DeploymentMode><DisklessModeRequested>1</DisklessModeRequested><Port>0</Port>
<PrivateProcess>$PID</PrivateProcess><InstanceVisible>0</InstanceVisible><CleanDataFolderOnStartup>1</CleanDataFolderOnStartup>
<Network><ListenOnlyOnLocalConnections>1</ListenOnlyOnLocalConnections><ListenOnTCPConnections>1</ListenOnTCPConnections></Network>
<TMCompatibilitySKU>0</TMCompatibilitySKU><ServerLocation>0</ServerLocation>
<Feature><DataSourceReferenceEnabled>2</DataSourceReferenceEnabled></Feature>
<Security><RequireClientAuthentication>1</RequireClientAuthentication></Security>
</ConfigurationSettings>
"@ | Set-Content -LiteralPath (Join-Path $Folder 'msmdsrv.ini') -Encoding utf8
    $instance = 'PBIPTextRoundtrip_' + [Guid]::NewGuid().ToString('N')
    $launch = @{
        FilePath = Join-Path $Bin 'msmdsrv.exe'
        ArgumentList = @('-c', '-n', $instance, '-s', ('"' + $Folder + '"'))
        WorkingDirectory = $Bin
        PassThru = $true
        WindowStyle = 'Hidden'
    }
    $process = Start-Process @launch
    $server = $null
    try {
        $portFile = Join-Path $Folder 'msmdsrv.port.txt'
        $port = ''
        for ($attempt = 0; $attempt -lt 100 -and -not $process.HasExited; $attempt++) {
            if (Test-Path -LiteralPath $portFile -PathType Leaf) {
                $port = [IO.File]::ReadAllText($portFile).Replace([string][char]0, '').Trim()
                if ($port -match '^\d{1,5}$' -and [int]$port -ge 1 -and [int]$port -le 65535) { break }
            }
            Start-Sleep -Milliseconds 200
        }
        if ($port -notmatch '^\d{1,5}$' -or [int]$port -lt 1 -or [int]$port -gt 65535) {
            throw [ArgumentException]::new('The isolated local Analysis Services engine could not start.')
        }
        $server = [Microsoft.AnalysisServices.Tabular.Server]::new()
        $server.Connect("Data Source=localhost:$port;Timeout=30")
        $baseline = Get-ModelErrors $server $Before 'baseline'
        $finished = Get-ModelErrors $server $After 'proposed'
        $expressions = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::Ordinal)
        foreach ($entry in Get-ModelObjects $Before) { $expressions.Add($entry.Key, $entry.Expression) }
        foreach ($entry in Get-ModelObjects $After) {
            $key = $entry.Key
            if ($finished.ContainsKey($key) -and (-not $baseline.ContainsKey($key) -or
                    $baseline[$key] -cne $finished[$key] -or $expressions[$key] -cne $entry.Expression)) {
                $parts = ConvertFrom-Json -InputObject $key -NoEnumerate
                $owner = if ($parts[0]) { " in table '$($parts[0])'" } else { '' }
                throw [ArgumentException]::new("The local engine rejected $($parts[1]) object '$($parts[2])'$owner.")
            }
        }
    } finally {
        if ($server) { $server.Dispose() }
        if (-not $process.HasExited) {
            Stop-Process -Id $process.Id
            [void]$process.WaitForExit(5000)
        }
        $process.Dispose()
    }
}

try {
    $bin = $env:PBIP_ROUNDTRIP_DESKTOP_BIN
    if (-not $bin) { $bin = Join-Path $env:ProgramFiles 'Microsoft Power BI Desktop/bin' }
    $dll = Join-Path $bin 'Microsoft.PowerBI.Tabular.dll'
    if (-not (Test-Path -LiteralPath $dll -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $bin 'msmdsrv.exe') -PathType Leaf)) {
        throw [ArgumentException]::new('Power BI Desktop Tabular Object Model and local Analysis Services engine are required. Set PBIP_ROUNDTRIP_DESKTOP_BIN to the installed Desktop bin directory.')
    }
    [void][Reflection.Assembly]::LoadFrom($dll)
    $before = Import-Model $Original 'original'
    if ($Mode -eq 'Inspect') {
        if ($OriginalExtensions -or $ProposedExtensions) {
            Test-ModelDependencies (Get-ValidationModel $before $OriginalExtensions) `
                (Get-ValidationModel $before $ProposedExtensions) $bin "$Output-engine"
        }
        Write-Result @{ fields = @(Get-FieldInventory $before) }
        exit 0
    }
    $wanted = Import-Model $Proposed 'proposed'
    $serializer = [Microsoft.AnalysisServices.Tabular.TmdlSerializer]
    if ($Mode -eq 'Verify') {
        if ($serializer::SerializeDatabase($before) -cne $serializer::SerializeDatabase($wanted)) {
            throw [ArgumentException]::new('The model reloaded from the staged files differs from the requested model.')
        }
        Write-Result @{ verified = $true; fields = @(Get-FieldInventory $before) }
        exit 0
    }

    if ($OriginalExtensions -or $ProposedExtensions -or
            $serializer::SerializeDatabase($before) -cne $serializer::SerializeDatabase($wanted)) {
        Test-ModelDependencies (Get-ValidationModel $before $OriginalExtensions) `
            (Get-ValidationModel $wanted $ProposedExtensions) $bin "$Output-engine"
    }
    $serializer::SerializeDatabaseToFolder($wanted, $Output)
    Write-Result @{ fields = @(Get-FieldInventory $before) }
} catch [ArgumentException] {
    Write-Result @{ error = $_.Exception.Message }
    exit 1
} catch {
    Write-Result @{ error = "The Tabular Object Model or local engine failed ($($_.Exception.GetType().Name))." }
    exit 1
}
