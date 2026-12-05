param(
  [string]$PluginName = "session-pulse"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PluginsDir = Join-Path $HOME ".gemini\config\plugins"
$TargetLink = Join-Path $PluginsDir $PluginName

if (-not (Test-Path $PluginsDir)) {
  New-Item -ItemType Directory -Path $PluginsDir -Force | Out-Null
}

if (Test-Path $TargetLink) {
  $item = Get-Item $TargetLink -Force
  if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    cmd /c rmdir "$TargetLink" | Out-Null
  } else {
    Remove-Item -Path $TargetLink -Recurse -Force
  }
}

New-Item -ItemType Junction -Path $TargetLink -Target $RepoRoot | Out-Null
Write-Output "Linked $TargetLink -> $RepoRoot"
