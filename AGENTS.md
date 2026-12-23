# Breeze Audiobook Studio 项目执行规则（Windows）

## 命令执行防挂死约束

- 在本项目（Windows 环境）运行 `pytest` 或 `packaging\build_win.ps1` 时，由于沙箱环境会阻塞 Python `asyncio` 的本地 `socketpair`，必须**直接使用沙箱外模式执行**，避免先在沙箱内试跑导致卡死。
- 执行上述命令时，必须显式设置 `NotificationTimeoutSeconds`（建议 `60` 秒；完整打包可按需设置 `120`–`180` 秒），防止进程异常静默挂死。
