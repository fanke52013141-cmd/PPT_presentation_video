# Public build is free of local project data and credentials. -PrivateMigration
# explicitly opts in to an owner-only snapshot. PowerShell 5.1 needs the BOM.
[CmdletBinding()]
param(
    [string]$DestinationRoot = (Join-Path ([Environment]::GetFolderPath('Desktop')) "PPT视频工作台_便携版_$(Get-Date -Format 'yyyyMMdd-HHmmss')"),
    [switch]$NoZip,
    [switch]$PrivateMigration,
    [switch]$AllowOversize
)

$ErrorActionPreference = 'Stop'
$sourceRoot = (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
$destination = [System.IO.Path]::GetFullPath($DestinationRoot)
$portablePython = Join-Path $sourceRoot 'runtime\python\python.exe'
$builder = Join-Path $PSScriptRoot 'portable_release.py'
if (-not (Test-Path -LiteralPath $portablePython -PathType Leaf)) {
    throw '缺少嵌入式 Python。先运行 scripts\prepare_portable_runtime.ps1 -DryRun 查看所有前置材料。'
}
if (Test-Path -LiteralPath $destination) { throw "目标已存在：$destination" }
if ($destination.TrimEnd('\') -eq $sourceRoot.TrimEnd('\') -or $destination.StartsWith($sourceRoot.TrimEnd('\') + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
    throw '成品目录不能位于源仓库内。'
}
$parent = Split-Path -Parent $destination
$name = Split-Path -Leaf $destination
$zipDestination = Join-Path $parent "$name.zip"
if (-not $NoZip -and (Test-Path -LiteralPath $zipDestination)) { throw "压缩包已存在：$zipDestination" }

& $portablePython $builder $sourceRoot --preflight
if ($LASTEXITCODE -ne 0) { throw '请先补齐以上便携版前置材料。' }
if ($PrivateMigration) {
    Write-Warning '私人迁机包带有访问凭据、账户和令牌，仅用于自己的受信设备。默认构建不包含这些数据。'
}
function Protect-PrivateBundle {
    param([string]$Path)
    $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $icacls = Join-Path $env:SystemRoot 'System32\icacls.exe'
    $rights = if (Test-Path -LiteralPath $Path -PathType Container) { '(OI)(CI)F' } else { 'F' }
    & $icacls $Path /inheritance:r /grant:r "*${sid}:$rights" "*S-1-5-18:$rights" | Out-Host
    if ($LASTEXITCODE -ne 0) { throw '无法限制私人迁机包权限，已停止。' }
}
$stageRoot = Join-Path $parent ('.ppt-studio-staging-' + [Guid]::NewGuid().ToString('N'))
$staged = Join-Path $stageRoot $name
$zipStage = Join-Path $stageRoot "$name.zip"
try {
    New-Item -ItemType Directory -Path $stageRoot | Out-Null
    if ($PrivateMigration) { Protect-PrivateBundle $stageRoot }
    $arguments = @($builder, $sourceRoot, $staged)
    if ($PrivateMigration) { $arguments += '--private-migration' }
    & $portablePython @arguments
    if ($LASTEXITCODE -ne 0) { throw '暂存便携包失败，未发布成品。' }
    $readmePath = Join-Path $staged '便携版使用说明.txt'
    $purpose = if ($PrivateMigration) {
        '私人迁机：包含账号、令牌、API 凭据和已保存的模型/模板配置，不包含历史项目。禁止公开分发。'
    } else {
        '公开分发：不包含源电脑的账号、令牌、API 凭据、模板库或历史项目。首次使用请配置自己的模型和云端语音。'
    }
    $readme = @"
PPT 视频工作台（便携版）

$purpose

1. 解压并复制整个目录到可写位置（Windows 10/11 64 位）。
2. 双击「启动.bat」打开浏览器。可通过「停止.bat」只关闭此安装。
3. 按主流程制作；此版本没有可选讲解人步骤，但保留作品输出的第 8 步编号。
4. 包内已有 Python、Node.js、FFmpeg、离线 Chromium 和字幕字体。首次真实 AI 生成仍需配置可用云端模型。
"@
    [System.IO.File]::WriteAllText($readmePath, $readme, [System.Text.UTF8Encoding]::new($true))

    $pkgPython = Join-Path $staged 'runtime\python\python.exe'
    & $pkgPython -c 'from pathlib import Path; import sys, database, fastapi, yaml, numpy, pptx, sqlalchemy, uvicorn; assert Path(database.__file__).parent.resolve() in [Path(p).resolve() for p in sys.path]; print(sys.version)'
    if ($LASTEXITCODE -ne 0) { throw '包内 Python 库与应用导入验证失败。' }
    & (Join-Path $staged 'runtime\node\node.exe') --version
    if ($LASTEXITCODE -ne 0) { throw '包内 Node 验证失败。' }
    & (Join-Path $staged 'tools\ffmpeg\bin\ffmpeg.exe') -version | Select-Object -First 1 | Out-Host
    if ($LASTEXITCODE -ne 0) { throw '包内 FFmpeg 验证失败。' }
    $size = (Get-ChildItem -LiteralPath $staged -Recurse -File -Force | Measure-Object -Property Length -Sum).Sum
    if ($size -gt 1.6GB -and -not $AllowOversize) {
        throw ('暂存包 {0:N2} GB 超过 1.6 GB 预算；人工复核后才用 -AllowOversize。' -f ($size / 1GB))
    }
    if (-not $NoZip) {
        & (Join-Path $env:SystemRoot 'System32\tar.exe') -a -c -f $zipStage -C $stageRoot $name
        if ($LASTEXITCODE -ne 0) { throw 'ZIP 压缩失败，未发布成品。' }
    }
    Move-Item -LiteralPath $staged -Destination $destination
    if ($PrivateMigration) { Protect-PrivateBundle $destination }
    if (-not $NoZip) {
        Move-Item -LiteralPath $zipStage -Destination $zipDestination
        if ($PrivateMigration) { Protect-PrivateBundle $zipDestination }
    }
    Write-Host ('发布已验证的便携包：{0}（{1:N2} GB）' -f $destination, ($size / 1GB))
} finally {
    if (Test-Path -LiteralPath $stageRoot) {
        Remove-Item -LiteralPath $stageRoot -Recurse -Force
    }
}
