<#
    UsageMonitor - build script.

    Run locally, it builds a DEVELOPMENT executable:
        powershell -ExecutionPolicy Bypass -File build.ps1

    The version is read from core/__init__.py (APP_VERSION) and never changed
    here. A dev build is marked everywhere it shows:
      - file name        exec/UsageMonitor-v<version>-dev-<commit>[-dirty].exe
      - in the app       "v<version>-dev+<commit>" in the footer (highlighted),
                         in the window title (plus "[DEV]") and in reports
      - file properties  "(DEV build)" description, pre-release flag, commit
    "dirty" means the working tree had uncommitted changes to tracked files.

    Release executables are built only by GitHub Actions
    (.github/workflows/release.yml), which runs this script with -Release.

    -Release       release build (plain version, no dev marks). Refused outside
                   GitHub Actions and on a dirty tree.
#>

param(
    [switch]$Release
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$utf8 = [Text.UTF8Encoding]::new($false)

function Write-Step($msg) { Write-Host "`n== $msg ==" -ForegroundColor Cyan }

# git writes to stderr on "not a repository"; under Windows PowerShell 5.1 with
# ErrorActionPreference=Stop that would abort the script, so isolate it.
function Invoke-Git {
    param([Parameter(ValueFromRemainingArguments)][string[]]$GitArgs)
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { return $null }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & git @GitArgs 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        return $out
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $prev
    }
}

# pip and PyInstaller log to stderr; same Windows PowerShell 5.1 problem as
# above when the output is redirected. Only the exit code decides.
# A plain function on purpose: no param() block, so "-m" reaches python via $args
# instead of being parsed as a PowerShell parameter.
function Invoke-Python {
    $pyArgs = $args
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & python @pyArgs 2>&1 | ForEach-Object { "$_" } | Out-Host
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
}

# Values for later workflow steps (no-op outside GitHub Actions).
function Set-ActionOutput($name, $value) {
    if ($env:GITHUB_OUTPUT) {
        [IO.File]::AppendAllText($env:GITHUB_OUTPUT, "$name=$value`n", $utf8)
    }
}

# --- channel ---
$channel = if ($Release) { "release" } else { "dev" }
if ($Release -and $env:GITHUB_ACTIONS -ne "true") {
    Write-Error ("Release builds are made by GitHub Actions only: push the tag v<version> " +
                 "(see README). Run build.ps1 without -Release for a dev build.")
}

# --- version from core/__init__.py ---
$initText = [IO.File]::ReadAllText((Join-Path $PSScriptRoot "core\__init__.py"), $utf8)
if ($initText -notmatch '(?m)^APP_VERSION\s*=\s*"(\d+\.\d+\.\d+)"') {
    Write-Error "APP_VERSION in core/__init__.py is missing or not x.y.z."
}
$Version = $Matches[1]

# --- commit / dirty state ---
$commit = Invoke-Git rev-parse --short=7 HEAD
if (-not $commit) { $commit = "nogit" }
$dirty = $false
if ($commit -ne "nogit") {
    $status = Invoke-Git status --porcelain --untracked-files=no
    if ($status) { $dirty = $true }
}
if ($Release -and ($dirty -or $commit -eq "nogit")) {
    Write-Error "A release build needs a clean git checkout (commit=$commit, dirty=$dirty)."
}

if ($Release) {
    $buildId        = $commit
    $displayVersion = $Version
    # <name>-<X.Y.Z>-<platform>.<ext>: the maznet.pl update server maps release
    # files to platforms by this name. Release builds run on windows-latest (x64).
    $exeName        = "UsageMonitor-$Version-windows-x86_64.exe"
} else {
    $buildId        = if ($dirty) { "$commit.dirty" } else { $commit }
    $displayVersion = "$Version-dev+$buildId"
    $exeName        = "UsageMonitor-v$Version-dev-$($buildId.Replace('.', '-')).exe"
}

$color = if ($Release) { "Green" } else { "Yellow" }
Write-Host "UsageMonitor build - $channel v$displayVersion" -ForegroundColor $color
if ($dirty) { Write-Host "Working tree has uncommitted changes (marked as .dirty)." -ForegroundColor Yellow }

# --- python check ---
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Error "Python not found on PATH."
}

$buildInfo   = Join-Path $PSScriptRoot "core\_build_info.py"
$versionFile = Join-Path $PSScriptRoot "version_info.txt"
$keepDist    = $false

try {
    # --- dependencies ---
    Write-Step "Installing dependencies"
    if ((Invoke-Python -m pip install --disable-pip-version-check -r requirements.txt) -ne 0) {
        Write-Error "pip install (requirements) failed."
    }
    if ((Invoke-Python -m pip install --disable-pip-version-check -r requirements-build.txt) -ne 0) {
        Write-Error "pip install (build tools) failed."
    }

    # --- build stamp read by core/__init__.py (removed again in finally) ---
    Write-Step "Stamping build ($channel, $buildId)"
    $stamp = @"
# Generated by build.ps1 for the duration of a build - do not edit or commit.
APP_CHANNEL = "$channel"
APP_BUILD = "$buildId"
"@
    [IO.File]::WriteAllText($buildInfo, $stamp + "`n", $utf8)

    # --- Windows version resource ---
    $p  = $Version.Split('.')
    $vv = "$($p[0]), $($p[1]), $($p[2]), 0"
    if ($Release) {
        $flags       = "0x0"
        $description = "UsageMonitor - CPU/RAM usage monitor"
        $comments    = "Release build from commit $commit"
    } else {
        $flags       = "0x2"   # VS_FF_PRERELEASE
        $description = "UsageMonitor - CPU/RAM usage monitor (DEV build)"
        $comments    = "Development build from commit $buildId - not an official release"
    }
    $versionInfo = @"
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=($vv),
    prodvers=($vv),
    mask=0x3f, flags=$flags, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('040904B0', [
        StringStruct('CompanyName', 'MAZNET Mateusz Mazur'),
        StringStruct('FileDescription', '$description'),
        StringStruct('FileVersion', '$displayVersion'),
        StringStruct('InternalName', 'UsageMonitor'),
        StringStruct('LegalCopyright', '(c) 2026 Mateusz Mazur'),
        StringStruct('OriginalFilename', 'UsageMonitor.exe'),
        StringStruct('ProductName', 'UsageMonitor'),
        StringStruct('ProductVersion', '$displayVersion'),
        StringStruct('Comments', '$comments')
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"@
    [IO.File]::WriteAllText($versionFile, $versionInfo, $utf8)

    # --- build ---
    Write-Step "Running PyInstaller"
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue build, dist
    if ((Invoke-Python -m PyInstaller --noconfirm --clean UsageMonitor.spec) -ne 0) {
        Write-Error "PyInstaller build failed."
    }

    $exe = "dist\UsageMonitor.exe"
    if (-not (Test-Path $exe)) { Write-Error "Build output not found: $exe" }

    # --- move exe to exec/ ---
    Write-Step "Moving executable"
    $execDir = Join-Path $PSScriptRoot "exec"
    New-Item -ItemType Directory -Force -Path $execDir | Out-Null
    $target = Join-Path $execDir $exeName
    # Move-Item -Force still refuses an existing target here, so clear it first
    # (rebuilding the same commit must not fail). A running instance holds a
    # lock on its own .exe - say so plainly instead of failing on Remove-Item.
    if (Test-Path $target) {
        $running = Get-Process -ErrorAction SilentlyContinue |
            Where-Object { $_.Path -eq $target }
        if ($running) {
            $keepDist = $true
            Write-Error "$exeName is running (PID $($running.Id -join ', ')). Close it and run the build again; the new build is waiting in dist\UsageMonitor.exe."
        }
        Remove-Item -Path $target -Force
    }
    Move-Item -Path $exe -Destination $target -Force

    $sizeMB = [math]::Round((Get-Item $target).Length / 1MB, 1)
    Write-Host "$exeName - $sizeMB MB" -ForegroundColor $color
    if ($sizeMB -gt 40) {
        Write-Host ("The .exe is much larger than the expected ~13 MB. Check the build machine " +
                    "for PyQt / PySide / cefpython3 - pywebview pulls them in as backends.") -ForegroundColor Yellow
    }

    Set-ActionOutput "exe" $target
    Set-ActionOutput "name" $exeName
    Set-ActionOutput "version" $displayVersion
    if ($env:GITHUB_STEP_SUMMARY) {
        $summary = "### UsageMonitor $channel build`n`n| | |`n|---|---|`n| File | ``$exeName`` |`n| Version | ``$displayVersion`` |`n| Size | $sizeMB MB |`n| Commit | ``$commit`` |`n"
        [IO.File]::AppendAllText($env:GITHUB_STEP_SUMMARY, $summary, $utf8)
    }
} finally {
    # --- cleanup: build stamp + PyInstaller junk, even when the build failed ---
    Write-Step "Cleaning up"
    Remove-Item -Force -ErrorAction SilentlyContinue $buildInfo, $versionFile
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue build
    if (-not $keepDist) { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue dist }
    Get-ChildItem -Path $PSScriptRoot -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host "`nDone -> $target" -ForegroundColor $color
