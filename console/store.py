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
# 用户选择
# ---------------------------------------------------------------------------

def set_selected(tokens, selected=True):
    """批量勾选/取消。只改用户字段，不碰状态。"""
    data = load_nodes()
    nodes = data.get("nodes") or {}
    hit = 0
    for t in tokens:
        if t in nodes:
            nodes[t]["selected"] = bool(selected)
            hit += 1
    save_nodes(data)
    return hit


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
