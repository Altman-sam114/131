# Windows 兼容适配

在已有项目工作区、提示词库和只读终端查看器上补齐 Windows 执行边界。保留未来服务器接口的适配层与现有调度策略，不绑定尚未提供的协议。

## 本次修改

- 消除服务器启动对 Unix pwd 的依赖；磁盘指标在无 statvfs 时正常退化。
- Windows argv 解析、序列化、绝对 Codex 路径及恢复命令；npm Codex shim 直接由 Node 启动。
- 盘符/UNC 项目名称与路径归一化；UTF-8 BOM 配置和任务文件。
- UTF-8 默认编码和可选 Windows 输出编码，增量转换到网页终端。
- 可选 pywinpty 3.0.5 ConPTY：120×32、只读实时采集、结束状态、进程树停止、资源释放。缺失依赖时在创建窗口禁用该选项，标准输出查看仍可使用。
- PowerShell 启动检查 Python 3.11+、实际模块导入、可选终端依赖安装及 UTF-8 环境。
- 便携的 Windows 专项测试及 Windows 主机 ConPTY 验收测试。

## 验证边界

macOS 上执行完整 Python 单元测试（34 项：33 通过、1 项按平台跳过）、smoke 与前端 JavaScript 语法检查，均通过。真实 Windows ConPTY 测试按平台跳过，不能据此宣称 Windows 部署验收完成。Windows 系统 API、PowerShell、实际 npm 安装路径与进程树停止需在 Windows 主机进一步检查。

部署步骤和后续验收项见 `md/windows-deployment.md`。

## 预览清理

本会话的两个 `scripts/preview_console.py` 演示进程已退出；18086、18087 端口已无监听，内置浏览器标签页列表为空。未停止真实业务服务。Codex 原生面板不允许通过电脑操作工具检查，因此未宣称关闭了不可枚举的面板；对应演示服务已停止。
