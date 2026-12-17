# Windows lane for claude-runner (Windows PowerShell 5.1). bin/lane.py runs this through WSL interop with
# -EncodedCommand, after setting these variables ahead of this text:
#   $Mode            'check' or 'evidence'
#   $Project         folder name for this project, e.g. sgalland-runner-sandbox
#   $Url             the project's GitHub URL; Windows git's own login is used
#   $Base            the commit the patch applies to (it is on GitHub)
#   $Task            task id, used in file names
#   $TimeoutMinutes  limit for the gate or the evidence script
#   $KeepBuilds      runnable builds kept per project
#   $MaxBuildsGB     size cap for those builds
#   $LaneTest        tests only (PowerShell on Linux): skip Visual Studio, run scripts with this PowerShell
# Standard input carries a git patch (git diff --binary) against $Base: the task's changes.
# check:    apply the patch to a clean clone, run tools\ci\check.ps1 as it is at $Base (a task cannot change the
#           gate), keep what the gate put in $env:RUNNER_LANE_OUT as a runnable build.
# evidence: apply the patch, run .runner\evidence.ps1 as it is at $Base with an output folder.
# The last line printed is 'RUNNER-LANE-RESULT <base64 of UTF-8 JSON>'; everything before it is log.
$ErrorActionPreference = 'Stop'
$Root = Join-Path $env:USERPROFILE 'runner-lane'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$result = [ordered]@{ status = 'error'; message = ''; mode = $Mode; task = $Task; base = $Base; seconds = 0 }
$started = Get-Date
$env:GIT_TERMINAL_PROMPT = '0'
$env:GCM_INTERACTIVE = 'never'
$onWindows = $env:OS -eq 'Windows_NT'
if ($onWindows) {
    # WSL hands Windows programs the PATH from when WSL started; read the current one instead.
    $env:Path = ([Environment]::GetEnvironmentVariable('Path','Machine'), [Environment]::GetEnvironmentVariable('Path','User') | Where-Object { $_ }) -join ';'
}

function Finish {
    $result.seconds = [int]((Get-Date) - $started).TotalSeconds
    if ($script:LogFile -and (Test-Path -LiteralPath $script:LogFile)) {
        $result.log = $script:LogFile
        $result.log_tail = ((Get-Content -LiteralPath $script:LogFile -Tail 80) -join "`n")
    }
    $json = $result | ConvertTo-Json -Depth 4 -Compress
    [Console]::Out.WriteLine('RUNNER-LANE-RESULT ' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json)))
    exit 0
}

function Write-Log([string]$text) {
    Add-Content -LiteralPath $script:LogFile -Value $text -Encoding UTF8
}

function Quote-Arg([string]$a) {
    if ($a -match '[\s"]') { return '"' + $a.Replace('"', '\"') + '"' }
    return $a
}

# Runs a program with its output appended to the log. Returns the exit code, or -1 on timeout (the whole
# process tree is ended).
function Invoke-Logged([string]$File, [string[]]$Arguments, [string]$Dir, [int]$TimeoutSec = 0) {
    $out = [IO.Path]::GetTempFileName()
    $err = [IO.Path]::GetTempFileName()
    $line = ($Arguments | ForEach-Object { Quote-Arg $_ }) -join ' '
    Write-Log "> $File $line"
    $start = @{ FilePath = $File; WorkingDirectory = $Dir; NoNewWindow = $true; PassThru = $true
        RedirectStandardOutput = $out; RedirectStandardError = $err }
    if ($line) { $start.ArgumentList = $line }
    $p = Start-Process @start
    $null = $p.Handle  # without this, Windows PowerShell 5.1 can lose the exit code
    $limit = -1
    if ($TimeoutSec -gt 0) { $limit = $TimeoutSec * 1000 }
    $done = $p.WaitForExit($limit)
    if (-not $done) {
        if ($onWindows) { & taskkill.exe /T /F /PID $p.Id | Out-Null } else { Stop-Process -Id $p.Id -Force }
        $p.WaitForExit()
        Write-Log "(stopped after $TimeoutSec s)"
    }
    foreach ($f in @($out, $err)) {
        $text = Get-Content -LiteralPath $f -Raw -ErrorAction SilentlyContinue
        if ($text) { Add-Content -LiteralPath $script:LogFile -Value $text -Encoding UTF8 }
        Remove-Item -LiteralPath $f -ErrorAction SilentlyContinue
    }
    if (-not $done) { return -1 }
    return $p.ExitCode
}

function Invoke-Git([string[]]$GitArgs, [string]$Dir) {
    $code = Invoke-Logged 'git' $GitArgs $Dir 900
    if ($code -ne 0) { throw "git $($GitArgs -join ' ') failed (exit $code); see the log" }
}

# The x64 C++ build environment of the newest Visual Studio (cl, link, cmake, ninja on PATH).
function Import-VsEnvironment {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (-not (Test-Path -LiteralPath $vswhere)) { throw 'vswhere.exe not found; is Visual Studio installed?' }
    $vs = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if (-not $vs) { throw 'no Visual Studio with the x64 C++ tools found' }
    $vcvars = Join-Path $vs 'VC\Auxiliary\Build\vcvars64.bat'
    $lines = & cmd.exe /c "call `"$vcvars`" >nul 2>&1 && set"
    foreach ($l in $lines) {
        if ($l -match '^([^=]+)=(.*)$') { Set-Item -LiteralPath "env:$($matches[1])" -Value $matches[2] }
    }
    if (-not $env:VCToolsInstallDir) { throw "vcvars64.bat did not set up the C++ tools ($vcvars)" }
    $result.visual_studio = $vs
}

function Remove-Junction([string]$path) {
    if ($onWindows -and (Test-Path -LiteralPath $path)) { & cmd.exe /c "rmdir `"$path`"" | Out-Null }
}

# Keeps the newest $KeepBuilds builds and stays under $MaxBuildsGB; 'latest' points at the newest.
function Save-Build([string]$pending) {
    $dir = Join-Path $Root "builds/$Project"
    $name = "$stamp-$Task-$($Base.Substring(0, 7))"
    $dest = Join-Path $dir $name
    Move-Item -LiteralPath $pending -Destination $dest
    $latest = Join-Path $dir 'latest'
    Remove-Junction $latest
    if ($onWindows) { New-Item -ItemType Junction -Path $latest -Target $dest | Out-Null }
    Set-Content -LiteralPath (Join-Path $dir 'latest.txt') -Value $dest -Encoding UTF8
    $builds = @(Get-ChildItem -LiteralPath $dir -Directory | Where-Object { $_.Name -notin @('latest', 'pending') } | Sort-Object Name -Descending)
    $keep = [Math]::Max(1, $KeepBuilds)
    $total = 0
    $inUse = @()
    for ($i = 0; $i -lt $builds.Count; $i++) {
        $size = (Get-ChildItem -LiteralPath $builds[$i].FullName -Recurse -File | Measure-Object Length -Sum).Sum
        $total += [double]$size
        if ($i -ge $keep -or ($i -gt 0 -and $total -gt $MaxBuildsGB * 1GB)) {
            # An old build can't be deleted while someone is running its celadon.exe. The lane itself passed, so
            # keep going: remove what can be removed and say which folder stayed (the next lane tries again).
            Remove-Item -LiteralPath $builds[$i].FullName -Recurse -Force -ErrorAction SilentlyContinue
            if (Test-Path -LiteralPath $builds[$i].FullName) { $inUse += $builds[$i].Name }
        }
    }
    if ($inUse.Count -gt 0) { $result.message = "old build(s) still in use, not fully deleted: $($inUse -join ', ')" }
    $result.build = $dest
    $result.build_latest = $latest
}

function Remove-Old([string]$dir, [int]$keep) {
    if (-not (Test-Path -LiteralPath $dir)) { return }
    Get-ChildItem -LiteralPath $dir | Sort-Object Name -Descending | Select-Object -Skip $keep |
        Remove-Item -Recurse -Force
}

try {
    foreach ($d in @('src', 'logs', 'patches', 'builds', 'evidence')) {
        New-Item -ItemType Directory -Force -Path (Join-Path $Root "$d/$Project") | Out-Null
    }
    $script:LogFile = Join-Path $Root "logs/$Project/$stamp-$Task-$Mode.log"
    Set-Content -LiteralPath $script:LogFile -Value "lane $Mode for $Project $Task at $Base" -Encoding UTF8
    Remove-Old (Join-Path $Root "logs/$Project") 40

    $patch = Join-Path $Root "patches/$Project/$stamp-$Task.patch"
    $in = [Console]::OpenStandardInput()
    $fs = [IO.File]::Create($patch)
    try { $in.CopyTo($fs) } finally { $fs.Close() }
    Remove-Old (Join-Path $Root "patches/$Project") 20

    if (-not $LaneTest) { Import-VsEnvironment }
    if (-not (Get-Command git -CommandType Application -ErrorAction SilentlyContinue)) { throw 'git is not on PATH' }

    # A clone of our own, kept between runs so builds are incremental. Line endings stay as in the
    # repository (core.autocrlf off), so the patch from Linux applies.
    $src = Join-Path $Root "src/$Project"
    if (-not (Test-Path -LiteralPath (Join-Path $src '.git'))) {
        Invoke-Git @('clone', '-q', '-c', 'core.autocrlf=false', $Url, $src) $Root
    }
    Invoke-Git @('config', 'core.autocrlf', 'false') $src
    Invoke-Git @('fetch', '-q', 'origin') $src
    Invoke-Git @('checkout', '-q', '--force', '--detach', $Base) $src
    Invoke-Git @('clean', '-fdq') $src  # untracked files go; ignored build folders stay
    if ((Get-Item -LiteralPath $patch).Length -gt 0) {
        Invoke-Git @('apply', '--whitespace=nowarn', $patch) $src
    }

    if ($Mode -eq 'check') { $gate = 'tools/ci/check.ps1' } else { $gate = '.runner/evidence.ps1' }
    if ((Invoke-Logged 'git' @('cat-file', '-e', "$($Base):$gate") $src 60) -ne 0) {
        $result.status = 'skipped'
        $result.message = "$gate does not exist at $($Base.Substring(0, 7))"
        Finish
    }
    Invoke-Git @('checkout', '-q', $Base, '--', $gate) $src

    if ($LaneTest) { $ps = $LaneTest } else { $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe' }
    $runArgs = @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', $gate)
    if ($Mode -eq 'check') {
        $pending = Join-Path $Root "builds/$Project/pending"
        if (Test-Path -LiteralPath $pending) { Remove-Item -LiteralPath $pending -Recurse -Force }
        New-Item -ItemType Directory -Path $pending | Out-Null
        $env:RUNNER_LANE_OUT = $pending
        $code = Invoke-Logged $ps $runArgs $src ($TimeoutMinutes * 60)
        $result.exit_code = $code
        if ($code -eq 0) { $result.status = 'passed' } elseif ($code -eq -1) { $result.status = 'timeout' } else { $result.status = 'failed' }
        if ($code -eq 0 -and @(Get-ChildItem -LiteralPath $pending).Count -gt 0) {
            Save-Build $pending
        } else {
            Remove-Item -LiteralPath $pending -Recurse -Force
        }
    } else {
        $out = Join-Path $Root "evidence/$Project/$stamp"
        New-Item -ItemType Directory -Path $out | Out-Null
        Remove-Old (Join-Path $Root "evidence/$Project") 5
        $code = Invoke-Logged $ps ($runArgs + @($out)) $src ($TimeoutMinutes * 60)
        $result.exit_code = $code
        $result.evidence_dir = $out
        if ($code -eq 0) { $result.status = 'passed' } else { $result.status = 'failed' }
    }
} catch {
    $result.status = 'error'
    $result.message = $_.Exception.Message
    if ($script:LogFile) { Write-Log "ERROR: $($_.Exception.Message)" }
}
Finish
