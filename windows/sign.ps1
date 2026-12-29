# J2: signs the built installer and app files with Authenticode (signtool.exe).
# Run on Windows AFTER windows\package.ps1. Needs the Windows SDK (signtool.exe) and a
# real code-signing certificate that you bought or received from a CA. Nothing here is
# simulated: without a certificate the script stops with an error.
#
# Certificate options (set ONE in your environment, never in a file in this repo):
#   $env:JARVIS_SIGN_CERT   path to a .pfx / .p12 file (also set $env:JARVIS_SIGN_PASSWORD)
#   $env:JARVIS_SIGN_THUMB  SHA-1 thumbprint of a certificate already in your Cert:\CurrentUser\My store
#   $env:JARVIS_SIGN_SUBJECT  subject name of a certificate in your store (for example "CN=Your Name")
# Optional:
#   $env:JARVIS_TIMESTAMP_URL  default http://timestamp.digicert.com
#
# Example:
#   powershell -ExecutionPolicy Bypass -File windows\sign.ps1 -Version 1.0.0
[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$Path = ""
)

$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'Run windows\sign.ps1 on Windows.' }

$root = Split-Path $PSScriptRoot -Parent
$signTool = Get-Command signtool.exe -ErrorAction SilentlyContinue
if (-not $signTool) {
    $kits = 'C:\Program Files (x86)\Windows Kits\10\bin'
    if (Test-Path $kits) {
        $found = Get-ChildItem $kits -Recurse -Filter signtool.exe -ErrorAction SilentlyContinue | Where-Object { $_.FullName -like '*x64*' } | Sort-Object FullName -Descending | Select-Object -First 1
        if ($found) { $signTool = @{ Source = $found.FullName } }
    }
}
if (-not $signTool) { throw 'signtool.exe was not found. Install the Windows SDK (Signing Tools) and run again.' }
$signtoolExe = if ($signTool.Source) { $signTool.Source } else { $signTool.Path }

if (-not $Version) {
    $Version = ([xml](Get-Content (Join-Path $root 'Directory.Build.props'))).Project.PropertyGroup.Version
    if (-not $Version) { throw 'Could not read Version from Directory.Build.props.' }
}

if ($Path) {
    $files = @($Path)
} else {
    $files = @(
        (Join-Path $root "dist\release\JARVIS-Setup-$Version.exe")
    )
}
$missing = @($files | Where-Object { -not (Test-Path $_) })
if ($missing.Count -gt 0) { throw ("File not found: " + ($missing -join ', ') + '. Run windows\package.ps1 first.') }

$stamp = if ($env:JARVIS_TIMESTAMP_URL) { $env:JARVIS_TIMESTAMP_URL } else { 'http://timestamp.digicert.com' }
$certArgs = @()
if ($env:JARVIS_SIGN_CERT) {
    if (-not (Test-Path $env:JARVIS_SIGN_CERT)) { throw 'JARVIS_SIGN_CERT points to a file that does not exist.' }
    $certArgs = @('/f', $env:JARVIS_SIGN_CERT)
    if ($env:JARVIS_SIGN_PASSWORD) { $certArgs += @('/p', $env:JARVIS_SIGN_PASSWORD) }
} elseif ($env:JARVIS_SIGN_THUMB) {
    $certArgs = @('/sha1', $env:JARVIS_SIGN_THUMB)
} elseif ($env:JARVIS_SIGN_SUBJECT) {
    $certArgs = @('/n', $env:JARVIS_SIGN_SUBJECT)
} else {
    throw 'No signing certificate is set. Buy or obtain a code-signing certificate, then set JARVIS_SIGN_CERT (+ JARVIS_SIGN_PASSWORD) or JARVIS_SIGN_THUMB or JARVIS_SIGN_SUBJECT for this terminal. The installer stays unsigned until then.'
}

foreach ($file in $files) {
    Write-Host "Signing $file ..."
    & $signtoolExe sign /fd SHA256 /tr $stamp /td SHA256 @certArgs $file
    if ($LASTEXITCODE) { throw "signtool sign failed for $file. Check the certificate and timestamp URL." }
    & $signtoolExe verify /pa /v $file
    if ($LASTEXITCODE) { throw "Signature check failed for $file." }
}

Write-Host "Signed and verified: $($files -join ', ')"
