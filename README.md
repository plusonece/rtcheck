# RTCheck

RTCheck 是一个面向 Shell 管道的静态数据契约检查工具，计划基于论文《RT: Regular Types for the Streaming Shell》的研究原型进行工程化改造。它旨在不执行脚本，检查通过 `|` 连接的命令之间的数据格式和内容约束是否兼容，并给出问题位置、原因及可能的反例。

## 计划提供的入口

- **命令行**：检查单个 Shell 脚本，也支持多文件和目录扫描。
- **Pre-commit**：在 Git 提交前检查本次提交涉及的 Shell 脚本。
- **GitHub Actions**：在 Push 和 Pull Request 工作流中运行检查。

## 项目状态

项目仍处于设计和原型工程化阶段。上述命令和 Action 都是计划接口，目前尚未发布为可用版本。
