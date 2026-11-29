$script:OwVoiceEnvironmentSchema = 1
$script:OwVoiceEnvironmentUtf8 = New-Object System.Text.UTF8Encoding($false)

function Get-OwVoiceMirrorPlan {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot)
    $path = (Get-OwVoiceEnvironmentPath $ProjectRoot).MirrorPlan
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $null }
    try { return Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return $null }
}

function Find-OwVoiceProbePython {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot)
    $venvPython = Join-Path (Get-OwVoiceEnvironmentPath $ProjectRoot).Venv "Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPython -PathType Leaf) { return $venvPython }
    # 探测脚本只用标准库，任何 CPython 都能跑，不必强求 3.10。
    foreach ($name in @("python.exe", "python3.exe")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if ($null -ne $command) { return $command.Source }
    }
    return ""
}

# 探测国内链路并生成镜像工程，返回镜像计划（失败时返回 $null）。
#
# 计划同时决定两件事：
#   * uv 从哪个索引装依赖：写成 .runtime\uv-mirror 供 --project 使用；
#   * 资源下载是否优先走 mirror：通过 OWVOICE_MIRROR 传给子进程。
function Resolve-OwVoiceMirrorPlan {
    param(
        [Parameter(Mandatory=$true)][string]$ProjectRoot,
        [string]$PythonPath = "",
        [ValidateSet("", "auto", "cn", "off")][string]$Mode = ""
    )
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    $picker = Join-Path $paths.Root "scripts\pick_mirror.py"
    if (-not (Test-Path -LiteralPath $picker -PathType Leaf)) { return $null }
    if ([string]::IsNullOrWhiteSpace($Mode)) {
        $Mode = if ([string]::IsNullOrWhiteSpace($env:OWVOICE_MIRROR)) { "auto" } else { [string]$env:OWVOICE_MIRROR }
    }
    $python = $PythonPath
    if ([string]::IsNullOrWhiteSpace($python)) { $python = Find-OwVoiceProbePython $ProjectRoot }
    if ([string]::IsNullOrWhiteSpace($python) -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
        Write-Host "未找到可用于探测镜像的 Python，将直接使用官方源。" -ForegroundColor Yellow
        return $null
    }
    $decided = $null
    try {
        $output = & $python $picker decide --project-root $paths.Root --mode $Mode 2>$null
        $line = @($output | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }) | Select-Object -Last 1
        if (-not [string]::IsNullOrWhiteSpace($line)) { $decided = $line | ConvertFrom-Json }
    } catch { $decided = $null }
    if ($null -eq $decided) {
        Write-Host "镜像探测未返回结果，将直接使用官方源。" -ForegroundColor Yellow
        return $null
    }
    $env:OWVOICE_MIRROR = [string]$decided.mode
    try { & $python $picker prepare --project-root $paths.Root 2>$null | Out-Null } catch { }
    if ([string]$decided.mode -eq "cn") {
        Write-Host ("已启用国内镜像：PyPI {0}，Torch {1}。" -f [string]$decided.pypi.name, [string]$decided.torch.name) -ForegroundColor Green
    } elseif ([string]$decided.requested -eq "off") {
        Write-Host "已按配置关闭国内镜像，依赖与资源都使用官方源。" -ForegroundColor Cyan
    } else {
        Write-Host "未发现明显更快的国内镜像，依赖继续使用官方源。" -ForegroundColor Cyan
    }
    return $decided
}

# 安装前体检：抽样各资源来源，打印实测速度与预计耗时。任何失败都不阻断安装。
function Show-OwVoiceNetworkReport {
    param(
        [Parameter(Mandatory=$true)][string]$ProjectRoot,
        [ValidateSet("CPU", "GPU")][string]$Mode = "GPU",
        [string]$PythonPath = "",
        [switch]$WithTraining
    )
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    $checker = Join-Path $paths.Root "scripts\network_check.py"
    if (-not (Test-Path -LiteralPath $checker -PathType Leaf)) { return }
    $python = $PythonPath
    if ([string]::IsNullOrWhiteSpace($python)) { $python = Find-OwVoiceProbePython $ProjectRoot }
    if ([string]::IsNullOrWhiteSpace($python) -or -not (Test-Path -LiteralPath $python -PathType Leaf)) { return }
    $reportArguments = @($checker, "--project-root", $paths.Root, "--mode", $Mode)
    if ($WithTraining) { $reportArguments += "--with-training" }
    # 系统里没有 CPython 3.10 时，体检表要多列一行"还会下载一份解释器"。
    $needsPython = $true
    try {
        $reportSpec = Read-OwVoiceEnvironmentSpec $paths.Root
        $needsPython = -not (Test-OwVoiceSystemPython -PythonSpec $reportSpec.python)
    } catch { }
    if ($needsPython) { $reportArguments += "--python-download" }
    Write-Host "`n正在体检下载链路（每个来源抽样约 1.5 MB，约 10-30 秒）……" -ForegroundColor Cyan
    try {
        # 不能直接 & $python：PS 5.1 打开 transcript 时会把子进程输出的中日韩字符
        # 写坏（日志里出现「资资源源」这种重复字）。交给追踪进程后，输出会由
        # PowerShell 自己重新打印一遍，屏幕和日志都正常。
        $reportExit = Invoke-OwVoiceTrackedProcess -FilePath $python -Arguments $reportArguments -Activity "正在体检下载链路" -LogRoot $paths.Runtime
        if ($reportExit -ne 0) { Write-Host "网络体检未完成，继续安装。" -ForegroundColor Yellow }
    } catch {
        Write-Host "网络体检未完成，继续安装。" -ForegroundColor Yellow
    }
    Write-Host ""
}
# 返回 uv sync 要用的 --project 目标与附加参数；镜像工程不可用时回落到项目根目录。
function Get-OwVoiceSyncTarget {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [object]$Plan)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    $result = [PSCustomObject]@{ Project = $paths.Root; ExtraArguments = @(); UsingMirror = $false }
    if ($null -eq $Plan -or [string]$Plan.mode -ne "cn") { return $result }
    if (-not (Test-Path -LiteralPath (Join-Path $paths.MirrorProject "uv.lock") -PathType Leaf)) { return $result }
    $result.Project = $paths.MirrorProject
    $result.UsingMirror = $true
    if (-not [string]::IsNullOrWhiteSpace([string]$Plan.pypi.index)) {
        # 默认索引只影响构建隔离环境（如 jieba 的 setuptools）；lock 里的
        # wheel URL 已在镜像工程中改写，--frozen 仍按 lock 的 SHA256 校验。
        $result.ExtraArguments = @("--default-index", [string]$Plan.pypi.index)
    }
    return $result
}

function Get-OwVoiceEnvironmentPath {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot)
    $root = [System.IO.Path]::GetFullPath($ProjectRoot)
    return [PSCustomObject]@{
        Root = $root
        Spec = Join-Path $root "environment-spec.json"
        Runtime = Join-Path $root ".runtime"
        State = Join-Path $root ".runtime\environment-state.json"
        Lock = Join-Path $root ".runtime\environment.lock"
        JournalRoot = Join-Path $root ".runtime\environment-transactions"
        Venv = Join-Path $root ".venv"
        Candidate = Join-Path $root ".venv.next"
        OldVenv = Join-Path $root ".venv.old"
        MirrorPlan = Join-Path $root ".cache\mirror-plan.json"
        MirrorProject = Join-Path $root ".runtime\uv-mirror"
        RuntimePython = Join-Path $root ".runtime\python"
    }
}

function Write-OwVoiceEnvironmentJsonAtomic {
    param([Parameter(Mandatory=$true)][string]$Path, [Parameter(Mandatory=$true)]$Value)
    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $temporary = "$Path.$([Guid]::NewGuid().ToString('N')).tmp"
    try {
        $json = $Value | ConvertTo-Json -Depth 20
        [System.IO.File]::WriteAllText($temporary, $json, $script:OwVoiceEnvironmentUtf8)
        Move-Item -LiteralPath $temporary -Destination $Path -Force
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue }
    }
}

function Enter-OwVoiceEnvironmentLock {
    param([Parameter(Mandatory=$true)][string]$Path)
    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    try {
        return New-Object System.IO.FileStream($Path, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    } catch {
        throw "环境操作正在由另一个 OwVoice 任务执行：$Path"
    }
}

function Test-OwVoiceSha256([object]$Value) { return ([string]$Value -match '^[0-9a-fA-F]{64}$') }

function Get-OwVoiceFileSha256 {
    param([Parameter(Mandatory=$true)][string]$Path)
    $algorithm = [System.Security.Cryptography.SHA256]::Create()
    $stream = $null
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        return ([BitConverter]::ToString($algorithm.ComputeHash($stream))).Replace("-", "").ToLowerInvariant()
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
        $algorithm.Dispose()
    }
}

function Get-OwVoiceAvailableFreeBytes {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot)
    try {
        $root = [System.IO.Path]::GetPathRoot([System.IO.Path]::GetFullPath($ProjectRoot))
        if ([string]::IsNullOrWhiteSpace($root)) { return $null }
        $drive = New-Object System.IO.DriveInfo -ArgumentList $root
        if (-not $drive.IsReady) { return $null }
        return [long]$drive.AvailableFreeSpace
    } catch {
        # 空间信息不可读时交给上层继续执行其他门禁，不把权限异常误报成空间不足。
        return $null
    }
}

function Test-OwVoicePythonCompatible {
    param([object]$Python, [object]$PythonSpec)
    if ($null -eq $Python -or $null -eq $PythonSpec) { return $false }
    $parts = ([string]$Python.version).Split(".")
    $majorMinor = if ($parts.Count -ge 2) { "$($parts[0]).$($parts[1])" } else { "" }
    return [string]$Python.implementation -eq [string]$PythonSpec.implementation -and
        [string]$Python.architecture -eq [string]$PythonSpec.architecture -and
        $majorMinor -eq [string]$PythonSpec.compatible_major_minor
}

function Get-OwVoiceExistingPythonPath {
    param([Parameter(Mandatory=$true)]$PythonSpec)
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($null -eq $command -or -not (Test-Path -LiteralPath $command.Source -PathType Leaf)) { return $null }
    try {
        $info = Get-OwVoicePythonInfo -PythonPath $command.Source
        if (Test-OwVoicePythonCompatible $info $PythonSpec) { return $command.Source }
    } catch { return $null }
    return $null
}

function Read-OwVoiceEnvironmentSpec {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    if (-not (Test-Path -LiteralPath $paths.Spec -PathType Leaf)) { throw "缺少环境规范：$($paths.Spec)" }
    try { $spec = Get-Content -LiteralPath $paths.Spec -Raw -Encoding UTF8 | ConvertFrom-Json } catch { throw "environment-spec.json 不是有效 JSON：$($_.Exception.Message)" }
    if ($null -eq $spec -or $spec.schema -ne $script:OwVoiceEnvironmentSchema) { throw "environment-spec.json schema 无效。" }
    $pythonSpec = $spec.python
    if ($null -eq $pythonSpec -or ([string]$pythonSpec.implementation) -ne "CPython" -or
        ([string]$pythonSpec.version) -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$' -or
        ([string]$pythonSpec.version_range) -ne ">=3.10,<3.11" -or
        ([string]$pythonSpec.compatible_major_minor) -ne "3.10" -or
        @($pythonSpec.tested_versions).Count -lt 2 -or
        @($pythonSpec.tested_versions) -notcontains "3.10.10" -or
        @($pythonSpec.tested_versions) -notcontains "3.10.21" -or
        ([string]$pythonSpec.architecture) -ne "x64" -or ([string]$pythonSpec.source) -ne "existing-system") { throw "environment-spec.json 的 Python 规范无效。" }
    $dependencySpec = $spec.dependencies
    if ($null -eq $dependencySpec -or -not (Test-OwVoiceSha256 $dependencySpec.pyproject_sha256) -or -not (Test-OwVoiceSha256 $dependencySpec.lock_sha256) -or @($dependencySpec.modes).Count -lt 2 -or @($dependencySpec.modes) -notcontains "CPU" -or @($dependencySpec.modes) -notcontains "GPU" -or [string]::IsNullOrWhiteSpace([string]$dependencySpec.training_extra)) { throw "environment-spec.json 的依赖规范无效。" }
    $resourceSpec = $spec.resources
    if ($null -eq $resourceSpec -or $resourceSpec.schema -ne 2 -or ([string]$resourceSpec.lock_file) -ne "resource-lock.json") { throw "environment-spec.json 的资源规范无效。" }
    $toolSpec = $spec.tools
    if ($null -eq $toolSpec -or [string]::IsNullOrWhiteSpace([string]$toolSpec.uv_version) -or -not (Test-OwVoiceSha256 $toolSpec.uv_sha256)) { throw "environment-spec.json 的工具规范无效。" }
    $resourceLockPath = Join-Path $paths.Root ([string]$resourceSpec.lock_file)
    if (-not (Test-Path -LiteralPath $resourceLockPath -PathType Leaf)) { throw "环境规范引用的资源锁不存在：$($resourceSpec.lock_file)" }
    $projectPath = Join-Path $paths.Root "pyproject.toml"
    $lockPath = Join-Path $paths.Root "uv.lock"
    $uvPath = Join-Path $paths.Root "tools\uv\uv.exe"
    if (-not (Test-Path -LiteralPath $projectPath -PathType Leaf) -or -not (Test-Path -LiteralPath $lockPath -PathType Leaf) -or -not (Test-Path -LiteralPath $uvPath -PathType Leaf)) { throw "环境规范依赖的 pyproject.toml、uv.lock 或 uv.exe 缺失。" }
    $actualProjectHash = Get-OwVoiceFileSha256 $projectPath
    $actualLockHash = Get-OwVoiceFileSha256 $lockPath
    $actualUvHash = Get-OwVoiceFileSha256 $uvPath
    if ($actualProjectHash -ne ([string]$dependencySpec.pyproject_sha256).ToLowerInvariant() -or $actualLockHash -ne ([string]$dependencySpec.lock_sha256).ToLowerInvariant() -or $actualUvHash -ne ([string]$toolSpec.uv_sha256).ToLowerInvariant()) { throw "环境规范哈希与实际安装输入不一致。" }
    return $spec
}

function Get-OwVoiceEnvironmentFingerprint {
    param([Parameter(Mandatory=$true)]$Spec, [Parameter(Mandatory=$true)][ValidateSet("CPU", "GPU")][string]$Mode, [Parameter(Mandatory=$true)][bool]$WithTraining)
    $input = "{0}|{1}|{2}|{3}|{4}" -f $Spec.python.version_range, $Spec.dependencies.pyproject_sha256, $Spec.dependencies.lock_sha256, $Mode.ToUpperInvariant(), $WithTraining.ToString().ToLowerInvariant()
    $sha = New-Object System.Security.Cryptography.SHA256Managed
    try { return ([BitConverter]::ToString($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($input)))).Replace("-", "").ToLowerInvariant() } finally { $sha.Dispose() }
}

function New-OwVoiceEnvironmentState {
    param(
        [Parameter(Mandatory=$true)]$Spec,
        [Parameter(Mandatory=$true)][ValidateSet("CPU", "GPU")][string]$Mode,
        [bool]$WithTraining=$false,
        [Parameter(Mandatory=$true)][string]$EnvironmentFingerprint,
        $Python=$null,
        [bool]$Verified=$true,
        [string]$ProjectRoot="",
        [string]$TransactionId=""
    )
    return [PSCustomObject][ordered]@{
        schema = $script:OwVoiceEnvironmentSchema
        project_root = $ProjectRoot
        mode = $Mode.ToUpperInvariant()
        with_training = $WithTraining
        environment_fingerprint = $EnvironmentFingerprint.ToLowerInvariant()
        python = $Python
        python_version = if ($null -ne $Python -and -not [string]::IsNullOrWhiteSpace([string]$Python.version)) { [string]$Python.version } else { [string]$Spec.python.version }
        python_version_range = [string]$Spec.python.version_range
        python_implementation = [string]$Spec.python.implementation
        architecture = [string]$Spec.python.architecture
        pyproject_sha256 = ([string]$Spec.dependencies.pyproject_sha256).ToLowerInvariant()
        lock_sha256 = ([string]$Spec.dependencies.lock_sha256).ToLowerInvariant()
        resource_schema = [int]$Spec.resources.schema
        verified = $Verified
        transaction_id = $TransactionId
        updated_at = [DateTime]::UtcNow.ToString("o")
    }
}

function Get-OwVoicePythonInfo {
    param([Parameter(Mandatory=$true)][string]$PythonPath)
    if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) { return $null }
    $code = "import json,platform,struct,sys; print(json.dumps({'implementation':platform.python_implementation(),'version':'.'.join(str(x) for x in sys.version_info[:3]),'architecture':'x64' if struct.calcsize('P') * 8 == 64 else 'x86'}, ensure_ascii=False))"
    try {
        $output = & $PythonPath -c $code 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        return (($output -join "") | ConvertFrom-Json)
    } catch { return $null }
}

function Get-OwVoiceEnvironmentState {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [switch]$MigrateLegacy)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    if (Test-Path -LiteralPath $paths.State -PathType Leaf) {
        try { $state = Get-Content -LiteralPath $paths.State -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return $null }
        if ($null -eq $state -or $state.schema -ne $script:OwVoiceEnvironmentSchema) { return $null }
        return $state
    }
    if (-not $MigrateLegacy) { return $null }
    $legacyPath = Join-Path $paths.Root ".cache\setup-state.json"
    if (-not (Test-Path -LiteralPath $legacyPath -PathType Leaf)) { return $null }
    try { $legacy = Get-Content -LiteralPath $legacyPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return $null }
    if ($null -eq $legacy -or $legacy.schema -ne 2 -or $legacy.dependenciesReady -ne $true -or [string]$legacy.mode -notin @("CPU", "GPU")) { return $null }
    $spec = Read-OwVoiceEnvironmentSpec $paths.Root
    $mode = ([string]$legacy.mode).ToUpperInvariant()
    $withTraining = ($legacy.trainingReady -eq $true)
    $fingerprint = Get-OwVoiceEnvironmentFingerprint $spec $mode $withTraining
    $pythonInfo = Get-OwVoicePythonInfo (Join-Path $paths.Venv "Scripts\python.exe")
    $migrated = [ordered]@{
        schema=$script:OwVoiceEnvironmentSchema; project_root=$paths.Root; mode=$mode; with_training=$withTraining
        environment_fingerprint=$fingerprint; python=[string]$legacy.python
        python_version=if ($null -ne $pythonInfo) { [string]$pythonInfo.version } else { [string]$spec.python.version }; python_version_range=[string]$spec.python.version_range; python_implementation=[string]$spec.python.implementation
        architecture=[string]$spec.python.architecture; pyproject_sha256=([string]$spec.dependencies.pyproject_sha256).ToLowerInvariant()
        lock_sha256=([string]$spec.dependencies.lock_sha256).ToLowerInvariant(); resource_schema=[int]$spec.resources.schema
        verified=$true; legacy=$true; legacy_fingerprint=[string]$legacy.environmentSha256; migrated_at=[DateTime]::UtcNow.ToString("o")
    }
    Write-OwVoiceEnvironmentJsonAtomic -Path $paths.State -Value $migrated
    return ([PSCustomObject]$migrated)
}

function Get-OwVoiceEnvironmentPlan {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][ValidateSet("CPU", "GPU")][string]$Mode, [bool]$WithTraining=$false, [switch]$MigrateLegacy)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    $spec = Read-OwVoiceEnvironmentSpec $paths.Root
    $mode = $Mode.ToUpperInvariant()
    $fingerprint = Get-OwVoiceEnvironmentFingerprint $spec $mode $WithTraining
    $pythonPath = Join-Path $paths.Venv "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $paths.Venv -PathType Container)) { return [PSCustomObject]@{ schema=1; action="create"; reason="missing_environment"; mode=$mode; with_training=$WithTraining; environment_fingerprint=$fingerprint } }
    if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) { return [PSCustomObject]@{ schema=1; action="repair"; reason="python_missing"; mode=$mode; with_training=$WithTraining; environment_fingerprint=$fingerprint } }
    $state = Get-OwVoiceEnvironmentState -ProjectRoot $paths.Root -MigrateLegacy:$MigrateLegacy
    if ($null -eq $state) { return [PSCustomObject]@{ schema=1; action="repair"; reason="state_missing_or_invalid"; mode=$mode; with_training=$WithTraining; environment_fingerprint=$fingerprint } }
    $python = Get-OwVoicePythonInfo $pythonPath
    if (-not (Test-OwVoicePythonCompatible $python $spec.python)) { return [PSCustomObject]@{ schema=1; action="repair"; reason="python_incompatible"; mode=$mode; with_training=$WithTraining; environment_fingerprint=$fingerprint } }
    if ([string]$state.mode -ne $mode -or ($state.with_training -eq $true) -ne $WithTraining) { return [PSCustomObject]@{ schema=1; action="migrate"; reason="mode_or_training_changed"; mode=$mode; with_training=$WithTraining; environment_fingerprint=$fingerprint } }
    if ([string]$state.environment_fingerprint -ne $fingerprint -or $state.legacy -eq $true) { return [PSCustomObject]@{ schema=1; action="migrate"; reason="spec_changed_or_legacy_state"; mode=$mode; with_training=$WithTraining; environment_fingerprint=$fingerprint } }
    return [PSCustomObject]@{ schema=1; action="reuse"; reason="environment_matches_spec"; mode=$mode; with_training=$WithTraining; environment_fingerprint=$fingerprint }
}

function Test-OwVoiceEnvironmentPreflight {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][ValidateSet("CPU", "GPU")][string]$Mode, [bool]$WithTraining=$false, [long]$RequiredFreeBytes=0, [string]$UvPath="")
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    try { $spec = Read-OwVoiceEnvironmentSpec $paths.Root } catch { return [PSCustomObject]@{ ok=$false; code="ENV_SPEC_INVALID"; message=$_.Exception.Message } }
    if (-not [Environment]::Is64BitOperatingSystem) { return [PSCustomObject]@{ ok=$false; code="ENV_OS_UNSUPPORTED"; message="仅支持 64 位 Windows。" } }
    if ($paths.Root.Length -gt 180) { return [PSCustomObject]@{ ok=$false; code="ENV_PATH_TOO_LONG"; message="项目路径过长。" } }
    if ([string]::IsNullOrWhiteSpace($UvPath)) { $UvPath = Join-Path $paths.Root "tools\uv\uv.exe" }
    if (-not (Test-Path -LiteralPath $UvPath -PathType Leaf)) { return [PSCustomObject]@{ ok=$false; code="ENV_UV_MISSING"; message="缺少固定版本 uv：$UvPath" } }
    if ((Get-OwVoiceFileSha256 $UvPath) -ne ([string]$spec.tools.uv_sha256).ToLowerInvariant()) { return [PSCustomObject]@{ ok=$false; code="ENV_UV_HASH_MISMATCH"; message="固定版本 uv 校验失败。" } }
    if ($RequiredFreeBytes -gt 0) { $freeBytes = Get-OwVoiceAvailableFreeBytes -ProjectRoot $paths.Root; if ($null -eq $freeBytes -or [long]$freeBytes -lt $RequiredFreeBytes) { return [PSCustomObject]@{ ok=$false; code="ENV_DISK_SPACE_INSUFFICIENT"; message="磁盘可用空间不足或无法读取。" } } }
    return [PSCustomObject]@{ ok=$true; code="OK"; mode=$Mode.ToUpperInvariant(); with_training=$WithTraining; python_version=[string]$spec.python.version; python_version_range=[string]$spec.python.version_range; uv_path=[System.IO.Path]::GetFullPath($UvPath) }
}

function ConvertTo-OwVoiceProcessArgument {
    param([Parameter(Mandatory=$true)][string]$Value)
    return '"' + $Value.Replace('"', '\"') + '"'
}

function Invoke-OwVoiceTrackedProcess {
    param(
        [Parameter(Mandatory=$true)][string]$FilePath,
        [Parameter(Mandatory=$true)][string[]]$Arguments,
        [Parameter(Mandatory=$true)][string]$Activity,
        [Parameter(Mandatory=$true)][string]$LogRoot,
        [string]$WorkingDirectory="",
        [int[]]$AcceptExitCodes=@(0)
    )
    New-Item -ItemType Directory -Force -Path $LogRoot | Out-Null
    if ([string]::IsNullOrWhiteSpace($WorkingDirectory)) { $WorkingDirectory = $LogRoot }
    $token = [Guid]::NewGuid().ToString("N")
    $stdoutPath = Join-Path $LogRoot ("process-" + $token + ".out.log")
    $stderrPath = Join-Path $LogRoot ("process-" + $token + ".err.log")
    $argumentLine = (@($Arguments) | ForEach-Object { ConvertTo-OwVoiceProcessArgument ([string]$_) }) -join " "
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $script:OwVoiceLastProcessFailureDetail = ""
    $script:OwVoiceLastProcessFailureLogs = ""
    $process = $null
    $accepted = $false
    try {
        $startInfo = New-Object System.Diagnostics.ProcessStartInfo
        $startInfo.FileName = $FilePath
        $startInfo.Arguments = $argumentLine
        $startInfo.WorkingDirectory = $WorkingDirectory
        $startInfo.UseShellExecute = $false
        $startInfo.CreateNoWindow = $true
        $startInfo.RedirectStandardOutput = $true
        $startInfo.RedirectStandardError = $true
        $startInfo.StandardOutputEncoding = [System.Text.Encoding]::UTF8
        $startInfo.StandardErrorEncoding = [System.Text.Encoding]::UTF8
        $process = New-Object System.Diagnostics.Process
        $process.StartInfo = $startInfo
        if (-not $process.Start()) { throw "无法启动子进程：$FilePath" }
        # 逐行读取、边读边回显：以前用 ReadToEndAsync，下载进度要等整个子进程
        # 结束才一次性刷出来，用户在长下载（预训练 1.7 GB）期间什么都看不到。
        $stdoutLines = New-Object System.Collections.Generic.List[string]
        $stderrLines = New-Object System.Collections.Generic.List[string]
        $outTask = $process.StandardOutput.ReadLineAsync()
        $errTask = $process.StandardError.ReadLineAsync()
        $lastStatus = ""
        $progressClock = [Diagnostics.Stopwatch]::StartNew()
        $idleClock = [Diagnostics.Stopwatch]::StartNew()
        while ($null -ne $outTask -or $null -ne $errTask) {
            $consumed = 0
            while ($null -ne $outTask -and $outTask.IsCompleted -and $consumed -lt 200) {
                $line = $null
                try { $line = $outTask.Result } catch { $line = $null }
                if ($null -eq $line) { $outTask = $null; break }
                $stdoutLines.Add($line)
                Write-Host $line
                if (-not [string]::IsNullOrWhiteSpace($line)) { $lastStatus = $line.Trim() }
                $outTask = $process.StandardOutput.ReadLineAsync()
                $consumed++
            }
            while ($null -ne $errTask -and $errTask.IsCompleted -and $consumed -lt 200) {
                $line = $null
                try { $line = $errTask.Result } catch { $line = $null }
                if ($null -eq $line) { $errTask = $null; break }
                $stderrLines.Add($line)
                Write-Host $line
                if (-not [string]::IsNullOrWhiteSpace($line)) { $lastStatus = $line.Trim() }
                $errTask = $process.StandardError.ReadLineAsync()
                $consumed++
            }
            if ($consumed -gt 0) { $idleClock.Restart() }
            if ($progressClock.Elapsed.TotalSeconds -ge 1) {
                $status = "已用时 {0:N0} 秒" -f $watch.Elapsed.TotalSeconds
                if (-not [string]::IsNullOrWhiteSpace($lastStatus)) {
                    $tail = if ($lastStatus.Length -gt 90) { $lastStatus.Substring(0, 90) + "…" } else { $lastStatus }
                    $status += " · " + $tail
                }
                Write-Progress -Activity $Activity -Status $status
                $progressClock.Restart()
            }
            if ($consumed -eq 0) {
                # 子进程已退出但管道没关（例如被孙进程继承）时不要死等。
                if ($process.HasExited -and $idleClock.Elapsed.TotalSeconds -ge 2) { break }
                Start-Sleep -Milliseconds 60
            }
        }
        $process.WaitForExit()
        Write-Progress -Activity $Activity -Completed
        $stdoutText = ($stdoutLines -join [Environment]::NewLine)
        $stderrText = ($stderrLines -join [Environment]::NewLine)
        # 日志只是诊断信息：目录被清理、被杀软占用都不该让整个步骤失败。
        try {
            New-Item -ItemType Directory -Force -Path $LogRoot | Out-Null
            [System.IO.File]::WriteAllText($stdoutPath, $stdoutText, $script:OwVoiceEnvironmentUtf8)
            [System.IO.File]::WriteAllText($stderrPath, $stderrText, $script:OwVoiceEnvironmentUtf8)
        } catch {
            Write-Host ("（子进程日志写入失败，已忽略：{0}）" -f $_.Exception.Message) -ForegroundColor DarkYellow
        }
        $accepted = [int]$process.ExitCode -in @($AcceptExitCodes)
        if (-not $accepted) {
            $detailLines = @(@($stderrLines) + @($stdoutLines) | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) } | Select-Object -Last 20)
            $script:OwVoiceLastProcessFailureDetail = ($detailLines -join " | ").Trim()
            $script:OwVoiceLastProcessFailureLogs = "$stdoutPath；$stderrPath"
        }
        return [int]$process.ExitCode
    } catch {
        if ([string]::IsNullOrWhiteSpace($script:OwVoiceLastProcessFailureDetail)) {
            $script:OwVoiceLastProcessFailureDetail = ([string]$_.Exception.Message).Trim()
        }
        $script:OwVoiceLastProcessFailureLogs = "$stdoutPath；$stderrPath"
        throw
    } finally {
        $watch.Stop()
        Write-Progress -Activity $Activity -Completed
        if ($null -ne $process) { $process.Dispose() }
        if ($accepted) { Remove-Item -LiteralPath $stdoutPath, $stderrPath -Force -ErrorAction SilentlyContinue }
    }
}

function Get-OwVoiceLastProcessFailureMessage {
    if (-not [string]::IsNullOrWhiteSpace($script:OwVoiceLastProcessFailureDetail)) {
        return "$($script:OwVoiceLastProcessFailureDetail)（子进程日志：$($script:OwVoiceLastProcessFailureLogs)）"
    }
    if (-not [string]::IsNullOrWhiteSpace($script:OwVoiceLastProcessFailureLogs)) {
        return "子进程未返回可读错误；日志：$($script:OwVoiceLastProcessFailureLogs)"
    }
    return ""
}

# 系统里是否已有可用的 CPython 3.10.x x64。
function Test-OwVoiceSystemPython {
    param([Parameter(Mandatory=$true)][object]$PythonSpec)
    return -not [string]::IsNullOrWhiteSpace((Get-OwVoiceExistingPythonPath -PythonSpec $PythonSpec))
}

# 在 .runtime\python 下查找已经下载过的托管 CPython（uv 的托管发行版目录）。
function Find-OwVoiceManagedPython {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][object]$PythonSpec)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    if (-not (Test-Path -LiteralPath $paths.RuntimePython -PathType Container)) { return "" }
    foreach ($exe in @(Get-ChildItem -LiteralPath $paths.RuntimePython -Filter "python.exe" -Recurse -File -ErrorAction SilentlyContinue)) {
        try {
            $info = Get-OwVoicePythonInfo $exe.FullName
            if (Test-OwVoicePythonCompatible $info $PythonSpec) { return $exe.FullName }
        } catch { }
    }
    return ""
}

# 用内置 uv 下载托管 CPython 到 .runtime\python，返回解释器路径（失败返回空串）。
#
# 为什么需要它：发布包不附带 Python，而 setup 原先要求系统里已有 CPython 3.10，
# 没装过的用户会直接卡住。uv 可以自取 python-build-standalone 的构建，
# 下载约 21 MB、安装后约 57 MB，不需要管理员权限，也不写注册表。
function Install-OwVoiceManagedPython {
    param(
        [Parameter(Mandatory=$true)][string]$ProjectRoot,
        [Parameter(Mandatory=$true)][string]$UvPath,
        [Parameter(Mandatory=$true)][object]$PythonSpec,
        [string]$Mirror = ""
    )
    $found = Find-OwVoiceManagedPython -ProjectRoot $ProjectRoot -PythonSpec $PythonSpec
    if (-not [string]::IsNullOrWhiteSpace($found)) { return $found }

    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    New-Item -ItemType Directory -Force -Path $paths.RuntimePython | Out-Null
    $env:UV_PYTHON_INSTALL_DIR = $paths.RuntimePython

    # 请求顺序：spec 里最新的 tested_versions → 3.10 主线兜底。
    # 3.10.10 在 Windows 上没有 python-build-standalone 构建，所以不能只认 version。
    $ordered = @()
    foreach ($candidate in @($PythonSpec.tested_versions)) {
        try { $ordered += [PSCustomObject]@{ Text = [string]$candidate; Version = [version]([string]$candidate) } } catch { }
    }
    $requests = @()
    foreach ($item in @($ordered | Sort-Object -Property Version -Descending)) { $requests += $item.Text }
    $requests += [string]$PythonSpec.compatible_major_minor
    $requests = @($requests | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)

    foreach ($request in $requests) {
        Write-Host "正在下载托管 CPython $request（约 21 MB，安装后约 57 MB，无需预装 Python）。" -ForegroundColor Cyan
        $installArguments = @("python", "install", $request, "--install-dir", $paths.RuntimePython, "--no-bin", "--no-registry")
        if (-not [string]::IsNullOrWhiteSpace($Mirror)) { $installArguments += @("--mirror", $Mirror) }
        $exitCode = Invoke-OwVoiceTrackedProcess -FilePath $UvPath -Arguments $installArguments -Activity "正在下载 CPython $request" -LogRoot $paths.Runtime
        if ($exitCode -eq 0) {
            $found = Find-OwVoiceManagedPython -ProjectRoot $ProjectRoot -PythonSpec $PythonSpec
            if (-not [string]::IsNullOrWhiteSpace($found)) { return $found }
        }
        Write-Host "CPython $request 获取失败，尝试下一个版本……" -ForegroundColor Yellow
    }
    return ""
}
function New-OwVoiceCandidateEnvironment {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][string]$TransactionId, [Parameter(Mandatory=$true)][string]$CandidatePath, [Parameter(Mandatory=$true)][ValidateSet("CPU", "GPU")][string]$Mode, [bool]$WithTraining=$false, [string]$UvPath="")
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot
    try { $candidate = [System.IO.Path]::GetFullPath($CandidatePath) } catch { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_PATH_INVALID"; message="候选环境路径无效。" } }
    if (-not $candidate.Equals([System.IO.Path]::GetFullPath($paths.Candidate), [System.StringComparison]::OrdinalIgnoreCase)) { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_PATH_INVALID"; message="候选环境必须是项目目录下的 .venv.next。" } }
    $parsed = [Guid]::Empty
    if (-not [Guid]::TryParse($TransactionId, [ref]$parsed)) { return [PSCustomObject]@{ ok=$false; code="ENV_TRANSACTION_ID_INVALID"; message="事务 ID 无效。" } }
    # 候选环境是否已存在，要等拿到环境锁之后再判断：那时才能区分
    # "另一个安装正在用" 和 "上次被中途关掉留下的残骸"。
    if ([string]::IsNullOrWhiteSpace($UvPath)) { $UvPath = Join-Path $paths.Root "tools\uv\uv.exe" }
    if (-not (Test-Path -LiteralPath $UvPath -PathType Leaf)) { return [PSCustomObject]@{ ok=$false; code="ENV_UV_MISSING"; message="缺少固定版本 uv。" } }
    $spec = Read-OwVoiceEnvironmentSpec $paths.Root
    $lock = $null; $created = $false
    $savedProjectEnvironment = $env:UV_PROJECT_ENVIRONMENT; $savedPythonInstallDir = $env:UV_PYTHON_INSTALL_DIR; $savedCacheDir = $env:UV_CACHE_DIR; $savedPythonMirror = $env:UV_PYTHON_INSTALL_MIRROR
    try {
        $lock = Enter-OwVoiceEnvironmentLock $paths.Lock
        $runtimePython = $paths.RuntimePython; $cache = Join-Path $paths.Root ".cache\uv"
        New-Item -ItemType Directory -Force -Path $cache | Out-Null
        $env:UV_PROJECT_ENVIRONMENT = $candidate; $env:UV_CACHE_DIR = $cache
        # 托管解释器固定落在项目内：既能随应用一起卸载，也不会污染全局 uv 目录。
        $env:UV_PYTHON_INSTALL_DIR = $runtimePython
        $mirrorPlan = Get-OwVoiceMirrorPlan $paths.Root
        $pythonMirror = if ($null -ne $mirrorPlan) { [string]$mirrorPlan.python_mirror } else { "" }
        $source = "fresh"
        # 上次运行可能被中途关掉（关窗 / 断电 / 强杀），留下一个没提交的候选环境。
        # 只要它还指向兼容的 3.10.x x64，就直接在它上面继续同步：uv sync 幂等，
        # 会补齐缺的包并复用已下载的 wheel，没必要整份删掉重下几个 GB。
        $resumeCandidate = $false
        if (Test-Path -LiteralPath $candidate) {
            $leftover = Get-OwVoicePythonInfo (Join-Path $candidate "Scripts\python.exe")
            if (Test-OwVoicePythonCompatible $leftover $spec.python) {
                Write-Host "发现上次中断留下的候选环境，直接在它上面继续同步依赖（已下载的包会复用）。" -ForegroundColor Yellow
                $resumeCandidate = $true
                $source = "resumed"
            } else {
                Write-Host "清理上次中断留下的不可用候选环境，然后重建。" -ForegroundColor Yellow
                try { Remove-Item -LiteralPath $candidate -Recurse -Force -ErrorAction Stop }
                catch { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_STALE_LOCKED"; message="无法清理上次中断留下的候选环境（可能仍被占用）：$($_.Exception.Message)" } }
            }
        }
        $currentPython = Join-Path $paths.Venv "Scripts\python.exe"
        $currentInfo = Get-OwVoicePythonInfo $currentPython
        if ($resumeCandidate) {
            # 候选环境已在位，跳过复制与创建，直接进入依赖同步。
        } elseif ((Test-Path -LiteralPath $paths.Venv -PathType Container) -and (Test-OwVoicePythonCompatible $currentInfo $spec.python)) {
            Write-Host "正在复制并复用旧环境；文件较多时需要几分钟，请勿关闭窗口。" -ForegroundColor Cyan
            $copyWatch = [Diagnostics.Stopwatch]::StartNew()
            $copyExitCode = Invoke-OwVoiceTrackedProcess -FilePath "robocopy.exe" -Arguments @($paths.Venv, $candidate, "/E", "/COPY:DAT", "/DCOPY:DAT", "/R:2", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP") -Activity "正在复制并复用旧环境" -LogRoot $paths.Runtime -WorkingDirectory $paths.Root -AcceptExitCodes @(0, 1, 2, 3, 4, 5, 6, 7)
            $copyWatch.Stop()
            if ($copyExitCode -gt 7) { throw "旧环境复制失败，robocopy 退出码：$copyExitCode" }
            Write-Host ("旧环境复制完成，已用时 {0:N0} 秒。" -f $copyWatch.Elapsed.TotalSeconds) -ForegroundColor Green
            $source = "cloned"
        } else {
            $existingPython = Get-OwVoiceExistingPythonPath -PythonSpec $spec.python
            if ([string]::IsNullOrWhiteSpace($existingPython)) {
                Write-Host "未找到系统 CPython 3.10.x，改用内置 uv 下载托管解释器。" -ForegroundColor Yellow
                $existingPython = Install-OwVoiceManagedPython -ProjectRoot $paths.Root -UvPath $UvPath -PythonSpec $spec.python -Mirror $pythonMirror
                if ([string]::IsNullOrWhiteSpace($existingPython)) {
                    throw "无法获取 CPython 3.10.x：内置下载失败。请检查网络后重试，或手动安装 Python $($spec.python.version) x64 并加入 PATH。"
                }
            }
            Write-Host "正在创建候选 Python 3.10.x 环境。" -ForegroundColor Cyan
            $venvExitCode = Invoke-OwVoiceTrackedProcess -FilePath $UvPath -Arguments @("venv", $candidate, "--python", $existingPython) -Activity "正在创建候选 Python 环境" -LogRoot $paths.Runtime
            if ($venvExitCode -ne 0) { throw "候选 Python 环境创建失败。" }
        }
        if (-not (Test-Path -LiteralPath $candidate -PathType Container)) { throw "候选 Python 环境创建失败。" }
        $created = $true
        $syncTarget = Get-OwVoiceSyncTarget -ProjectRoot $paths.Root -Plan (Get-OwVoiceMirrorPlan $paths.Root)
        if ($syncTarget.UsingMirror) {
            Write-Host "依赖将从国内镜像下载（lock 中的 wheel URL 已改写，SHA256 校验不变）。" -ForegroundColor Cyan
        }
        $arguments = @("sync", "--project", $syncTarget.Project, "--frozen", "--extra", $Mode.ToLowerInvariant(), "--no-dev", "--no-install-project")
        if ($WithTraining) { $arguments += @("--extra", [string]$spec.dependencies.training_extra) }
        $arguments += $syncTarget.ExtraArguments
        Write-Host "正在按锁文件同步依赖；出现 Uninstalled 表示移除旧环境中不再需要的包，不是在卸载 OwVoice。" -ForegroundColor Cyan
        $syncWatch = [Diagnostics.Stopwatch]::StartNew()
        $syncExitCode = Invoke-OwVoiceTrackedProcess -FilePath $UvPath -Arguments $arguments -Activity "正在按锁文件同步依赖" -LogRoot $paths.Runtime
        if ($syncExitCode -ne 0 -and $syncTarget.UsingMirror) {
            # 镜像不可用时不能让用户卡死：回落到官方锁文件再试一次。
            Write-Host "国内镜像同步失败，正在改用官方源重试……" -ForegroundColor Yellow
            $fallback = @("sync", "--project", $paths.Root, "--frozen", "--extra", $Mode.ToLowerInvariant(), "--no-dev", "--no-install-project")
            if ($WithTraining) { $fallback += @("--extra", [string]$spec.dependencies.training_extra) }
            $syncExitCode = Invoke-OwVoiceTrackedProcess -FilePath $UvPath -Arguments $fallback -Activity "正在改用官方源同步依赖" -LogRoot $paths.Runtime
        }
        $syncWatch.Stop()
        if ($syncExitCode -ne 0) { throw "候选环境依赖安装失败。" }
        Write-Host ("依赖同步完成，已用时 {0:N0} 秒。" -f $syncWatch.Elapsed.TotalSeconds) -ForegroundColor Green
        return [PSCustomObject]@{ ok=$true; code="OK"; phase="candidate_created"; transaction_id=$TransactionId; candidate_path=$candidate; mode=$Mode.ToUpperInvariant(); with_training=$WithTraining; source=$source }
    } catch {
        if ($created -and (Test-Path -LiteralPath $candidate)) { Remove-Item -LiteralPath $candidate -Recurse -Force -ErrorAction SilentlyContinue }
        return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_CREATE_FAILED"; message=$_.Exception.Message; transaction_id=$TransactionId }
    } finally {
        if ($null -ne $lock) { $lock.Dispose() }
        if ($null -eq $savedProjectEnvironment) { Remove-Item Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue } else { $env:UV_PROJECT_ENVIRONMENT = $savedProjectEnvironment }
        if ($null -eq $savedPythonInstallDir) { Remove-Item Env:UV_PYTHON_INSTALL_DIR -ErrorAction SilentlyContinue } else { $env:UV_PYTHON_INSTALL_DIR = $savedPythonInstallDir }
        if ($null -eq $savedCacheDir) { Remove-Item Env:UV_CACHE_DIR -ErrorAction SilentlyContinue } else { $env:UV_CACHE_DIR = $savedCacheDir }
        if ($null -eq $savedPythonMirror) { Remove-Item Env:UV_PYTHON_INSTALL_MIRROR -ErrorAction SilentlyContinue } else { $env:UV_PYTHON_INSTALL_MIRROR = $savedPythonMirror }
    }
}

function Test-OwVoiceCandidateEnvironment {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][string]$TransactionId, [Parameter(Mandatory=$true)][string]$CandidatePath, [Parameter(Mandatory=$true)][ValidateSet("CPU", "GPU")][string]$Mode, [bool]$WithTraining=$false, [switch]$VerifyProjectResources)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot; $candidate = [System.IO.Path]::GetFullPath($CandidatePath)
    if (-not $candidate.Equals([System.IO.Path]::GetFullPath($paths.Candidate), [System.StringComparison]::OrdinalIgnoreCase)) { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_PATH_INVALID"; message="候选环境路径无效。" } }
    $python = Join-Path $candidate "Scripts\python.exe"; $verifier = Join-Path $paths.Root "scripts\environment\verify_environment.py"; $runtimeVerifier = Join-Path $paths.Root "scripts\verify_runtime.py"
    if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or -not (Test-Path -LiteralPath $verifier -PathType Leaf) -or -not (Test-Path -LiteralPath $runtimeVerifier -PathType Leaf)) { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_INCOMPLETE"; message="候选环境缺少 Python 或验证器。" } }
    $outputPath = Join-Path $paths.Runtime ("environment-candidate-" + $TransactionId + ".json")
    try {
        New-Item -ItemType Directory -Force -Path $paths.Runtime | Out-Null
        $verifyArgs = @($verifier, "--project-root", $paths.Root, "--mode", $Mode.ToLowerInvariant(), "--output", $outputPath)
        if ($WithTraining) { $verifyArgs += "--with-training" }
        $verifyExitCode = Invoke-OwVoiceTrackedProcess -FilePath $python -Arguments $verifyArgs -Activity "正在校验候选环境依赖" -LogRoot $paths.Runtime -WorkingDirectory $paths.Root
        if ($verifyExitCode -ne 0 -or -not (Test-Path -LiteralPath $outputPath -PathType Leaf)) {
            $failure = Get-OwVoiceLastProcessFailureMessage
            if ([string]::IsNullOrWhiteSpace($failure)) { $failure = "候选环境校验器未生成结果。" }
            throw $failure
        }
        $result = Get-Content -LiteralPath $outputPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($result.ok -ne $true) { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_VERIFY_FAILED"; result=$result } }
        if ($VerifyProjectResources) {
            $runtimeArgs = @($runtimeVerifier, "--project-dir", $paths.Root)
            if ($WithTraining) { $runtimeArgs += "--training" }
            $runtimeExitCode = Invoke-OwVoiceTrackedProcess -FilePath $python -Arguments $runtimeArgs -Activity "正在校验候选环境运行资源" -LogRoot $paths.Runtime -WorkingDirectory $paths.Root
            if ($runtimeExitCode -ne 0) { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_RUNTIME_VERIFY_FAILED"; message=(Get-OwVoiceLastProcessFailureMessage); result=$result } }
        }
        return [PSCustomObject]@{ ok=$true; code="OK"; phase="candidate_verified"; transaction_id=$TransactionId; candidate_path=$candidate; state=$result }
    } catch { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_VERIFY_FAILED"; message=$_.Exception.Message; transaction_id=$TransactionId } }
}

function Get-OwVoiceEnvironmentJournalPath { param($Paths, [string]$TransactionId) return Join-Path $Paths.JournalRoot ($TransactionId + ".json") }

function Switch-OwVoiceEnvironment {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][string]$TransactionId, [Parameter(Mandatory=$true)][string]$CandidatePath, [Parameter(Mandatory=$true)]$State)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot; $candidate = [System.IO.Path]::GetFullPath($CandidatePath)
    if (-not $candidate.Equals([System.IO.Path]::GetFullPath($paths.Candidate), [System.StringComparison]::OrdinalIgnoreCase) -or -not (Test-Path -LiteralPath $candidate -PathType Container)) { return [PSCustomObject]@{ ok=$false; code="ENV_CANDIDATE_PATH_INVALID"; message="候选环境不存在或路径无效。" } }
    if (Test-Path -LiteralPath $paths.OldVenv) { return [PSCustomObject]@{ ok=$false; code="ENV_OLD_ENVIRONMENT_EXISTS"; message="已有未完成环境事务，拒绝覆盖 .venv.old。" } }
    $parsed = [Guid]::Empty; if (-not [Guid]::TryParse($TransactionId, [ref]$parsed)) { return [PSCustomObject]@{ ok=$false; code="ENV_TRANSACTION_ID_INVALID"; message="事务 ID 无效。" } }
    $journalPath = Get-OwVoiceEnvironmentJournalPath $paths $TransactionId; if (Test-Path -LiteralPath $journalPath) { return [PSCustomObject]@{ ok=$false; code="ENV_TRANSACTION_EXISTS"; message="环境事务已存在。" } }
    $lock = $null; $movedOld = $false; $movedCandidate = $false; $stateBackup = Join-Path $paths.Runtime ("environment-state-" + $TransactionId + ".bak")
    try {
        $lock = Enter-OwVoiceEnvironmentLock $paths.Lock
        $journal = [ordered]@{ schema=1; transaction_id=$TransactionId; phase="prepared"; project_root=$paths.Root; candidate_path=$candidate; current_path=$paths.Venv; old_path=$paths.OldVenv; state_path=$paths.State; state_backup_path=$stateBackup; previous_state_exists=(Test-Path -LiteralPath $paths.State -PathType Leaf) }
        Write-OwVoiceEnvironmentJsonAtomic -Path $journalPath -Value $journal
        if (Test-Path -LiteralPath $paths.Venv) { Move-Item -LiteralPath $paths.Venv -Destination $paths.OldVenv -Force; $movedOld = $true }
        Move-Item -LiteralPath $candidate -Destination $paths.Venv -Force; $movedCandidate = $true
        if (Test-Path -LiteralPath $paths.State -PathType Leaf) { Move-Item -LiteralPath $paths.State -Destination $stateBackup -Force }
        $stateObject = [ordered]@{}; foreach ($property in $State.PSObject.Properties) { $stateObject[$property.Name] = $property.Value }
        $stateObject["schema"] = $script:OwVoiceEnvironmentSchema; $stateObject["project_root"] = $paths.Root; $stateObject["transaction_id"] = $TransactionId; $stateObject["updated_at"] = [DateTime]::UtcNow.ToString("o")
        Write-OwVoiceEnvironmentJsonAtomic -Path $paths.State -Value $stateObject
        $journal.phase = "switched"; Write-OwVoiceEnvironmentJsonAtomic -Path $journalPath -Value $journal
        return [PSCustomObject]@{ ok=$true; code="OK"; phase="switched"; transaction_id=$TransactionId; state_path=$paths.State }
    } catch {
        if ($movedCandidate -and (Test-Path -LiteralPath $paths.Venv) -and -not (Test-Path -LiteralPath $candidate)) { Move-Item -LiteralPath $paths.Venv -Destination $candidate -Force }
        if ($movedOld -and (Test-Path -LiteralPath $paths.OldVenv) -and -not (Test-Path -LiteralPath $paths.Venv)) { Move-Item -LiteralPath $paths.OldVenv -Destination $paths.Venv -Force }
        if (Test-Path -LiteralPath $stateBackup) { Move-Item -LiteralPath $stateBackup -Destination $paths.State -Force }
        if (Test-Path -LiteralPath $journalPath) { Remove-Item -LiteralPath $journalPath -Force -ErrorAction SilentlyContinue }
        return [PSCustomObject]@{ ok=$false; code="ENV_SWITCH_FAILED"; message=$_.Exception.Message; transaction_id=$TransactionId }
    } finally { if ($null -ne $lock) { $lock.Dispose() } }
}

function Restore-OwVoiceEnvironment {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][string]$TransactionId)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot; $journalPath = Get-OwVoiceEnvironmentJournalPath $paths $TransactionId
    if (-not (Test-Path -LiteralPath $journalPath -PathType Leaf)) { return [PSCustomObject]@{ ok=$false; code="ENV_TRANSACTION_NOT_FOUND"; message="找不到环境事务。" } }
    try { $journal = Get-Content -LiteralPath $journalPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return [PSCustomObject]@{ ok=$false; code="ENV_JOURNAL_INVALID"; message="环境事务记录损坏。" } }
    $lock = $null
    try {
        $lock = Enter-OwVoiceEnvironmentLock $paths.Lock
        if (Test-Path -LiteralPath $paths.Venv) { Remove-Item -LiteralPath $paths.Venv -Recurse -Force }
        if (Test-Path -LiteralPath $paths.Candidate) { Remove-Item -LiteralPath $paths.Candidate -Recurse -Force }
        if (Test-Path -LiteralPath $paths.OldVenv) { Move-Item -LiteralPath $paths.OldVenv -Destination $paths.Venv -Force }
        if (Test-Path -LiteralPath ([string]$journal.state_backup_path)) { Move-Item -LiteralPath ([string]$journal.state_backup_path) -Destination $paths.State -Force } elseif ($journal.previous_state_exists -ne $true -and (Test-Path -LiteralPath $paths.State)) { Remove-Item -LiteralPath $paths.State -Force }
        Remove-Item -LiteralPath $journalPath -Force
        return [PSCustomObject]@{ ok=$true; code="OK"; phase="rolled_back"; transaction_id=$TransactionId }
    } catch { return [PSCustomObject]@{ ok=$false; code="ENV_RESTORE_FAILED"; message=$_.Exception.Message; transaction_id=$TransactionId } } finally { if ($null -ne $lock) { $lock.Dispose() } }
}

function Complete-OwVoiceEnvironmentTransaction {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][string]$TransactionId, $State=$null)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot; $journalPath = Get-OwVoiceEnvironmentJournalPath $paths $TransactionId
    if (-not (Test-Path -LiteralPath $journalPath -PathType Leaf)) {
        if ($null -ne $State) { Write-OwVoiceEnvironmentJsonAtomic -Path $paths.State -Value $State; return [PSCustomObject]@{ ok=$true; code="OK"; phase="state_saved"; transaction_id=$TransactionId } }
        return [PSCustomObject]@{ ok=$false; code="ENV_TRANSACTION_NOT_FOUND"; message="找不到环境事务。" }
    }
    $lock = $null
    try { $lock = Enter-OwVoiceEnvironmentLock $paths.Lock; if (Test-Path -LiteralPath $paths.OldVenv) { Remove-Item -LiteralPath $paths.OldVenv -Recurse -Force }; $journal = Get-Content -LiteralPath $journalPath -Raw -Encoding UTF8 | ConvertFrom-Json; if (Test-Path -LiteralPath ([string]$journal.state_backup_path)) { Remove-Item -LiteralPath ([string]$journal.state_backup_path) -Force }; Remove-Item -LiteralPath $journalPath -Force; return [PSCustomObject]@{ ok=$true; code="OK"; phase="committed"; transaction_id=$TransactionId } } catch { return [PSCustomObject]@{ ok=$false; code="ENV_COMPLETE_FAILED"; message=$_.Exception.Message; transaction_id=$TransactionId } } finally { if ($null -ne $lock) { $lock.Dispose() } }
}

function Remove-OwVoiceEnvironmentTemporaryFiles {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot, [Parameter(Mandatory=$true)][string]$TransactionId)
    $paths = Get-OwVoiceEnvironmentPath $ProjectRoot; $journalPath = Get-OwVoiceEnvironmentJournalPath $paths $TransactionId
    if (-not (Test-Path -LiteralPath $journalPath -PathType Leaf)) { return [PSCustomObject]@{ ok=$true; code="OK"; phase="nothing_to_remove" } }
    try { $journal = Get-Content -LiteralPath $journalPath -Raw -Encoding UTF8 | ConvertFrom-Json; $candidate = [System.IO.Path]::GetFullPath([string]$journal.candidate_path); if ($candidate.Equals([System.IO.Path]::GetFullPath($paths.Candidate), [System.StringComparison]::OrdinalIgnoreCase) -and (Test-Path -LiteralPath $candidate)) { Remove-Item -LiteralPath $candidate -Recurse -Force }; Remove-Item -LiteralPath $journalPath -Force; return [PSCustomObject]@{ ok=$true; code="OK"; phase="temporary_files_removed"; transaction_id=$TransactionId } } catch { return [PSCustomObject]@{ ok=$false; code="ENV_TEMPORARY_CLEANUP_FAILED"; message=$_.Exception.Message; transaction_id=$TransactionId } }
}

Export-ModuleMember -Function @("Read-OwVoiceEnvironmentSpec", "Get-OwVoiceEnvironmentState", "Get-OwVoiceEnvironmentPlan", "Get-OwVoiceEnvironmentFingerprint", "Get-OwVoicePythonInfo", "Test-OwVoicePythonCompatible", "New-OwVoiceEnvironmentState", "Get-OwVoiceAvailableFreeBytes", "Test-OwVoiceEnvironmentPreflight", "Invoke-OwVoiceTrackedProcess", "Get-OwVoiceLastProcessFailureMessage", "Resolve-OwVoiceMirrorPlan", "Get-OwVoiceMirrorPlan", "Show-OwVoiceNetworkReport", "Test-OwVoiceSystemPython", "Find-OwVoiceManagedPython", "Install-OwVoiceManagedPython", "New-OwVoiceCandidateEnvironment", "Test-OwVoiceCandidateEnvironment", "Switch-OwVoiceEnvironment", "Restore-OwVoiceEnvironment", "Complete-OwVoiceEnvironmentTransaction", "Remove-OwVoiceEnvironmentTemporaryFiles")
