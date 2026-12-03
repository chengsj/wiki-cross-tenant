# 按选择同步（目录 / 文件级）· 设计方案

> 状态：**已全部落地（v1.0）**——勾选写在 `state/nodes.json`，折叠后经
> `--source-roots @state/run-roots.txt` 交给 `share-copy.py`，跳过经 `--exclude-nodes` 传递；
> 范围外的旧副本由 `share-copy.py prune` 显式清理。
> 关联：`docs/design-console.md`（控制台方案）；本文只讨论**同步范围**这一件事

---

## 0. 一句话结论

**能实现，核心代码约 3 天。但有一个前置缺陷必须先修**：现有增量逻辑把「本轮没扫到」直接当成「源端已删除」，一旦允许用户自选范围（甚至只是换个 `--source-root`），上一轮迁好的节点就会被误删。这个缺陷**今天就存在**，不是新功能引入的。

---

## 1. 现状：范围只有一档，而且换范围会误删

### 1.1 现在能选什么

```bash
--source-root <node_token>    # 不传 = 整个知识库；传了 = 该节点 + 全部子孙
```

实际能力范围：

| 需求 | 现在能不能 |
|---|---|
| 迁整个知识库 | ✅ 不传 `--source-root` |
| 迁某一棵子树 | ✅ 传该目录的 node_token |
| 迁单个文件 | ⚠️ 勉强能（传该文件的 token，它 `has_child=false` 只迁自己），**但会挂到目标根，层级丢失** |
| 迁不连续的多个目录 | ❌ 要跑多次 run |
| 只选某几个平级文件 | ❌ 同上，且层级丢失 |
| 排除某个子目录（草稿/归档） | ❌ |
| 按类型排除（跳过 file 附件） | ❌ |

### 1.2 致命点：换范围 = 宣布范围外的节点被删除

`share-copy.py:396` 的消失判定是**全局差集**：

```python
disappeared = [src_nt for src_nt in m["node_mapping"] if src_nt not in current_src_nodes]
```

它的隐含前提是「本轮 BFS 的结果 = 全集」。改成按选择同步后，BFS 只扫选中部分，这个前提就直接不成立。

**实测验证**（用真实代码路径跑断言，非推演）：

```
场景：上一轮迁了 A 子树（A → A1 / A2，共 3 个节点），本轮改成只迁 B

BFS 返回: ['B']
disappeared = ['A', 'A1', 'A2']
护栏阈值 = max(5, int(3 * 0.2)) = 5
护栏是否拦截: False
```

`disappeared=3 < 阈值 5`，上次加的批量删除护栏**拦不住**。后果：A、A1、A2 被 move 到 `_迁移回收站`，mapping 被 pop 掉。

也就是说 —— **不用等新功能上线，今天只要换一次 `--source-root` 重跑，就会踩到**。只要上一轮迁的节点数 ≤ 5，或者 ≤ mapping 总数的 20%，就必然触发。

### 1.3 第二个现状问题：父节点缺失就直接失败

`share-copy.py:823`：

```python
elif psrc:                                    # 父节点不在 mapping 里
    log(f"DEFER ... (parent 未就绪)")
    _record_failure(m, n, "parent-missing", ...)
    continue
```

只选一个深层文件时，它在目标端的父目录不存在 → 直接 `parent-missing` 失败。所以「选单个文件」这条路现在其实是走不通的，除非那个文件本来就在顶级。

---

## 2. 设计目标

1. 用户能选：**整个库 / 若干目录 / 若干文件 / 任意组合**，且能排除
2. 选择**缩小**时，目标端已迁的副本保留，不被删
3. 选择**扩大**时，新增部分按增量正常迁移
4. 选深层文件时，层级自动保留（或按需扁平化）
5. 现有 `--source-root` 的行为不变（向后兼容）

---

## 3. 选择模型

### 3.1 三种 mode

| mode | 含义 | 展开方式 | 适用 |
|---|---|---|---|
| `all` | 整个知识库 | 从 space 顶级 BFS | 首次全量 |
| `roots` | 若干起点（目录或文件） | 每次运行**重新 BFS 展开**，源端新增的子节点自动纳入 | 持续同步某些目录 |
| `explicit` | 精确节点白名单 | **只处理列出的 token**，不枚举目录内容 | 一次性迁特定几篇 |

`roots` 和 `explicit` 的区别很关键：选中一个目录后，半年后目录里多了 10 篇新文档——

- `roots`：自动跟着迁（因为每轮重新展开）
- `explicit`：不动（因为只认当初列出的 token）

控制台里对应两个勾选语义：「同步这个目录（含后续新增）」vs「只同步选中的这几篇」。

### 3.2 存储：`state/selection.json`

意图与事实分离——`selection.json` 是用户的**意图**，`mapping.json` 是已发生的事实：

```json
{
  "mode": "roots",
  "roots": ["wikcnAbc123", "wikcnDef456"],
  "exclude": {
    "title_glob": ["*草稿*", "*归档*"],
    "obj_types": ["file"]
  },
  "ancestors": "copy",
  "updated_at": "2026-11-27T10:10:00+08:00"
}
```

放在 `state/` 下而不是塞进 `mapping.json`：selection 会频繁改，mapping 每次运行都被重写，混在一起容易互相踩。

---

## 4. 核心改造：消失判定从「全局差集」改成「按父节点判定」

这是整个方案的地基，也是修上述缺陷的地方。

### 4.1 原理

一个节点「消失」，唯一可信的证据是：**它的父节点本轮成功枚举了子列表，而它不在列表里**。

如果父节点本轮根本没扫（不在选择范围内），那这个节点只是「范围外」，不是删除。

BFS 时记录 `listed_parents`（成功拿到子列表的父节点集合）：

```python
def bfs_sources(space_id, roots, profile):
    """多起点 BFS。返回 (nodes, listed_parents)。"""
    nodes, listed, seen, queue = [], set(), set(), []

    for r in roots:                       # roots 已去重、已排序（浅的在前）
        if r["node_token"] in seen:
            continue
        seen.add(r["node_token"])
        nodes.append((0, r))
        queue.append((0, r))

    while queue:
        depth, parent = queue.pop(0)
        pt = parent["node_token"]
        if not parent.get("has_child"):
            listed.add(pt)                # 没有子节点 = 成功枚举出空集
            continue
        children = list_children(space_id, pt, profile)   # 失败抛，不吞
        listed.add(pt)
        for c in children:
            ct = c["node_token"]
            if ct in seen:
                continue
            seen.add(ct)
            nodes.append((depth + 1, c))
            queue.append((depth + 1, c))
        sleep_jitter(0.2)
    return nodes, listed
```

枚举 space 顶级时，用一个哨兵 `""` 代表「空间根」，这样顶级节点也能用同一套逻辑判定。

### 4.2 三态分类

```python
def _classify_scoped(nodes, listed_parents, m):
    current = {n["node_token"] for _, n in nodes}
    deleted, out_of_scope = [], []

    for src_nt, parent in m["parents"].items():
        if src_nt in current:
            continue
        if parent in listed_parents:     # 父节点枚举过 → 真的不在了
            deleted.append(src_nt)
        else:                            # 父节点本轮未扫 → 范围外
            out_of_scope.append(src_nt)

    return deleted, out_of_scope
```

| 情形 | 判定 | 动作 |
|---|---|---|
| 父节点枚举成功，子不在结果里 | **真删除** | 移入 `_迁移回收站` + 清 mapping（现有行为，保留） |
| 父节点本轮未扫 | **范围外** | **完全不动**，mapping 保留，实际是 no-op |
| 父节点枚举失败 | **未知** | 抛错中止（已是现有行为） |

护栏也要跟着改：比例基数从「mapping 总数」改成「本轮范围内的节点数」，否则选 3 篇去同步、源端真删了 2 篇就会误拦。

### 4.3 顺带修掉的问题

这一改动同时修掉：切换 `--source-root` 误删（第 1.2 节实测的场景）、以及「多次 run 迁不同目录时互相干扰」。

---

## 5. 父链补齐：选深层文件怎么保住层级

### 5.1 关键认知

飞书 wiki 的目录节点**本身就是文档节点**（有 `obj_type`：docx / sheet / bitable …），没有独立的「文件夹」类型。

所以「补齐祖先」不是造占位垃圾——**祖先在源端是真实存在的，照常 copy 即可，无损**。

### 5.2 三种策略

| 策略 | 行为 | 适用 | 代价 |
|---|---|---|---|
| `copy`（默认） | 沿 `parent_node_token` 向上收集祖先，把未迁的祖先也加入迁移队列 | 希望目标端层级和源端一致 | 为了放一个文件，可能顺带迁一个很大的上层文档 |
| `flat` | 全部挂到 `--target-root`（或目标根），不保留层级 | 目标端本来就要重新组织结构 | 丢失层级，同名文件可能冲突 |
| `shell` | 只建同名空文档占位 | 不推荐 | 飞书没有文件夹类型，建出来就是空 docx，是污染 |

默认 `copy`。控制台在勾选深层节点时必须提示：**「本次将额外迁移 3 个中间层节点（这些是源端真实目录，会带内容）」**，让用户有预期。

### 5.3 实现要点

```python
_ancestor_cache = {}   # node_token -> node dict，一次运行内复用

def collect_ancestors(node, space_id, profile):
    """向上走到顶级，返回 [顶级, …, 直接父]（不含自身）。"""
    chain, cur = [], node
    while cur.get("parent_node_token"):
        p = cur["parent_node_token"]
        if p not in _ancestor_cache:
            d = api("GET", "/open-apis/wiki/v2/spaces/get_node",
                    params={"token": p}, profile=profile)
            _ancestor_cache[p] = (d.get("node") or {})
        cur = _ancestor_cache[p]
        if not cur:
            break
        chain.append(cur)
    return list(reversed(chain))
```

必须带缓存：选 100 个文件、都在同一个 5 层目录下，没缓存要发 500 次 `get_node`，有缓存只发 5 次。

迁移顺序天然安全：祖先链按「顶级在前」入队，而 `cmd_run` 的父节点解析本来就是先到先迁（`psrc in m["node_mapping"]` 才继续），所以祖先一定先于子孙被处理。

---

## 6. 增量语义：缩小范围不删

这是最容易做错的地方，明确规则：

| 操作 | 目标端副本 | mapping | 说明 |
|---|---|---|---|
| 范围不变，源端有更新 | 更新（重迁） | 更新 | 现有行为 |
| 范围**扩大** | 新增节点照迁 | 追加 | 现有行为 |
| 范围**缩小**（取消勾选某目录） | **保留，不删** | **保留** | 默认行为，只停止更新 |
| 源端真删除 | 移入 `_迁移回收站` | pop | 第 4 节的三态判定 |
| 用户显式要求清理 | 移入回收站 | pop | 新命令 `prune`，二次确认 |

「取消勾选」不等于「删除目标端」——用户只是不想继续同步了，不代表要把已经迁好的东西删掉。真要清理另给命令：

```bash
share-copy.py prune --out-of-scope --dry-run     # 先看清单
share-copy.py prune --out-of-scope --confirm     # 真删
```

`--dry-run` 打印「将移入 `_迁移回收站` 的 N 篇 + 双端链接」，确认后执行。不加 `--confirm` 一律不删。

---

## 7. CLI 参数（向后兼容）

```bash
# 现有，行为不变（内部转成 mode=roots, roots=[X], ancestors=copy）
--source-root <token>

# 新增：多个起点
--source-roots tokA,tokB,tokC
--source-roots @selected.txt          # 一行一个 token，# 开头为注释

# 新增：精确白名单（不递归展开目录内容）
--only-nodes tokA,tokB

# 新增：排除
--exclude-title "*草稿*" --exclude-title "*归档*"    # 可重复
--exclude-type file                                   # 可重复

# 新增：祖先策略
--ancestors copy|flat|shell      # 默认 copy

# 新增：清理范围外副本（独立子命令，不在 run 里）
prune --out-of-scope [--dry-run|--confirm]
```

`--source-root` 与 `--source-roots` / `--only-nodes` 互斥，同时传报错，避免语义歧义。

---

## 8. 工作量拆解

| # | 改动 | 位置 | 代码量 | 估时 |
|---|---|---|---|---|
| 1 | `bfs_sources` 多起点 + `listed_parents` | share-copy.py | ~60 行 | 0.5 天 |
| 2 | `_classify_scoped` 三态判定 + 护栏基数修正 | share-copy.py | ~50 行 | 0.5 天 |
| 3 | 祖先链补齐（含缓存） | share-copy.py | ~50 行 | 0.5 天 |
| 4 | `selection.json` 读写 + 参数解析 + 互斥校验 | share-copy.py / common.py | ~70 行 | 0.5 天 |
| 5 | `prune` 子命令（dry-run + confirm） | share-copy.py | ~60 行 | 0.5 天 |
| 6 | 断言测试（含 1.2 那个误删场景的回归） | tests/ | ~12 条 | 0.5 天 |
| | **核心合计** | | **~290 行** | **3 天** |

界面部分不额外计入——目录页勾选本来就属于控制台 P2，只是把「勾选结果」传给 `--source-roots` / `--only-nodes`。

**可以独立交付**：这 3 天做完，命令行就能按任意组合选，控制台上线前也有价值。

---

## 9. 风险

| 风险 | 说明 | 应对 |
|---|---|---|
| 老 mapping 兼容 | 新增 `parents` 判定依赖字段，历史 mapping 可能缺项 | `parents` 现有代码已在写（`share-copy.py:832`）；缺失的按「范围外」处理，不判删除，宁可漏判不可误删 |
| `roots` 每次重扫的成本 | 选了一个 3000 节点的目录，每轮 BFS 都要全扫一遍 | BFS 本身很快（比 copy 便宜两个数量级），可接受；提供 `--use-cached-tree` 跳过重扫 |
| 祖先策略选错 | 用户没注意 `ancestors=copy`，顺带迁了一批大文档 | 运行前打印「额外迁 N 个中间层节点」并计入预计耗时；控制台勾选时实时提示 |
| 同名节点冲突 | `flat` 策略下，不同目录的同名文件都挂到目标根 | 目标端已存在同名时**不覆盖**，记入报告待人工处理（与现有「冲突不覆盖」原则一致） |
| 选择与 mapping 不同步 | 用户在控制台勾选后没保存就点运行 | 运行前回显 selection 摘要让用户确认，不做隐式保存 |

---

## 10. 与目录页的关系

这块正好是控制台「页面 2 · 目录」的底层能力。勾选树 → 生成 selection：

```
☑ ▾ 选品规范（目录）           ← mode=roots，持续同步
☑     ├─ 选品规范 v3.docx
☐     └─ 草稿-0412.docx       ← 排除
☑   供应商清单.sheet           ← 单文件
☐   内部备忘录.docx            ← 未选
```

- 勾父节点 = `roots`（后续新增自动纳入）
- 只勾个别子文件 = `explicit`（只认这几篇）
- 两种可以在一次选择里混用：界面内部拆成 `roots[] + explicit[]`，后端按并集处理

统计条要把「额外补齐的中间层节点」算进去，不能只报勾选数。

---

## 11. 建议的实施顺序

1. **先修三态判定（第 4 节）+ 补回归测试** —— 这是缺陷修复，不修就没法安全地做后面任何事
2. 再做多起点 + 祖先补齐（第 5 节）
3. 再做 `selection.json` + `prune`（第 6 节）
4. 控制台目录页勾选（并入 P2）

前两步做完（约 1.5 天），命令行就能按任意组合选目录/文件，可以立刻拿真实库验证。

---

## 12. 实施记录（P0 第 1 步已完成）

### 12.1 改动清单

| 文件 | 改动 |
|---|---|
| `share-copy.py` | `bfs_sources()` 多起点 + 返回 `listed_parents`；`_classify_scoped()` 三态判定；护栏分母改 `judged_total`；`--source-roots` + `@file`；`--source-root` 保持兼容 |
| `sync.py` | 透传 `--source-roots` |
| `tests/test_scope.py` | 13 条断言，含核心误删场景的回归 |

`--source-root` 与 `--source-roots` 同时传会直接退出码 2（不做隐式合并，避免「起点到底是谁」含糊）。

### 12.2 实现时发现的三个补充（设计文档原先没写到）

**① 需要「传递闭包」：父节点被判删除时，子孙必须一起判删**

只按「父节点是否列举成功」判定会漏掉一种情况：A 被删了，A1 的父节点 A 也已不存在——**根本没法列举 A 的子节点**，于是 A1 落入「范围外」。结果 `_do_trash_nodes` 会认为 A1「还活着」，把它从即将进回收站的 A 里**搬出来挂到目标根**，变成孤儿副本。

所以加了一层闭包：`deleted` 里任一节点的子孙，即使没有列举证据也一并判删。这个方向是安全的——父节点在源端都不存在了，其子树不可能还活着。

**② `has_child=false` 的父节点不能记入 `listed_parents`**

`has_child` 来自节点列表接口，可能过期。如果它报 false 而 mapping 里确有子节点，一旦把该父节点记入 `listed`，那些子节点就会被判「真删除」。所以只有**真正调用过 `list_children` 并成功返回**才记账——这也是第 4.1 节代码里 `listed.add(pt)` 放在 `list_children` 之后而不是之前的原因。

**③ `--use-cached-tree` 下完全不做删除判定**

读缓存树时没有 `listed_parents`，无法区分「没扫」和「不存在」。传入 `None`，所有缺失节点归入范围外。代价是缓存模式**不能同步删除**，日志会打一条 WARN 说明。

### 12.3 验证

```
13 passed, 0 failed
```

关键两条：

```
PASS  换 --source-root（A→B）不会误删上一轮迁好的 A 子树
      → 3 个范围外节点保持不动（旧实现会误删 3 个）
PASS  整个子树被删：父被判删除后，子节点跟着走（顶层收敛）
      → 两个都判删除，顶层收敛到 A 一个
```

第一条直接锁死了第 1.2 节那个缺陷；第二条防止闭包改动把「真删除」误伤成「不删」。

### 12.4 进度

| 项 | 状态 |
|---|---|
| 三态判定 + 多起点 BFS + 护栏修正 | ✅ `cf8a76c` |
| 祖先链补齐（`--ancestors copy\|flat`） | ✅ `19cb28a` |
| `explicit` 模式（`--only-nodes`） | ⬜ 未做（对叶子文件而言 `--source-roots` 行为已等价，优先级低） |
| `selection.json` 持久化 | ✅ 由 `nodes.json` 的 `selected` 字段承担（勾选只改视图，不动 `mapping.json`） |
| `prune --out-of-scope` | ✅ 实现为 `share-copy.py prune`（用 `--source-roots` 表达范围，默认不动目标端，`--yes` 才移进 `_迁移回收站`） |
| 控制台目录页勾选 | ✅ 控制台 P2（`d87239c`） |

测试 27 条全过（`python tests/test_scope.py`，含 prune 的 5 条）。

祖先链的实现要点：`collect_ancestors()` 带 cache 与 `max_depth=20`，成环不死循环；只补「不在本轮扫描结果、也不在 mapping 里」的祖先；祖先以 `depth=0` 插到最前，靠稳定排序保证先于孩子被 copy。`--ancestors flat` 保留旧的「挂到 target_root」行为。

测试 27 条全过（`python tests/test_scope.py`）。
