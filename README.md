# BIG-CC

CC 的个人多项目工作仓库。各项目统一收纳在 `projects/` 下独立子目录中，代码、文档与自动化构建互不干扰。

- **维护者**：`cjxfdc`
- **初始化日期**：2026-12-09

> 说明：原仓库主页中的 AgentChat 完整产品介绍、文档导航及 `2.6.20.1 → 3.0.0.1` 全版本演进说明已完整迁入 [`projects/agentchat/README.md`](projects/agentchat/README.md)，方便按独立项目追踪完整更新来龙去脉。

## 项目空间目录

| 项目 | 目录路径 | 简介 | 最新版本 / 发布 |
| --- | --- | --- | --- |
| **AgentChat** | [`projects/agentchat/`](projects/agentchat/) | Windows 多 Agent 协作桌面应用 + 微信风格私有网络手机端（Android / iOS） | [`v3.0.0.1`](https://github.com/cjxfdc/BIG-CC/releases/tag/v3.0.0.1)（稳定） · [v3.0.0.2 预发布](https://github.com/cjxfdc/BIG-CC/releases/tag/v3.0.0.2) · [完整项目说明与版本脉络](projects/agentchat/README.md) · [更新记录](projects/agentchat/CHANGELOG.md) |

## 目录与协作约定（防多项目干扰）

- **独立目录**：每个新项目统一放置在 `projects/<项目名>/` 下，并在各自目录内维护独立的 `README.md`、`CHANGELOG.md` 与 `docs/`。
- **CI/CD 隔离**：`.github/workflows/` 下的工作流均按项目前缀命名并绑定各自 `paths` 过滤（例如 `agentchat-android-apk.yml` 仅监听 `projects/agentchat/mobile-app/**`），上传或修改其他项目不会误触发无关构建。
- **标签规范**：AgentChat 兼容历史 `v*` 与 `agentchat-v*` 标签；后续新增其他项目建议使用 `<项目名>-vX.Y.Z` 标签发布。
