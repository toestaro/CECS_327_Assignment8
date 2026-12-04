<#
.SYNOPSIS
    Starts server.py and client.py in their own PowerShell windows, answering their
    IP/port prompts from a JSON config so only the queries need to be typed.
.PARAMETER ConfigPath
    JSON file with "IP address" and "port". Defaults to local-run.json next to this script.
.PARAMETER ServerTimeoutSeconds
    How long to wait for the server to start listening before giving up.
.EXAMPLE
    .\Start-LocalRun.ps1
.EXAMPLE
    .\Start-LocalRun.ps1 -ConfigPath .\other.json
#>
[CmdletBinding()]
param(
    [string]$ConfigPath = (Join-Path $PSScriptRoot 'local-run.json'),
    [int]$ServerTimeoutSeconds = 30
)

$ErrorActionPreference = 'Stop'

$config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
$ip = [string]$config.'IP address'
$port = 0

$parsedIp = $null
if (-not [System.Net.IPAddress]::TryParse($ip, [ref]$parsedIp) -or
    $parsedIp.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) {
    throw "Config '$ConfigPath': 'IP address' must be an IPv4 address, got '$ip'."
}
if (-not [int]::TryParse([string]$config.port, [ref]$port) -or $port -lt 1 -or $port -gt 65535) {
    throw "Config '$ConfigPath': 'port' must be an integer from 1 to 65535, got '$($config.port)'."
}

function Find-ProjectPython {
    $ErrorActionPreference = 'Continue'
    $candidates = @(Get-Command python -All -CommandType Application -ErrorAction SilentlyContinue |
        ForEach-Object { , @($_.Source) })
    $candidates += @(Get-Command py -All -CommandType Application -ErrorAction SilentlyContinue |
        ForEach-Object { , @($_.Source, '-3') })
    $candidates += @(Get-ChildItem -Path 'HKCU:\Software\Python\PythonCore', 'HKLM:\Software\Python\PythonCore',
            'HKLM:\Software\WOW6432Node\Python\PythonCore' -ErrorAction SilentlyContinue |
        Sort-Object { [version]($_.PSChildName -replace '[^\d.].*$') } -Descending |
        ForEach-Object { (Get-ItemProperty -LiteralPath "$($_.PSPath)\InstallPath" -ErrorAction SilentlyContinue).ExecutablePath } |
        Where-Object { $_ -and (Test-Path -LiteralPath $_) } |
        ForEach-Object { , @($_) })

    $tried = @()
    foreach ($candidate in $candidates) {
        $exe, $prefixArgs = $candidate
        try {
            $output = $null | & $exe @prefixArgs -c 'import sys, psycopg2, dotenv, tzdata; print(sys.executable)' 2>$null
        } catch {
            $output = $null
        }
        $resolved = @($output)[-1]
        if ($LASTEXITCODE -eq 0 -and $resolved -and (Test-Path -LiteralPath $resolved)) {
            return $resolved
        }
        $tried += "$exe $prefixArgs".Trim()
    }

    $triedText = if ($tried) { $tried -join "`n  " } else { '(no python/py on PATH and no registered Python installs)' }
    throw "No Python found could import psycopg2, dotenv and tzdata. Tried:`n  $triedText`nInstall them with 'pip install psycopg2-binary python-dotenv tzdata' using one of the Pythons above."
}

$python = Find-ProjectPython
Write-Host "Using Python: $python"

function Test-PortListening([int]$Port) {
    [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

if (Test-PortListening $port) {
    throw "Port $port is already in use. Close the old server window or pick another port in '$ConfigPath'."
}

$inputShim = @'
import builtins, runpy, sys
script, answers = sys.argv[1], iter(sys.argv[2:])
real_input = builtins.input
def fed_input(prompt=''):
    answer = next(answers, None)
    if answer is None:
        return real_input(prompt)
    print(prompt + answer)
    return answer
builtins.input = fed_input
sys.argv = [script]
runpy.run_path(script, run_name='__main__')
'@

function Start-PythonWindow([string]$Title, [string]$Script, [string[]]$Answers) {
    $answerArgs = ($Answers | ForEach-Object { "'$_'" }) -join ' '
    $command = @"
`$Host.UI.RawUI.WindowTitle = '$Title'
`$shim = @'
$inputShim
'@
& '$python' -c `$shim '$Script' $answerArgs
"@
    $encoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($command))
    Start-Process -FilePath 'powershell.exe' -WorkingDirectory $PSScriptRoot `
        -ArgumentList '-NoExit', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $encoded
}

Start-PythonWindow -Title "Server :$port" -Script 'server.py' -Answers @("$port")

Write-Host "Waiting for server to listen on port $port..."
$deadline = (Get-Date).AddSeconds($ServerTimeoutSeconds)
while (-not (Test-PortListening $port)) {
    if ((Get-Date) -gt $deadline) {
        throw "Server did not start listening on port $port within $ServerTimeoutSeconds s. Check the server window for errors."
    }
    Start-Sleep -Milliseconds 500
}

Start-PythonWindow -Title "Client -> ${ip}:$port" -Script 'client.py' -Answers @($ip, "$port")
Write-Host "Server and client started ($ip`:$port)."
