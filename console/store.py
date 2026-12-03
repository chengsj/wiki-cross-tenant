"""节点级状态派生视图（P2 数据层）。

**单一真相源原则**：`state/mapping.json` 是唯一事实，本模块产出的
`state/nodes.json` 只是它的一个视图 + 用户自己的勾选。

任何时候 `nodes.json` 都可以丢掉重建，重建后结论完全一样（用户字段除外）。
不允许出现「mapping 说同步了、nodes 说没同步」这种两套账。

派生需要两份输入：

  state/source-tree.json   cmd_scan 的 BFS 结果（源端有哪些节点、层级、编辑时间）
  state/mapping.json       已经迁了什么（node_mapping、edit_times 快照、failures）

输出 `nodes.json` 的每个节点带一个 status：

  pending   还没迁过
  synced    迁过，且源端编辑时间与快照一致
  stale     迁过，但源端又改过了 —— 这就是「同步更新日期」要表达的「这篇落后了」
  failed    没迁成功（只认「上次 reconcile 之后」新增的失败，历史失败不污染状态）
  skipped   用户主动排除
  trashed   增量回收进 _迁移回收站
"""

import json
import os
import re
import sys
import tempfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

STATE_DIR = os.path.join(ROOT, "state")
TREE_PATH = os.path.join(STATE_DIR, "source-tree.json")
MAPPING_PATH = os.path.join(STATE_DIR, "mapping.json")
NODES_PATH = os.path.join(STATE_DIR, "nodes.json")


def set_state_dir(path):
    """切换事实文件所在目录。

    演示数据必须能跟真实 state/ 完全隔离 —— 否则「跑个样例」会把
    真实库的 mapping.json 覆盖掉，那是不可逆的事故。
    """
    global STATE_DIR, TREE_PATH, MAPPING_PATH, NODES_PATH
    STATE_DIR = os.path.abspath(path)
    TREE_PATH = os.path.join(STATE_DIR, "source-tree.json")
    MAPPING_PATH = os.path.join(STATE_DIR, "mapping.json")
    NODES_PATH = os.path.join(STATE_DIR, "nodes.json")
    return STATE_DIR

STATUS_LABEL = {
    "pending": "未同步",
    "synced": "已同步",
    "stale": "源端有更新",
    "failed": "失败",
    "skipped": "已跳过",
    "trashed": "已删除",
}

# 这些状态计入「需要处理」，用于顶部统计条与「只看待处理」筛选
ACTIONABLE = ("pending", "stale", "failed")


# ---------------------------------------------------------------------------
# JSON 读写（原子写，不给半份文件）
# ---------------------------------------------------------------------------

def read_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def atomic_write(path, data):
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_nodes():
    return read_json(NODES_PATH, {"nodes": {}, "reconciled_at": "", "space": {}})


def save_nodes(data):
    atomic_write(NODES_PATH, data)


# ---------------------------------------------------------------------------
# 状态判定
# ---------------------------------------------------------------------------

def derive_status(*, in_mapping, src_edit, synced_edit, has_new_failure,
                  skipped=False, trashed=False):
    """返回 (status, 说明)。纯函数，便于断言。"""
    if skipped:
        return "skipped", "用户主动排除"
    if trashed:
        return "trashed", "已回收进 _迁移回收站"
    if not in_mapping:
        if has_new_failure:
            return "failed", "上次运行未成功"
        return "pending", "尚未迁移"
    if has_new_failure:
        return "failed", "上次运行失败（目标端仍是旧副本）"
    if src_edit and synced_edit and str(src_edit) != str(synced_edit):
        return "stale", "源端编辑时间晚于已同步版本"
    return "synced", ""


def _tree_nodes(tree):
    """把 source-tree.json 的 nodes 列表规范成 [(order, node_dict), ...]。"""
    if not tree:
        return []
    items = tree.get("nodes") or []
    out = []
    for i, n in enumerate(items):
        if isinstance(n, dict) and n.get("node_token"):
            out.append((i, n))
    return out


def _mapping_failures(mapping, since=""):
    """取 mapping.failures 里「since 之后」的失败，按 node_token 归并（保留最新一条）。

    since 为空表示第一次 reconcile，历史失败全部算数。
    failures 在 mapping 里是从不清空的（累积），不清洗的话一个三个月前的失败
    会让节点永远显示红色，新的失败反而被淹没。
    """
    out = {}
    for f in (mapping.get("failures") or []):
        nt = f.get("node_token") or ""
        if not nt:
            continue
        at = f.get("at") or ""
        if since and at and at < since:
            continue
        prev = out.get(nt)
        if not prev or (at or "") >= (prev.get("at") or ""):
            out[nt] = f
    return out


# ---------------------------------------------------------------------------
# reconcile：树 + mapping → nodes
# ---------------------------------------------------------------------------

def reconcile(tree=None, mapping=None, prev=None, now=None):
    """派生 nodes.json。

    prev 里的用户字段（selected / skipped）会被保留；其余全部从两份事实重算。
    """
    tree = tree if tree is not None else read_json(TREE_PATH, {})
    mapping = mapping if mapping is not None else read_json(MAPPING_PATH, {})
    prev = prev if prev is not None else load_nodes()
    now = now or datetime.now().isoformat(timespec="seconds")

    prev_nodes = (prev or {}).get("nodes") or {}
    since = (prev or {}).get("reconciled_at") or ""

    node_map = mapping.get("node_mapping") or {}
    edit_snapshot = mapping.get("edit_times") or {}
    parents = mapping.get("parents") or {}
    titles = mapping.get("titles") or {}
    obj_type = mapping.get("obj_type") or {}
    failures = _mapping_failures(mapping, since=since)

    meta = mapping.get("meta") or {}
    src_domain = meta.get("source_domain") or ""
    dst_domain = meta.get("target_domain") or ""

    nodes = {}
    for order, n in _tree_nodes(tree):
        token = n["node_token"]
        old = prev_nodes.get(token) or {}
        src_edit = n.get("obj_edit_time")
        synced_edit = edit_snapshot.get(token)
        in_map = token in node_map
        dst_token = node_map.get(token) or ""
        failure = failures.get(token)

        # 「已回收」只可能来自 mapping 里已消失但 prev 标记过的节点；
        # 树里还存在的节点不可能是 trashed。
        status, reason = derive_status(
            in_mapping=in_map,
            src_edit=src_edit,
            synced_edit=synced_edit,
            has_new_failure=bool(failure),
            skipped=bool(old.get("skipped")),
        )

        # 跳过与选中互斥：留着 selected=True 的「已跳过」节点，
        # 会让「已选 N 篇」的统计和实际要跑的节点数对不上。
        skipped = bool(old.get("skipped"))
        selected = False if skipped else bool(old.get("selected", status in ACTIONABLE))

        nodes[token] = {
            "title": n.get("title") or titles.get(token) or "(无标题)",
            "obj_type": n.get("obj_type") or "",
            "obj_token": n.get("obj_token") or "",
            "parent": n.get("parent_node_token") or "",
            "depth": int(n.get("depth") or 0),
            "order": order,
            "has_child": bool(n.get("has_child")),

            "status": status,
            "status_label": STATUS_LABEL.get(status, status),
            "reason": reason,
            "in_mapping": in_map,
            "dst_node_token": dst_token,
            "src_edit_time": src_edit,
            "synced_edit_time": synced_edit,
            "error": ({k: failure.get(k) for k in ("stage", "error", "at")}
                      if failure else None),

            "selected": selected,
            "skipped": skipped,
        }

    # 曾经迁移过、但这次源树里没有的节点：标记 trashed 而不是直接丢掉，
    # 否则「上个月迁的这篇哪去了」在界面上无迹可查。
    for token, old in prev_nodes.items():
        if token in nodes:
            continue
        if token in node_map:
            nodes[token] = dict(old)
            nodes[token]["status"] = "trashed"
            nodes[token]["status_label"] = STATUS_LABEL["trashed"]
            nodes[token]["reason"] = "源端已无此节点（可能在 _迁移回收站）"

    space = {
        "src": meta.get("source_space_id") or "",
        "dst": meta.get("target_space_id") or "",
    }
    return {
        "space": space,
        "src_domain": src_domain,
        "dst_domain": dst_domain,
        "tree_scanned_at": (tree or {}).get("scanned_at") or "",
        "reconciled_at": now,
        "nodes": nodes,
    }


def refresh(now=None):
    """读两份事实文件、重建、落盘。返回 nodes data。"""
    data = reconcile(now=now)
    save_nodes(data)
    return data


def _view_is_stale():
    """mapping.json 比 nodes.json 新 —— 说明中间跑过一轮，视图已经落后了。"""
    try:
        return os.path.getmtime(MAPPING_PATH) > os.path.getmtime(NODES_PATH)
    except OSError:
        return False


def ready(now=None):
    """取当前视图；nodes.json 不存在就先派生一次。

    「第一次打开页面什么都没看到」是最常见的困惑，所以不要求用户先跑命令。

    另外：跑完一轮之后 mapping 比视图新，这里顺手重算 —— 否则「重试成功了但
    界面还红着」，用户会以为工具坏了。勾选与跳过是用户字段，重算会原样保留。
    """
    data = load_nodes()
    if not (data.get("nodes") or {}):
        tree = read_json(TREE_PATH, {})
        if tree.get("nodes"):
            data = refresh(now=now)
    elif _view_is_stale():
        data = refresh(now=now)
    return data


def has_facts():
    """是否已经有可派生的事实文件（source-tree.json 非空）。"""
    tree = read_json(TREE_PATH, {}) or {}
    return bool(tree.get("nodes"))


def obj_types(data):
    """树里出现过的类型 → 篇数，供类型筛选下拉使用。"""
    counts = {}
    for n in ((data or {}).get("nodes") or {}).values():
        t = n.get("obj_type") or ""
        if t:
            counts[t] = counts.get(t, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def space_meta(data):
    data = data or {}
    return {
        "src_space": (data.get("space") or {}).get("src") or "",
        "dst_space": (data.get("space") or {}).get("dst") or "",
        "src_domain": data.get("src_domain") or "",
        "dst_domain": data.get("dst_domain") or "",
        "tree_scanned_at": data.get("tree_scanned_at") or "",
        "reconciled_at": data.get("reconciled_at") or "",
        "state_dir": STATE_DIR,
    }


# ---------------------------------------------------------------------------
# 视图聚合
# ---------------------------------------------------------------------------

def summary(data):
    nodes = (data or {}).get("nodes") or {}
    counts = {k: 0 for k in STATUS_LABEL}
    for n in nodes.values():
        s = n.get("status") or "pending"
        counts[s] = counts.get(s, 0) + 1
    counts["total"] = len(nodes)
    counts["actionable"] = sum(counts.get(k, 0) for k in ACTIONABLE)
    counts["selected"] = sum(1 for n in nodes.values() if n.get("selected"))
    counts["selected_dirs"] = sum(1 for n in nodes.values()
                                  if n.get("selected") and n.get("has_child"))
    counts["selected_docs"] = counts["selected"] - counts["selected_dirs"]
    return counts


def _sort_key(node):
    return (float("inf") if node.get("order") is None else node.get("order"),)


def build_tree_view(data, only=None):
    """返回嵌套树：[{...node, children: [...]}]，按源端 BFS 顺序。

    only: 可选的过滤函数 node -> bool。过滤后父节点若被排除，
          其子节点上提为根（避免因为父节点未命中筛选而整棵子树消失）。
    """
    nodes = (data or {}).get("nodes") or {}
    keep = {t: n for t, n in nodes.items() if (only is None or only(n))}

    children = {}
    roots = []
    for token, n in keep.items():
        p = n.get("parent") or ""
        if p and p in keep:
            children.setdefault(p, []).append(token)
        else:
            roots.append(token)

    def build(token, depth=0):
        kids = sorted(children.get(token, []), key=lambda t: _sort_key(keep[t]))
        node = dict(keep[token])
        node["token"] = token
        node["view_depth"] = depth
        node["children"] = [build(k, depth + 1) for k in kids]
        return node

    return [build(t) for t in sorted(roots, key=lambda t: _sort_key(keep[t]))]


# ---------------------------------------------------------------------------
# 树形关系（父子、子树、半选态）
# ---------------------------------------------------------------------------

def children_index(data):
    """{parent_token: [child_token, ...]}。按源端顺序排序，界面直接照着渲染。"""
    nodes = (data or {}).get("nodes") or {}
    kids = {}
    for token, n in nodes.items():
        p = n.get("parent") or ""
        kids.setdefault(p, []).append(token)
    for p in kids:
        kids[p].sort(key=lambda t: _sort_key(nodes[t]))
    return kids


def subtree_tokens(data, token):
    """token 自身 + 全部子孙。带 visited 防环（父指针脏数据时会成环）。"""
    nodes = (data or {}).get("nodes") or {}
    if token not in nodes:
        return []
    kids = children_index(data)
    out, stack, seen = [], [token], set()
    while stack:
        t = stack.pop()
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
        stack.extend(kids.get(t, []))
    return out


def subtree_stats(data):
    """{token: {"selected": n, "total": n, "actionable": n}}，含自身和全部子孙。

    前端据此画半选态（◐）。必须基于**全量**节点算 —— 若按筛选后的可见集算，
    「父节点显示全选、实际只选了一半」这种坑就会出现。
    """
    nodes = (data or {}).get("nodes") or {}
    kids = children_index(data)
    memo = {}

    def calc(t, guard):
        if t in memo:
            return memo[t]
        if t in guard:                             # 环：不计
            return {"selected": 0, "total": 0, "actionable": 0}
        guard.add(t)
        n = nodes[t]
        acc = {"selected": 1 if n.get("selected") else 0,
               "total": 1,
               "actionable": 1 if n.get("status") in ACTIONABLE else 0}
        for k in kids.get(t, []):
            sub = calc(k, guard)
            for key in acc:
                acc[key] += sub[key]
        guard.discard(t)
        memo[t] = acc
        return acc

    return {t: calc(t, set()) for t in nodes}


def annotate(data, stats=None):
    """给每个节点补 agg（子树统计）与 check（全选 / 半选 / 未选）。"""
    stats = stats if stats is not None else subtree_stats(data)
    nodes = (data or {}).get("nodes") or {}
    out = {}
    for token, n in nodes.items():
        agg = stats.get(token) or {"selected": 0, "total": 1, "actionable": 0}
        own = 1 if n.get("selected") else 0
        if own and agg["selected"] >= agg["total"]:
            check = "all"
        elif agg["selected"] > 0:
            check = "part"
        else:
            check = "none"
        item = dict(n)
        item["token"] = token
        item["agg"] = agg
        item["check"] = check
        out[token] = item
    return out


# ---------------------------------------------------------------------------
# 筛选
# ---------------------------------------------------------------------------

STATUS_FILTERS = {
    "actionable": ACTIONABLE,
    "all": tuple(STATUS_LABEL),
}


def _status_set(status):
    """把 'actionable' / 'stale,failed' / '' 解析成状态集合；空表示不过滤。"""
    if not status:
        return None
    raw = str(status).strip()
    if not raw:
        return None
    if raw in STATUS_FILTERS:
        return set(STATUS_FILTERS[raw])
    return {s for s in re.split(r"[,;\s]+", raw) if s}


def select_filtered(data, *, status=None, q="", obj_type="", trashed=False):
    """按状态 / 标题关键字 / 类型过滤，返回一份只有命中节点的 data。

    已删除节点默认不出现：它们是「源端已经没了」的墓碑，混在正常树里
    会让「共 N 篇」这个数字对不上源端。
    """
    nodes = (data or {}).get("nodes") or {}
    wanted = _status_set(status)
    kw = (q or "").strip().lower()
    otype = (obj_type or "").strip()

    keep = {}
    for token, n in nodes.items():
        if n.get("status") == "trashed" and not trashed:
            continue
        if wanted is not None and n.get("status") not in wanted:
            continue
        if kw and kw not in str(n.get("title") or "").lower():
            continue
        if otype and n.get("obj_type") != otype:
            continue
        keep[token] = n
    return {**data, "nodes": keep}


def build_view(data, *, status=None, q="", obj_type="", trashed=False):
    """筛选 + 嵌套 + 补 agg/check。返回 (roots, matched_count)。"""
    full = annotate(data)
    picked = select_filtered(data, status=status, q=q, obj_type=obj_type, trashed=trashed)
    keep = set((picked.get("nodes") or {}).keys())

    kids = children_index(data)
    roots = []
    for token in (data.get("nodes") or {}):
        if token not in keep:
            continue
        p = (data["nodes"][token].get("parent") or "")
        if not p or p not in keep:
            roots.append(token)
    roots.sort(key=lambda t: _sort_key(data["nodes"][t]))

    def build(token, depth):
        item = dict(full[token])
        item["view_depth"] = depth
        item["children"] = [build(k, depth + 1) for k in kids.get(token, []) if k in keep]
        return item

    return [build(t, 0) for t in roots], len(keep)


# ---------------------------------------------------------------------------
# 用户选择
# ---------------------------------------------------------------------------

def _rederive(n):
    """把用户字段改完后重算状态（取消跳过时用得到）。

    不能简单写死成 pending —— 节点可能早就迁过，源端也可能又改过，
    必须回到 derive_status 那条唯一口径上。
    """
    status, reason = derive_status(
        in_mapping=bool(n.get("in_mapping")),
        src_edit=n.get("src_edit_time"),
        synced_edit=n.get("synced_edit_time"),
        has_new_failure=bool(n.get("error")),
        skipped=bool(n.get("skipped")),
        trashed=n.get("status") == "trashed",
    )
    n["status"] = status
    n["status_label"] = STATUS_LABEL.get(status, status)
    n["reason"] = reason


def set_selected(tokens, selected=True, subtree=False):
    """批量勾选/取消。只改用户字段，不碰状态。

    subtree=True 时把每个 token 的子孙一起处理 —— 「勾父节点 = 全选子节点」
    放在后端做，前端就不用先自己展开再提交，少一份可能对不上的清单。
    """
    data = load_nodes()
    nodes = data.get("nodes") or {}
    target = []
    seen = set()
    for t in tokens:
        if t not in nodes:
            continue
        group = subtree_tokens(data, t) if subtree else [t]
        for x in group:
            if x not in seen:
                seen.add(x)
                target.append(x)

    changed = 0
    for t in target:
        n = nodes[t]
        if n.get("status") == "trashed":
            continue                               # 墓碑节点不参与勾选
        if bool(n.get("selected")) != bool(selected):
            changed += 1
        n["selected"] = bool(selected)
        if selected and n.get("skipped"):
            n["skipped"] = False
            _rederive(n)
    save_nodes(data)
    return {"changed": changed, "touched": len(target), "tokens": target,
            "summary": summary(data)}


def set_skipped(token, skipped=True):
    data = load_nodes()
    node = (data.get("nodes") or {}).get(token)
    if not node:
        return False
    node["skipped"] = bool(skipped)
    if skipped:
        node["status"] = "skipped"
        node["status_label"] = STATUS_LABEL["skipped"]
        node["reason"] = "用户主动排除"
        node["selected"] = False
    else:
        _rederive(node)
    save_nodes(data)
    return True


def selected_tokens(data=None):
    """当前勾选、且真的可以跑的节点。

    跳过与已删除的节点即使残留 selected 也要排除 —— 否则「已选 N 篇」
    会和 share-copy 实际处理的节点数对不上。
    """
    data = data if data is not None else load_nodes()
    return [t for t, n in (data.get("nodes") or {}).items()
            if n.get("selected") and n.get("status") not in ("skipped", "trashed")]


def sync_roots(data=None):
    """勾选集 → `share-copy.py --source-roots` 的起点集。

    只保留**最上层**的勾中节点：父节点也勾了的话，从父节点 BFS 就已经覆盖它。
    不折叠的话，2000 篇的库会传 2000 个起点，每个起点各调一次 list_children ——
    既白跑请求，又更容易撞限流（99991400）。

    返回的 roots 是有序的（按源端 BFS 顺序），界面上「本次范围」照这个列。
    """
    # 用 ready() 而不是 load_nodes()：手工跑过一次 share-copy 之后 nodes.json
    # 可能还不存在，这时按「勾选集为空」处理会把人挡在门外（其实只是视图没派生）。
    data = data if data is not None else ready()
    nodes = data.get("nodes") or {}

    picked = [t for t, n in nodes.items()
              if n.get("selected") and n.get("status") not in ("skipped", "trashed")]
    picked_set = set(picked)

    roots = []
    for t in picked:
        cur, guard, covered = t, {t}, False
        while True:
            p = (nodes.get(cur) or {}).get("parent") or ""
            if not p or p not in nodes or p in guard:   # 到顶 / 断链 / 成环
                break
            if p in picked_set:                          # 祖先也勾了 → 被覆盖
                covered = True
                break
            guard.add(p)
            cur = p
        if not covered:
            roots.append(t)

    roots.sort(key=lambda t: _sort_key(nodes[t]))
    dirs = sum(1 for t in picked if nodes[t].get("has_child"))
    docs = len(picked) - dirs
    # 「跳过」是排除清单，与勾选范围正交：勾了目录又跳过其中一篇时必须靠它
    excluded = [t for t, n in nodes.items() if n.get("skipped")]
    return {
        "roots": roots,
        "nodes": len(picked),
        "docs": docs,
        "dirs": dirs,
        "excluded": excluded,
        "estimate_sec": docs * 4 + dirs,     # 目录本身也是一篇，但没有正文，按 1 秒估
        "empty": not picked,
    }


def ancestors(data, token):
    """自下而上的祖先链（不含自身）。父指针成环时停下。"""
    nodes = (data or {}).get("nodes") or {}
    out, seen, cur = [], {token}, token
    while True:
        p = (nodes.get(cur) or {}).get("parent") or ""
        if not p or p not in nodes or p in seen:
            return out
        seen.add(p)
        out.append(p)
        cur = p


def snapshot(data, tokens):
    """只回传这批 token 及其祖先的状态，供前端局部刷新。

    勾一下父节点就重传整棵树在 5000 篇的库上是不可接受的；
    而祖先的半选态会跟着变，所以祖先必须一起带上。
    """
    full = annotate(data)
    need = set()
    for t in tokens:
        if t in full:
            need.add(t)
            need.update(ancestors(data, t))
    return {t: {k: full[t].get(k) for k in
                ("selected", "skipped", "status", "status_label", "check", "agg")}
            for t in need}
