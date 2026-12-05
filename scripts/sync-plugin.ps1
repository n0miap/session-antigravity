param(
  [string]$PluginName = "session-pulse"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$TargetDir = Join-Path $HOME ".gemini\config\plugins\$PluginName"

if (-not (Test-Path $TargetDir)) {
  New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
}

# Copy runtime + plugin files without .git or __pycache__
$excludeDirs = @(".git", "__pycache__", ".pytest_cache", ".vscode")
Get-ChildItem -Path $RepoRoot -Force | Where-Object { $excludeDirs -notcontains $_.Name } | ForEach-Object {
  $dest = Join-Path $TargetDir $_.Name
  if ($_.PSIsContainer) {
    robocopy $_.FullName $dest /E /XD __pycache__ .pytest_cache .git /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null
  } else {
    Copy-Item -Path $_.FullName -Destination $dest -Force
  }
}

Write-Output "Synced $RepoRoot -> $TargetDir"
