param(
    [string]$HerdrHome = $(if ($env:HERDR_APP_HOME) { $env:HERDR_APP_HOME } else { Join-Path $env:USERPROFILE ".config\herdr-app" })
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

$LayoutsDest = Join-Path $HerdrHome "layouts"
$ModsDest = Join-Path $HerdrHome "mods"
$DataDest = Join-Path $HerdrHome "data\herdr-teams"

New-Item -ItemType Directory -Force -Path $LayoutsDest, $ModsDest, $DataDest | Out-Null

# Copy selectable layout without modifying active layout or main.json
Copy-Item -Force (Join-Path $RepoRoot "layouts\herdr-teams.json") (Join-Path $LayoutsDest "herdr-teams.json")

# Copy owned mod files without recursive deletes
foreach ($modName in @("teams-sidebar", "teams-detail", "teams-tabs")) {
    $src = Join-Path $RepoRoot "mods\$modName"
    $dst = Join-Path $ModsDest $modName
    New-Item -ItemType Directory -Force -Path $dst | Out-Null
    Get-ChildItem -Path $src -File -Include *.js,mod.json -Recurse | ForEach-Object {
        Copy-Item -Force $_.FullName (Join-Path $dst $_.Name)
    }
}

# Copy backend .py, .md guides, and templates if present (no recursive deletes)
foreach ($ext in @("*.py", "*.md")) {
    Get-ChildItem -Path $RepoRoot -Filter $ext -File -ErrorAction SilentlyContinue | Where-Object Name -NotLike "test_*" | ForEach-Object {
        Copy-Item -Force $_.FullName (Join-Path $DataDest $_.Name)
    }
}
$TemplatesSrc = Join-Path $RepoRoot "templates"
if (Test-Path $TemplatesSrc) {
    $TemplatesDst = Join-Path $DataDest "templates"
    New-Item -ItemType Directory -Force -Path $TemplatesDst | Out-Null
    Get-ChildItem -Path $TemplatesSrc -File | ForEach-Object {
        $target = Join-Path $TemplatesDst $_.Name
        if (-not (Test-Path -LiteralPath $target)) {
            Copy-Item -LiteralPath $_.FullName -Destination $target
        }
    }
}

$configPath = Join-Path $DataDest "config.json"
if (-not (Test-Path -LiteralPath $configPath)) {
    $previousAppHome = $env:HERDR_APP_HOME
    try {
        $env:HERDR_APP_HOME = $HerdrHome
        $defaults = python (Join-Path $DataDest "teams.py") settings.defaults
        if ($LASTEXITCODE -ne 0) { throw "Unable to initialize Teams settings" }
    } finally {
        $env:HERDR_APP_HOME = $previousAppHome
    }
    $defaults | ConvertFrom-Json | ConvertTo-Json -Depth 20 | Set-Content -Encoding utf8 -LiteralPath $configPath
}

Write-Host "Installed HerdrTeams UI to $HerdrHome"
Write-Host "  Layout: $LayoutsDest\herdr-teams.json (active layout untouched)"
Write-Host "  Mods:   $ModsDest\teams-sidebar, teams-detail, teams-tabs"
Write-Host "  Data:   $DataDest"
