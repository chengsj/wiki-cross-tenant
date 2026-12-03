# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.1.0] - 2026-12-03

首个可用版本：命令行 + 本地控制台都能跑完整流程，133 条回归断言全绿。

### Added

- **迁移主流程**：添加协作者 + 服务端副本（无损保留 docx/doc/sheet/bitable/mindnote 等原生类型），
  复制后自动移除协作者、恢复源文档分享设置
- **增量同步**：按标题 / 编辑时间 / 父节点判定新增、更新、移动、删除；删除与更新走目标端 `_迁移回收站`
- **三态消失判定**：区分「真删除」「本轮范围外」「枚举失败」，换 `--source-root` 重跑不再误删
- **多起点 BFS**：`--source-roots a,b,c` 或 `@文件`，深层节点自动补祖先
- **排除清单**：`--exclude-nodes`，勾了目录但跳过其中某几篇时也生效；被排除节点不判删除
- **链接改写 / 评论迁移 / HTML 汇总报告**：`fix-mentions.py` / `migrate-comments.py` / `report.py`
- **前置自检**：`preflight.py` 逐项检查 lark-cli、profile、token、scope、API 烟雾测试
- **清理范围外副本**：`share-copy.py prune`，默认只预览，`--yes` 才把顶层节点移进 `_迁移回收站`
- **本地控制台**（`sync-console.py`，只监听 127.0.0.1）：
  - 账号页：填 App ID/Secret（Secret 走 stdin 不进 argv）、扫码登录、权限明细与一键补齐
  - 目录页：源端目录树、六种状态、勾选（目录=子树 / 文件=单篇）、跳过、筛选、源/目标原文跳转
  - 执行页：按勾选或整库、二次确认、实时日志、进度、中止（断开不等于回滚）
  - 历史页：按 run_id 列表、日志回看、失败节点单篇重试（成功后清掉旧失败记录）
  - 清理入口：先出清单再确认，走同一套任务队列与历史

### Changed

- `share-copy.py` 抽出 `build_parser()`，命令行契约可被测试断言
- `Job.finish()` 改为**先落摘要再改状态**，修掉「刚跑完打开历史读到空摘要」的竞态
- 页脚与服务版本号统一由 `console/server.py` 的 `VERSION` 注入

### Fixed

- Windows 上前置自检跑不起来、权限检查恒为空
- `prune --json` 曾在 `--yes` 守卫之前返回，导致 `--yes --json` 静默不动手
- 目录页操作列过窄，四个链接被挤成竖排

