#!/usr/bin/env python3
"""跨租户 wiki 迁移主脚本：添加协作者 + 服务端副本。

思路：
  1. BFS 源知识库节点（wiki/v2/spaces/{src_space}/nodes，按 parent_node_token 递归）
  2. 对每个源节点：添加目标用户为协作者（view 权限），绕过密码/分享限制
     如果添加协作者被 1063002 拒绝（外部访问未开启），临时开启 → copy → 恢复关闭
  3. 调用目标 profile 的 wiki/v2/spaces/{src_space}/nodes/{src_node}/copy
       data: {target_space_id, target_parent_token}
     不传 title → 标题保持 1:1
  4. 写入 mapping.json：node_mapping / obj_mapping / obj_type
  5. 复制完成后移除协作者（源文档不受任何影响）

子命令：
  scan        只列源节点 → state/source-tree.json，便于检查
  run         BFS + 添加协作者 + copy + 移除协作者（断点续传）
  cleanup     移除残留的协作者（迁移中断后清理用）
  status      打印 mapping 概览

约束：
  - 不暴露递归参数：API 没有；自己 BFS。
  - shortcut 节点：单独标 shortcut 类型，副本走默认行为（飞书会复制为 origin 副本，丢失 origin 引用）。
  - 父节点必须先成功 copy，子节点才能用 target_parent_token 挂上去。
  - 源文档的密码完全不变；外部访问如需临时开启会自动恢复。
"""

import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (
    api, api_paged, log, sleep_jitter, short,
    load_mapping, save_mapping, MAPPING_PATH, STATE_DIR,
    LarkCliError,
)

# 增量"消失节点"护栏：超过 max(下限, 已映射数 × 比例) 就中止，需显式 --allow-mass-delete
MASS_DELETE_MIN = 5
MASS_DELETE_RATIO = 0.2

# ---------------------------------------------------------------------------
# 源端 BFS
# ---------------------------------------------------------------------------

def list_children(space_id, parent_token, profile):
    params = {"space_id": space_id}
    if parent_token:
        params["parent_node_token"] = parent_token
    return api_paged(
        "GET",
        f"/open-apis/wiki/v2/spaces/{space_id}/nodes",
        params=params, profile=profile, item_key="items", page_size=50,
    )


ROOT_SENTINEL = ""  # parent_node_token 为空 = 挂在 space 顶级，用它当哨兵


def bfs_sources(space_id, roots, profile):
    """从若干起点 BFS，返回 (nodes, listed_parents)。

    nodes: [(depth, node_dict), ...]，根在前
    listed_parents: 本次**成功列举过子节点**的父节点集合。
      - 枚举 space 顶级时加入哨兵 ROOT_SENTINEL
      - 只有真正调用过 list_children 并成功返回的父节点才加入；
        has_child=false 的节点**不加入**（没有列举过，不能据此判定子节点消失）

    这个集合是「消失判定」的唯一依据：父节点列举成功而子节点不在结果里，
    才算真删除；父节点本轮没扫到，只能算「范围外」。
    详见 docs/design-selection.md 第 4 节。

    任何一层列举失败都抛 LarkCliError，**不允许静默跳过**——静默跳过会让
    「读不到」被误当成「已删除」。
    """
    out, listed, seen = [], set(), set()
    queue = []

    if not roots:
        # 整个 space 的一级节点
        tops = list_children(space_id, None, profile)
        listed.add(ROOT_SENTINEL)
        for n in tops:
            nt = n.get("node_token") or ""
            if not nt or nt in seen:
                continue
            seen.add(nt)
            out.append((0, n))
            queue.append((0, n))
    else:
        for tok in roots:
            tok = (tok or "").strip()
            if not tok:
                continue
            d = api(
                "GET",
                "/open-apis/wiki/v2/spaces/get_node",
                params={"token": tok}, profile=profile,
            )
            root = d.get("node")
            if not root:
                raise LarkCliError("bfs-root", f"get_node 返回空 node: {tok}")
            nt = root.get("node_token") or tok
            if nt in seen:
                continue
            seen.add(nt)
            out.append((0, root))
            queue.append((0, root))

    while queue:
        depth, parent = queue.pop(0)
        pt = parent.get("node_token") or ""
        if not parent.get("has_child"):
            continue
        children = list_children(space_id, pt, profile)
        listed.add(pt)  # 只有列举成功才记账
        for c in children:
            ct = c.get("node_token") or ""
            if not ct or ct in seen:
                continue
            seen.add(ct)
            out.append((depth + 1, c))
            queue.append((depth + 1, c))
        sleep_jitter(0.2)
    return out, listed


def bfs_source(space_id, root_node, profile):
    """兼容旧签名：只要 nodes。新代码请用 bfs_sources。"""
    nodes, _ = bfs_sources(space_id, [root_node] if root_node else [], profile)
    return nodes


# ---------------------------------------------------------------------------
# 同步范围（selection）解析
# ---------------------------------------------------------------------------

def _read_token_file(path):
    if not os.path.exists(path):
        raise LarkCliError("args", f"节点清单文件不存在: {path}")
    items = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                items.append(line)
    return items


def _split_tokens(value):
    """支持 "a,b,c"、每段都可以是 "@file"（一行一个 token，# 开头为注释）。"""
    value = (value or "").strip()
    if not value:
        return []
    out = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if part.startswith("@"):
            out.extend(_read_token_file(part[1:]))
        else:
            out.append(part)
    return out


def resolve_roots(args):
    """从 --source-root / --source-roots 解析起点列表（去重、保序）。"""
    raw = []
    single = getattr(args, "source_root", "") or ""
    if single:
        raw.append(single)
    for item in (getattr(args, "source_roots", None) or []):
        raw.extend(_split_tokens(item))
    out, seen = [], set()
    for t in raw:
        t = (t or "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out


def root_tokens(args):
    """统一取起点集合：优先用 cmd_run 预先解析好塞进 args 的，兜底自己算。"""
    cached = getattr(args, "root_tokens", None)
    if cached is not None:
        return cached
    return set(resolve_roots(args))


def resolve_excludes(args):
    """排除清单（页面上「跳过」的节点）。

    与 --source-roots 的区别：起点是「从哪开始扫」，排除是「扫到了也别管」。
    只勾了目录、但其中某一篇被跳过时，只能靠这个清单把那一篇摘出来 ——
    否则「跳过」在界面上是个说法，实际照样复制过去。
    """
    raw = []
    for item in (getattr(args, "exclude_nodes", None) or []):
        raw.extend(_split_tokens(item))
    out, seen = [], set()
    for t in raw:
        t = (t or "").strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def apply_excludes(nodes, excludes, roots=None):
    """从节点列表里摘掉被排除的节点及其子孙，返回 (kept, dropped, excl_set)。

    两条例外，都是为了让「排除」不把结构搞坏：

    1. **显式勾中的起点优先**。用户跳过了目录 D、却勾了里面的 A 时，D 的排除
       会把 A 一起带走 —— 但 A 是明确要迁的，得捞回来。
    2. **留下的节点必须能走到根**。被排除的 D 若还挂着留下的子孙，D 要留作
       结构父节点，否则那篇 copy 会以 parent-missing 失败。
    """
    if not excludes:
        return nodes, 0, set()

    by_token = {n.get("node_token") or "": n for _, n in nodes}
    kids = {}
    for _, n in nodes:
        kids.setdefault(n.get("parent_node_token") or "", []).append(n.get("node_token") or "")

    excl = set()
    stack = [t for t in excludes if t in by_token]
    while stack:
        t = stack.pop()
        if t in excl:
            continue
        excl.add(t)
        stack.extend(kids.get(t, []))

    for r in [x for x in (roots or []) if x in excl]:
        stack = [r]
        while stack:                       # 起点及其子树的排除一律撤销
            t = stack.pop()
            excl.discard(t)
            stack.extend(kids.get(t, []))

    parent_of = {n.get("node_token") or "": n.get("parent_node_token") or "" for _, n in nodes}
    kept = [(d, n) for d, n in nodes if (n.get("node_token") or "") not in excl]
    # 把「留下的节点」的祖先链重新捞回来（只做结构，不多迁别的东西）
    rescue = set()
    for _, n in kept:
        p = n.get("parent_node_token") or ""
        while p and p in excl and p not in rescue:
            rescue.add(p)
            p = parent_of.get(p, "")
    if rescue:
        excl -= rescue
        kept = [(d, n) for d, n in nodes if (n.get("node_token") or "") not in excl]
        kept.sort(key=lambda x: x[0])

    return kept, len(nodes) - len(kept), excl


def collect_ancestors(node, space_id, profile, cache=None, max_depth=20):
    """沿 parent_node_token 向上收集祖先，返回 [顶级, …, 直接父]（不含自身）。

    祖先是源端真实存在的节点（飞书 wiki 没有「文件夹」类型，目录本身也是文档），
    所以照常 copy 即可、无损；不是为了放一个子文件而人造的占位物。

    max_depth 防父指针成环（脏数据）导致死循环。
    """
    cache = cache if cache is not None else {}
    chain, seen = [], {(node.get("node_token") or "")}
    cur = node
    for _ in range(max_depth):
        pt = cur.get("parent_node_token") or ""
        if not pt:
            break
        if pt in cache:
            anc = cache[pt]
        else:
            d = api(
                "GET",
                "/open-apis/wiki/v2/spaces/get_node",
                params={"token": pt}, profile=profile,
            )
            anc = d.get("node") or {}
            cache[pt] = anc
            sleep_jitter(0.1)
        if not anc:
            break
        nt = anc.get("node_token") or pt
        if nt in seen:  # 父指针成环
            break
        seen.add(nt)
        chain.append(anc)
        cur = anc
    return list(reversed(chain))


# ---------------------------------------------------------------------------
# 分享 / 回收
# ---------------------------------------------------------------------------


def add_collaborator(node_token, member_open_id, profile):
    """添加目标用户为 wiki 节点协作者（view 权限），用于绕过密码/分享限制。"""
    return api(
        "POST",
        f"/open-apis/drive/v1/permissions/{node_token}/members",
        params={"type": "wiki", "need_notification": "false"},
        data={
            "member_type": "openid",
            "member_id": member_open_id,
            "perm": "view",
        },
        profile=profile,
    )


def remove_collaborator(node_token, member_open_id, profile):
    """移除协作者。"""
    return api(
        "DELETE",
        f"/open-apis/drive/v1/permissions/{node_token}/members/{member_open_id}",
        params={"type": "wiki", "member_type": "openid"},
        profile=profile,
    )


def read_external_access(node_token, profile):
    """读取当前的 external_access_entity 值。

    返回 str（空串 = 字段缺失，等价于默认「不对外」）；**读取失败返回 None**。
    调用方必须区分「未知」和「关闭」：把未知当关闭会导致恢复时把原本
    对外开放的源文档改窄，破坏源组织自己的分享。
    """
    try:
        res = api(
            "GET",
            f"/open-apis/drive/v2/permissions/{node_token}/public",
            params={"type": "wiki"},
            profile=profile,
        )
        return (res.get("permission_public") or {}).get("external_access_entity") or ""
    except LarkCliError:
        return None


def open_external_access(node_token, profile):
    """临时开启「允许内容被分享到组织外」。

    返回用于恢复的原始值；返回 None 表示「没有改动过，无需恢复」。
    原始值读不到时直接放弃开启：宁可让这次 copy 失败，也不去改一个
    自己读不到的权限设置。不碰密码、不碰链接分享范围。
    """
    original = read_external_access(node_token, profile)
    if original is None:
        log(f"  WARN 读不到 external_access_entity，跳过临时开启: {short(node_token, 14)}")
        return None
    try:
        api(
            "PATCH",
            f"/open-apis/drive/v2/permissions/{node_token}/public",
            params={"type": "wiki"},
            data={"external_access_entity": "open"},
            profile=profile,
        )
        # 字段缺失时按飞书的默认语义恢复到 closed
        return original or "closed"
    except LarkCliError as e:
        log(f"  WARN 临时开启外部访问失败: {e}")
        return None


def restore_external_access(node_token, original_value, profile):
    """恢复 external_access_entity 到原始值。返回 True=已恢复或无需恢复。

    失败返回 False —— 由调用方记入 permission_risks 并在报告里暴露，
    不再静默放过（静默的后果是源文档长期对外可见）。
    """
    if not original_value or original_value == "open":
        return True  # 原来就是 open / 没改过，不需要恢复
    try:
        api(
            "PATCH",
            f"/open-apis/drive/v2/permissions/{node_token}/public",
            params={"type": "wiki"},
            data={"external_access_entity": original_value},
            profile=profile,
        )
        return True
    except LarkCliError:
        return False


def _record_permission_risk(m, n, node_token, original_value):
    """记录一篇源文档的外部分享设置没能恢复，供报告与人工复核。"""
    risks = m.setdefault("permission_risks", [])
    if any(r.get("node_token") == node_token for r in risks):
        return
    risks.append({
        "node_token": node_token,
        "title": n.get("title") or "",
        "original": original_value,
        "at": datetime.now().isoformat(timespec="seconds"),
    })


def _restore_or_record(m, n, node_token, original_value, profile, quiet=False):
    """恢复源端外部分享设置；失败则留痕 + 提示手动处理。"""
    if not original_value:
        return True
    if restore_external_access(node_token, original_value, profile):
        if not quiet:
            log(f"    外部访问已恢复")
        return True
    _record_permission_risk(m, n, node_token, original_value)
    save_mapping(m)
    log(f"    ERROR: 外部分享设置未恢复（应恢复为 {original_value}），"
        f"已记入 permission_risks，请到源文档「...→ 权限」手动改回")
    return False


def sync_permissions(src_node, dst_node, src_profile, dst_profile):
    """把源端的公开权限同步到目标端（密码除外）。

    读取源端的 external_access_entity / link_share_entity / copy_entity /
    comment_entity / share_entity / manage_collaborator_entity / security_entity，
    写入目标端。不碰密码。
    """
    try:
        res = api(
            "GET",
            f"/open-apis/drive/v2/permissions/{src_node}/public",
            params={"type": "wiki"},
            profile=src_profile,
        )
        src_perm = res.get("permission_public") or {}
    except LarkCliError:
        return

    # 只同步这些字段（不含密码相关）
    fields = {}
    for key in ("external_access_entity", "link_share_entity", "copy_entity",
                "comment_entity", "share_entity", "manage_collaborator_entity",
                "security_entity"):
        if key in src_perm:
            fields[key] = src_perm[key]

    if not fields:
        return

    try:
        api(
            "PATCH",
            f"/open-apis/drive/v2/permissions/{dst_node}/public",
            params={"type": "wiki"},
            data=fields,
            profile=dst_profile,
        )
    except LarkCliError:
        pass


# ---------------------------------------------------------------------------
# 跨租户副本
# ---------------------------------------------------------------------------


def copy_node(src_space, src_node, target_space, target_parent, target_profile):
    data = {"target_space_id": target_space}
    if target_parent:
        data["target_parent_token"] = target_parent
    res = api(
        "POST",
        f"/open-apis/wiki/v2/spaces/{src_space}/nodes/{src_node}/copy",
        data=data, profile=target_profile,
    )
    return res.get("node") or {}


def move_node(space_id, node_token, target_parent_token, profile):
    """在同一知识库内移动节点（含子树）。"""
    return api(
        "POST",
        f"/open-apis/wiki/v2/spaces/{space_id}/nodes/{node_token}/move",
        data={"target_parent_token": target_parent_token},
        profile=profile,
    )


def _wait_bitable_ready(obj_token, profile, max_wait=300, interval=10):
    """轮询等待 bitable 异步复制完成。

    飞书跨租户 copy bitable 是异步的：API 返回成功但数据还在后台复制。
    如果在复制完成前恢复源端权限（关闭 external_access），后台进程就读不到源端，
    导致 bitable 永久损坏（1254002）。

    返回 True 表示就绪，False 表示超时。
    """
    import time as _time
    waited = 0
    while waited < max_wait:
        try:
            api("GET", f"/open-apis/bitable/v1/apps/{obj_token}",
                profile=profile, timeout=15)
            return True  # 可访问 = 复制完成
        except LarkCliError as e:
            if e.code == 1254036:
                # "Bitable is copying, please try again later"
                pass
            elif e.code == 1254002:
                # 还没准备好
                pass
            else:
                # 其他错误，不继续等
                log(f"  bitable wait: unexpected {e}")
                return False
        _time.sleep(interval)
        waited += interval
        if waited % 30 == 0:
            log(f"  bitable 异步复制中…已等 {waited}s")
    log(f"  bitable 等待超时 ({max_wait}s)，仍恢复源端权限")
    return False


# ---------------------------------------------------------------------------
# 增量同步辅助
# ---------------------------------------------------------------------------

def _get_or_create_trash(space_id, parent_token, profile):
    """获取或创建 _迁移回收站 节点。返回 node_token。"""
    # 先看 parent 下面有没有已经创建的
    try:
        children = list_children(space_id, parent_token, profile)
        for c in children:
            if c.get("title") == "_迁移回收站":
                return c["node_token"]
    except LarkCliError:
        pass
    # 创建
    res = api(
        "POST",
        f"/open-apis/wiki/v2/spaces/{space_id}/nodes",
        data={
            "obj_type": "docx",
            "parent_node_token": parent_token,
            "title": "_迁移回收站",
        },
        profile=profile,
    )
    nt = (res.get("node") or {}).get("node_token") or ""
    if nt:
        log(f"  创建回收站节点: {nt}")
    return nt


def _list_target_children(space_id, parent_token, profile):
    """列出目标端某节点的所有直接子节点。"""
    try:
        return list_children(space_id, parent_token, profile)
    except LarkCliError:
        return []


MISSING_PARENT = object()  # 区分「父节点字段缺失」与「父节点为空（挂在顶级）」


def _classify_scoped(nodes, listed_parents, m, excluded=None):
    """按「父节点是否列举成功」把 mapping 里的节点分成三态。

    返回 (new_nodes, deleted, out_of_scope, changed, moved, judged_total)

      new_nodes     [(depth, node_dict), ...]  不在 mapping 里的
      deleted       [src_node_token, ...]      父节点列举成功、却不在结果里 → 真删除
      out_of_scope  [src_node_token, ...]      父节点本轮没扫 → 范围外，**绝不能删**
      changed       [(depth, node_dict), ...]  edit_time 变了
      moved         [(depth, node_dict), ...]  parent 变了
      judged_total  int  本次真正做出判断的节点数（护栏比例的分母）

    listed_parents 为 None 表示「未知」（如 --use-cached-tree 用缓存树），
    此时一律不判删除 —— 宁可漏判，不可误删。

    excluded 是被用户排除（--exclude-nodes）的节点：它们「本轮没扫到」是
    用户的选择，不是源端删了 —— 必须归入范围外，否则一勾一跳过就把目标端
    的副本回收了。

    旧实现是全局差集 mapping - 本轮BFS，隐含「BFS 结果 = 全集」；一旦按选择
    同步（或只是换个 --source-root），范围外的历史节点会被整批误判为删除。
    详见 docs/design-selection.md 第 4 节。
    """
    current_src_nodes = set()
    new_nodes = []
    changed_nodes = []
    moved_nodes = []

    for depth, n in nodes:
        nt = n.get("node_token") or ""
        if not nt:
            continue
        current_src_nodes.add(nt)
        if nt not in m["node_mapping"]:
            new_nodes.append((depth, n))
        else:
            # 已在 mapping 中，检查 edit_time 是否变化
            old_edit_time = m.get("edit_times", {}).get(nt)
            new_edit_time = n.get("obj_edit_time")
            if old_edit_time and new_edit_time and str(new_edit_time) != str(old_edit_time):
                changed_nodes.append((depth, n))

            # 检查父节点是否变化（位置移动）
            old_parent = m.get("parents", {}).get(nt, "")
            new_parent = n.get("parent_node_token") or ""
            if old_parent != new_parent:
                moved_nodes.append((depth, n))

    in_scope_alive = sum(1 for nt in current_src_nodes if nt in m["node_mapping"])
    deleted, out_of_scope = [], []
    excluded = excluded or set()

    for src_nt in m["node_mapping"]:
        if src_nt in current_src_nodes:
            continue
        if src_nt in excluded:
            out_of_scope.append(src_nt)          # 用户排除的，别当成删除
            continue
        parent = m.get("parents", {}).get(src_nt, MISSING_PARENT)
        if parent is MISSING_PARENT:
            # 老 mapping 没记父节点 → 无从判断，保守归入范围外
            out_of_scope.append(src_nt)
        elif listed_parents is None:
            out_of_scope.append(src_nt)
        elif parent in listed_parents:
            deleted.append(src_nt)
        else:
            out_of_scope.append(src_nt)

    # 传递闭包：父节点被判删除时，它的子孙一定也跟着没了（源端父节点都不存在，
    # 不可能再列出子节点）。这类节点没有「列举证据」，但必须跟着父节点一起回收，
    # 否则 _do_trash_nodes 会把它们当「还活着」搬出父节点、留在目标端成为孤儿副本。
    if deleted:
        deleted_set = set(deleted)
        grew = True
        while grew:
            grew = False
            for nt in m["node_mapping"]:
                if nt in current_src_nodes or nt in deleted_set:
                    continue
                if m.get("parents", {}).get(nt) in deleted_set:
                    deleted_set.add(nt)
                    grew = True
        if len(deleted_set) > len(deleted):
            deleted = list(deleted_set)
            out_of_scope = [nt for nt in out_of_scope if nt not in deleted_set]

    judged_total = in_scope_alive + len(deleted)
    return new_nodes, deleted, out_of_scope, changed_nodes, moved_nodes, judged_total


def _find_top_level_disappeared(disappeared, m):
    """从消失节点中找顶层的（父节点未消失的）。
    子节点跟着父走，不需要单独处理。"""
    disappeared_set = set(disappeared)
    top_level = []
    for nt in disappeared:
        parent = m.get("parents", {}).get(nt, "")
        if parent not in disappeared_set:
            top_level.append(nt)
    return top_level


def _do_trash_nodes(top_disappeared, all_disappeared_set, m, target_space, trash_token, target_profile):
    """把消失的顶层节点 move 到回收站，并从 mapping 中清理。

    在 move 之前，先把目标端该节点下"还活着"的子节点（不在 all_disappeared_set 中的）
    移出来到该节点的父节点下，避免把它们误带进回收站。
    """
    trashed = 0
    trashed_subtrees = set()   # 真正回收成功的节点及其子孙
    for src_nt in top_disappeared:
        dst_nt = m["node_mapping"].get(src_nt, "")
        title = m.get("titles", {}).get(src_nt, "?")
        if not dst_nt:
            continue

        # 找 mapping 中 parents[x] == src_nt 且 x 不在 disappeared 中的子节点 → 还活着
        alive_children = []
        for child_src, parent_src in list(m.get("parents", {}).items()):
            if parent_src == src_nt and child_src not in all_disappeared_set:
                child_dst = m["node_mapping"].get(child_src, "")
                if child_dst:
                    alive_children.append((child_src, child_dst))

        # 把还活着的子节点从目标端移出来（移到 dst_nt 的父节点下）
        if alive_children:
            # 找 dst_nt 的父节点：通过 src_nt 的 parent 在 mapping 中找
            src_parent = m.get("parents", {}).get(src_nt, "")
            dst_parent = m["node_mapping"].get(src_parent, "") if src_parent else ""
            if not dst_parent:
                dst_parent = m["meta"].get("target_root_node", "")
            for child_src, child_dst in alive_children:
                try:
                    move_node(target_space, child_dst, dst_parent, target_profile)
                    log(f"  存活子节点移出: {short(m.get('titles', {}).get(child_src, '?'), 30)}")
                except LarkCliError as e:
                    log(f"  存活子节点移出失败: {child_dst} — {e}")
                sleep_jitter(0.2)

        try:
            move_node(target_space, dst_nt, trash_token, target_profile)
            log(f"  回收: {short(title, 40)} → _迁移回收站")
            trashed += 1
            # 只有真正回收成功的子树才允许清 mapping；失败的留着，下次增量会重试。
            # 否则目标端旧副本还活着、mapping 已丢，下次会当成"新增"再造一份重复文档。
            stack = [src_nt]
            while stack:
                cur = stack.pop()
                trashed_subtrees.add(cur)
                stack.extend(
                    child for child, parent in m.get("parents", {}).items() if parent == cur
                )
        except LarkCliError as e:
            log(f"  回收失败: {short(title, 40)} — {e}（保留 mapping，下次重试）")
        sleep_jitter(0.3)

    # 从 mapping 中清理 —— 只清理真正回收成功的节点
    for nt in all_disappeared_set & trashed_subtrees:
        m["node_mapping"].pop(nt, None)
        m["titles"].pop(nt, None)
        m["parents"].pop(nt, None)
        m.get("edit_times", {}).pop(nt, None)

    return trashed


def _do_update_node(depth, n, m, args, target_member_id, trash_token):
    """处理内容变更的节点：移子节点出 → 旧节点进回收站 → re-copy → 子节点移回。

    返回 True 表示成功。
    """
    src_nt = n.get("node_token") or ""
    src_ot = n.get("obj_token") or ""
    otype = n.get("obj_type") or ""
    title = short(n.get("title") or "(untitled)", 50)
    old_dst_nt = m["node_mapping"].get(src_nt, "")
    if not old_dst_nt:
        return False

    target_space = args.target_space
    target_profile = args.target_profile

    log(f"  更新: {otype} {title}")

    # 1) 找 old_dst_nt 在目标端的子节点，移到临时位置（old_dst_nt 的父节点）
    # 先找 old_dst_nt 的父节点（即这个节点在目标端应挂载的位置）
    src_parent = n.get("parent_node_token") or ""
    anc_mode = getattr(args, "ancestors", "copy")
    if src_nt in root_tokens(args) and (anc_mode != "copy" or not src_parent):
        target_parent = m["meta"]["target_root_node"]
    elif src_parent and src_parent in m["node_mapping"]:
        target_parent = m["node_mapping"][src_parent]
    else:
        target_parent = m["meta"]["target_root_node"]

    # 列出旧目标节点的子节点
    dst_children = _list_target_children(target_space, old_dst_nt, target_profile)
    child_tokens = [c["node_token"] for c in dst_children if c.get("node_token")]

    # 把子节点暂时移到 target_parent（和旧节点同级）
    for ct in child_tokens:
        try:
            move_node(target_space, ct, target_parent, target_profile)
        except LarkCliError as e:
            log(f"    子节点移出失败 {ct}: {e}")
            return False
        sleep_jitter(0.2)

    if child_tokens:
        log(f"    {len(child_tokens)} 个子节点已移出")

    # 2) 旧节点移到回收站
    try:
        move_node(target_space, old_dst_nt, trash_token, target_profile)
        log(f"    旧节点已移入回收站")
    except LarkCliError as e:
        log(f"    旧节点回收失败: {e}")
        # 子节点已移出，但旧节点回收失败，尝试把子节点移回来
        for ct in child_tokens:
            try:
                move_node(target_space, ct, old_dst_nt, target_profile)
            except LarkCliError:
                pass
        return False

    # 3) 重新 copy（和全量 copy 一样的流程）
    original_external = ""
    if target_member_id:
        try:
            add_collaborator(src_nt, target_member_id, args.source_profile)
        except LarkCliError as e:
            if e.code == 1063002:
                log(f"    外部访问未开启，临时开启...")
                original_external = open_external_access(src_nt, args.source_profile)
                if original_external:
                    try:
                        add_collaborator(src_nt, target_member_id, args.source_profile)
                    except LarkCliError as e2:
                        log(f"    add-collaborator retry fail: {e2}")
                else:
                    log(f"    open external access fail（见上方 WARN）")
            else:
                log(f"    add-collaborator warn: {e}")

    try:
        new_node = copy_node(
            args.source_space, src_nt, args.target_space, target_parent,
            args.target_profile,
        )
    except LarkCliError as e:
        log(f"    RE-COPY FAIL: {e}")
        if target_member_id:
            try:
                remove_collaborator(src_nt, target_member_id, args.source_profile)
            except LarkCliError:
                pass
        _restore_or_record(m, n, src_nt, original_external, args.source_profile)
        return False

    new_nt = new_node.get("node_token") or ""
    new_ot = new_node.get("obj_token") or ""
    new_type = new_node.get("obj_type") or ""

    if not new_nt or not new_ot:
        log(f"    RE-COPY EMPTY")
        if target_member_id:
            try:
                remove_collaborator(src_nt, target_member_id, args.source_profile)
            except LarkCliError:
                pass
        _restore_or_record(m, n, src_nt, original_external, args.source_profile)
        return False

    # bitable 等待
    if new_type == "bitable":
        _wait_bitable_ready(new_ot, args.target_profile)

    # 清理协作者 + 恢复外部访问
    if target_member_id:
        try:
            remove_collaborator(src_nt, target_member_id, args.source_profile)
        except LarkCliError as e:
            log(f"    remove-collaborator warn: {e}")
    _restore_or_record(m, n, src_nt, original_external, args.source_profile)

    # 同步权限
    sync_permissions(src_nt, new_nt, args.source_profile, args.target_profile)

    # 更新 mapping
    old_dst_nt = m["node_mapping"].get(src_nt, "")
    old_dst_ot = m["obj_mapping"].get(src_ot, "")
    m["node_mapping"][src_nt] = new_nt
    m["obj_mapping"][src_ot] = new_ot
    m["obj_type"][new_ot] = new_type
    m["edit_times"][src_nt] = str(n.get("obj_edit_time") or "")
    _clear_failure(m, src_nt)

    # 记录旧目标token → 新目标token的映射，供 fix-mentions 改写其他文档中的死链
    # 不能放在 node_mapping/obj_mapping 里，否则下次增量会误判为消失节点
    remap = m.setdefault("dst_remap", {})
    if old_dst_nt and old_dst_nt != new_nt:
        remap[old_dst_nt] = new_nt
    if old_dst_ot and old_dst_ot != new_ot:
        remap[old_dst_ot] = new_ot

    # 清除该文档的 comment_id_mapping，让评论重新迁移到新副本
    cid_map = m.get("comment_id_mapping", {})
    prefix = f"{src_ot}/"
    stale_keys = [k for k in cid_map if k.startswith(prefix)]
    for k in stale_keys:
        del cid_map[k]
    if stale_keys:
        log(f"    清除 {len(stale_keys)} 条旧评论映射，将重新迁移")

    log(f"    → node={new_nt} obj={new_ot}")

    # 4) 子节点移回新节点下
    for ct in child_tokens:
        try:
            move_node(target_space, ct, new_nt, target_profile)
        except LarkCliError as e:
            log(f"    子节点移回失败 {ct}: {e}")
        sleep_jitter(0.2)

    if child_tokens:
        log(f"    {len(child_tokens)} 个子节点已移回")

    return True


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------

def cmd_scan(args):
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        roots = resolve_roots(args)
    except LarkCliError as e:
        log(f"ERROR: 解析节点清单失败: {e}")
        return 2
    args.root_tokens = set(roots)
    desc = f"{len(roots)} 个起点" if roots else "(top)"
    log(f"BFS source space={args.source_space} roots={desc}")
    try:
        nodes, listed_parents = bfs_sources(args.source_space, roots, args.source_profile)
    except LarkCliError as e:
        log(f"ERROR: 扫描源知识库失败，已中止: {e}")
        return 1
    log(f"got {len(nodes)} nodes, listed_parents={len(listed_parents)}")

    types = {}
    for _, n in nodes:
        t = n.get("obj_type", "?")
        types[t] = types.get(t, 0) + 1
    for t, c in sorted(types.items(), key=lambda x: -x[1]):
        log(f"  {t}: {c}")

    out_path = os.path.join(STATE_DIR, "source-tree.json")
    payload = {
        "scanned_at": datetime.now().isoformat(timespec="seconds"),
        "source_space_id": args.source_space,
        "source_roots": roots,
        "count": len(nodes),
        "nodes": [
            {"depth": d, **{k: n.get(k) for k in (
                "node_token", "obj_token", "obj_type", "title",
                "parent_node_token", "node_type", "has_child",
                "origin_node_token", "origin_space_id",
                "obj_edit_time", "obj_create_time",
            )}}
            for d, n in nodes
        ],
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    log(f"saved {out_path}")
    return 0


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

def cmd_run(args):
    os.makedirs(STATE_DIR, exist_ok=True)
    m = load_mapping()

    # 同步范围先解析出来：meta 要用，BFS 也要用，_do_update_node 里判「是不是起点」也要用
    try:
        roots = resolve_roots(args)
    except LarkCliError as e:
        log(f"ERROR: 解析节点清单失败: {e}")
        return 2
    args.root_tokens = set(roots)

    # 写入 / 覆盖 meta
    meta = m["meta"]
    meta.update({
        "source_profile": args.source_profile,
        "target_profile": args.target_profile,
        "source_space_id": args.source_space,
        "target_space_id": args.target_space,
        "source_root_node": roots[0] if len(roots) == 1 else "",
        "source_root_nodes": roots,
        "target_root_node": args.target_root or "",
        "source_domain": args.source_domain or meta.get("source_domain", ""),
        "target_domain": args.target_domain or meta.get("target_domain", ""),
        "target_member_id": args.target_member_id or meta.get("target_member_id", ""),
    })
    save_mapping(m)

    # 1. BFS 源
    tree_path = os.path.join(STATE_DIR, "source-tree.json")
    listed_parents = None
    if args.use_cached_tree and os.path.exists(tree_path):
        with open(tree_path, "r", encoding="utf-8") as f:
            tree = json.load(f)
        nodes = [(n["depth"], n) for n in tree["nodes"]]
        log(f"loaded cached tree: {len(nodes)} nodes")
        log("WARN: 使用缓存树，本轮不做消失判定（无 listed_parents），范围外的节点一律保留")
    else:
        desc = f"{len(roots)} 个起点" if roots else "(top)"
        log(f"BFS source space={args.source_space} roots={desc}")
        try:
            nodes, listed_parents = bfs_sources(args.source_space, roots, args.source_profile)
        except LarkCliError as e:
            log(f"ERROR: 扫描源知识库失败，已中止（目标端与 mapping 均未改动）: {e}")
            log("       若只是个别子树读不到，用 --source-root 或 --source-roots 只迁可读的那部分。")
            return 1
        log(f"got {len(nodes)} nodes, listed_parents={len(listed_parents)}")
        # 缓存一份
        with open(tree_path, "w", encoding="utf-8") as f:
            json.dump({
                "scanned_at": datetime.now().isoformat(timespec="seconds"),
                "source_space_id": args.source_space,
                "source_roots": roots,
                "count": len(nodes),
                "nodes": [{"depth": d, **n} for d, n in nodes],
            }, f, ensure_ascii=False, indent=2)

    # 1.5) 补齐祖先链：选了深层文件时，目标端需要它的父目录先存在
    ancestors_mode = getattr(args, "ancestors", "copy")
    if roots and ancestors_mode == "copy" and listed_parents is not None:
        by_token = {n.get("node_token"): n for _, n in nodes}
        cache, have, extra = {}, set(by_token), []
        for tok in roots:
            rn = by_token.get(tok)
            if not rn:
                continue
            for anc in collect_ancestors(rn, args.source_space, args.source_profile, cache):
                at = anc.get("node_token") or ""
                if not at or at in have or at in m["node_mapping"]:
                    continue
                have.add(at)
                extra.append(anc)
        if extra:
            log(f"补充 {len(extra)} 个中间层祖先节点（--ancestors copy；"
                f"不想迁它们用 --ancestors flat）")
            for a in extra:
                log(f"  + 祖先: {short(a.get('title') or '(untitled)', 40)} "
                    f"({a.get('obj_type') or '?'})")
            # depth 0 且排在前面：稳定排序会保证祖先先于它们的孩子被处理
            nodes = [(0, a) for a in extra] + nodes

    # 1.6) 排除清单：页面上被「跳过」的节点，扫到了也不处理
    excl_set = set()
    excludes = resolve_excludes(args)
    if excludes:
        nodes, dropped_n, excl_set = apply_excludes(nodes, excludes, roots=roots)
        log(f"按排除清单跳过 {dropped_n} 个节点（含其子孙）；已在目标端的副本保持不动")

    # 按 depth 排序，父先于子
    nodes.sort(key=lambda x: x[0])

    # 获取目标用户在源租户的 open_id
    target_member_id = m["meta"].get("target_member_id", "")
    if not target_member_id:
        log("WARN: target_member_id 未设置，跳过协作者步骤（可能因密码导致 copy 失败）")

    # =====================================================================
    # 增量模式判断：mapping 中已有节点 → 增量；否则 → 全量
    # =====================================================================
    is_incremental = len(m.get("node_mapping", {})) > 0
    if is_incremental:
        log("=== 增量模式 ===")
        (new_nodes, deleted, out_of_scope,
         changed_nodes, moved_nodes, judged_total) = _classify_scoped(
            nodes, listed_parents, m, excluded=excl_set)
        log(f"分类结果: 新增={len(new_nodes)} 消失={len(deleted)} 范围外={len(out_of_scope)} "
            f"变更={len(changed_nodes)} 移动={len(moved_nodes)}")
        if out_of_scope:
            log(f"范围外 {len(out_of_scope)} 个节点保持不动（父节点本轮未扫描，不据此判删除）")

        # 护栏：一次消失这么多节点，更可能是 BFS 不完整（限流/权限/网络）而不是真的删了。
        # 误判的代价是把目标端副本批量扔进回收站并清掉 mapping，所以宁可中止。
        # 分母用 judged_total（本轮真正判断过的节点数）而不是 mapping 总数：
        # 按选择同步时 mapping 会远大于本轮范围，用总数当分母会把正常删除误拦成「异常」。
        mass_threshold = max(MASS_DELETE_MIN, int(judged_total * MASS_DELETE_RATIO))
        if deleted and not args.allow_mass_delete and len(deleted) > mass_threshold:
            log(f"ERROR: 消失节点 {len(deleted)}/{judged_total} 超过阈值 {mass_threshold}，"
                f"疑似源端扫描不完整")
            log("       已中止，mapping 与目标端均未改动。")
            log("       确认源端确实删了这么多节点，再加 --allow-mass-delete 重跑。")
            return 1
        if deleted and judged_total and len(deleted) == judged_total:
            log(f"WARN: 本轮范围内 {judged_total} 个节点全部消失，请确认源端确实如此"
                f"（已回收的副本仍在 _迁移回收站，可手动恢复）")

        trash_token = ""
        needs_trash = len(deleted) > 0 or len(changed_nodes) > 0

        if needs_trash:
            target_root = m["meta"]["target_root_node"] or ""
            trash_token = _get_or_create_trash(
                args.target_space, target_root, args.target_profile
            )
            if not trash_token:
                log("ERROR: 无法创建回收站节点，中止增量")
                return 1

        # --- 1. 处理消失节点（只有 deleted 会进这里，范围外的一律不动）---
        if deleted:
            top_disappeared = _find_top_level_disappeared(deleted, m)
            all_disappeared_set = set(deleted)
            log(f"消失节点: 共 {len(deleted)} 个，顶层 {len(top_disappeared)} 个")
            trashed = _do_trash_nodes(top_disappeared, all_disappeared_set, m, args.target_space, trash_token, args.target_profile)
            log(f"已回收 {trashed} 个顶层节点")
            save_mapping(m)

        # --- 2. 处理新增节点（先于移动，让新父节点进入 mapping）---
        if new_nodes:
            log(f"处理 {len(new_nodes)} 个新增节点")
        nodes_to_copy = new_nodes
    else:
        log("=== 全量模式 ===")
        nodes_to_copy = nodes

    # =====================================================================
    # 正常 copy 流程（全量时处理所有节点，增量时只处理新增）
    # =====================================================================
    total = len(nodes_to_copy)
    done_cnt = 0
    skipped_cnt = 0
    for idx, (depth, n) in enumerate(nodes_to_copy, 1):
        nt = n.get("node_token") or ""
        ot = n.get("obj_token") or ""
        otype = n.get("obj_type") or ""
        title = short(n.get("title") or "(untitled)", 50)
        psrc = n.get("parent_node_token") or ""

        if not nt or not ot:
            log(f"[{idx}/{total}] SKIP (missing token): {title}")
            continue

        if nt in m["node_mapping"]:
            skipped_cnt += 1
            continue

        # 父节点映射
        target_parent = ""
        if nt in root_tokens(args) and (ancestors_mode != "copy" or not psrc):
            target_parent = m["meta"]["target_root_node"]
        elif psrc and psrc in m["node_mapping"]:
            target_parent = m["node_mapping"][psrc]
        elif psrc:
            log(f"[{idx}/{total}] DEFER {otype}: {title} (parent {psrc[:8]} 未就绪)")
            _record_failure(m, n, "parent-missing", f"parent {psrc} not in mapping")
            continue
        else:
            target_parent = m["meta"]["target_root_node"]

        # 记录基础信息
        m["titles"][nt] = n.get("title") or ""
        m["parents"][nt] = psrc
        m["obj_type"][ot] = otype

        log(f"[{idx}/{total}] depth={depth} {otype}: {title}")

        # 1) 添加目标用户为协作者
        original_external = ""
        if target_member_id:
            try:
                add_collaborator(nt, target_member_id, args.source_profile)
            except LarkCliError as e:
                if e.code == 1063002:
                    log(f"  外部访问未开启，临时开启...")
                    original_external = open_external_access(nt, args.source_profile)
                    if original_external:
                        try:
                            add_collaborator(nt, target_member_id, args.source_profile)
                        except LarkCliError as e2:
                            log(f"  add-collaborator retry fail: {e2}")
                    else:
                        log(f"  open external access fail（见上方 WARN），copy 可能失败")
                else:
                    log(f"  add-collaborator warn: {e}")

        # 2) 复制
        try:
            new_node = copy_node(
                args.source_space, nt, args.target_space, target_parent,
                args.target_profile,
            )
        except LarkCliError as e:
            log(f"  COPY FAIL: {e}")
            _record_failure(m, n, "copy", str(e))
            if target_member_id:
                try:
                    remove_collaborator(nt, target_member_id, args.source_profile)
                except LarkCliError:
                    pass
            _restore_or_record(m, n, nt, original_external, args.source_profile)
            save_mapping(m)
            sleep_jitter(0.4)
            continue

        new_nt = new_node.get("node_token") or ""
        new_ot = new_node.get("obj_token") or ""
        new_type = new_node.get("obj_type") or ""

        if not new_nt or not new_ot:
            log(f"  COPY EMPTY: {new_node}")
            _record_failure(m, n, "copy-empty", json.dumps(new_node, ensure_ascii=False)[:200])
            if target_member_id:
                try:
                    remove_collaborator(nt, target_member_id, args.source_profile)
                except LarkCliError:
                    pass
            _restore_or_record(m, n, nt, original_external, args.source_profile)
            save_mapping(m)
            continue

        m["node_mapping"][nt] = new_nt
        m["obj_mapping"][ot] = new_ot
        m["obj_type"][new_ot] = new_type
        m["edit_times"][nt] = str(n.get("obj_edit_time") or "")
        _clear_failure(m, nt)        # 这篇已经成了，旧的失败记录不该再让它显示红色
        log(f"  → node={new_nt} obj={new_ot} type={new_type}")

        # 2.5) bitable 异步等待
        if new_type == "bitable":
            _wait_bitable_ready(new_ot, args.target_profile)

        # 3) 清理
        if target_member_id:
            try:
                remove_collaborator(nt, target_member_id, args.source_profile)
            except LarkCliError as e:
                log(f"  remove-collaborator warn: {e}")
        _restore_or_record(m, n, nt, original_external, args.source_profile)

        # 4) 同步权限
        sync_permissions(nt, new_nt, args.source_profile, args.target_profile)

        done_cnt += 1
        if done_cnt % 10 == 0:
            save_mapping(m)
        sleep_jitter(0.4)

    save_mapping(m)

    # =====================================================================
    # 增量后续步骤：移动 → 变更（新增已在上面 copy 完，mapping 已更新）
    # =====================================================================
    if is_incremental:
        # --- 3. 处理移动节点（新增节点已 copy，mapping 中能找到新父节点）---
        if moved_nodes:
            changed_set = set(n.get("node_token") for _, n in changed_nodes)
            moved_only = [(d, n) for d, n in moved_nodes if n.get("node_token") not in changed_set]
            log(f"处理 {len(moved_only)} 个移动节点（排除 {len(moved_nodes)-len(moved_only)} 个同时变更的）")
            moved_cnt = 0
            for depth, n in moved_only:
                src_nt = n.get("node_token") or ""
                dst_nt = m["node_mapping"].get(src_nt, "")
                new_parent_src = n.get("parent_node_token") or ""
                title = short(n.get("title") or "", 40)
                if not dst_nt:
                    continue
                if new_parent_src and new_parent_src in m["node_mapping"]:
                    new_parent_dst = m["node_mapping"][new_parent_src]
                elif not new_parent_src or src_nt in root_tokens(args):
                    new_parent_dst = m["meta"]["target_root_node"]
                else:
                    log(f"  移动跳过: {title} (新父节点 {new_parent_src[:8]} 不在 mapping)")
                    continue
                try:
                    move_node(args.target_space, dst_nt, new_parent_dst, args.target_profile)
                    m["parents"][src_nt] = new_parent_src
                    log(f"  移动: {title} → 新位置")
                    moved_cnt += 1
                except LarkCliError as e:
                    log(f"  移动失败: {title} — {e}")
                sleep_jitter(0.3)
            log(f"移动完成: {moved_cnt}/{len(moved_only)}")
            save_mapping(m)

        # --- 4. 处理变更节点（浅→深）---
        if changed_nodes:
            changed_nodes.sort(key=lambda x: x[0])
            log(f"处理 {len(changed_nodes)} 个变更节点")
            updated = 0
            for depth, n in changed_nodes:
                ok = _do_update_node(depth, n, m, args, target_member_id, trash_token)
                if ok:
                    updated += 1
                save_mapping(m)
                sleep_jitter(0.4)
            log(f"更新完成: {updated}/{len(changed_nodes)}")

        log(f"增量完成. new_copied={done_cnt} deleted={len(deleted)} "
            f"out_of_scope={len(out_of_scope)} changed={len(changed_nodes)} "
            f"moved={len(moved_nodes)} skipped={skipped_cnt}")
    else:
        log(f"done. copied={done_cnt} resumed_skip={skipped_cnt} failures={len(m['failures'])}")
    if m["failures"]:
        log("recent failures:")
        for f in m["failures"][-10:]:
            log(f"  {f['stage']}: {short(f['title'], 40)} — {short(f['error'], 80)}")

    risks = m.get("permission_risks") or []
    if risks:
        log(f"WARN: {len(risks)} 篇源文档的外部访问设置未能自动恢复（详见 state/report.html），请手动改回：")
        for r in risks[-5:]:
            log(f"  {short(r.get('title') or '?', 40)} — 应恢复为 {r.get('original')}")
    return 0


def _record_failure(m, n, stage, error):
    m["failures"].append({
        "node_token": n.get("node_token"),
        "obj_token": n.get("obj_token"),
        "obj_type": n.get("obj_type"),
        "title": n.get("title") or "",
        "stage": stage,
        "error": error,
        "at": datetime.now().isoformat(timespec="seconds"),
    })


def _clear_failure(m, node_token):
    """节点成功了就把它的旧失败记录删掉。

    failures 是累积的（保留历史便于排查），但界面按「最近一条」判状态：
    不清的话，重试成功之后那篇还会红着，用户会以为重试没用。
    """
    if not node_token:
        return
    kept = [f for f in m.get("failures", []) if f.get("node_token") != node_token]
    if len(kept) != len(m.get("failures", [])):
        m["failures"] = kept


# ---------------------------------------------------------------------------
# prune（清理范围外的副本）
# ---------------------------------------------------------------------------

def _scope_tokens(m, roots):
    """当前范围内、且在 mapping 里的节点集合（用 mapping 的父子关系算，不扫源端）。

    roots 为空 = 整库 → 全部算范围内，于是没有可清理的东西。
    """
    if not roots:
        return set(m.get("node_mapping") or {})
    kids = {}
    for nt, p in (m.get("parents") or {}).items():
        kids.setdefault(p, []).append(nt)
    out, stack = set(), list(roots)
    while stack:
        t = stack.pop()
        if t in out:
            continue
        out.add(t)
        stack.extend(kids.get(t, []))
    return out


def cmd_prune(args):
    """把「已经迁过、但当前范围外」的副本移进 _迁移回收站。

    与 run 的关系：run 只处理范围内的节点，范围外的一律不动（这是安全默认）。
    所以用户改变了同步范围之后，目标端会留下一批不再维护的旧副本 ——
    这个命令就是显式清理它们：**不带 --yes 一律不动目标端**，只列清单。
    """
    m = load_mapping()
    mapping = m.get("node_mapping") or {}
    if not mapping:
        log("mapping 为空：还没有迁过任何节点，无需清理")
        return _prune_json({"outside": 0, "top": [], "roots": [],
                            "dry_run": True, "trashed": 0}) if args.json else 0

    try:
        roots = resolve_roots(args)
    except LarkCliError as e:
        log(f"ERROR: 解析起点失败: {e}")
        return 2

    in_scope = _scope_tokens(m, roots)
    outside = [nt for nt in mapping if nt not in in_scope]
    outside_set = set(outside)
    top = [nt for nt in outside if (m.get("parents") or {}).get(nt) not in outside_set]

    titles = m.get("titles") or {}
    log(f"范围: {'整库（全部保留）' if not roots else str(len(roots)) + ' 个起点'}"
        f"；mapping {len(mapping)} 个节点，范围内 {len(in_scope)}，范围外 {len(outside)}"
        f"（顶层 {len(top)}）")
    for nt in top:
        log(f"  待清理: {short(titles.get(nt) or '?', 40)} → {mapping.get(nt)}")
    if outside:
        log(f"  共 {len(outside)} 个节点会被移进目标端的 _迁移回收站（含子孙），"
            f"可手动恢复")

    # 预览清单：后面无论「只预览」还是「真动手」都回这一份（dry_run 会改）
    payload = {
        "outside": len(outside), "top": [
            {"node_token": nt, "title": titles.get(nt) or "",
             "dst_node_token": mapping.get(nt) or ""} for nt in top
        ], "roots": roots, "dry_run": True, "trashed": 0,
    }

    if not outside:
        log("没有范围外的副本，无需清理")
        return _prune_json(payload) if args.json else 0
    if args.dry_run:
        log("（dry-run：什么都没做；去掉 --dry-run 并加 --yes 才会真的移进回收站）")
        return _prune_json(payload) if args.json else 0
    if not args.yes:
        log("ERROR: 这是把目标端文档移进回收站的操作，必须加 --yes 确认（先跑一次 --dry-run 看清楚）")
        # 这里必须回非零：只给 --json 不给 --yes 时静默返回 0 会让调用方
        # 以为「已经清理完了」，而实际上一个都没动
        return _prune_json(payload, ok=False,
                           error="需要 --yes 确认") if args.json else 2

    target_root = (m.get("meta") or {}).get("target_root_node") or ""
    trash_token = _get_or_create_trash(
        args.target_space, target_root, args.target_profile)
    if not trash_token:
        log("ERROR: 无法创建/找到回收站节点，中止")
        return _prune_json(payload, ok=False,
                           error="无法创建/找到回收站节点") if args.json else 1

    trashed = _do_trash_nodes(top, outside_set, m, args.target_space,
                              trash_token, args.target_profile)
    save_mapping(m)
    log(f"已回收 {trashed} 个顶层节点（共 {len(outside)} 个含子孙）")
    payload.update(dry_run=False, trashed=trashed)
    return _prune_json(payload) if args.json else 0


def _prune_json(payload, ok=True, error=""):
    """打印一行机器可读结果（控制台按前缀截取，不看其它输出）。

    ok=False 时仍然打印完整清单：调用方拿得到「为什么没做」也拿得到清单，
    不用为了看清单再跑一次。
    """
    payload["ok"] = bool(ok)
    if error:
        payload["error"] = error
    print("PRUNE_JSON " + json.dumps(payload, ensure_ascii=False), flush=True)
    return 0 if ok else 2


# ---------------------------------------------------------------------------
# cleanup（移除残留协作者）
# ---------------------------------------------------------------------------

def cmd_cleanup(args):
    m = load_mapping()
    src_profile = m["meta"].get("source_profile") or args.source_profile
    target_member_id = m["meta"].get("target_member_id", "")
    if not src_profile:
        log("ERROR: source_profile 未知")
        return 1
    if not target_member_id:
        log("ERROR: target_member_id 未知，无法清理协作者")
        return 1

    items = list(m["node_mapping"].keys())
    log(f"removing collaborator from {len(items)} source nodes via profile={src_profile}")
    removed, errs = 0, 0
    for nt in items:
        try:
            remove_collaborator(nt, target_member_id, src_profile)
            removed += 1
        except LarkCliError as e:
            errs += 1
            if errs <= 5:
                log(f"  remove fail {nt}: {e}")
        if removed % 20 == 0 and removed:
            log(f"  removed {removed}/{len(items)}")
        sleep_jitter(0.2)
    log(f"removed={removed} failed={errs}")
    return 0


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def cmd_status(args):
    m = load_mapping()
    log(f"meta: {json.dumps(m['meta'], ensure_ascii=False)}")
    log(f"node_mapping: {len(m['node_mapping'])}")
    log(f"obj_mapping:  {len(m['obj_mapping'])}")
    log(f"failures:     {len(m['failures'])}")
    by_type = {}
    for ot, t in m["obj_type"].items():
        if ot in m["obj_mapping"]:
            by_type[t] = by_type.get(t, 0) + 1
    for t, c in sorted(by_type.items(), key=lambda x: -x[1]):
        log(f"  {t}: {c}")
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def build_parser():
    """命令行契约单独抽出来 —— 测试要断言「某个子命令没有哪个参数」，
    不然只能靠拼 argv 去试，试不出「不该存在」这件事。"""
    ap = argparse.ArgumentParser(description="wiki cross-tenant copy")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("scan", help="只 BFS 源，输出 source-tree.json")
    p.add_argument("--source-profile", required=True)
    p.add_argument("--source-space", required=True)
    p.add_argument("--source-root", default="", help="只扫某个子树（node_token）")
    p.add_argument("--source-roots", action="append", default=None, metavar="LIST",
                   help="多个起点：a,b,c 或 @file（一行一个，# 注释）")

    p = sub.add_parser("run", help="添加协作者 + 跨租户 copy + 移除协作者")
    p.add_argument("--source-profile", required=True)
    p.add_argument("--target-profile", required=True)
    p.add_argument("--source-space", required=True)
    p.add_argument("--target-space", required=True)
    p.add_argument("--source-root", default="", help="单个起点（node_token，目录或文件）")
    p.add_argument("--source-roots", action="append", default=None, metavar="LIST",
                   help="多个起点：a,b,c 或 @file（一行一个，# 注释）；与 --source-root 互斥")
    p.add_argument("--ancestors", choices=["copy", "flat"], default="copy",
                   help="选了深层节点时怎么处理祖先：copy=连同祖先一起迁（默认，保留层级）；"
                        "flat=只迁选中的，挂到 --target-root 下")
    p.add_argument("--target-root", default="", help="目标侧挂载父节点；空=顶级")
    p.add_argument("--exclude-nodes", action="append", default=None, metavar="LIST",
                   help="排除清单：a,b,c 或 @file。扫到了也不迁（不动目标端已有副本）；"
                        "用于「勾了目录、但跳过其中几篇」")
    p.add_argument("--source-domain", default="")
    p.add_argument("--target-domain", default="")
    p.add_argument("--target-member-id", default="",
                   help="目标用户在源租户视角的 open_id（协作者方案必须）")
    p.add_argument("--use-cached-tree", action="store_true")
    p.add_argument("--allow-mass-delete", action="store_true",
                   help="确认源端真的批量删除了节点，跳过消失节点比例护栏")

    p = sub.add_parser("prune", help="把当前范围外的已迁副本移进 _迁移回收站")
    p.add_argument("--source-profile", required=True)
    p.add_argument("--target-profile", required=True)
    p.add_argument("--source-space", required=True)
    p.add_argument("--target-space", required=True)
    p.add_argument("--source-roots", action="append", default=None, metavar="LIST",
                   help="当前范围：a,b,c 或 @file；空=整库（此时没有范围外的东西）")
    p.add_argument("--dry-run", action="store_true", help="只列清单，不动目标端")
    p.add_argument("--yes", action="store_true",
                   help="确认执行（真正移进回收站）；与 --dry-run 互斥，都没给则报错退出")
    p.add_argument("--json", action="store_true", help="额外打印一行机器可读的 PRUNE_JSON")

    p = sub.add_parser("cleanup", help="移除残留的协作者（迁移中断后清理用）")
    p.add_argument("--source-profile", default="")

    p = sub.add_parser("status", help="打印 mapping 概览")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 1

    # --source-root 与 --source-roots 互斥：同时给会让「起点到底是谁」变得含糊
    if getattr(args, "source_root", "") and (getattr(args, "source_roots", None) or None):
        log("ERROR: --source-root 与 --source-roots 不能同时使用，请只保留一个")
        return 2

    # prune 的两个开关一个说「别动」一个说「动」——同时给说明调用方拼错了，
    # 静默按 --dry-run 处理会让人以为已经清理过
    if getattr(args, "dry_run", False) and getattr(args, "yes", False):
        log("ERROR: --dry-run 与 --yes 互相矛盾，请只保留一个")
        return 2

    return {
        "scan": cmd_scan,
        "run": cmd_run,
        "prune": cmd_prune,
        "cleanup": cmd_cleanup,
        "status": cmd_status,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
