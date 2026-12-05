param([string]$ReviewRoot)
if (-not $ReviewRoot) {
    $pointer = Join-Path $env:LOCALAPPDATA 'VideoCloner\Template Editor\current_workspace.json'
    $ReviewRoot = (Get-Content -LiteralPath $pointer -Raw -Encoding UTF8 | ConvertFrom-Json).path
}
$ErrorActionPreference = 'Stop'
$ReviewRoot = (Resolve-Path -LiteralPath $ReviewRoot).Path
$id = Split-Path -Leaf $ReviewRoot
$downloads = Join-Path $env:USERPROFILE 'Downloads'
$stage = Join-Path $env:TEMP ('VC_PATTERN_RESULT_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null
try {
    foreach ($n in @('install_result.json','git_status.txt','git_head.txt','design_decisions_result.json','CURRENT_DESIGN_DECISIONS.md')) {
        $p = Join-Path $ReviewRoot $n
        if (Test-Path -LiteralPath $p) { Copy-Item -LiteralPath $p -Destination $stage }
    }
    foreach ($reel in @('DZsqH7auhjt','Df2FOWBhCrR','DdcjzkthTA7')) {
        $p = Join-Path $ReviewRoot "$reel\review_identity.json"
        if (-not (Test-Path -LiteralPath $p)) { throw "Review identity missing: $reel" }
        Copy-Item -LiteralPath $p -Destination (Join-Path $stage "$reel-review_identity.json")
        $identity = Get-Content -LiteralPath $p -Raw | ConvertFrom-Json
        $files = @(Get-ChildItem -LiteralPath $downloads -File -Filter "VC_PATTERN_DRAFT_${id}_${reel}*.json")
        foreach ($file in $files) {
            $d = Get-Content -LiteralPath $file.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($d.schema -ne 'vc.visual_pattern_draft.v3' -or $d.reviewId -ne $id -or $d.identity.reel -ne $reel -or $d.identity.run -ne $identity.run -or $d.identity.fcpxmlSha256 -ne $identity.fcpxmlSha256 -or $d.identity.bridgeReportSha256 -ne $identity.bridgeReportSha256) { throw "Draft identity mismatch: $($file.Name)" }
            Copy-Item -LiteralPath $file.FullName -Destination $stage
        }
        Write-Host "$reel : $($files.Count) exported draft(s)"
    }
    $out = Join-Path $downloads ('VC_TEMPLATE_EDITOR_POLISH_RESULT_' + (Get-Date -Format yyyyMMdd_HHmmss) + '.zip')
    Compress-Archive -Path "$stage\*" -DestinationPath $out -Force
    Write-Host "UPLOAD: $out"
} finally { Remove-Item -LiteralPath $stage -Recurse -Force }
