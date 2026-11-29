# 更新日志

## 未发布

- 修复 ffmpeg 固定直链失效导致安装必然失败的问题：`gyan.dev` 只保留最新版，`packages/ffmpeg-9.0.1-essentials_build.zip` 已返回 404；改用 GitHub Release 上的同一份归档（size 与 SHA256 与资源锁完全一致），并新增 `gh-proxy.com` 镜像。
- 资源下载改为多来源顺序回退：ffmpeg、G2PW、NLTK 在主源返回 404 或连接被重置时自动改用备用镜像，不再一次失败就中止安装。
- NLTK 数据新增 `gh-proxy.com` 镜像：`raw.githubusercontent.com` 在国内会被直接重置，原先安装会停在"安装 NLTK 数据"这一步并退出。
- 新增安装前镜像探测（`scripts/pick_mirror.py`）：用 `uv.lock` 里的真实 wheel 对比官方源与国内镜像的实测吞吐，自动决定是否走镜像；可用 `OWVOICE_MIRROR=cn|off` 或 `setup_v2.ps1 -Mirror` 强制指定。
- 依赖同步支持国内镜像：`uv sync --frozen` 严格按 `uv.lock` 里记录的绝对 wheel URL 下载，`--default-index` 对它无效，因此改为把 lock 的 URL 前缀改写到 `.runtime/uv-mirror` 后再同步；`--frozen` 仍按 lock 的 SHA256 校验，字节一致性由镜像保证。镜像不可用时自动回退官方源重试。
- 资源来源顺序新增 `mirror` 优先模式：探测到国内链路更快时，`mirror` 类来源排在主源之前（`scripts/resource_lock.py::ordered_sources`）。
- 修复 Windows 上 `uv.lock` 被 `core.autocrlf` 转成 CRLF、导致 `environment-spec.json` 的 `lock_sha256` 校验失败的问题（表现为安装一启动就报"环境规范哈希与实际安装输入不一致"）：`.gitattributes` 增加 `*.lock text eol=lf`，与 `environment-spec.json` 记录的 LF 规范一致。
- 新增慢源熔断：冷启动 20 秒内吞吐低于 256 KB/s 就判定该来源不可用并切换下一个（实测 gyan.dev 从"耗 3 小时"变成 21.5 秒失败）；所有来源都慢时会挑实测最快的一个做不限速兜底，不会把"网慢"变成"装不上"。开关 `OWVOICE_MIN_MBPS` / `OWVOICE_SPEED_FUSE`。
- 下载进度新增瞬时速度与剩余时间（如 `下载进度：1.0 MB / 4.0 MB (25%)  341 KB/s  剩余约 9 秒`），切换来源时打印原因。
- 大文件改为分块并行下载（默认 4 段，`OWVOICE_PARALLEL_SEGMENTS` 可调）：实测 lid.176 125 MB 由 5.5–6.1 MB/s 提升到 19.6 MB/s，gh-proxy 上的 ffmpeg 由 0.32 MB/s 提升到 3.3 MB/s；服务器不支持 Range 时自动回落单连接。
- 预训练资源改为镜像优先，并让 `HF_ENDPOINT` 无条件生效（原先只有 `OWVOICE_ALLOW_UNPINNED_RESOURCES=1` 时才认，用户最常用的 `set HF_ENDPOINT=https://hf-mirror.com` 实际被忽略）。仍按资源锁逐文件校验 SHA256，端点只影响"从哪取"。
- README 增加"首次配置下载很慢或中途失败"排查项与全部镜像/下载开关说明。
- 新增安装前"链路体检"：开始下载前抽样各资源来源（PyPI、torch、预训练、G2PW、ffmpeg、fastText、NLTK），打印实测速度、体积与预计耗时，并标出偏慢或不可用的来源。体检只读、不改变安装内容，`setup_v2.ps1 -SkipNetworkCheck` 可跳过。
- 不再要求机器上预装 Python：检测不到兼容的 CPython 3.10.x x64 时，用内置 `uv` 把托管解释器下载到 `.runtime\python`（约 21 MB，装完约 57 MB，无需管理员权限、不写注册表），已有则直接复用。`3.10.10` 在 Windows 没有 python-build-standalone 构建，因此按 `tested_versions` 里最新的 `3.10.21` 请求、失败再退 `3.10` 主线；版本门禁只比 `major.minor`，与 `environment-spec.json` 无需改动。
- 修复安装中途被关掉后无法继续：残留的 `.venv.next` 会让后续每次运行都报 SETUP-500「候选环境已存在，拒绝自动删除」，而提示还让人"直接重跑"。现在把候选环境的判断挪到取得环境锁之后——解释器兼容就原地继续 `uv sync`（幂等，实测 1.7 秒确认 152 个包已就绪、torch cu128 可用），不兼容才清理重建。
- 修复日志/终端里中文表格显示成重复字（如「资资源源」「21 秒秒」）：PowerShell 5.1 打开 transcript 时会把子进程输出的中日韩字节写坏，网络体检改为走统一的追踪进程，输出由 PowerShell 自己重新打印。
- 链路体检的"偏慢"提示改为按当前模式给建议：已经在用国内镜像时不再劝人加 `-Mirror cn`（ffmpeg 与 NLTK 走的就是 gh-proxy 公共代理，国内没有更快的替代）。
- `setup.bat` 现在转发命令行参数，`setup.bat -Mirror cn`、`setup.bat -SkipNetworkCheck` 可以直接用。
- 子进程输出改为逐行流式回显：NLTK、预训练、`uv sync` 的下载进度、速度与剩余时间现在实时可见，不用等整个步骤跑完才一次性刷出来；进度条同时显示当前行与已用时，失败时仍保留最后 20 行作为错误详情。
- 修复最终运行检查里刷出的大段 NLTK「Security Violation」：`verify_runtime.py` 没有设置 `NLTK_DATA`，`g2p_en` 在导入时找不到词性标注器就会调 `nltk.download()` 联网，而 nltk 3.10 的 SSRF 保护拒绝经代理的抓取。现在与前端启动保持一致，导入前先指向 `data\nltk_data`。
- 最终运行检查改为窄行摘要（`核心依赖 19/19 通过` 这类），完整 JSON 保留在 `--json`；终端折行越少，宽字符被拆开显示的假象也越少。
- 修复下载进度"下载完一个才跳出一条"：子进程输出到管道时 Python 默认块缓冲（实测进程结束前文件 0 字节、结束后才写入），所以行会攒到进程退出。现在各下载脚本开头启用行缓冲，安装器同时设置 `PYTHONUNBUFFERED=1`。
- 每个来源开始连接时先打印 `正在连接来源 1/2：主机名……`：首字节可能要等几十秒，没有这行会显得像卡死。
- 子进程日志写入改为尽力而为：运行期间日志目录被清掉（或被杀软占用）时，以前会在步骤成功之后抛异常，把整步变成失败；现在会重建目录后重试，仍失败也只提示一句，不影响安装结果。

## v0.2.0

- 修复安装阶段错误地从 GPT-SoVITS 仓库查找 `fast_langdetect/lid.176.bin` 的问题。
- 完整语言识别模型改从 fastText 官方地址下载，并增加断点续传、重试、大小与 SHA256 校验；失败时自动使用轻量模型，不再阻断安装。
- 发布包内置签名并校验的 uv 0.12.12，支持现有 CPython 3.10.x x64（`>=3.10,<3.11`）创建项目环境；新安装推荐 3.10.10，3.10.21 已完成兼容性验证。
- 依赖改用 `uv.lock` 完整锁定；移除需要本地原生编译的 `jieba-fast` 与 `pyopenjtalk`，改用 `jieba` 和带 Windows wheel 的 `pyopenjtalk-plus`。
- CPU/GPU 均使用 CPU 版 ONNX Runtime，避免切换模式后与 `onnxruntime-gpu` 发生 DLL 冲突。
- 新增磁盘空间、目录权限、路径长度、VC++ 运行库、端口占用、进程占用和 NVIDIA 驱动版本预检，并统一生成安装日志。
- GPT-SoVITS 核心资源固定上游提交并增加关键文件校验；G2PW 与 NLTK 改为临时目录原子解压，避免中断后误判为安装成功。
- 应用更新改用 schema 3 校验清单，清单同时记录 CPython 3.10.x x64 兼容范围、依赖锁和资源锁身份；更新时优先复用兼容虚拟环境和相同 Torch，只同步变化项，并保留角色模型、预训练模型、头像、本地配置、输出及缓存。
- 发布包强制生成全新的空模型注册表；启动时会迁移旧绝对路径，导入时可自动登记已存在且完整的模型目录。
- 防止多个安装目录因共用本地端口而串用模型或训练记录；检测到其他 OwVoice 服务时会明确提示关闭。
- 模型导入统一以 `model.json` 中的 ID 为准；支持选择单个外部模型目录或包含多个模型的集合目录，并可原地登记 `data\\models` 中已有的模型而不重复复制权重。
- 发布脚本新增用户数据隔离硬检查，发现模型、训练记录、虚拟环境、缓存或音频残留时直接终止构建。
- 为 v0.1.2 用户提供一次性修复更新器，解决旧更新器首次跨版本更新不安全的问题。
- 修复 UpdateBridge 在部分 Windows PowerShell 控制台中重复显示中文字符的问题。
- 环境重建改为候选环境验证通过后原子切换；执行前展示 CPU/GPU、下载量与空间需求并要求明确同意，拒绝或失败时保留原环境。
- 模型注册表和训练任务改用原子 JSON 写入；注册表损坏时保留诊断副本，只在用户确认后根据合法模型目录重建。
- 加强模型元数据、权重类型、参考音频和推理参数校验；裸训练输出存在多个候选权重时要求用户明确选择。
- 训练流程增加磁盘空间门禁、精确产物追踪和临时模型包原子落盘，避免误选旧权重或留下半成品模型。
- 增加日志轮转、稳定错误编号、日志复制按钮和用户主动生成的脱敏诊断包；诊断包不会自动上传。
- 修复 Windows 中文路径/编码下英语词典读取异常。
- 修复切换、卸载模型与语音合成并发时的状态竞争，并增加模型状态检查。
- 修复提示词默认值缓存和 Qt 后台任务错误处理问题。
