# 跨租户迁移控制台 · 设计方案

> 状态：**已实现（v1.0）**，四个页面 + 清理均已落地，见 [console-usage.md](./console-usage.md)
> 基线代码：`main` @ `9421b3b`（P0 修复 + 控制台四页 + prune + 133 条回归断言）
> 编写日期：2026-11-27（2026-12-03 更新状态）

---

## 0. 一句话结论

现有项目是**一套能跑通、但没有操作界面的命令行工具**。5 个问题里有 3 个是「没有」：没有账号配置入口、没有可追溯的同步日志、没有按文件/文件夹选择同步范围。

建议在现有 6 个脚本之上加一层**本地 Web 控制台**（不重写迁移逻辑），把「8 步前置 + 9 个参数」变成「4 个页面 + 勾选 + 点开始」，并补上节点级状态、结构化日志和失败重试，形成闭环。

---

## 1. 现状核查

### 1.1 项目如何启动

**结论：可以启动，但门槛在「前置准备」，不在「启动」本身。**

环境要求：Python 3（脚本是纯标准库，无 pip 依赖）+ Node.js（`lark-cli` 要求）。

启动前必须完成 8 步前置（`README.md` 第 12–211 行）：

| # | 步骤 | 难点 |
|---|---|---|
| 1 | 安装 `lark-cli` | 简单 |
| 2 | **源、目标两个租户各建一个企业自建应用**，拿 App ID / Secret | 需要两边的管理员权限 |
| 3 | `lark-cli config init --name seewo` / `--name xupt` 各建一个 profile | 容易漏做第二个 |
| 4 | 两边分别导入 scope JSON → 创建版本 → 提交发布 → 等审核 | 最长的一步，要等管理员审核 |
| 5 | 两个账号**互为外部联系人**（两边都要加一次） | 常被忽略，漏了会在 copy 时报 1063002 |
| 6 | 两个终端分别 `lark-cli auth login --profile ...` 授权 | 容易在错误的浏览器里授权 |
| 7 | 取 space id；**手工对比两次协作者列表**才能拿到 `target-member-id` | 最麻烦的一步，要人工 diff |
| 8 | `python3 preflight.py ...` 自检 | 输出是纯文本，看哪项红要自己认 |

实际启动命令（9 个参数全手抄）：

```bash
python3 sync.py \
  --source-profile seewo --target-profile xupt \
  --source-space <源端space_id> --target-space <目标端space_id> \
  --source-domain xxx.feishu.cn --target-domain yyy.feishu.cn \
  --target-member-id <ou_xxx>
```

> Windows 提示：README 只写 `python3`，Windows 上实际是 `python`。这是文档缺口，不是功能缺口。

`sync.py` 会依次调 `share-copy.py run` → `fix-mentions.py` → `migrate-comments.py` → `report.py`，任何一步非 0 退出就整体中止。

---

### 1.2 两个飞书账号在哪里配置

**结论：本项目内没有配置入口。账号配置在 `lark-cli` 里，项目只用 profile 名引用它。**

实测本机 `lark-cli` 的机制：

```bash
lark-cli config init --app-id <ID> --app-secret-stdin --name <profile名> --brand feishu
```

- 配置落在 `~/.lark-cli/config.json`，结构为 `apps[]`，每个 app 一条：`appId` / `brand` / `lang` / `users[]{userOpenId,userName}`
- **App Secret 不存这个文件**，只存一个引用（`appSecret.source` + `appSecret.id`），真实值在系统安全存储里
- 项目侧只通过 `--source-profile` / `--target-profile` 传 profile 名
- 登录态：`lark-cli auth login --profile <名> --scope "..."`，需要在浏览器里点授权

所以「配两个账号」目前的操作是：**敲两条 `config init` + 两条 `auth login`**，再自己记住哪个是源、哪个是目标。没有任何界面，也没有「源/目标」的角色标记。

→ **确实需要配置页面。**

#### 补充：把命令包成界面时踩到的 5 条硬约束（全部实测）

这些决定了界面**能做什么、不能做什么**，不是设计偏好问题：

| # | 约束 | 实测证据 | 对设计的影响 |
|---|---|---|---|
| 1 | **App Secret 物理上取不回来** | `config.json` 里只有 `appSecret: {source:"keychain", id:"appsec-…5bb3"}`，无明文；`config show` 回显 `"****"` | 界面只能**单向写入**，永远不做「回显/查看 secret」；改 secret = 重新 `init` 同名 profile |
| 2 | **没有 `config list`** | `lark-cli config list` → `unknown subcommand "list"` | 账号列表必须**直接读 `config.json` 的 `apps[]`**，不能靠 CLI 枚举 |
| 3 | **`config show` 只能看当前 profile** | 无 `--name` 参数（`config show --help` 只有 `-h`） | 同上；且输出是「JSON + 尾行 `Config file path: …`」两段拼接，**解析必须先切到最后一个 `}`** |
| 4 | **`config remove` 没有 `--name`，一删全清** | `config remove --help` 只有 `-h`；帮助文案「clears all tokens and config」 | **界面不提供「删除某个账号」**，只提供「登出」（`auth logout`，保留 app 配置） |
| 5 | **登录可以完全不阻塞** | `auth login --no-wait --json` 立即返回 `device_code` + `verification_url`；`--device-code` 再完成；`auth qrcode <url> -o x.png` 出图 | 可以做成「点登录 → 出二维码 → 页面自己轮询」的网页流程，不需要用户切到终端 |

另外两条对体验影响很大：

- **登录必须显式带 `--scope`**，不带则新权限不生效（`preflight.py:140` 注释已写明）。用户不可能手记那 30 个 scope —— 控制台直接用 `preflight._SOURCE_SCOPES` / `_TARGET_SCOPES` 全量申请，这是「包一层」最实在的收益。
- **`auth check --scope "a b c" --json` 直接返回 `{granted, missing, ok}`**，权限自检不用自己比对字符串，可以直接渲染成表格。

`config init` 在 Agent 上下文（`OPENCLAW_HOME`/`HERMES_HOME` 已设置）会默认拒绝，需 `--force-init`。本机实测这两个变量**未设置**，所以正常可用；但控制台仍要识别该拒绝并原样回显 stderr，不能吞掉。

---

### 1.3 有没有同步日志？失败有没有补偿

**结论：有实时输出和最终报告，缺「可追溯的运行日志」和「主动补偿」。**

现有三层记录：

| 层 | 位置 | 特点 |
|---|---|---|
| 实时日志 | 终端 stdout，`[HH:MM:SS]` 前缀 | **不落盘**，窗口一关就没了 |
| 结构化状态 | `state/mapping.json` | `node_mapping` / `obj_mapping` / `failures` / `edit_times` |
| 人读报告 | `state/report.html` | 只列需要人工处理的问题，不列成功的 |

补偿能力盘点：

| 能力 | 现状 | 说明 |
|---|---|---|
| API 级重试 | ✅ 有（本次新增） | 429/5xx 指数退避；POST 不盲重试避免重复建副本 |
| 断点续传 | ✅ 有 | `mapping.json` 记录已完成的节点，中断后重跑跳过 |
| 隐式节点重试 | ⚠️ 半有 | copy 失败的节点不进 `node_mapping`，下次运行会被当作「新增」再试一次 |
| 单节点手动重试 | ❌ 没有 | 想只重跑某一篇，只能改代码或清 mapping |
| 失败历史隔离 | ❌ 没有 | `failures` 只追加不清空，第 5 次运行时报告里混着第 1 次的失败 |
| 运行维度隔离 | ❌ 没有 | 没有 run id，无法回答「这次运行比上次好还是差」 |
| 「这篇到底同步成功没有」 | ❌ 查不到 | 只能去 `mapping.json` 里搜 token |

最实际的影响：**迁移 500 篇文档、失败 12 篇，你无法在一屏内看清是哪 12 篇、为什么失败、重试过没有。**

---

### 1.4 能不能选择同步哪些文件/文件夹

**结论：只有「选一棵子树」或「全库」，没有节点级选择。**

现有唯一入口：

```bash
--source-root <node_token>   # 不传 = 整个知识库；传了 = 该节点及其全部子孙
```

缺的能力：

- 不能排除某个子目录（比如「草稿」「归档」）
- 不能只选某几篇平级文档
- 不能按类型排除（比如跳过所有 `file` 附件）
- 没有「这篇已同步 / 那篇落后了」的标识
- 没有源端更新时间与目标端同步时间的对比

**但数据基础是有的**：`mapping.edit_times` 已经存了每个源节点的 `obj_edit_time` 快照，增量判断就是靠它。缺的只是把这层数据展示出来 + 让用户勾选。

> **更正**：这里原来写的是「可以实现，且不需要改迁移逻辑」——**实测证明是错的**。消失判定是全局差集（`mapping - 本轮BFS`），隐含前提是「BFS 结果 = 全集」；一旦允许自选范围，范围外的历史节点会被判成「源端已删除」并移入回收站。**这个缺陷今天就存在**：换一次 `--source-root` 重跑，只要上一轮迁的节点 ≤5 个或 ≤ mapping 总数的 20%，护栏拦不住，直接误删。
>
> 所以「按选择同步」必须先修判定逻辑。完整方案见 **[design-selection.md](./design-selection.md)**，核心约 3 天，第一步是缺陷修复。

---

### 1.5 有没有文件大小/数量限制？支持哪些类型

#### 复制的类型覆盖（实测代码）

| 类型 | 复制 | 链接改写 | 评论迁移 |
|---|---|---|---|
| docx（新版文档） | ✅ | ✅ | ✅ |
| doc（旧版文档） | ✅ | ⚠️ 复制后变 docx，按 docx 处理 | ✅ |
| sheet（电子表格） | ✅ | ✅ 单元格内链接 | ⚠️ 只扫描不迁移 |
| bitable（多维表格） | ✅ | ✅ 超链接字段 | ⚠️ 只扫描不迁移 |
| mindnote（思维导图） | ✅ | ❌ | ⚠️ 只扫描不迁移 |
| file（附件） | ✅ | ❌ | ⚠️ 只扫描不迁移 |
| slides（幻灯片） | ✅ | ❌ | ⚠️ 只扫描不迁移 |
| shortcut（快捷方式） | ⚠️ | ❌ | — |

> 复制走的是服务端 `wiki/v2/spaces/{space}/nodes/{node}/copy`，不是「导出再导入」，所以 docx 的格式、sheet 的公式、bitable 的视图都能原样保留。
> `shortcut` 复制后会变成实体副本，丢失对原文档的引用——这一点在 `share-copy.py` 头部注释里已声明。

#### 已知的飞书侧硬限制

| 限制项 | 数值 | 来源可信度 | 对本项目的影响 |
|---|---|---|---|
| 单文件上传（普通接口） | ≤ 20 MB，超出需分片上传 | 飞书官方文档 | `file` 类型的附件可能受此影响 |
| 上传接口频控 | 5 QPS，10000 次/天，超限返回 `1061045` | 飞书官方文档 | 已有重试覆盖 |
| 单文档内容块 | 40,000 blocks，每块 10 万字符 | 二手资料，**待实测核实** | 超大文档 copy 可能失败 |
| 单文件大小上限（分片） | 500 MB（说法不一） | 二手资料，**待实测核实** | 同上 |
| wiki 节点数上限 | 未查到公开数字 | — | 实际瓶颈是 API 频控和本机内存 |
| copy 接口频控 | 未查到公开数字 | — | 需在自检里实测 |

**代码现状：这三类限制一个都没主动检查。** 全靠 API 报错，报错后记一条 failure 然后继续下一篇。

#### 容量参考（按现有代码的串行节奏估算）

每节点约 3 次 API（加协作者 → copy → 移除协作者）+ `sleep(0.4)`，实测单节点约 1.5–2.5 秒：

| 节点数 | 预计耗时（只有 copy 步骤） |
|---|---|
| 100 | 3–5 分钟 |
| 1,000 | 25–40 分钟 |
| 5,000 | 2–3.5 小时 |
| 10,000 | 4–7 小时 |

链接改写和评论迁移是另一轮全量遍历，通常比 copy 快，但如果 `fix-mentions` 命中多，会额外花时间（那部分是逐 block 提交，未批量化）。

---

## 2. 差距汇总

| # | 你的问题 | 现状 | 缺口 |
|---|---|---|---|
| 1 | 怎么启动 | 能跑 | 8 步前置无向导，9 个参数手抄 |
| 2 | 账号在哪配 | 在 lark-cli，项目无入口 | 无配置页、无源/目标角色标记 |
| 3 | 有日志吗/能补偿吗 | 有实时输出+报告 | 日志不落盘、无 run 维度、失败无法单点重试 |
| 4 | 能选文件吗 | 只能选整棵子树 | 无节点级勾选、无同步状态视图 |
| 5 | 有限制吗 | 无主动检查 | 限制靠报错暴露，用户事前不知道 |

---

## 3. 方案：本地 Web 控制台

### 3.1 定位与边界

**做什么**：在现有脚本外面加一层「配置 + 浏览 + 触发 + 查看」的界面，把手工步骤收敛成表单和按钮。

**不做什么**：

- 不改迁移逻辑（copy / 链接改写 / 评论迁移的实现原样复用）
- 不做多用户、不做服务端部署、不做权限体系
- 不接管凭据存储（App Secret 一律交给 `lark-cli` 自己管）

**部署形态**：本机单进程 `python sync-console.py`，浏览器打开 `http://127.0.0.1:8765`。只监听回环地址，局域网访问不到。

### 3.2 技术选型

| 项 | 选择 | 理由 |
|---|---|---|
| 后端 | Python 标准库 `ThreadingHTTPServer` | 项目现在是 0 依赖，迁移常在隔离网络做，不能因为加界面就要求 `pip install` |
| 前端 | 单页 HTML + 原生 JS + 原生 CSS | 无构建步骤，双击就能跑；不引 CDN，断网可用 |
| 数据 | JSON / JSONL 落 `state/` | 体量在几千节点级别，不需要数据库 |
| 实时日志 | SSE（`text/event-stream`） | 单向推送，标准库可实现，比 WebSocket 简单 |

### 3.3 目录结构

```
sync-console.py              # 入口：起服务、打开浏览器
console/
  server.py                  # 路由分发
  page_config.py             # 页面 1：账号与环境配置
  page_tree.py               # 页面 2：源目录树
  page_run.py                # 页面 3：同步执行
  page_logs.py               # 页面 4：运行日志
  lark.py                    # 封装 lark-cli 子进程（config / auth / status）
  store.py                   # nodes.json / runs 读写与 reconcile
  static/
    index.html  app.js  style.css
state/
  nodes.json                 # 节点级状态 + 用户选择（派生视图）
  runs/
    20261127-0904-a1b2/
      run.json               # 本次运行的参数、统计、结论
      events.jsonl           # 逐条事件（append only）
```

### 3.4 状态模型（这是整个方案的地基）

**关键决策：`mapping.json` 仍然是唯一真相源，`nodes.json` 是派生视图 + 用户选择。**

不允许出现两个状态源。`nodes.json` 里的同步状态任何时候都可以从 `mapping.json` 重建，重建时保留用户字段（`selected` / `skipped`）。

```jsonc
// state/nodes.json
{
  "space": { "src": "690xxxx", "dst": "701xxxx" },
  "tree_refreshed_at": "2026-11-27T09:00:00",
  "nodes": {
    "wikcnAbCdEf": {
      "title": "选品规范 v3",
      "obj_type": "docx",
      "parent": "wikcnRoot12",
      "depth": 2,
      "src_url": "https://xxx.feishu.cn/wiki/wikcnAbCdEf",

      // ↓ 从 mapping.json 派生，每次 run 后重建
      "status": "stale",              // pending|synced|stale|failed|skipped|trashed
      "dst_node_token": "wikcnZzYyXx",
      "dst_url": "https://yyy.feishu.cn/wiki/wikcnZzYyXx",
      "src_edit_time": 1732600000,
      "synced_edit_time": 1732500000, // 上次同步时的源端版本
      "last_synced_at": "2026-11-26T22:10:00",
      "last_run_id": "20261126-2210-c3d4",
      "error": null,                  // {code, msg, stage, at}

      // ↓ 用户选择，重建时保留
      "selected": true,
      "skipped": false
    }
  }
}
```

状态判定规则：

| 状态 | 判定条件 | 界面颜色 |
|---|---|---|
| `pending` | `node_mapping` 里没有这个 token | 灰 · 未同步 |
| `synced` | 有映射，且 `src_edit_time == synced_edit_time` | 绿 · 已同步 |
| `stale` | 有映射，但源端 `src_edit_time` 已变大 | 橙 · 源端有更新 |
| `failed` | `failures` 里最近一条（且未成功过） | 红 · 失败 |
| `skipped` | 用户主动排除 | 浅灰 · 已跳过 |
| `trashed` | 增量回收进 `_迁移回收站` | 深灰 · 已删除 |

> `stale` 就是你要的「同步更新日期」的落点：源端改过、目标端还是旧版本，一眼可见。

### 3.5 页面设计

#### 页面 1 · 配置（账号配置入口）

你的判断是对的：`config init` 是命令，但**用户不该接触命令行**。控制台把它包成一个表单 + 一条登录流水线，secret 不进终端、scope 不用背。

```
┌─ 账号 ────────────────────────────────────────────────────────────┐
│                                                                   │
│  ● 源租户（迁出）  seewo                              [自检][登出] │
│    App ID  cli_aaf7…5bb3     品牌 feishu                          │
│    登录   程森军 Andy Cheng   ● token 需刷新（自动续）             │
│    权限   22/24 项就绪   ✗ 缺 docs:document.comment:read          │
│                  [补齐缺失权限]                                   │
│    Space  [690xxxxxxxx]   域名 [agqg3o3wxu.feishu.cn]             │
│                                                                   │
│  ○ 目标租户（迁入）  xupt                               [登录][删除]│
│    App ID  cli_bb2c…4171     品牌 feishu                          │
│    登录   未登录 ── 点「登录」出二维码，扫码即完成                 │
│    权限   — 登录后自动检查                                        │
│    Space  [701xxxxxxxx]   域名 [rcnwnx20zrwi.feishu.cn]           │
│    目标用户在源端的 open_id [ou_xxxx] [自动探测]                   │
│                                                                   │
│  [ + 添加账号 ]                          [ 运行完整前置自检 ]      │
└───────────────────────────────────────────────────────────────────┘
```

**账号卡片的数据来自哪**（不能用 `config show`，原因见 1.2 约束 3）：

| 字段 | 来源 |
|---|---|
| 账号列表 / App ID / 品牌 | 读 `~/.lark-cli/config.json` 的 `apps[]` |
| 登录用户 / token 状态 | `lark-cli auth list --json` → 按 `appId` join |
| 权限就绪度 | `lark-cli auth check --scope "<必需 scope>" --json` → `missing` 长度 |
| 显示名（seewo / xupt） | 控制台私有 `console/accounts.json` |
| 角色（源/目标）、space、域名 | 同上 |

**控制台的「账号」= lark-cli profile + 一层自己的语义**。lark-cli 里没有「源/目标」概念，这层映射只在控制台存在，运行时翻译成 `--source-profile` / `--target-profile`。所以 `accounts.json` 是唯一新增的配置文件，长这样：

```json
{ "accounts": [
  { "profile": "cli_aaf7a1a7a6785bb3", "display_name": "seewo", "role": "source",
    "space_id": "690xxxxxxxx", "domain": "agqg3o3wxu.feishu.cn" },
  { "profile": "cli_bb2c…4171", "display_name": "xupt", "role": "target",
    "space_id": "701xxxxxxxx", "domain": "rcnwnx20zrwi.feishu.cn" }
] }
```

---

##### 交互 ①：添加账号（替代手敲 `config init`）

表单四项：App ID、App Secret、显示名、角色（源/目标）。提交后后端只做一件事：

```python
subprocess.run(
    [cli, "config", "init", "--app-id", app_id, "--app-secret-stdin",
     "--name", app_id, "--brand", brand, "--force-init"],
    input=secret,                      # 仅在内存，从 HTTP body 直接进 stdin
    capture_output=True, text=True, env={**os.environ, "LARK_NO_TELEMETRY": "1"},
)
```

三条硬规则：

- **Secret 单向**：只写不读。表单不做「回显」，编辑时留空 = 不修改；要换 secret 就重填并走同一个 `init`（同名 profile 是 update 语义）。**永不写入 `accounts.json`、`run.log`、浏览器 localStorage**。
- **失败必须回显原文**：`config init` 在 Agent 环境下会拒绝（需 `--force-init`），App ID 格式错、secret 错也会失败。控制台把 `stderr` 原样贴回表单下方，不做「配置失败」这类模糊提示。
- **必须先测通再入库**：`init` 成功后立刻跑一次 `auth list --json` 确认该 appId 出现，再写 `accounts.json`。否则会出现「控制台里有账号、CLI 里其实没有」的幽灵条目。

##### 交互 ②：登录（Device Flow 搬进网页，这是体验提升最大的一步）

`auth login` 默认阻塞，但 `--no-wait` 让它变成标准的「出码 → 轮询」两段式，正好适配网页：

```
点「登录」
  → POST /api/accounts/{p}/login
      lark-cli auth login --profile {p} --scope "<SOURCE_SCOPES 或 TARGET_SCOPES>" --no-wait --json
      ← { device_code, verification_url, expires_in }
      lark-cli auth qrcode "<verification_url>" -o console/tmp/qr-{p}.png --size 240
  → 弹窗：二维码 + 可复制的链接 + 倒计时
  → 前端每 2s GET /api/accounts/{p}/login-status
      后端后台线程已在跑：auth login --profile {p} --device-code {code} --json
      ← pending / authorized / expired / denied
  → authorized → 自动关闭弹窗、刷新卡片、立刻跑一次权限自检
```

两个实现要点，不做就会出 bug：

- **`--device-code` 是阻塞的**，必须丢到后台线程（每 profile 一个），状态存内存字典。否则一个 HTTP 请求被卡住 5 分钟，前端超时后用户看到「登录失败」但实际已成功。
- **`--scope` 必须带全**，且源端要含 `contact:user.*`（探测 open_id 用）。直接用：

```python
from preflight import _SOURCE_SCOPES, _TARGET_SCOPES   # 单一来源，避免两份清单漂移
```

用户全程不需要知道 scope 是什么——**这是「包一层」最实在的收益**，也是现在最容易劝退的地方。

##### 交互 ③：权限自检（比 preflight 的终端输出更可读）

```
能力                        所需 scope                        结果
协作者增删                  docs:permission.member:create     ✓ 已授权
外部访问设置                docs:permission.setting:write_only ✓ 已授权
读取文档内容                docs:document.content:read        ✓ 已授权
迁移评论                    docs:document.comment:read        ✗ 缺失
                            docs:document.comment:create      ✗ 缺失
                                                    [补齐缺失权限]
```

点「补齐缺失权限」= 用 `missing` 列表重新走一次交互 ②（`--scope` 只传缺的），扫码即补。比现在「复制那条 `auth login --scope "…"` 长命令去终端粘贴」省掉一整步。

##### 交互 ④：「删除账号」只做登出，不做删配置

因为 `config remove` **没有 `--name`，执行会清空全部 app 配置和全部 token**（含另一个租户的登录态）。所以：

| 按钮 | 实际动作 | 影响面 |
|---|---|---|
| 登出 | `auth logout --profile {p}` + 卡片置灰 | 只清该 profile 的 token，app 配置保留，可重新扫码 |
| 删除账号 | 仅从 `console/accounts.json` 移除映射 | 不动 lark-cli，随时可加回 |
| 彻底清除 | **不提供按钮**，页面只给一行提示：手动执行 `lark-cli config remove` 会清空所有账号 | 需要显式自觉 |

这不是功能缺失，是**故意不给**——这个 CLI 没有单删能力，硬做只能靠改 `config.json`，风险远大于收益。

##### 交互 ⑤：`target-member-id` 自动探测（原第 7 步）

点「自动探测」→ 后端只读对比：列源端协作者 → 按显示名匹配目标端登录用户 → 唯一命中则回填；多处命中列出候选让人选；零命中给手动输入框。**全程不向源端写任何数据**（只调用 `GET` 成员列表）。

---

##### 安全：这个页面会经手 App Secret，必须加的三道

本地 Web 服务接收 secret，如果只做 `bind 127.0.0.1` 是不够的——任何本地进程、甚至恶意网页都能往 `127.0.0.1:8765` 发 POST（DNS rebinding / CSRF）：

1. **启动令牌**：服务启动时生成随机 token，打印成 `http://127.0.0.1:8765/?t=<token>`，所有 API 要求 `X-Console-Token` 头。**不用 cookie**（cookie 会被浏览器自动携带，正好绕不过这层）。
2. **校验 `Origin` / `Host`**：只接受 `127.0.0.1` 与 `localhost`，拒绝其他来源，挡 DNS rebinding。
3. **secret 不落任何日志**：请求体在进入 `subprocess` 前就被丢弃；错误日志里若含 secret 则打码。`console/tmp/*.png`（二维码）每次登录后即删。

#### 页面 2 · 目录（核心页）

```
统计条：共 486 · 已同步 421 · 源端有更新 23 · 未同步 38 · 失败 4
[刷新源目录]  [只看失败]  [搜索标题…]  [类型▾]

☑  名称                          类型      源端更新     状态        操作
☑ ▾ 选品规范                     目录      11-26 22:10  ● 部分同步   —
☑   ├─ 选品规范 v3.docx          docx      11-26 22:10  ● 已同步    [查看]
☑   ├─ 供应商清单.sheet          sheet     11-25 09:30  ● 源端有更新 [查看]
☐   └─ 草稿-0412.docx            docx      11-20 14:00  ● 未同步    [查看]
☑ ▸ 运营手册                     目录      11-24 18:00  ● 已同步    —
```

- 勾选父节点 = 全选子节点，半选态用 `◐` 表示
- 状态色标 + 文字双编码（不依赖颜色区分，色盲可用）
- 点「查看」跳到飞书对应页面（源端或目标端，两个链接都给）
- 顶部统计条实时反映勾选变化：「已选 458 篇（含 6 个中间层目录），预计 18–24 分钟」

勾选语义分两种，界面要能区分（细节见 [design-selection.md](./design-selection.md)）：

| 勾选方式 | 后端 mode | 后续新增的文档 |
|---|---|---|
| 勾**目录** | `roots` | **自动跟着迁**（每轮重新展开） |
| 只勾**个别文件** | `explicit` | 不动（只认这几篇） |

两者可在同一次选择里混用，后端按并集处理。父节点勾选与子节点勾选混合时，浅的优先、自动去重。

勾中深层文件时，必须提示会**额外迁移其祖先节点**（祖先在源端是真实目录节点，照常复制、无损，但要让人知道这次会多迁几个）——否则用户看到统计「选 3 篇」实际跑了 8 篇会困惑。

筛选规则（简单两条，不做复杂 DSL）：

```
排除：[*草稿*]  按名称通配
排除：[file]    按类型
```

范围缩小（取消勾选）**不会删除目标端已有副本**，只停止更新；要清理得单独走 `prune` 命令并二次确认。这点界面上要写清楚，否则用户不敢取消勾选。

#### 页面 3 · 同步执行

- 显示本次将要处理的内容：数量、按类型分布、预计耗时
- 点「开始」→ 生成 `run_id`，进度条 + 滚动日志（SSE 推送）
- 「中止」：写一个 stop flag，脚本在节点循环里检查后优雅退出（已完成的保留，支持续跑）

#### 页面 4 · 运行日志（问题 3 的答案）

```
┌ 运行记录 ─────────────┬ 本次详情 ──────────────────────────┐
│ 11-27 09:04  ✓ 187/190 │ 参数：源 seewo → 目标 xupt         │
│   3 失败  28 分钟      │ 耗时：28m12s                       │
│ 11-26 22:10  ✓ 458/486 │ 成功 187 · 失败 3 · 跳过 2         │
│   4 失败  1h12m        │ ─────────────────────────────────  │
│ 11-26 09:30  ✗ 中断    │ 失败明细：                         │
│                        │ 文档       阶段   错误码   重试    │
│                        │ 供应商清单 copy   1063002  3次  [重试]│
│                        │ 草稿-0412  copy   1254002  2次  [重试]│
│                        │ 归档-2023  comment 锚点失败 1次  [重试]│
│                        │                                    │
│                        │ [重试全部失败]  [导出 CSV]         │
└────────────────────────┴────────────────────────────────────┘
```

日志落盘形态 `events.jsonl`，每行一条：

```json
{"ts":"2026-11-27T09:04:12","run_id":"20261127-0904-a1b2","node":"wikcnAbCd","title":"供应商清单","level":"info","stage":"copy","event":"started"}
{"ts":"2026-11-27T09:04:15","run_id":"...","node":"wikcnAbCd","title":"供应商清单","level":"error","stage":"copy","event":"failed","code":"1063002","retry":1,"msg":"..."}
{"ts":"2026-11-27T09:05:00","run_id":"...","level":"info","event":"run_summary","ok":187,"failed":3,"skipped":2}
```

好处：可 `grep`、可回放、可按节点查「这篇历史上失败过几次」，也能直接喂给分析脚本。

### 3.6 失败补偿（三层，链路闭环）

| 层 | 触发 | 行为 | 上限 |
|---|---|---|---|
| L1 API 级 | 单次 HTTP 调用 429/5xx/超时 | 指数退避重试（已实现） | 5 次，封顶 30s |
| L2 节点级 | 一个节点的 copy 整体失败 | 间隔 5s / 20s 再试 2 次 | 3 次 |
| L3 人工级 | 仍失败 → `status=failed` | 日志页红标 + 「重试」按钮 | 人工决定 |

**补偿的幂等保证**：重试前先查 `mapping.json` 里该源节点是否已有 `dst_node_token`。

- 有 → 走「删除旧副本 + 重新复制」，不会留下两份
- 无 → 正常新建

这条规则是补偿机制能安全存在的前提，否则重试会制造重复文档。

**闭环路径**：

```
目录页勾选 → 生成 run → nodes.json 状态变化 → 日志页可见
     ↑                                              ↓
     └────── 失败项点重试（只跑失败节点） ←──────────┘
```

---

## 4. 限制的工程处理（问题 5 落地）

方案里不写死「支持多大」，而是**事前告知 + 事中防护 + 事后归类**：

| 环节 | 做法 |
|---|---|
| 事前 | 目录页显示每个节点的类型；`file` 类型额外标注「附件，大小未知」；勾选后统计条给出「其中 N 个 file 类型需人工确认」 |
| 事前 | 节点数 > 2000 时提示预计耗时（> 1 小时），建议分批 |
| 事中 | 全局令牌桶限流，默认 1 并发；遇到 `1061045`（频控）自动降速并加长退避 |
| 事中 | 单节点失败不中断整批，记录后继续 |
| 事后 | 报告单列「超限/需人工处理」，附源链接 |

**自检里加一项「容量探针」**：`preflight` 额外做一次 copy 接口的实测调用（复制一篇测试文档再删掉），把真实耗时和频控响应记录下来。这样「copy 接口有没有频控」这个未知项，第一次运行就能有答案，而不是靠猜。

---

## 5. 实施分期

每个阶段结束都是**可用的状态**，不是半成品。

| 阶段 | 交付 | 你的收益 | 估时 | 状态 |
|---|---|---|---|---|
| **P0** 范围判定修复 | `bfs_sources` 多起点 + `parents` 三态判定 + 回归断言（见 [design-selection.md](./design-selection.md)） | **修掉现存误删缺陷**；命令行就能按任意组合选目录/文件 | 1.5 天 | ✅ 已完成 |
| **P1** 账号与自检 | 页面 1 + `lark.py`；账号卡片（`profile list` + 归一化 `auth status`）、添加账号（`init` 包表单）、扫码登录（Device Flow 三段式）、权限自检 + 一键补齐、member-id 自动探测 | **一条命令都不用敲**：8 步前置 → 一个页面点完，secret 不进终端、scope 不用背 | 3 天 | ✅ 已完成（见 [console-usage.md](./console-usage.md)） |
| **P2** 目录与选择 | 页面 2 + `store.py` reconcile；树形展示、状态色标、勾选（roots / explicit）、筛选 | 问题 4 解决；能看清哪篇落后、能只同步想同步的 | 3 天 | ✅ 已完成（构造数据可跑通，见 [console-usage.md](./console-usage.md)） |
| **P3** 执行与日志 | 页面 3 + 4；按勾选集同步、排除清单、日志落盘与回看、失败单篇重试 | 问题 3 解决；闭环成型 | 3 天 | ✅ 已完成（SSE 仍用 1 秒轮询 + `since` 增量，见下文） |
| **P4** 增强 | 导出 CSV、定时同步、多组源/目标并存、`prune` 清理 | 长期运维便利 | 2.5 天 | 🟡 `prune` 已完成（预览 + `--yes` 确认 + 界面入口）；其余未做 |

合计约 **13 个工作日**（原 11 天 + P0 的 1.5 天 + P4 的 prune）。已完成 12 天。

### P1 实施时与方案的差异（已落地，记录备查）

| 方案原写法 | 实际做法 | 原因 |
|---|---|---|
| 读 `config.json` 的 `apps[]` + `auth list` join | 直接用 `lark-cli profile list` | 一次调用同时给出 name / appId / brand / 登录用户 / tokenStatus；`config.json` 的 app 条目里**根本没有 name 字段** |
| 用 `auth check --scope` 判断权限 | 用 `preflight.SCOPE_REQUIREMENTS` 矩阵 | `auth check` 按 scope 字面判断，不认「粗粒度覆盖细粒度」，会把 `drive:drive` 覆盖的能力全判成缺失 |
| `lark-cli config init` 直接裸调 | 必须带 `--force-init` | 在 Agent 上下文（`OPENCLAW_HOME`/`HERMES_HOME`）里默认拒绝执行 |
| 图片路由 `/api/qrcode` | 直接返回 base64 data URL | `<img>` 带不了 `X-Console-Token` 头，图片路由会绕开鉴权；顺带免掉临时文件生命周期管理 |
| — | 新增第六个交互：未纳管 profile 自动发现 | 命令行建过的账号否则在界面里完全看不见 |

#### P2 落地时定下的几条

- **单一真相源没变**：`mapping.json` 仍是唯一事实，`nodes.json` 只是视图 + 用户勾选，
  随时可删了重算（`POST /api/tree/refresh`）。两套账打架的问题从结构上不存在。
- **勾选语义放后端做**：`POST /api/tree/select` 带 `subtree` 标志，父节点的子孙由服务端展开，
  前端不自己算——少一份可能对不上的清单。
- **半选态基于全量树**：先在全量节点上算 `agg/check`，再套筛选。否则「筛掉几个兄弟，
  父节点就显示成全选」这种坑必踩。
- **勾选回包只带受影响的节点**（含祖先），不重传整棵树：5000 篇的库上每次点击传 2MB 不可接受。
- **取消勾选不删副本**：只改 `selected`，`mapping.json` 一个字节不动，`tests/test_tree.py` 有断言。
- **演示数据与真实账本硬隔离**：`--demo` 只写 `state/demo/`，且写入前检查目标
  `mapping.json` 的 `source_space_id`，是真实库就拒绝覆盖。

#### P3 落地时定下的几条

- **执行放在服务进程里，不是浏览器里**：页面只是任务的观察窗口。跑到一半关页面不影响
  `share-copy.py`，重新打开还能接上看日志。
- **单飞**：同一时刻只允许一个任务；第二次启动返回 409 而不是排队 —— 两个 run 并发写
  同一个 `mapping.json` 是必然丢账，不是概率问题。
- **不经 shell**：argv 数组直达进程。Windows 下 `cmd.exe` 会把 `&`/`|` 当元字符二次解析
  （二维码那次踩过），profile 名或路径里带这些字符时整条命令会被截断。
- **子进程 stdin 接 DEVNULL**：万一某处等输入，宁可立刻 EOF 报错，也不要挂住让用户以为卡死。
- **进度靠解析现有日志**（`[12/190]`），不往脚本里注入埋点：脚本改格式最多让进度停住，
  不影响迁移本身；反过来「为了进度条改脚本」是把风险放到主链路上。
- **SSE 暂缓**：1 秒轮询 + `since` 增量取行，千行级日志完全够用，还不用处理重连与心跳。

#### P3 收尾（勾选集 / 历史 / 重试 / prune）落地时定下的几条

- **勾选集折叠成起点集再传**：2000 篇逐篇当起点，每篇都要一次 `list_children`，
  既浪费请求又更容易撞限流；只保留「最上层」的勾选节点即可表达同一范围。
  折叠在前端还是后端做？放后端（`store.sync_roots()`），前端只负责显示结果。
- **空勾选不退化成整库**：量级差一个数量级，猜错代价高。唯一例外是首次运行（还没有
  `source-tree.json`，本来就谈不上勾选），这时界面会写明「首扫」。
- **「跳过」必须独立传给脚本**（`--exclude-nodes`）：否则勾了目录、跳过其中一篇，
  脚本照样复制过去——界面上那个「跳过」就只是说法。
- **排除节点不判删除**：归 `out_of_scope` 而不是 `deleted`，否则「勾一下、跳一篇」
  就把目标端副本回收了。**但排除的父节点要保住**：用户跳过目录 D 却勾了 D 下的 A，
  D 必须留作结构父节点，否则 copy 报 parent-missing。
- **重试成功后清掉旧失败记录**：`failures` 是累积的，界面按最近一条判状态；
  不清就永远红着，用户会以为重试没用。
- **视图落后要自动重算**（`mtime(mapping) > mtime(nodes)`）：否则「重试成功了但界面还红着」。
- **prune 的默认值选「不动」而不是「预览」**：两个开关都不给时**报错退出（码 2）**。
  静默当预览，会让拼错参数的调用方以为「已经清理过」；报错至少会有人来看。
- **prune 只搬顶层**：子孙跟着顶层走，逐个搬会让「父节点已被搬走」的中间态变多，
  失败重试也更难对齐。
- **任务收尾先落摘要再改状态**（`Job.finish`）：`alive()` 只认 `status`，
  顺序反了就有「界面看到跑完 → 立刻打开历史 → 读到空摘要」的窗口（测试里十次撞一次）。
  等运行历史页真需要推送再换。
- **中止 ≠ 回滚**：已完成节点已记账可续跑，但正在复制的那一篇可能留下未记账副本 ——
  界面上把这句话写在按钮旁边，不藏在文档里。
- **关闭控制台不停任务**：中途杀脚本比留个后台进程更容易脏账；终端里打印「任务仍在运行 + 日志路径」。

**P0 必须最先做**，不是可选项：它修的是一个今天就能触发的误删——换 `--source-root` 重跑、且上一轮迁的节点 ≤5 个或 ≤20% 时，护栏拦不住，目标端副本会被移进回收站、mapping 被清空。而且不修它，P2 的勾选功能上线第一天就会踩到同样的坑。

P1 单独交付也有价值：它把最劝退的那一段（建应用、贴 secret、手抄 30 个 scope、去终端粘长命令、比对协作者列表拿 open_id）全部收进一个页面。

> P4 的「多组源/目标并存」需要把 `state/` 从单例改成 `state/spaces/<id>/`。当前 `common.py` 里 `STATE_DIR` 是硬编码的，这是唯一一处需要动到现有模块的地方，所以放到最后做。

---

## 6. 风险与待确认

### 风险

| 风险 | 说明 | 应对 |
|---|---|---|
| `lark-cli config init` 在 Agent 环境下会拒绝 | 检测到 `OPENCLAW_HOME` / `HERMES_HOME` 时默认不允许建 app | 控制台是普通进程，正常不受影响；提供 `--force-init` 兜底 |
| 双状态源不一致 | `nodes.json` 与 `mapping.json` 各说各话 | 已定：`mapping.json` 唯一真相，`nodes.json` 每次启动/运行后全量重建 |
| 大库前端卡顿 | 5000+ 节点渲染慢 | 树形懒加载，默认只展开两层 |
| SSE 长连接断 | 长时间运行页面休眠 | 心跳 + 前端自动重连 + 断线后从 `events.jsonl` 补齐 |
| 凭据泄露 | 两个租户的 App Secret | Secret 只走 `stdin` 且单向写入；只听 `127.0.0.1` + 启动令牌 + Origin 校验；日志遮蔽 |
| `config remove` 一删全清 | 没有 `--name`，会连同另一个租户的 token 一起清掉 | 界面**不提供**删除账号按钮，只做「登出」+ 移除本地映射 |
| profile 命名语义不清 | `config.json` 的 `apps[]` 里**没有 name 字段**，`--name` 写入位置未实测 | 控制台不依赖 CLI 的 name 语义，显示名一律存自己的 `accounts.json`；`--name` 直接传 appId，保证可预测 |

### 需要你确认的 4 件事

1. **规模**：预计一次迁移多少节点？单个最大文档多大？这决定要不要先做性能优化（比如 `fix-mentions` 的批量化）。
2. **是否需要定时自动同步**（比如每天凌晨跑一次增量），还是纯手工触发就够。
3. **是否只有「一组」源→目标**，还是会有多组并存。这决定 `state/` 要不要重构成多空间。
4. **运行环境是否隔离网络**：我默认全程不引外链（字体、图标、JS 全本地），如果你们有内网代理要求，需要提前说。

---

## 附：本方案不做的事

- 不做「把飞书文档导出成本地 Markdown」——那是另一个工具（`LarkSync`）的定位
- 不做双向同步——飞书侧的写入权限、冲突解决规则都没定义，风险远大于收益
- 不改「源端只读」原则——所有写操作只发生在目标端，这是现有实现最重要的安全边界
