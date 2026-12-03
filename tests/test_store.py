"""节点状态派生（P2 数据层）回归测试。

不依赖 pytest，直接跑：
    python tests/test_store.py

核心要固定住的两件事：
  1. 状态只由「源树 + mapping」决定，nodes.json 可随时丢弃重建
  2. 历史失败不能污染当前状态（mapping.failures 从不清空，累积是常态）
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "console"))

import store  # noqa: E402

# 与真实 state/ 彻底隔离：reconcile(prev=None) 的语义是「读磁盘上的 nodes.json」，
# 不隔离的话，开发机上只要跑过一次真实同步，这里的「无 prev」用例就会读到那份
# nodes.json，历史失败被 since 过滤掉，用例随机变红（2026-12-03 踩到）。
store.set_state_dir(tempfile.mkdtemp(prefix="wiki-store-test-"))

CHECKS = []


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

def tree_fixture():
    return {
        "scanned_at": "2026-11-27T09:00:00",
        "source_space_id": "690xxx",
        "nodes": [
            {"depth": 0, "node_token": "A", "obj_token": "objA", "obj_type": "docx",
             "title": "选品规范", "parent_node_token": "", "has_child": True,
             "obj_edit_time": "100"},
            {"depth": 1, "node_token": "A1", "obj_token": "objA1", "obj_type": "docx",
             "title": "细则", "parent_node_token": "A", "has_child": False,
             "obj_edit_time": "200"},
            {"depth": 1, "node_token": "A2", "obj_token": "objA2", "obj_type": "sheet",
             "title": "数据表", "parent_node_token": "A", "has_child": False,
             "obj_edit_time": "300"},
            {"depth": 0, "node_token": "B", "obj_token": "objB", "obj_type": "docx",
             "title": "周报", "parent_node_token": "", "has_child": False,
             "obj_edit_time": "400"},
        ],
    }


def mapping_fixture():
    return {
        "meta": {
            "source_space_id": "690xxx",
            "target_space_id": "701yyy",
            "source_domain": "a.feishu.cn",
            "target_domain": "b.feishu.cn",
        },
        "node_mapping": {"A": "dstA", "A1": "dstA1"},
        "edit_times": {"A": "100", "A1": "150"},     # A1 源端已到 200 → stale
        "titles": {"A": "选品规范", "A1": "细则"},
        "parents": {"A": "", "A1": "A"},
        "obj_type": {"objA": "docx"},
        "failures": [
            # 历史失败：早于上次 reconcile，不应污染状态
            {"node_token": "A2", "stage": "copy", "error": "old", "at": "2026-11-01T00:00:00"},
            # 新失败：晚于上次 reconcile，应判 failed
            {"node_token": "B", "stage": "copy", "error": "权限不足", "at": "2026-11-27T10:05:00"},
        ],
    }


def prev_fixture():
    return {
        "reconciled_at": "2026-11-27T10:00:00",
        "nodes": {
            "A": {"selected": True, "skipped": False},
            "A1": {"selected": False, "skipped": False},
            "A2": {"selected": True, "skipped": True},        # 用户主动跳过
            "GONE": {                                          # 上一轮迁过、这轮树里没有
                "title": "已删文档", "parent": "", "order": 99,
                "status": "synced", "selected": False, "skipped": False,
                "dst_node_token": "dstGONE",
            },
        },
    }


def mapping_with_gone():
    m = mapping_fixture()
    m["node_mapping"]["GONE"] = "dstGONE"
    m["edit_times"]["GONE"] = "1"
    return m


def build():
    return store.reconcile(tree=tree_fixture(), mapping=mapping_with_gone(),
                           prev=prev_fixture(), now="2026-11-27T11:00:00")


# ---------------------------------------------------------------------------
# 状态判定
# ---------------------------------------------------------------------------

@check("synced：有映射且编辑时间一致")
def test_synced():
    n = build()["nodes"]["A"]
    assert n["status"] == "synced", n["status"]
    assert n["dst_node_token"] == "dstA"
    assert n["reason"] == ""
    return "A → synced"


@check("stale：源端编辑时间晚于快照")
def test_stale():
    n = build()["nodes"]["A1"]
    assert n["status"] == "stale", n["status"]
    assert n["src_edit_time"] == "200" and n["synced_edit_time"] == "150"
    assert "编辑时间" in n["reason"]
    return "A1 源端 200 / 已同步 150 → stale"


@check("pending：没迁过、也没有新失败")
def test_pending():
    n = build()["nodes"]["A2"]
    assert n["status"] == "skipped", f"A2 被用户跳过应优先: {n['status']}"
    # 去掉 skipped 再看
    p = prev_fixture()
    p["nodes"]["A2"]["skipped"] = False
    d = store.reconcile(tree=tree_fixture(), mapping=mapping_with_gone(), prev=p)
    assert d["nodes"]["A2"]["status"] == "pending", d["nodes"]["A2"]["status"]
    return "A2 → skipped（用户跳过优先）；取消跳过后 → pending"


@check("failed：没迁过且有新失败")
def test_failed():
    n = build()["nodes"]["B"]
    assert n["status"] == "failed", n["status"]
    assert n["error"] and n["error"]["stage"] == "copy"
    assert "权限不足" in n["error"]["error"]
    return "B → failed，带出 stage 与原始错误"


@check("★ 历史失败不污染状态（failures 从不清空）")
def test_old_failure_ignored():
    d = build()
    # A2 有一条 11-01 的旧失败，但早于 prev.reconciled_at（11-27T10:00）
    assert not d["nodes"]["A2"]["error"], "旧失败被当成了当前错误"
    # 同时新失败仍然生效
    assert d["nodes"]["B"]["error"], "新失败被误过滤"
    return "11-01 的失败被吸收，11-27T10:05 的失败保留"


@check("★ 已同步节点不因历史失败标红")
def test_synced_beats_failure():
    m = mapping_fixture()
    m["failures"].append({"node_token": "A", "stage": "recopy",
                          "error": "某次重迁失败", "at": "2026-11-27T10:30:00"})
    p = prev_fixture()
    d = store.reconcile(tree=tree_fixture(), mapping=m,
                        prev=p, now="2026-11-27T11:00:00")
    n = d["nodes"]["A"]
    # 有新失败 → 如实标 failed，但仍保留目标端 token，界面能同时给出旧副本链接
    assert n["status"] == "failed", n["status"]
    assert n["dst_node_token"] == "dstA", "失败时不该丢掉已有副本的链接"
    assert "旧副本" in n["reason"]
    return "失败的节点仍带 dst_token，可回看旧副本"


@check("首轮 reconcile：无 prev，历史失败全部算数")
def test_first_run():
    d = store.reconcile(tree=tree_fixture(), mapping=mapping_fixture(),
                        prev=None, now="2026-11-27T11:00:00")
    assert d["nodes"]["A2"]["status"] == "failed", d["nodes"]["A2"]["status"]
    return "无 prev 时 11-01 的失败也算当前失败（保守）"


# ---------------------------------------------------------------------------
# 用户字段与 trashed
# ---------------------------------------------------------------------------

@check("reconcile 保留用户字段（selected / skipped）")
def test_preserve_user_fields():
    d = build()
    assert d["nodes"]["A"]["selected"] is True
    assert d["nodes"]["A1"]["selected"] is False, "用户取消勾选后重建不能变回勾选"
    assert d["nodes"]["A2"]["skipped"] is True
    return "勾选与跳过跨重建保持"


@check("源端已消失但曾迁过 → trashed，不是凭空丢掉")
def test_trashed():
    d = build()
    g = d["nodes"]["GONE"]
    assert g["status"] == "trashed", g["status"]
    assert g["dst_node_token"] == "dstGONE"
    assert "回收站" in g["reason"]
    return "GONE 标记为已删除，保留原 dst 链接"


@check("默认勾选：待处理项默认选中，已同步不选中")
def test_default_selected():
    d = store.reconcile(tree=tree_fixture(), mapping=mapping_fixture(),
                        prev=None, now="2026-11-27T11:00:00")
    assert d["nodes"]["A"]["selected"] is False or d["nodes"]["A"]["status"] != "synced"
    assert d["nodes"]["A1"]["selected"] is True, "stale 应默认勾选（待处理）"
    assert d["nodes"]["A2"]["selected"] is True, "failed 应默认勾选"
    return "stale / failed 默认选中，synced 默认不选"


# ---------------------------------------------------------------------------
# 树视图
# ---------------------------------------------------------------------------

@check("树视图：层级与顺序正确")
def test_tree_view():
    d = build()
    view = store.build_tree_view(d, only=lambda n: n["status"] != "trashed")
    roots = [r["token"] for r in view]
    assert roots == ["A", "B"], roots
    a = view[0]
    assert [c["token"] for c in a["children"]] == ["A1", "A2"]
    assert a["view_depth"] == 0 and a["children"][0]["view_depth"] == 1
    return "A(A1,A2) + B，顺序按源端 BFS"


@check("★ 筛选后父节点被排除时子节点上提为根")
def test_tree_filter_promotes():
    d = build()
    # 只保留 docx 类型：A 是 docx，A2 是 sheet 被排除
    view = store.build_tree_view(d, only=lambda n: n.get("obj_type") == "docx"
                                and n["status"] != "trashed")
    tokens = [r["token"] for r in view]
    assert "A" in tokens
    assert [c["token"] for c in view[0]["children"]] == ["A1"]
    # 把 A 也排除，A1 应该上提而不是消失
    view2 = store.build_tree_view(d, only=lambda n: n["status"] == "stale")
    assert [r["token"] for r in view2] == ["A1"], [r["token"] for r in view2]
    return "父节点被过滤时子节点上提，不会整棵子树消失"


@check("统计：各状态计数与 actionable")
def test_summary():
    s = store.summary(build())
    assert s["total"] == 5, s
    assert s["synced"] == 1 and s["stale"] == 1 and s["failed"] == 1
    assert s["skipped"] == 1 and s["trashed"] == 1
    assert s["actionable"] == 2, s      # stale + failed
    return f"total={s['total']} actionable={s['actionable']}"


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------

@check("原子写：nodes.json 可读回，坏文件不炸")
def test_persistence():
    tmp = tempfile.mkdtemp(prefix="store-test-")
    old_path = store.NODES_PATH
    store.NODES_PATH = os.path.join(tmp, "nodes.json")
    try:
        data = build()
        store.save_nodes(data)
        back = store.load_nodes()
        assert back["nodes"]["A"]["status"] == "synced"
        assert back["reconciled_at"] == "2026-11-27T11:00:00"

        with open(store.NODES_PATH, "w", encoding="utf-8") as f:
            f.write("{ 坏了")
        assert store.load_nodes() == {"nodes": {}, "reconciled_at": "", "space": {}}

        # set_selected 在坏文件上不崩
        res = store.set_selected(["A"], True)
        assert res["changed"] == 0
    finally:
        store.NODES_PATH = old_path
    return "读写往返一致；坏文件回退空结构"


@check("set_selected / set_skipped 只改用户字段")
def test_selection_api():
    tmp = tempfile.mkdtemp(prefix="store-sel-")
    old_path = store.NODES_PATH
    store.NODES_PATH = os.path.join(tmp, "nodes.json")
    try:
        store.save_nodes(build())
        res = store.set_selected(["A", "B"], True)
        assert res["touched"] == 2, res           # A/B 本来就默认勾选，changed 可能为 0
        d = store.load_nodes()
        assert d["nodes"]["A"]["selected"] is True
        assert d["nodes"]["B"]["selected"] is True
        assert d["nodes"]["B"]["status"] == "failed", "勾选不该改状态"

        assert store.set_skipped("B", True)
        d = store.load_nodes()
        assert d["nodes"]["B"]["status"] == "skipped"
        assert d["nodes"]["B"]["selected"] is False, "跳过时应取消勾选"

        assert store.selected_tokens(d) == ["A"]
        assert not store.set_skipped("NOT_EXIST")
    finally:
        store.NODES_PATH = old_path
    return "勾选/跳过只写用户字段，状态另行派生"


@check("空树 / 空 mapping 不炸")
def test_empty():
    d = store.reconcile(tree=None, mapping=None, prev=None)
    assert d["nodes"] == {}
    s = store.summary(d)
    assert s["total"] == 0
    assert store.build_tree_view(d) == []
    return "空输入返回空结构"


# ---------------------------------------------------------------------------

def main():
    ok, fail = 0, 0
    for name, fn in CHECKS:
        try:
            note = fn()
            ok += 1
            print(f"  PASS  {name}")
            if note:
                print(f"        → {note}")
        except Exception as e:                     # noqa: BLE001
            fail += 1
            print(f"  FAIL  {name}")
            print(f"        {type(e).__name__}: {e}")
    print()
    print(f"{ok} passed, {fail} failed")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
