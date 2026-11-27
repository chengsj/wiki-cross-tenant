"""构造数据：一份「看起来像真的」的源端知识库 + 迁移账本。

用途只有两个：

  1. 没接飞书也能把页面 2 走通（评审、演示、回归）
  2. 让状态色标有东西可看 —— 六种状态各来几个，包括「源端已删除」

**绝不写真实 state/**：默认落在 `state/demo/`，且写之前会检查目标目录里
有没有真的 mapping.json（有就拒绝覆盖）。演示数据覆盖真实账本 = 灾难。
"""

import json
import os
from datetime import datetime, timedelta

try:
    from . import store
except ImportError:                       # console/ 已在 sys.path 上
    import store

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIR = os.path.join(ROOT, "state", "demo")

SRC_SPACE = "6901234567890123456"
DST_SPACE = "7019876543210987654"
SRC_DOMAIN = "seewo.feishu.cn"
DST_DOMAIN = "xupt.feishu.cn"


# ---------------------------------------------------------------------------
# 树形素材： (标题, obj_type, 子树 or None)
# 说明：wiki 里没有独立的「文件夹」类型，一个节点既能挂子节点又是一篇文档，
#      所以这里用 has_child 表达层级，obj_type 仍是 docx / sheet / file。
# ---------------------------------------------------------------------------

TREE_SPEC = [
    ("选品规范", "docx", [
        ("选品规范 v3", "docx", None),
        ("供应商清单", "sheet", None),
        ("评分模型", "bitable", None),
        ("草稿-0412", "docx", None),
        ("2025 秋冬候选池", "sheet", None),
    ]),
    ("运营手册", "docx", [
        ("上新流程", "docx", None),
        ("直播排期", "sheet", None),
        ("归档-2023", "docx", [
            ("双十一复盘", "docx", None),
            ("年货节复盘", "docx", None),
        ]),
        ("活动 SOP", "docx", None),
    ]),
    ("客服知识库", "docx", [
        ("FAQ 汇总", "docx", None),
        ("话术模板", "docx", None),
        ("退换货规则", "docx", None),
    ]),
    ("会议纪要", "docx", [
        ("2026-11 周会", "docx", None),
        ("2026-10 月度复盘", "docx", None),
        ("2026-09 季度规划", "docx", None),
        ("2026-08 供应商大会", "docx", None),
    ]),
    ("培训材料", "file", None),
    ("品牌视觉规范", "slides", None),
    ("数据看板说明", "docx", None),
    ("待整理", "docx", [
        ("未命名文档 12", "docx", None),
        ("未命名文档 13", "docx", None),
        ("未命名文档 14", "docx", None),
    ]),
]

# 状态剧本：标题 → 目标状态。没列到的按 synced 处理（有映射、时间一致）。
# 保持「各种状态都有、但待处理不要太多」，看起来才像跑过几轮的库。
SCRIPT = {
    "供应商清单": "stale",
    "直播排期": "stale",
    "选品规范 v3": "stale",
    "草稿-0412": "pending",
    "话术模板": "pending",
    "活动 SOP": "pending",
    "未命名文档 12": "pending",
    "未命名文档 13": "pending",
    "培训材料": "pending",
    "未命名文档 14": "failed",
    "FAQ 汇总": "failed",
    "双十一复盘": "skipped",
    "年货节复盘": "skipped",
}

FAILURE_MSG = {
    "FAQ 汇总": ("copy", "1063002: 源文档未开启外部访问，无法复制到目标租户"),
    "未命名文档 14": ("copy", "1254002: 多维表格尚未就绪，稍后重试"),
}


def _walk(spec, parent, prefix, out):
    for i, (title, otype, kids) in enumerate(spec):
        token = f"{prefix}{i + 1}" if parent == "" else f"{prefix}_{i + 1}"
        node = {
            "node_token": token,
            "obj_token": "obj" + token,
            "obj_type": otype,
            "title": title,
            "parent_node_token": parent,
            "has_child": bool(kids),
            "depth": 0 if not parent else None,
        }
        out.append(node)
        if kids:
            _walk(kids, token, token, out)
    return out


def build(now=None):
    """返回 (tree, mapping)，两者能直接喂给 store.reconcile。"""
    now = now or datetime.now()
    nodes = []
    # 逐个顶级节点展开（顶层 token 用序号，保证稳定可读）
    for idx, (title, otype, kids) in enumerate(TREE_SPEC):
        token = f"nd{idx + 1:02d}"
        nodes.append({
            "node_token": token,
            "obj_token": "obj" + token,
            "obj_type": otype,
            "title": title,
            "parent_node_token": "",
            "has_child": bool(kids),
            "depth": 0,
        })
        if kids:
            _walk(kids, token, token, nodes)

    # depth 按父链补齐（真实 BFS 会给，这里自己算，避免展示层级错乱）
    by_parent = {}
    for n in nodes:
        by_parent.setdefault(n["parent_node_token"], []).append(n)
    stack = [(n, 0) for n in by_parent.get("", [])]
    while stack:
        n, d = stack.pop()
        n["depth"] = d
        for c in by_parent.get(n["node_token"], []):
            stack.append((c, d + 1))

    # 编辑时间：越靠后的节点越新，看起来像长期演进的库
    base = now - timedelta(days=30)
    for i, n in enumerate(nodes):
        ts = base + timedelta(days=i * 0.7, hours=(i * 7) % 24)
        n["obj_edit_time"] = str(int(ts.timestamp()))

    titles = {n["node_token"]: n["title"] for n in nodes}
    order = {n["node_token"]: i for i, n in enumerate(nodes)}

    node_mapping, edit_times, parents = {}, {}, {}
    failures = []

    for n in nodes:
        t = n["node_token"]
        state = SCRIPT.get(n["title"], "synced")
        parents[t] = n["parent_node_token"]
        if state in ("pending", "failed"):
            continue
        node_mapping[t] = "dst" + t
        if state == "stale":
            # 快照比源端旧一天 → derive_status 判 stale
            edit_times[t] = str(int(n["obj_edit_time"]) - 86400)
        else:
            edit_times[t] = n["obj_edit_time"]
        if state == "skipped":
            node_mapping.pop(t, None)
            edit_times.pop(t, None)

    for title, state in SCRIPT.items():
        if state != "failed":
            continue
        token = next((k for k, v in titles.items() if v == title), "")
        if not token:
            continue
        stage, msg = FAILURE_MSG.get(title, ("copy", "未知错误"))
        failures.append({
            "node_token": token,
            "stage": stage,
            "error": msg,
            "at": (now - timedelta(minutes=12)).isoformat(timespec="seconds"),
        })

    tree = {
        "scanned_at": (now - timedelta(minutes=3)).isoformat(timespec="seconds"),
        "source_space_id": SRC_SPACE,
        "root": "ROOT",
        "nodes": nodes,
    }
    mapping = {
        "meta": {
            "source_space_id": SRC_SPACE,
            "target_space_id": DST_SPACE,
            "source_domain": SRC_DOMAIN,
            "target_domain": DST_DOMAIN,
            "target_root_node": "dstROOT",
        },
        "node_mapping": node_mapping,
        "edit_times": edit_times,
        "titles": titles,
        "parents": parents,
        "obj_type": {n["obj_token"]: n["obj_type"] for n in nodes},
        "failures": failures,
        # 上一轮迁过、这次源端已经没有了 → 界面显示「已删除」墓碑
        "order": order,
    }
    # 墓碑：node_mapping 里有、tree 里没有
    mapping["node_mapping"]["ndGONE"] = "dstGONE"
    mapping["edit_times"]["ndGONE"] = "1"
    mapping["titles"]["ndGONE"] = "已下线的旧目录"
    return tree, mapping


def write(out_dir=None, now=None, force=False):
    """写 source-tree.json / mapping.json，清掉旧的 nodes.json（派生视图）。"""
    out_dir = os.path.abspath(out_dir or DEFAULT_DIR)
    tree_p, map_p = (os.path.join(out_dir, "source-tree.json"),
                     os.path.join(out_dir, "mapping.json"))

    # 安全阀：目标目录里已有 mapping.json 且不是演示数据，就别碰
    if os.path.exists(map_p) and not force:
        try:
            with open(map_p, "r", encoding="utf-8-sig") as f:
                old = json.load(f)
            if (old.get("meta") or {}).get("source_space_id") != SRC_SPACE:
                raise SystemExit(
                    f"拒绝写入：{map_p} 里是真实迁移账本（不是演示数据）。\n"
                    f"演示数据请换一个目录，或确认后加 --force。")

        except (json.JSONDecodeError, OSError):
            raise SystemExit(f"拒绝写入：{map_p} 读不出来，不确定是不是真实账本。")

    os.makedirs(out_dir, exist_ok=True)
    tree, mapping = build(now=now)
    for path, data in ((tree_p, tree), (map_p, mapping)):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    nodes_p = os.path.join(out_dir, "nodes.json")
    # 「已跳过」是用户状态，不在两份事实文件里 —— 用一份 seed 当作上一轮的
    # prev 交给 reconcile，否则演示数据里永远看不到 skipped 这一档。
    seed = {
        "reconciled_at": "",
        "nodes": {n["node_token"]: {"skipped": True}
                  for n in tree["nodes"] if SCRIPT.get(n["title"]) == "skipped"},
    }
    # 墓碑要靠 prev 才认得出来（只认 prev 里标记过的），单独放一条
    seed["nodes"]["ndGONE"] = {
        "title": "已下线的旧目录", "parent": "", "order": 999,
        "status": "synced", "selected": False, "skipped": False,
        "dst_node_token": "dstGONE",
    }
    view = store.reconcile(tree=tree, mapping=mapping, prev=seed,
                           now=(now or datetime.now()).isoformat(timespec="seconds"))
    store.atomic_write(nodes_p, view)
    return out_dir, len(tree["nodes"]), len(mapping["node_mapping"])


# ---------------------------------------------------------------------------
# 命令行：python console/demo.py [--out 目录] [--force]
# ---------------------------------------------------------------------------

def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="生成演示用的源树与迁移账本")
    ap.add_argument("--out", default=DEFAULT_DIR, help="输出目录，默认 state/demo")
    ap.add_argument("--force", action="store_true", help="目标已存在时强制覆盖")
    args = ap.parse_args(argv)

    out, n_nodes, n_map = write(args.out, force=args.force)
    print(f"已写入 {out}")
    print(f"  源端节点 {n_nodes} 个，已迁移 {n_map} 个")
    print("  启动控制台：python sync-console.py --demo")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
