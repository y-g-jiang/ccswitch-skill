# restart-codex-app.ps1 - restart ONLY the Codex desktop app; never kill standalone codex CLI sessions
#
# Why: `restart-codex.ps1` kills every codex.exe, which also kills `codex` TUI sessions
#      the user is actively working in. This script kills only the ChatGPT.exe process tree.
#
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File restart-codex-app.ps1
$ErrorActionPreference = 'Continue'

$before = Get-CimInstance Win32_Process -Filter "Name='codex.exe'" | Where-Object {
    $_.CommandLine -notlike '*app-server*'
}

Write-Output "=== close desktop app (kill ChatGPT.exe tree only) ==="
Get-Process ChatGPT -ErrorAction SilentlyContinue | ForEach-Object { [void]$_.CloseMainWindow() }
Start-Sleep -Seconds 4
if (Get-Process ChatGPT -ErrorAction SilentlyContinue) {
    & taskkill /F /T /IM ChatGPT.exe 2>&1 | ForEach-Object { "  $_" }
} else {
    "  closed gracefully"
}
Start-Sleep -Seconds 3

Write-Output "=== standalone CLI still alive? ==="
$after = Get-CimInstance Win32_Process -Filter "Name='codex.exe'" | Where-Object {
    $_.CommandLine -notlike '*app-server*'
}
foreach ($p in $before) {
    $alive = $after | Where-Object ProcessId -eq $p.ProcessId
    "  cli pid=$($p.ProcessId) alive=$([bool]$alive)"
}

Write-Output "=== relaunch desktop app ==="
$pkg = Get-AppxPackage OpenAI.Codex -ErrorAction SilentlyContinue | Select-Object -First 1
if ($pkg) {
    $manifest = Join-Path $pkg.InstallLocation 'AppxManifest.xml'
    $appId = 'App'
    if (Test-Path $manifest) {
        try {
            [xml]$xml = Get-Content $manifest -Raw
            $node = $xml.Package.Applications.Application | Select-Object -First 1
            if ($node -and $node.Id) { $appId = $node.Id }
        } catch { }
    }
    $aumid = "$($pkg.PackageFamilyName)!$appId"
    "  AUMID = $aumid"
    Start-Process explorer.exe -ArgumentList ("shell:AppsFolder\" + $aumid)
} else {
    "  OpenAI.Codex package not found"
}
Start-Sleep -Seconds 25
$win = Get-Process ChatGPT -ErrorAction SilentlyContinue | Where-Object MainWindowTitle
if ($win) { "  window ok: pid=$($win.Id) title='$($win.MainWindowTitle)'" } else { "  window not visible yet (may need 20-40s more)" }
