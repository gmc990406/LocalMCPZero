# ZERO 长任务与自动环境更新（2026-10-30）

## 已实现

- Git 由 ZERO 检测与准备：优先现有 Git；缺失时按需下载官方便携 MinGit，校验 SHA256 后解压到 ZERO runtime/tools/git。匿名 API 限额时使用固定官方发布与已核实校验值，不要求 GitHub 登录。
- 非仓库自动初始化，仓库内设置本地提交身份。新仓库默认排除常见凭证、依赖、缓存与构建目录。
- 任务通过独立临时 Git index 创建当前文件快照，包含未提交和未忽略的新文件；不改已有仓库的工作分支和用户 index。原任务目录是子目录时，保留对应工作目录。
- ZERO 为每个任务生成 context 文件和可直接调用的本地报告助手。助手处理任务身份、校验、原子写入和重复结果检查。Agent 不需要发现全局令牌或研究 MCP 连接。
- 本地报告与进度由 ZERO 自动接收。MCP 接入异常时，本地助手仍可交回，不把“自身回环接口可达”误当成“执行方已验证交回”。
- Grok 配置自检先核对实际配置，再检测回环工具；修复跨 await 使用 Monitor 的问题，改用 SemaphoreSlim。配置替换支持 LF/CRLF、注释、disabled 状态，并保留其他 MCP 和模型配置。
- max_runtime_sec 默认 0，不按固定 180 秒杀任务；明确设置运行上限时，超时原因保存为实际超时，不再误显示“会话结束”。
- 最终报告交回后等待执行进程退出；如 CLI 收尾卡住，30 秒后结束本任务进程树并按已提交报告收尾，不重复执行任务。
- 单次等待默认 100 秒，上限 120 秒。任务终态提前返回；查询超时不停止后台任务。客户端按 ready=false 继续调用，并传递 progress_cursor。
- 等待响应默认仅含精简状态和最多 5 条新增进度。完整任务内容、报告和日志按需获取；details=true 保留兼容的详细等待响应。
- 新登记计划默认允许原计划子任务在会话自然到期后继续；仍要求前置验收通过。只允许原派单方继续到期前登记的计划，不能借此派发新的无关任务。手动关闭、拒绝放行及紧急停止仍生效。

## 验证与范围

最终验证结果：全套联调回归 75 项通过；最后的结果信封检查 2 项通过；C# 配置测试 6 组通过；便携 Git 真实联网下载/校验/运行与初始化通过；真实本地 MCP HTTP 等待 120.11 秒通过（查询超时后任务仍运行，下一轮任务已完成时立即返回）；最终桌面编译 0 错误、6 条 App.xaml.cs 可空性警告。

- 新增回归：真实 Git 快照、用户暂存区保护、子目录、无 Git 的校验下载、匿名 API 限额、异常 ZIP、报告助手、结果身份校验、进度去重、精简等待、超时原因、计划自然到期边界和真实子进程回传。
- tests/isolated/GrokConfigHarness：直接运行实际 C# 配置替换代码，验证换行、注释、启用状态、其他配置保留和幂等。
- tests/isolated/verify_portable_git.py：真实下载和运行便携 Git；仅写临时目录，不改变系统 Git 或全局配置。
- tests/isolated/verify_wait_transport.py：在临时数据库和隔离端口上验证 120 秒 HTTP MCP 等待及任务完成提前返回；不调用模型。
- 测试夹具已包含新模块；客户端计数测试使用空白隔离库，避免复制生产历史导致行数断言污染。
- 当前运行的 ZERO 未重启，未调用真实 Grok 执行新版联调。ChatGPT 连接器和外部代理的 120 秒请求支持仍需真实链路验证；因此默认保留 100 秒余量。
- Git 文件快照不会自动合并任务分支回用户工作分支；验收仍与执行完成分离。
- 自动安装需要能连接官方发布地址；离线时可预先放入便携 Git，或配置 ZERO_GIT_EXE。

## 修改位置

- src/ZERO/Resources/zero_task_runtime.py（新增）
- src/ZERO/Resources/zero_liantiao.py
- src/ZERO/Resources/server.py
- src/ZERO/Services/GrokMcpConnectionManager.cs
- src/ZERO/Services/EnvironmentSetup.cs
- src/ZERO/ZERO.csproj
- tests/python/test_liantiao_runtime.py（新增）
- tests/python/test_liantiao_heal.py
- tests/python/test_liantiao_t6_clients.py
- tests/python/zvfix_env.py
- tests/isolated/GrokConfigHarness/
- tests/isolated/verify_portable_git.py
- tests/isolated/verify_wait_transport.py

## 编译和切换

本次编译输出目录：

    tests/zlt_build/long-task-c2c73aa61e19/

复现命令：

    python -m pytest -q tests/python/test_liantiao_runtime.py tests/python/test_liantiao_heal.py
    dotnet run --project tests/isolated/GrokConfigHarness/GrokConfigHarness.csproj
    python tests/isolated/verify_wait_transport.py
    dotnet build src/ZERO/ZERO.csproj --no-restore -o tests/zlt_build/long-task-c2c73aa61e19 -p:UseSharedCompilation=false

切换时先关闭当前 ZERO，再启动上述目录的 ZERO.exe，并确认 MCP 连接地址及客户端工具列表。不要把“源码已修改”当成“当前服务已经运行新版”。

修改前文件备份：

    %LOCALAPPDATA%/ZERO/backups/long-task-20261030-c2c73aa61e19/

用户原有未提交修改已保留；没有执行 git reset、checkout、自动提交或推送。
