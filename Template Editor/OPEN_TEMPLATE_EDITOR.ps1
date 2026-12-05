param([string]$RegressionZip = (Join-Path $env:USERPROFILE 'Downloads\VC_FINAL_STATIC_VISUAL_20261204_150234.zip'))
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$state = Join-Path $env:LOCALAPPDATA 'VideoCloner\Template Editor'
try {
    New-Item -ItemType Directory -Path $state -Force | Out-Null
    if (-not (Test-Path -LiteralPath $RegressionZip -PathType Leaf)) { throw "Regression ZIP missing: $RegressionZip" }
    $hash = (Get-FileHash -LiteralPath $RegressionZip -Algorithm SHA256).Hash
    $editorHash = (Get-FileHash -LiteralPath (Join-Path $PSScriptRoot 'pattern_editor.html') -Algorithm SHA256).Hash
    $pointer = Join-Path $state 'current_workspace.json'
    $review = $null
    if (Test-Path -LiteralPath $pointer -PathType Leaf) {
        $cached = Get-Content -LiteralPath $pointer -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($cached.regression_sha256 -eq $hash -and $cached.editor_sha256 -eq $editorHash -and (Test-Path -LiteralPath (Join-Path $cached.path 'index.html') -PathType Leaf)) { $review = $cached.path }
    }
    if (-not $review) {
        $review = Join-Path $state ('VC_TEMPLATE_EDITOR_POLISH_' + (Get-Date -Format yyyyMMdd_HHmmss) + '_' + [guid]::NewGuid().ToString('N').Substring(0,8))
        Push-Location $root
        try {
            $ocrPython = & python -c "from pathlib import Path; from video_cloner.config import RuntimeConfig; print(RuntimeConfig.load(Path.cwd()).python_ocr)"
            if ($LASTEXITCODE -ne 0 -or -not $ocrPython) { throw 'Existing Video Cloner Python runtime unavailable' }
            $ocrPython = ([string]$ocrPython).Trim()
            & $ocrPython -u (Join-Path $PSScriptRoot 'build_pattern_review.py') --root $root --regression $RegressionZip --out $review
            if ($LASTEXITCODE -ne 0) { throw 'Editor workspace generation failed' }
            [ordered]@{editor_version='v4_polish';review_id=(Split-Path -Leaf $review);scope='editor only; no native APPLY';regression_sha256=$hash;editor_sha256=$editorHash} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $review 'install_result.json') -Encoding UTF8
            & git status --short | Set-Content -LiteralPath (Join-Path $review 'git_status.txt')
            & git rev-parse HEAD | Set-Content -LiteralPath (Join-Path $review 'git_head.txt')
            [ordered]@{path=$review;regression_sha256=$hash;editor_sha256=$editorHash} | ConvertTo-Json | Set-Content -LiteralPath $pointer -Encoding UTF8
        } finally { Pop-Location }
    }
    Write-Host "REVIEW: $review\index.html"
    Invoke-Item -LiteralPath (Join-Path $review 'index.html')
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    # Keep errors visible even when launched by double-clicking the EXE.
    if ($Host.Name -eq 'ConsoleHost') { Read-Host 'Press Enter to close' | Out-Null }
    exit 1
}
