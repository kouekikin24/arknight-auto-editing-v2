param(
    [switch]$Sync,
    [switch]$NoFfmpeg,
    [string]$FfmpegDir = '',
    [switch]$KeepStage
)

$ErrorActionPreference = 'Stop'

function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        [Parameter(Mandatory = $true)][string]$FailureMessage
    )
    # Windows PowerShell 5.1 turns native stderr lines into terminating NativeCommandError
    # when $ErrorActionPreference is 'Stop' and callers redirect 2>&1 (e.g. Tee-Object).
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $FilePath @ArgumentList
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($code -ne 0) {
        throw "$FailureMessage (exit $code)"
    }
}

$root = $PSScriptRoot
Push-Location -LiteralPath $root
try {
    $envDir = if ($env:UV_PROJECT_ENVIRONMENT) { $env:UV_PROJECT_ENVIRONMENT } else { '.venv' }
    $py = Join-Path $envDir 'Scripts\python.exe'
    $uv = @((Join-Path $root 'uv.exe'), (Join-Path $envDir 'Scripts\uv.exe')) |
        Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if (-not $uv) {
        $uv = (Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    }

    # Children inherit the lock, so an orphaned sync or build still prevents a retry.
    $build = [IO.Directory]::CreateDirectory((Join-Path $root 'build'))
    $lock = [IO.File]::Open((Join-Path $build.FullName 'package.lock'), 'OpenOrCreate', 'ReadWrite', 'Inheritable')
    try {
        if ($Sync) {
            if (-not $uv) { throw 'Dependency sync requires uv.exe.' }
            Invoke-Native -FilePath $uv -ArgumentList @('sync', '--locked', '--extra', 'dev', '--inexact') `
                -FailureMessage 'uv sync failed'
        }
        if (-not (Test-Path -LiteralPath $py -PathType Leaf)) {
            throw 'Set UV_PROJECT_ENVIRONMENT to an existing build environment, or initialize once with -Sync.'
        }
        $options = @()
        if ($NoFfmpeg) { $options += '--no-ffmpeg' }
        if ($FfmpegDir) { $options += @('--ffmpeg-dir', $FfmpegDir) }
        if ($KeepStage) { $options += '--keep-stage' }
        $lockHandle = $lock.SafeFileHandle.DangerousGetHandle().ToInt64()
        $pyArgs = @('-B', '-X', 'utf8', (Join-Path $root 'tools\build_windows.py'), '--lock-handle', "$lockHandle") + $options
        Invoke-Native -FilePath $py -ArgumentList $pyArgs -FailureMessage 'Packaging failed'
    } finally {
        $lock.Dispose()
    }
} finally {
    Pop-Location
}
