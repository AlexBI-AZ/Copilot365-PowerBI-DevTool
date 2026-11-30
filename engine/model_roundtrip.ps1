param(
    [Parameter(Mandatory)] [ValidateSet('Plan', 'Verify')] [string] $Mode,
    [Parameter(Mandatory)] [string] $Original,
    [Parameter(Mandatory)] [string] $Proposed,
    [string] $Output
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
        while ($detail.InnerException) { $detail = $detail.InnerException }
        $location = ''
        if ($detail.LineNumber -is [int]) {
            $location = ' at line ' + $detail.LineNumber
        }
        throw [ArgumentException]::new("Microsoft's TMDL parser rejected the $Label model$location ($($detail.GetType().Name)).")
    }
}

function Get-DefinitionFiles([string] $Folder) {
    $files = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::Ordinal)
    foreach ($file in Get-ChildItem -LiteralPath $Folder -Recurse -File -Filter '*.tmdl') {
        $relative = [IO.Path]::GetRelativePath($Folder, $file.FullName).Replace('\', '/')
        $files.Add($relative, (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash)
    }
    return $files
}

function Compare-DefinitionFiles($Before, $After) {
    $paths = @($Before.Keys) + @($After.Keys)
    foreach ($path in $paths | Sort-Object -CaseSensitive -Unique) {
        if (-not $Before.ContainsKey($path) -or -not $After.ContainsKey($path) -or $Before[$path] -cne $After[$path]) {
            $path
        }
    }
}

function Get-MeasureErrors($Server, $Database, [string] $Label) {
    # This isolated engine transaction saves metadata only. It never requests refresh or runs a DAX query.
    $copy = $Database.Clone()
    $copy.Name = $copy.ID = $Label
    $Server.Databases.Add($copy)
    try {
        $copy.Update('ExpandFull')
        $Server.Refresh()
    } catch {
        throw [ArgumentException]::new("The local Analysis Services engine rejected the $Label model metadata. Check measure dependencies and model compatibility.")
    }
    $issues = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::Ordinal)
    foreach ($table in $Server.Databases[$Label].Model.Tables) {
        foreach ($measure in $table.Measures) {
            if ($measure.ErrorMessage -or $measure.State.ToString().EndsWith('Error')) {
                $key = ConvertTo-Json -Compress -InputObject @($table.Name, $measure.Name)
                $issues.Add($key, "$($measure.State):$($measure.ErrorMessage)")
            }
        }
    }
    return $issues
}

function Test-MeasureDependencies($Before, $After, $Edits, [string] $Bin, [string] $Folder) {
    [void](New-Item -ItemType Directory -Path $Folder)
    $escaped = [Security.SecurityElement]::Escape($Folder)
    @"
<ConfigurationSettings>
<DataDir>$escaped</DataDir><TempDir>$escaped</TempDir><LogDir>$escaped</LogDir><BackupDir>$escaped</BackupDir>
<DeploymentMode>1</DeploymentMode><DisklessModeRequested>1</DisklessModeRequested><Port>0</Port>
<PrivateProcess>$PID</PrivateProcess><InstanceVisible>0</InstanceVisible><CleanDataFolderOnStartup>1</CleanDataFolderOnStartup>
<Network><ListenOnlyOnLocalConnections>1</ListenOnlyOnLocalConnections><ListenOnTCPConnections>1</ListenOnTCPConnections></Network>
<TMCompatibilitySKU>0</TMCompatibilitySKU><ServerLocation>0</ServerLocation>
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
        $baseline = Get-MeasureErrors $server $Before 'baseline'
        $finished = Get-MeasureErrors $server $After 'proposed'
        $touched = @($Edits | ForEach-Object { ConvertTo-Json -Compress -InputObject @($_.table, $_.measure) })
        foreach ($key in $finished.Keys) {
            if ($key -cin $touched -or -not $baseline.ContainsKey($key) -or $baseline[$key] -cne $finished[$key]) {
                $parts = ConvertFrom-Json -InputObject $key -NoEnumerate
                throw [ArgumentException]::new("The local engine could not resolve the expression for measure '$($parts[1])' in table '$($parts[0])'.")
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
    $wanted = Import-Model $Proposed 'proposed'
    $serializer = [Microsoft.AnalysisServices.Tabular.TmdlSerializer]
    if ($Mode -eq 'Verify') {
        if ($serializer::SerializeDatabase($before) -cne $serializer::SerializeDatabase($wanted)) {
            throw [ArgumentException]::new('The model reloaded from the staged files differs from the requested model.')
        }
        Write-Result @{ verified = $true }
        exit 0
    }

    $edited = $before.Clone()
    $edits = @(
        foreach ($table in $before.Model.Tables) {
            $targetTable = $wanted.Model.Tables.Find($table.Name)
            if (-not $targetTable) { continue }
            foreach ($measure in $table.Measures) {
                $target = $targetTable.Measures.Find($measure.Name)
                if ($target -and $measure.Expression -cne $target.Expression) {
                    $edited.Model.Tables[$table.Name].Measures[$measure.Name].Expression = $target.Expression
                    @{ table = $table.Name; measure = $measure.Name }
                }
            }
        }
    )

    if ($serializer::SerializeDatabase($edited) -cne $serializer::SerializeDatabase($wanted)) {
        $requestedPath = "$Output-requested"
        $serializer::SerializeDatabaseToFolder($edited, $Output)
        $serializer::SerializeDatabaseToFolder($wanted, $requestedPath)
        $otherFiles = @(Compare-DefinitionFiles (Get-DefinitionFiles $Output) (Get-DefinitionFiles $requestedPath))
        $location = if ($otherFiles) { ' in ' + ($otherFiles -join ', ') } else { '' }
        throw [ArgumentException]::new("Unsupported model change$location. This importer supports expression changes to existing measures.")
    }
    if ($edits.Count -gt 0) {
        Test-MeasureDependencies $before $edited $edits $bin "$Output-engine"
    }
    $baselinePath = "$Output-baseline"
    $serializer::SerializeDatabaseToFolder($before, $baselinePath)
    $serializer::SerializeDatabaseToFolder($edited, $Output)
    $files = @(Compare-DefinitionFiles (Get-DefinitionFiles $baselinePath) (Get-DefinitionFiles $Output))
    Write-Result @{ edits = $edits; files = $files }
} catch [ArgumentException] {
    Write-Result @{ error = $_.Exception.Message }
    exit 1
} catch {
    Write-Result @{ error = "The Tabular Object Model or local engine failed ($($_.Exception.GetType().Name))." }
    exit 1
}
