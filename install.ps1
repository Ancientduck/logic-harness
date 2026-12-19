# =====================================================================
#  LOGIC crash-proof installer  (pure PowerShell)
#  - Installs LOGIC on a normal drive: the first fixed, non-USB drive that
#    is not the Windows drive (D:, E:, ...) if one exists, otherwise under
#    your user profile. You can type any other folder. Never System32.
#  - First clones https://github.com/Ancientduck/logic-harness if needed
#  - Installs uv (fast Python manager) into <LOGIC>\uv and uses it to download
#    LOGIC's OWN private Python 3.13 into <LOGIC>\python. Any Python already
#    on the PC (old OR brand new) is never touched, and nothing is added to
#    PATH or the registry for it, so it can never break LOGIC's dependencies.
#  - Python packages are installed with uv (parallel, NO cache kept on disk),
#    wheel-only (--no-build), so a C compiler is never needed. If uv fails
#    the installer falls back to pip automatically.
#  - Prefers requirements.lock (exact pinned versions) over requirements.txt
#  - Installs Everything + its es.exe command-line tool (same folder, on PATH)
#  - Python packages can be installed fully offline: put .whl files in a
#    "wheels" folder inside the LOGIC folder (npm/winget still
#    need internet).
#  - Never installs a browser (no Chrome / Chromium / Playwright browsers).
#  - Checks before every install and skips whatever is already present
#    (Git, Node/npm, 9Router, Everything, es.exe, uv, private Python).
#  - Creates the 'logic' terminal command right after the Python packages,
#    so it exists even if a later step (9Router / Everything) fails.
#  - Start LOGIC afterwards by typing  logic  in a NEW terminal, or run
#    start_logic.bat (it ships in the repo).
#
#  Usage:
#    Right-click -> Run with PowerShell
#    OR open PowerShell and run:  .\install.ps1
#    OR choose the folder yourself:  .\install.ps1 -InstallDir D:\logic-harness
# =====================================================================
param(
    [string]$InstallerPath = '',
    [string]$InstallDir    = '',
    [switch]$Elevated
)

$ErrorActionPreference = 'Stop'
$ProgressPreference   = 'SilentlyContinue'

# Never download a browser, and never keep package caches on disk.
$env:PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD = '1'
$env:PUPPETEER_SKIP_DOWNLOAD          = '1'
$env:PUPPETEER_SKIP_CHROMIUM_DOWNLOAD = '1'
$env:UV_NO_CACHE                      = '1'

# --- Bundled Python via uv (astral-sh) -------------------------------
# uv downloads a standalone CPython (python-build-standalone) into the LOGIC folder.
# '3.13' = newest 3.13.x that uv knows. Use an exact version such as '3.13.12' to pin it.
$PY_VERSION     = '3.13'
$UV_INSTALL_URL = 'https://astral.sh/uv/install.ps1'
$UV_DIR = $null   # set once the LOGIC folder is known (<LOGIC>\uv)
$PY_DIR = $null   # set once the LOGIC folder is known (<LOGIC>\python)

# --- Pinned es.exe (Everything command-line interface, voidtools) ----
$ES_VER = '1.1.0.27'
$ES_URL = "https://www.voidtools.com/ES-$ES_VER.x64.zip"
$ES_SHA = '16058CCAA225D2B40BF2FC67ACF64FD2D928A4BA485DEF7277885D66B6DC8A6A'

# ----------------------------------------------------------------------
# Helper functions
# ----------------------------------------------------------------------
function Write-Section([string]$Text) {
    Write-Host ''
    Write-Host "=== $Text ===" -ForegroundColor Cyan
}

function Test-IsAdmin {
    $identity  = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Add-UserPath([string]$Directory) {
    # Appends $Directory to the USER Path without flattening existing %VAR% entries.
    if (-not $Directory -or -not (Test-Path -LiteralPath $Directory)) { return }
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
    try {
        $existing = [string]$key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $parts = @($existing -split ';' | Where-Object { $_ })
        $want  = [Environment]::ExpandEnvironmentVariables($Directory).TrimEnd('\')
        $has   = $parts | Where-Object { [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\') -ieq $want }
        if (-not $has) {
            $newPath = (@($parts) + $Directory) -join ';'
            $key.SetValue('Path', $newPath, [Microsoft.Win32.RegistryValueKind]::ExpandString)
            # Setting + clearing a throw-away variable makes Windows broadcast the environment change.
            [Environment]::SetEnvironmentVariable('LOGIC_PATH_REFRESH', '1', 'User')
            [Environment]::SetEnvironmentVariable('LOGIC_PATH_REFRESH', $null, 'User')
            Write-Host "Added to your user PATH: $Directory" -ForegroundColor Green
        }
    } finally {
        $key.Close()
    }
}

function Get-PyVer([string]$Exe, [string[]]$Prefix = @()) {
    # Returns e.g. "3.13.18" or $null. Never throws.
    try {
        $out = & $Exe @Prefix -c "import sys;print('%d.%d.%d'%sys.version_info[:3])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out -match '^\d+\.\d+\.\d+$') { return $out.Trim() }
    } catch { }
    return $null
}

function Test-FileSha256([string]$Path, [string]$ExpectedUpper) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    $h = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
    return ($h -eq $ExpectedUpper)
}

function Invoke-Download([string]$Url, [string]$Dest, [string]$Label = 'file') {
    # Tries curl.exe (ships with Win10+) then Invoke-WebRequest, 3 rounds.
    for ($i = 1; $i -le 3; $i++) {
        try {
            Write-Host "Downloading $Label (attempt $i/3)..." -ForegroundColor Gray
            $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
            if ($curl) {
                & $curl.Source -L --fail --retry 2 --connect-timeout 20 -o $Dest $Url
                if ($LASTEXITCODE -eq 0 -and (Test-Path $Dest)) { return $true }
            }
            Invoke-WebRequest -Uri $Url -OutFile $Dest -UseBasicParsing -TimeoutSec 300
            if (Test-Path $Dest) { return $true }
        } catch {
            Write-Host "Download attempt $i failed: $($_.Exception.Message)" -ForegroundColor Yellow
            Start-Sleep -Seconds 2
        }
    }
    return $false
}

function Get-UvExe {
    if (-not $UV_DIR -or -not (Test-Path -LiteralPath $UV_DIR)) { return $null }
    $f = Get-ChildItem -LiteralPath $UV_DIR -Filter 'uv.exe' -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($f) { return $f.FullName }
    return $null
}

function Find-BundledPython {
    # Newest python.exe that uv placed under <LOGIC>\python\cpython-3.13*, or $null.
    if (-not $PY_DIR -or -not (Test-Path -LiteralPath $PY_DIR)) { return $null }
    $dirs = @(Get-ChildItem -LiteralPath $PY_DIR -Directory -Filter 'cpython-3.13*' -ErrorAction SilentlyContinue |
              Sort-Object -Property @{ Expression = { if ($_.Name -match 'cpython-(\d+\.\d+\.\d+)') { [version]$Matches[1] } else { [version]'0.0.0' } }; Descending = $true })
    foreach ($d in $dirs) {
        $exe = Join-Path $d.FullName 'python.exe'
        if (Test-Path -LiteralPath $exe -PathType Leaf) { return $exe }
    }
    return $null
}

function Install-Uv {
    $uv = Get-UvExe
    if ($uv) {
        Write-Host "Reusing uv: $uv" -ForegroundColor Green
        return $uv
    }
    Write-Host 'Installing uv (fast Python manager) into the LOGIC folder...' -ForegroundColor Gray
    New-Item -ItemType Directory -Path $UV_DIR -Force | Out-Null
    $env:UV_INSTALL_DIR           = $UV_DIR
    $env:INSTALLER_NO_MODIFY_PATH = '1'   # never touch the user's PATH
    $env:UV_NO_MODIFY_PATH        = '1'

    # Run uv's own installer in a child PowerShell so its exit/errors cannot stop this script.
    $hostExe = (Get-Process -Id $PID).Path
    if (-not $hostExe -or -not (Test-Path -LiteralPath $hostExe)) { $hostExe = "$PSHOME\powershell.exe" }
    $cmd = "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; irm '$UV_INSTALL_URL' | iex"
    for ($i = 1; $i -le 3; $i++) {
        try { & $hostExe -NoProfile -ExecutionPolicy Bypass -Command $cmd | Out-Host } catch { }
        $uv = Get-UvExe
        if ($uv) { break }
        Write-Host "uv install attempt $i/3 failed." -ForegroundColor Yellow
        Start-Sleep -Seconds 2
    }
    if (-not $uv) {
        throw 'Could not install uv. Check the internet connection (astral.sh and github.com must be reachable) and rerun.'
    }
    Write-Host "uv ready: $uv" -ForegroundColor Green
    return $uv
}

function Get-EmbeddedPython {
    # 1) Reuse an already-installed bundled Python
    $rt = Find-BundledPython
    if ($rt) {
        $v = Get-PyVer $rt
        if ($v -like '3.13.*') {
            Write-Host "Reusing LOGIC's bundled Python ${v}: $rt" -ForegroundColor Green
            return $rt
        }
        Write-Host "Existing bundled Python is $v - reinstalling 3.13." -ForegroundColor Yellow
        Remove-Item -LiteralPath $PY_DIR -Recurse -Force -ErrorAction SilentlyContinue
    }

    # 2) uv, then the standalone Python inside <LOGIC>\python
    $uv = Install-Uv
    New-Item -ItemType Directory -Path $PY_DIR -Force | Out-Null
    $env:UV_PYTHON_INSTALL_DIR      = $PY_DIR
    $env:UV_PYTHON_INSTALL_BIN      = '0'   # no python.exe shims in the user's profile
    $env:UV_PYTHON_INSTALL_REGISTRY = '0'   # no Windows registry entries
    Write-Host "Installing Python $PY_VERSION with uv into $PY_DIR ..." -ForegroundColor Gray
    & $uv python install $PY_VERSION | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw 'uv could not download Python. Check the internet connection (github.com must be reachable) and rerun.'
    }
    $rt = Find-BundledPython
    if (-not $rt) { throw "uv finished but python.exe was not found under $PY_DIR." }
    $v = Get-PyVer $rt
    if ($v -notlike '3.13.*') { throw "Bundled Python check failed (found Python $v)." }
    Write-Host "Bundled Python $v ready: $rt" -ForegroundColor Green
    return $rt
}

function Initialize-BundledPython([string]$PythonExe) {
    # uv marks its Pythons "externally managed", which makes plain 'pip install' fail.
    # LOGIC (and you) run plain pip install, so remove the marker from THIS private copy only.
    $pyHome = Split-Path -Parent $PythonExe
    Get-ChildItem -LiteralPath $pyHome -Recurse -Depth 2 -Filter 'EXTERNALLY-MANAGED' -File -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue

    # Make sure pip exists, so a plain 'pip install' works later.
    $pipOk = $false
    try { & $PythonExe -m pip --version *> $null; $pipOk = ($LASTEXITCODE -eq 0) } catch { }
    if (-not $pipOk) {
        Write-Host 'pip not found in the bundled Python - installing it with ensurepip...' -ForegroundColor Yellow
        & $PythonExe -m ensurepip --upgrade | Out-Host
        if ($LASTEXITCODE -ne 0) { Write-Host 'ensurepip failed - uv will still install the packages.' -ForegroundColor Yellow }
    }
}

function Refresh-Path {
    # Re-reads PATH from the registry so freshly installed software (Node, winget
    # installs...) works in THIS session - no PC restart needed. Removes duplicates.
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user    = [Environment]::GetEnvironmentVariable('Path', 'User')
    $extras  = @("$env:ProgramFiles\nodejs", "$env:APPDATA\npm")
    $all     = @((@($machine, $user, $env:Path) -join ';') -split ';') + $extras
    $seen    = @{}
    $keep    = New-Object System.Collections.Generic.List[string]
    foreach ($p in $all) {
        $p = "$p".Trim()
        if (-not $p) { continue }
        $k = $p.TrimEnd('\').ToLowerInvariant()
        if ($seen.ContainsKey($k)) { continue }
        if (($extras -contains $p) -and -not (Test-Path -LiteralPath $p)) { continue }
        $seen[$k] = $true
        $keep.Add($p)
    }
    $env:Path = $keep -join ';'
}

function Exit-Installer([int]$Code) {
    # In an elevated window that would vanish on exit, wait so errors can be read.
    if ($Elevated) {
        Write-Host ''
        Read-Host 'Press ENTER to close this window' | Out-Null
    }
    exit $Code
}

function Test-UnsafeDir([string]$Dir) {
    # True for empty/invalid paths and anything inside the Windows folder (System32 etc.).
    if (-not $Dir) { return $true }
    try { $full = [System.IO.Path]::GetFullPath($Dir).TrimEnd('\') } catch { return $true }
    $win = $env:windir.TrimEnd('\')
    return ($full -ieq $win) -or $full.StartsWith($win + '\', [System.StringComparison]::OrdinalIgnoreCase)
}

function Get-DefaultInstallRoot {
    # First fixed, non-USB drive that is NOT the Windows drive and has >= 3 GB free
    # (alphabetical: D: before E:). Falls back to a folder in the user profile.
    $sys = $env:SystemDrive
    try {
        $disks = @(Get-CimInstance -ClassName Win32_LogicalDisk -Filter 'DriveType=3' -ErrorAction Stop |
            Where-Object { $_.DeviceID -ne $sys -and $_.FreeSpace -ge 3GB } |
            Sort-Object DeviceID)
        foreach ($d in $disks) {
            $isUsb = $false
            try {
                $bus = (Get-Partition -DriveLetter $d.DeviceID.Substring(0, 1) -ErrorAction Stop |
                        Get-Disk -ErrorAction Stop).BusType
                if ("$bus" -eq 'USB') { $isUsb = $true }
            } catch { }
            if (-not $isUsb) { return (Join-Path ($d.DeviceID + '\') 'logic-harness') }
        }
    } catch { }
    return (Join-Path $env:LOCALAPPDATA 'logic-harness')
}

function Select-FolderDialog([string]$InitialDir) {
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
        $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
        $dlg.Description = 'Select or create the folder where LOGIC will be installed'
        $dlg.ShowNewFolderButton = $true
        if ($InitialDir -and (Test-Path -LiteralPath $InitialDir)) {
            $dlg.SelectedPath = $InitialDir
        }
        $res = $dlg.ShowDialog()
        if ($res -eq [System.Windows.Forms.DialogResult]::OK -and $dlg.SelectedPath) {
            return $dlg.SelectedPath
        }
    } catch {
        Write-Host "Could not open folder picker: $($_.Exception.Message)" -ForegroundColor Yellow
    }
    return $null
}

function Resolve-InstallRoot([string]$Requested) {
    # Returns an existing, writable folder that is not under C:\Windows.
    # With -InstallDir the choice is final; otherwise the user may accept the default, press B to browse, or type a path.
    $default     = Get-DefaultInstallRoot
    $interactive = -not $Requested
    $pick        = if ($Requested) { $Requested } else { $default }
    while ($true) {
        if ($interactive) {
            Write-Host ''
            Write-Host "Default install folder: $pick" -ForegroundColor Cyan
            $ans = (Read-Host 'Press ENTER to browse for a folder, Y to use default, or type a path').Trim().Trim('"')
            if (-not $ans) {
                $chosen = Select-FolderDialog (Split-Path -Parent $pick)
                if ($chosen) {
                    $pick = $chosen
                } else {
                    Write-Host 'Folder selection cancelled.' -ForegroundColor Yellow
                    continue
                }
            } elseif ($ans -ine 'y') {
                $pick = $ans
            }
        }
        $problem = $null
        $full    = $null
        try { $full = [System.IO.Path]::GetFullPath($pick) } catch { $problem = "'$pick' is not a valid folder path." }
        if ($full -and $full -match '^[A-Za-z]:\\$') { $full = Join-Path $full 'logic-harness' }
        if (-not $problem) {
            if ($full -notmatch '^[A-Za-z]:\\') { $problem = 'Please use a full path that starts with a drive letter, for example D:\logic-harness.' }
            elseif (-not (Test-Path -LiteralPath $full.Substring(0, 3))) { $problem = "Drive $($full.Substring(0, 2)) does not exist on this PC." }
            elseif (Test-UnsafeDir $full) { $problem = 'Please choose a folder outside the Windows directory (not System32).' }
            else {
                try { New-Item -ItemType Directory -Path $full -Force -ErrorAction Stop | Out-Null }
                catch { $problem = "Cannot create '$full': $($_.Exception.Message)" }
            }
        }
        if (-not $problem) { return $full }
        if (-not $interactive) { throw $problem }
        Write-Host $problem -ForegroundColor Yellow
        $pick = $default
    }
}

function Invoke-PipInstall([string]$PythonExe, [string[]]$PyPrefix, [string]$ReqFile) {
    $wheelsDir = Join-Path $scriptDir 'wheels'
    $hasWheels = (Test-Path $wheelsDir) -and (@(Get-ChildItem -LiteralPath $wheelsDir -Filter *.whl -ErrorAction SilentlyContinue).Count -gt 0)

    # Warn when the dependency list is not pinned (pinned = identical installs on every PC).
    $unpinned = @(Get-Content -LiteralPath $ReqFile |
        ForEach-Object { $_.Trim() } |
        Where-Object { $_ -and -not $_.StartsWith('#') -and -not $_.StartsWith('-') -and $_ -notmatch '==' })
    if ($unpinned.Count -gt 0) {
        Write-Host "Note: $($unpinned.Count) package(s) in $(Split-Path -Leaf $ReqFile) are not pinned to an exact version, so newer releases than the ones LOGIC was tested with may be installed." -ForegroundColor Yellow
        Write-Host 'To make every install identical, run this on your working PC and commit the file:  python -m pip freeze > requirements.lock' -ForegroundColor Yellow
    }

    # 1) uv: parallel downloads, far faster than pip. --no-build = wheels only (no compiler needed).
    $ok = $false
    $uv = Get-UvExe
    if ($uv) {
        if ($hasWheels) {
            Write-Host "Offline mode: installing wheels from $wheelsDir (PyPI will NOT be contacted)." -ForegroundColor Green
            & $uv pip install --python $PythonExe --no-build --no-index --find-links "$wheelsDir" -r $ReqFile
        } else {
            Write-Host 'Installing with uv (fast). Wheel-only mode: source builds are forbidden.' -ForegroundColor Gray
            Write-Host 'If this fails with "no matching distribution", a package has no wheel for Python 3.13 on Windows.' -ForegroundColor Yellow
            & $uv pip install --python $PythonExe --no-build -r $ReqFile
        }
        $ok = ($LASTEXITCODE -eq 0)
        if (-not $ok) { Write-Host 'uv could not finish the install - retrying with pip...' -ForegroundColor Yellow }
    }

    # 2) Fallback: classic pip (the previous behaviour).
    if (-not $ok) {
        if ($hasWheels) {
            & $PythonExe @PyPrefix -m pip install --no-cache-dir --no-index --find-links "$wheelsDir" --only-binary=:all: -r $ReqFile
        } else {
            & $PythonExe @PyPrefix -m pip install --no-cache-dir --only-binary=:all: -r $ReqFile
        }
        if ($LASTEXITCODE -ne 0) { throw 'Python dependencies installation failed. Review the error above.' }
    }
}

function Invoke-WingetInstall([string]$Id, [string]$Name, [string]$Scope = '') {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $winget) {
        throw "winget is unavailable. Install $Name manually, then run this installer again."
    }
    Write-Host "Installing $Name using winget..."
    $wingetArgs = @('install', '--id', $Id, '--exact', '--silent', '--accept-package-agreements', '--accept-source-agreements', '--disable-interactivity')
    if ($Scope) { $wingetArgs += @('--scope', $Scope) }
    & $winget.Source @wingetArgs
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        Write-Host "winget returned exit code $code; checking whether $Name is nevertheless installed..." -ForegroundColor Yellow
    }
}

function Get-EverythingExe {
    # Finds an existing Everything install wherever it is: running process, Program Files,
    # per-user folder, PATH, or the uninstall registry entry. Returns $null if none.
    $cand = New-Object System.Collections.Generic.List[string]
    foreach ($proc in @(Get-Process -Name 'Everything' -ErrorAction SilentlyContinue)) {
        try { if ($proc.Path) { $cand.Add($proc.Path) } } catch { }
    }
    $cand.Add((Join-Path $env:ProgramFiles 'Everything\Everything.exe'))
    if (${env:ProgramFiles(x86)}) { $cand.Add((Join-Path ${env:ProgramFiles(x86)} 'Everything\Everything.exe')) }
    $cand.Add((Join-Path $env:LOCALAPPDATA 'Programs\Everything\Everything.exe'))
    $onPath = Get-Command Everything.exe -ErrorAction SilentlyContinue
    if ($onPath) { $cand.Add($onPath.Source) }
    foreach ($root in @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
                        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
                        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*')) {
        foreach ($e in @(Get-ItemProperty -Path $root -ErrorAction SilentlyContinue |
                         Where-Object { $_.Publisher -like '*voidtools*' -and $_.DisplayName -like 'Everything*' })) {
            if ($e.InstallLocation) { $cand.Add((Join-Path $e.InstallLocation 'Everything.exe')) }
            if ($e.DisplayIcon)     { $cand.Add((($e.DisplayIcon -replace ',-?\d+$', '').Trim('"'))) }
        }
    }
    foreach ($c in $cand) {
        if ($c -and ((Split-Path -Leaf $c) -like 'Everything*.exe') -and (Test-Path -LiteralPath $c -PathType Leaf)) { return $c }
    }
    return $null
}

# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
try {
    # ------------------------------------------------------------------
    # Resolve script path + detect remote (irm | iex) execution
    # ------------------------------------------------------------------
    $scriptPath = $null
    $isRemote   = $false

    if ($InstallerPath -and (Test-Path -LiteralPath $InstallerPath)) {
        $scriptPath = $InstallerPath
    } elseif ($PSCommandPath -and (Test-Path -LiteralPath $PSCommandPath)) {
        $scriptPath = $PSCommandPath
    } elseif ($MyInvocation.MyCommand.Path -and (Test-Path -LiteralPath $MyInvocation.MyCommand.Path)) {
        $scriptPath = $MyInvocation.MyCommand.Path
    }

    # If we still don't have a real local path (no drive letter like C:\), 
    # this is almost certainly an irm | iex remote run.
    if (-not $scriptPath -or $scriptPath -notmatch '^[A-Za-z]:\\') {
        $isRemote   = $true
        $scriptPath = $null
        Write-Host 'Detected remote install (irm | iex). Will use current directory.' -ForegroundColor Yellow
    }

    # Elevate if needed. The relaunch uses the SAME PowerShell host (Windows PowerShell or
    # PowerShell 7), and -Elevated makes the new window wait for ENTER before it closes.
    if (-not (Test-IsAdmin)) {
        Write-Host 'Requesting administrator privileges through Windows UAC...' -ForegroundColor Yellow
        $hostExe = (Get-Process -Id $PID).Path
        if (-not $hostExe -or -not (Test-Path -LiteralPath $hostExe)) { $hostExe = "$PSHOME\powershell.exe" }

        if ($isRemote) {
            $url   = 'https://raw.githubusercontent.com/Ancientduck/logic-harness/main/install.ps1'
            $extra = ''
            if ($InstallDir) { $extra = " -InstallDir '$InstallDir'" }
            $elevCmd  = "& ([scriptblock]::Create((irm '$url'))) -Elevated$extra"
            $elevArgs = "-NoProfile -ExecutionPolicy Bypass -Command `"$elevCmd`""
        } else {
            $elevArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`" -InstallerPath `"$scriptPath`" -Elevated"
            if ($InstallDir) { $elevArgs += " -InstallDir `"$InstallDir`"" }
        }

        $child = Start-Process -FilePath $hostExe -ArgumentList $elevArgs -Verb RunAs -Wait -PassThru
        $code = $child.ExitCode
        if ($null -eq $code) {
            Write-Host 'Elevated process ended without reporting an exit code - treating as failure.' -ForegroundColor Red
            $code = 1
        }
        exit $code
    }

    Write-Host 'LOGIC setup: crash-proof installer (pinned Python 3.13, wheel-only).' -ForegroundColor Cyan

    # ---------------------------------------------------------------
    # 0/8 Ensure the logic-harness repo is present
    # ---------------------------------------------------------------
    Write-Section '1/8 Choose install location and get the logic-harness repository'

    $REPO_URL  = 'https://github.com/Ancientduck/logic-harness.git'
    $REPO_NAME = 'logic-harness'

    function Test-LogicRoot([string]$Dir) {
        if (-not $Dir) { return $false }
        return (Test-Path (Join-Path $Dir 'requirements.txt')) -and
               (Test-Path (Join-Path $Dir 'logic_tui.py'))
    }

    $scriptDir = $null

    # Reuse a LOGIC checkout the installer sits in (or next to) - never one under C:\Windows.
    if (-not $isRemote) {
        $here = Split-Path -Parent $scriptPath
        foreach ($c in @($here, (Join-Path $here $REPO_NAME))) {
            if ((Test-LogicRoot $c) -and -not (Test-UnsafeDir $c)) {
                $scriptDir = $c
                Write-Host "Found existing LOGIC harness at: $scriptDir" -ForegroundColor Green
                break
            }
        }
    }

    if (-not $scriptDir) {
        # Pick a normal drive (D:, E:, ...) or whatever the user types - never System32, whatever the working directory is.
        $installRoot = Resolve-InstallRoot -Requested $InstallDir
        Write-Host "LOGIC folder: $installRoot" -ForegroundColor Cyan
        $cloneTarget = $installRoot   # the chosen folder IS the repo folder

        if (Test-LogicRoot $cloneTarget) {
            $scriptDir = $cloneTarget
            Write-Host "Found existing LOGIC harness at: $scriptDir" -ForegroundColor Green
        } else {
            # Need to clone. First make sure git is available.
            $git = Get-Command git.exe -ErrorAction SilentlyContinue
            if (-not $git) {
                Write-Host 'Git not found - installing Git for Windows via winget...' -ForegroundColor Yellow
                Invoke-WingetInstall -Id 'Git.Git' -Name 'Git' -Scope 'user'
                Refresh-Path
                $git = Get-Command git.exe -ErrorAction SilentlyContinue
                if (-not $git) {
                    throw 'Git is still unavailable after installation. Install it manually from https://git-scm.com and rerun.'
                }
            }

            if (Test-Path -LiteralPath $cloneTarget) {
                $items = @(Get-ChildItem -LiteralPath $cloneTarget -Force -ErrorAction SilentlyContinue)
                if ($items.Count -gt 0) {
                    throw "The folder '$cloneTarget' is not empty and is not a complete LOGIC folder (it needs requirements.txt and logic_tui.py). Nothing was deleted. Fix or remove it yourself, or choose another install folder, then rerun."
                }
            }

            Write-Host "Cloning $REPO_URL -> $cloneTarget ..." -ForegroundColor Cyan
            & $git.Source clone --depth 1 $REPO_URL $cloneTarget
            if ($LASTEXITCODE -ne 0) {
                throw "git clone failed. Check your internet connection and try again."
            }
            $scriptDir = $cloneTarget
            Write-Host "Repository cloned successfully." -ForegroundColor Green
        }
    }

    # uv and the private Python live inside the LOGIC folder (same drive as LOGIC).
    $UV_DIR = Join-Path $scriptDir 'uv'
    $PY_DIR = Join-Path $scriptDir 'python'

    $requirements  = Join-Path $scriptDir 'requirements.txt'
    $dashboard     = Join-Path $scriptDir 'setup_dashboard.html'
    $tui           = Join-Path $scriptDir 'logic_tui.py'

    if (-not (Test-Path -LiteralPath $requirements -PathType Leaf)) {
        throw "requirements.txt was not found in the project root: $requirements"
    }
    if (-not (Test-Path -LiteralPath $tui -PathType Leaf)) {
        throw "logic_tui.py was not found in the project root: $tui"
    }

    Write-Host "LOGIC folder: $scriptDir"

    # Exact pinned versions (requirements.lock) win over the loose requirements.txt.
    $lockFile = Join-Path $scriptDir 'requirements.lock'
    if (Test-Path -LiteralPath $lockFile -PathType Leaf) {
        $requirements = $lockFile
        Write-Host 'Using pinned dependency list: requirements.lock' -ForegroundColor Green
    }

    # ---------------------------------------------------------------
    Write-Section '2/8 Private Python 3.13 (installed with uv into the LOGIC folder)'
    Write-Host "LOGIC uses its own Python in $PY_DIR so its libraries always match. Python versions already on this PC are left alone." -ForegroundColor Gray
    Refresh-Path
    $appPython   = Get-EmbeddedPython
    $appPyPrefix = @()
    Initialize-BundledPython $appPython

    $v = Get-PyVer -Exe $appPython -Prefix $appPyPrefix
    if (-not $v) { throw "Python at '$appPython' did not respond to a version check." }
    if (-not $v.StartsWith('3.13')) {
        throw "Refusing to continue: '$appPython' is Python $v. LOGIC requires 3.13.x."
    }
    Write-Host "Using LOGIC's private Python $v" -ForegroundColor Green

    # ---------------------------------------------------------------
    Write-Section '3/8 Python dependencies (uv, wheel-only, no cache, compiler-free)'
    Invoke-PipInstall -PythonExe $appPython -PyPrefix $appPyPrefix -ReqFile $requirements
    Write-Host 'Python dependencies installed (packages already present are left as they are).' -ForegroundColor Green

    # ---------------------------------------------------------------
    Write-Section '4/8 Install the logic command'
    $binDir = Join-Path $env:LOCALAPPDATA 'LOGIC\bin'
    New-Item -ItemType Directory -Path $binDir -Force | Out-Null
    $shim    = Join-Path $binDir 'logic.cmd'
    $pyHome  = Split-Path -Parent $appPython
    $uvExe   = Get-UvExe
    $uvHome  = if ($uvExe) { Split-Path -Parent $uvExe } else { $UV_DIR }
    $shimLines = @(
        '@echo off',
        'setlocal',
        "set `"PYDIR=$pyHome`"",
        "set `"PATH=%PYDIR%;%PYDIR%\Scripts;$uvHome;%PATH%`"",
        'set "PYTHONNOUSERSITE=1"',
        "cd /d `"$scriptDir`"",
        "`"%PYDIR%\python.exe`" `"$tui`" %*",
        'exit /b %errorlevel%'
    )
    $shimText = ($shimLines -join "`r`n") + "`r`n"
    $shimSame = $false
    if (Test-Path -LiteralPath $shim -PathType Leaf) {
        try { $shimSame = ([System.IO.File]::ReadAllText($shim) -ceq $shimText) } catch { }
    }
    if ($shimSame) {
        Write-Host "logic command already up to date: $shim" -ForegroundColor Green
    } else {
        [System.IO.File]::WriteAllText($shim, $shimText, [System.Text.Encoding]::ASCII)
        Write-Host "logic command written: $shim" -ForegroundColor Green
    }
    Add-UserPath $binDir

    # ---------------------------------------------------------------
    Write-Section '5/8 Node.js LTS and npm'
    Refresh-Path
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if ($npm) {
        Write-Host "Node.js / npm already installed: $($npm.Source)" -ForegroundColor Green
    } else {
        Invoke-WingetInstall -Id 'OpenJS.NodeJS.LTS' -Name 'Node.js LTS'
        Refresh-Path
        $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    }
    if (-not $npm) { throw 'npm is unavailable after installing Node.js. Restart Windows if PATH has not refreshed, then rerun the installer.' }
    & $npm.Source --version
    if ($LASTEXITCODE -ne 0) { throw 'npm version check failed.' }

    # ---------------------------------------------------------------
    Write-Section '6/8 9Router'
    $npmPrefix = (& $npm.Source config get prefix | Select-Object -Last 1)
    if ($npmPrefix) { $npmPrefix = "$npmPrefix".Trim() }
    function Find-9Router {
        $r = Get-Command 9router.cmd -ErrorAction SilentlyContinue
        if (-not $r) { $r = Get-Command 9router -ErrorAction SilentlyContinue }
        return $r
    }
    $router    = Find-9Router
    $routerPkg = $npmPrefix -and (Test-Path -LiteralPath (Join-Path $npmPrefix 'node_modules\9router'))
    if ($router -or $routerPkg) {
        Write-Host '9Router is already installed - skipping.' -ForegroundColor Green
    } else {
        # Throw-away npm cache so nothing is left behind in %LOCALAPPDATA%\npm-cache.
        $npmCache = Join-Path $env:TEMP ('logic-npm-cache-' + [System.Guid]::NewGuid().ToString('N'))
        try {
            & $npm.Source install --global 9router --no-audit --no-fund --cache "$npmCache"
            if ($LASTEXITCODE -ne 0) { throw 'Installing 9Router failed. Review the npm error above.' }
        } finally {
            Remove-Item -LiteralPath $npmCache -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if ($npmPrefix -and (Test-Path -LiteralPath $npmPrefix)) { Add-UserPath $npmPrefix }
    Refresh-Path
    $router = Find-9Router
    if (-not $router) {
        Write-Host '9Router is installed, but its command was not found in this session. Open a new terminal after setup.' -ForegroundColor Yellow
    } else {
        Write-Host "9Router command found: $($router.Source)" -ForegroundColor Green
    }

    # ---------------------------------------------------------------
    Write-Section '7/8 Everything search'
    $everythingExe = Get-EverythingExe
    if ($everythingExe) {
        Write-Host "Everything already installed: $everythingExe" -ForegroundColor Green
    } else {
        Invoke-WingetInstall -Id 'voidtools.Everything' -Name 'Everything search' -Scope 'user'
        $everythingExe = Get-EverythingExe
    }
    if (-not $everythingExe) {
        throw 'Everything was not found after installation. Install it from https://www.voidtools.com/ and rerun this installer.'
    }

    # ---------------------------------------------------------------
    Write-Section '8/8 es.exe (Everything command-line tool)'
    $esExe         = Join-Path $binDir 'es.exe'
    $esOnPath      = Get-Command es.exe -ErrorAction SilentlyContinue

    if ($esOnPath) {
        $esExe = $esOnPath.Source
        Write-Host "es.exe already present: $esExe" -ForegroundColor Green
    } elseif (Test-Path -LiteralPath $esExe -PathType Leaf) {
        Write-Host "es.exe already present: $esExe" -ForegroundColor Green
    } else {
        $esZip = Join-Path $env:TEMP "ES-$ES_VER.x64.zip"
        Remove-Item -LiteralPath $esZip -Force -ErrorAction SilentlyContinue
        if (-not (Invoke-Download -Url $ES_URL -Dest $esZip -Label "es.exe $ES_VER")) {
            throw "Could not download es.exe from $ES_URL. Check the internet connection, or download ES from https://www.voidtools.com/downloads and put es.exe in $binDir, then rerun."
        }
        if (-not (Test-FileSha256 -Path $esZip -ExpectedUpper $ES_SHA)) {
            $actual = (Get-FileHash -LiteralPath $esZip -Algorithm SHA256).Hash
            Remove-Item -LiteralPath $esZip -Force -ErrorAction SilentlyContinue
            throw "es.exe download failed the SHA-256 check (got $actual). The file was corrupted or tampered with - rerun the installer."
        }
        Write-Host 'Checksum OK.' -ForegroundColor Green

        $esExtract = Join-Path $env:TEMP ('logic-es-' + [System.Guid]::NewGuid().ToString('N'))
        Expand-Archive -LiteralPath $esZip -DestinationPath $esExtract -Force
        $esFound = Get-ChildItem -LiteralPath $esExtract -Filter 'es.exe' -Recurse -File | Select-Object -First 1
        if (-not $esFound) { throw 'es.exe was not found inside the downloaded archive.' }
        Copy-Item -LiteralPath $esFound.FullName -Destination $esExe -Force
        Remove-Item -LiteralPath $esExtract -Recurse -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $esZip -Force -ErrorAction SilentlyContinue
        Write-Host "es.exe installed: $esExe" -ForegroundColor Green
    }
    if (-not (Test-Path -LiteralPath $esExe -PathType Leaf)) { throw "es.exe is missing after installation: $esExe" }

    # Put the folder holding es.exe on PATH only if es.exe is not already reachable.
    if (-not $esOnPath) {
        Add-UserPath (Split-Path -Parent $esExe)
        Refresh-Path
        if (-not (Get-Command es.exe -ErrorAction SilentlyContinue)) {
            Write-Host 'es.exe is installed but not yet visible in this session. Open a new terminal after setup.' -ForegroundColor Yellow
        }
    }

    # es.exe talks to the running Everything app, so make sure it is running (background/tray).
    if (-not (Get-Process -Name 'Everything' -ErrorAction SilentlyContinue)) {
        Start-Process -FilePath $everythingExe -ArgumentList '-startup'
        Start-Sleep -Seconds 3
        Write-Host 'Everything started in the background.' -ForegroundColor Green
    }

    # ---------------------------------------------------------------
    Write-Section 'Setup dashboard'
    if (Test-Path -LiteralPath $dashboard) {
        Start-Process -FilePath $dashboard
    } else {
        Write-Host "Dashboard not found (optional): $dashboard" -ForegroundColor Yellow
    }

    Write-Host ''
    Write-Host 'INSTALLATION COMPLETED' -ForegroundColor Green
    Write-Host "Python runtime: $appPython"
    Write-Host "Launcher: $shim"
    $startBat = Join-Path $scriptDir 'start_logic.bat'
    if (Test-Path -LiteralPath $startBat) { Write-Host "Start LOGIC any time with: $startBat" -ForegroundColor Green }
    Write-Host 'Open a NEW Command Prompt or PowerShell window after setup.'
    Write-Host "LOGIC folder: $scriptDir"
    Write-Host 'Run: 9router'
    Write-Host 'Then open http://localhost:20128 and finish the provider/model/API-token setup.'
    Write-Host 'Finally run: logic'
    Exit-Installer 0
}
catch {
    Write-Host ''
    Write-Host "[ERROR] $($_.Exception.Message)" -ForegroundColor Red
    Write-Host ''
    Write-Host 'Fix the issue above (internet, disk space, antivirus) and run the installer again - it is safe to re-run.' -ForegroundColor Yellow
    Exit-Installer 1
}
