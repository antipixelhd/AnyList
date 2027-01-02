# Idempotent worktree bootstrap for AnyList on Windows.
# Links shared local caches/dependencies from the main checkout via NTFS junctions
# so fresh worktrees can run Python tests, Astro builds/checks, and Rust builds
# immediately without reinstalling dependencies or duplicating disk space.
# Secrets (.env, .env.providers, .cloud-runtime) stay only in the main checkout.

$ErrorActionPreference = 'Stop'

function Resolve-FullPath([string]$Path) {
    return [System.IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
}

function Get-FileSha256([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
}

function Ensure-Junction([string]$LinkPath, [string]$TargetPath, [string]$Label) {
    if (-not (Test-Path -LiteralPath $TargetPath)) {
        return "$Label=skip(missing-in-main)"
    }
    if (Test-Path -LiteralPath $LinkPath) {
        $item = Get-Item -LiteralPath $LinkPath -Force
        if ($item.LinkType -in @('Junction', 'SymbolicLink')) {
            return "$Label=linked"
        }
        return "$Label=existing-dir"
    }
    $parent = Split-Path -Parent $LinkPath
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    New-Item -ItemType Junction -Path $LinkPath -Target $TargetPath | Out-Null
    return "$Label=junction"
}

$worktreeRaw = (git rev-parse --show-toplevel 2>$null)
$commonRaw = (git rev-parse --git-common-dir 2>$null)
if (-not $worktreeRaw -or -not $commonRaw) {
    Write-Output "setup_worktree: not inside a git repository; skipping."
    exit 0
}

$worktreeRoot = Resolve-FullPath $worktreeRaw
if (-not [System.IO.Path]::IsPathRooted($commonRaw)) {
    $commonRaw = Join-Path (Get-Location).Path $commonRaw
}
$mainRoot = Resolve-FullPath (Split-Path -Parent (Resolve-FullPath $commonRaw))

if ($worktreeRoot -ieq $mainRoot) {
    Write-Output "setup_worktree: already in main workspace ($mainRoot); skipping."
    exit 0
}

$results = @()

# 1. Python virtual environment
$results += Ensure-Junction `
    -LinkPath (Join-Path $worktreeRoot '.venv') `
    -TargetPath (Join-Path $mainRoot '.venv') `
    -Label '.venv'

# 2. Frontend node_modules (junction when lockfile matches main; npm ci otherwise)
$wtFrontend = Join-Path $worktreeRoot 'frontend'
if (Test-Path -LiteralPath $wtFrontend) {
    $wtNodeModules = Join-Path $wtFrontend 'node_modules'
    $mainNodeModules = Join-Path $mainRoot 'frontend\node_modules'
    $wtLock = Get-FileSha256 (Join-Path $wtFrontend 'package-lock.json')
    $mainLock = Get-FileSha256 (Join-Path $mainRoot 'frontend\package-lock.json')

    if (Test-Path -LiteralPath $wtNodeModules) {
        $item = Get-Item -LiteralPath $wtNodeModules -Force
        if ($item.LinkType -in @('Junction', 'SymbolicLink')) {
            $results += 'frontend/node_modules=linked'
        } else {
            $results += 'frontend/node_modules=existing-dir'
        }
    } elseif ($wtLock -and $mainLock -and ($wtLock -eq $mainLock) -and (Test-Path -LiteralPath $mainNodeModules)) {
        $results += Ensure-Junction -LinkPath $wtNodeModules -TargetPath $mainNodeModules -Label 'frontend/node_modules'
    } else {
        Write-Output "setup_worktree: frontend lockfile differs or main node_modules absent; running npm ci..."
        & npm --prefix $wtFrontend ci --prefer-offline --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "setup_worktree: npm ci exited with code $LASTEXITCODE"
            $results += "frontend/node_modules=npm-ci-failed($LASTEXITCODE)"
        } else {
            $results += 'frontend/node_modules=npm-ci'
        }
    }
}

# 3. Rust read-sidecar build target cache (Cargo locks .cargo-lock safely across worktrees)
$wtSidecar = Join-Path $worktreeRoot 'read-sidecar'
if (Test-Path -LiteralPath $wtSidecar) {
    $results += Ensure-Junction `
        -LinkPath (Join-Path $wtSidecar 'target') `
        -TargetPath (Join-Path $mainRoot 'read-sidecar\target') `
        -Label 'read-sidecar/target'
}

Write-Output ("setup_worktree: ready ($($results -join ', '))")
