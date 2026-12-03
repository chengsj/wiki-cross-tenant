"""同步范围判定（三态）回归测试。

不依赖 pytest，直接跑：
    python tests/test_scope.py

覆盖的核心缺陷（见 docs/design-selection.md 第 1.2 节）：
换 --source-root 重跑时，旧实现把「本轮没扫到」当成「源端已删除」，
会把上一轮迁好的副本整批移进回收站并清空 mapping。
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

spec = importlib.util.spec_from_file_location("sc", os.path.join(ROOT, "share-copy.py"))
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)

from common import LarkCliError, _empty_mapping


# ---------------------------------------------------------------------------
# 测试夹具：用一棵内存树模拟源知识库
# ---------------------------------------------------------------------------

def node(nt, parent="", has_child=False, edit="100", otype="docx", title=None):
    return {
        "node_token": nt,
        "obj_token": "obj-" + nt,
        "obj_type": otype,
        "title": title or ("t-" + nt),
        "parent_node_token": parent,
        "has_child": has_child,
        "obj_edit_time": edit,
    }


def use_tree(tree):
    """tree: {"" | parent_token: [child_node, ...]}，装到 sc 上。"""
    by_token = {}
    for children in tree.values():
        for n in children:
            by_token[n["node_token"]] = n

    def fake_list_children(space_id, parent_token, profile):
        key = parent_token or ""
        if key not in tree:
            raise LarkCliError(404, f"list_children failed for {key or '(top)'}")
        return list(tree[key])

    def fake_api(method, path, params=None, profile=None, **kw):
        tok = (params or {}).get("token")
        if tok not in by_token:
            raise LarkCliError(131002, f"node not found: {tok}")
        return {"node": by_token[tok]}

    sc.list_children = fake_list_children
    sc.api = fake_api
    sc.sleep_jitter = lambda *_a, **_k: None


def mapping_of(pairs):
    """pairs: [(node_token, parent_token), ...] → 填好的 mapping。"""
    m = _empty_mapping()
    for nt, parent in pairs:
        m["node_mapping"][nt] = "dst-" + nt
        m["parents"][nt] = parent
        m["titles"][nt] = "t-" + nt
        m["edit_times"][nt] = "100"
    return m


def classify(nodes, listed, m):
    return sc._classify_scoped(nodes, listed, m)


CHECKS = []


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------------------
# 1. 核心回归：换起点不误删
# ---------------------------------------------------------------------------

@check("换 --source-root（A→B）不会误删上一轮迁好的 A 子树")
def test_switch_root_no_delete():
    # 源端：A 下有三个节点，B 是另一个独立节点
    use_tree({
        "": [node("A", has_child=True), node("B", title="B 文件")],
        "A": [node("A1", parent="A"), node("A2", parent="A")],
    })
    m = mapping_of([("A", ""), ("A1", "A"), ("A2", "A")])

    # 本轮只从 B 开始扫
    nodes, listed = sc.bfs_sources("sp", ["B"], "p")
    new, deleted, out, changed, moved, judged = classify(nodes, listed, m)

    assert [n["node_token"] for _, n in nodes] == ["B"], nodes
    assert deleted == [], f"范围外的节点被误判为删除: {deleted}"
    assert set(out) == {"A", "A1", "A2"}, out
    assert judged == 0, f"本轮范围内没有已迁节点，judged 应为 0: {judged}"

    # 对照：旧实现（全局差集）会把这 3 个全判成删除
    old_style = [nt for nt in m["node_mapping"] if nt not in {n["node_token"] for _, n in nodes}]
    assert set(old_style) == {"A", "A1", "A2"}
    return f"3 个范围外节点保持不动（旧实现会误删 {len(old_style)} 个）"


@check("选择目录同步时，未选中的平级目录不受影响")
def test_partial_scope_siblings():
    use_tree({
        "": [node("docs1", has_child=True), node("docs2", has_child=True)],
        "docs1": [node("d1a", parent="docs1")],
        "docs2": [node("d2a", parent="docs2")],
    })
    m = mapping_of([("docs1", ""), ("d1a", "docs1"), ("docs2", ""), ("d2a", "docs2")])

    nodes, listed = sc.bfs_sources("sp", ["docs1"], "p")
    new, deleted, out, changed, moved, judged = classify(nodes, listed, m)

    assert deleted == [], deleted
    assert set(out) == {"docs2", "d2a"}, out
    assert judged == 2, judged  # docs1 + d1a 在范围内
    return "docs2 子树归入范围外，不删；范围内 2 个节点判定为存活"


# ---------------------------------------------------------------------------
# 2. 真删除仍然要能判出来
# ---------------------------------------------------------------------------

@check("父节点列举成功、子节点不在结果里 → 判真删除")
def test_real_delete_detected():
    use_tree({
        "": [node("P", has_child=True)],
        "P": [node("Q", parent="P")],  # 源端只剩 Q，R 被删了
    })
    m = mapping_of([("P", ""), ("Q", "P"), ("R", "P")])

    nodes, listed = sc.bfs_sources("sp", [], "p")
    new, deleted, out, changed, moved, judged = classify(nodes, listed, m)

    assert deleted == ["R"], deleted
    assert out == [], out
    assert judged == 3, judged
    return "R 判为真删除，Q 存活，judged=3"


@check("整个子树被删：父被判删除后，子节点跟着走（顶层收敛）")
def test_whole_subtree_deleted():
    use_tree({"": []})  # 顶级空了
    m = mapping_of([("A", ""), ("A1", "A")])

    nodes, listed = sc.bfs_sources("sp", [], "p")
    new, deleted, out, changed, moved, judged = classify(nodes, listed, m)
    tops = sc._find_top_level_disappeared(deleted, m)

    assert set(deleted) == {"A", "A1"}, deleted
    assert tops == ["A"], tops
    return "两个都判删除，顶层收敛到 A 一个"


# ---------------------------------------------------------------------------
# 3. 保守边界：不确定的一律不删
# ---------------------------------------------------------------------------

@check("老 mapping 缺 parents 字段 → 归入范围外，不删")
def test_missing_parent_field():
    use_tree({"": []})
    m = _empty_mapping()
    m["node_mapping"]["X"] = "dst-X"   # 故意不写 parents

    nodes, listed = sc.bfs_sources("sp", [], "p")
    new, deleted, out, changed, moved, judged = classify(nodes, listed, m)

    assert deleted == []
    assert out == ["X"]
    return "字段缺失时保守不删"


@check("listed_parents=None（缓存树）→ 一律不判删除")
def test_cached_tree_no_delete():
    use_tree({"": []})
    m = mapping_of([("A", "")])

    nodes, listed = sc.bfs_sources("sp", [], "p")
    new, deleted, out, changed, moved, judged = classify(nodes, None, m)

    assert deleted == [], deleted
    assert out == ["A"]
    return "缓存树模式下不做删除判定"


@check("has_child=false 的父节点不记账 → 其子节点不会被误删")
def test_stale_has_child():
    # 父节点 P 报 has_child=false，但 mapping 里记着它有子节点 Q
    use_tree({"": [node("P", has_child=False)], "P": [node("Q", parent="P")]})
    m = mapping_of([("P", ""), ("Q", "P")])

    nodes, listed = sc.bfs_sources("sp", [], "p")
    new, deleted, out, changed, moved, judged = classify(nodes, listed, m)

    assert listed == {sc.ROOT_SENTINEL}, listed
    assert "P" not in listed, "has_child=false 的父节点不该进 listed"
    assert deleted == [], "没列举过就不该判删除"
    assert out == ["Q"], out
    return "has_child 与实际不符时，宁可不判"


@check("父节点列举失败 → 抛异常，不静默跳过")
def test_list_children_failure_raises():
    use_tree({"": [node("P", has_child=True)]})  # P 不在 tree 里 → 列举失败
    try:
        sc.bfs_sources("sp", [], "p")
    except LarkCliError:
        return "抛 LarkCliError，调用方会中止"
    raise AssertionError("列举失败竟然没抛异常")


@check("起点 get_node 失败 → 抛异常，不当成空知识库")
def test_root_not_found():
    use_tree({})
    try:
        sc.bfs_sources("sp", ["nope"], "p")
    except LarkCliError:
        return "抛 LarkCliError"
    raise AssertionError("根节点不存在却没抛异常")


# ---------------------------------------------------------------------------
# 4. 多起点
# ---------------------------------------------------------------------------

@check("多个起点：节点去重、深度正确")
def test_multi_roots():
    use_tree({
        "": [node("A", has_child=True), node("B", has_child=True)],
        "A": [node("A1", parent="A")],
        "B": [node("B1", parent="B")],
    })
    nodes, listed = sc.bfs_sources("sp", ["A", "B"], "p")
    tokens = [n["node_token"] for _, n in nodes]

    assert tokens.count("A") == 1 and tokens.count("B") == 1, tokens
    assert set(tokens) == {"A", "A1", "B", "B1"}, tokens
    assert listed == {"A", "B"}, listed
    return f"扫描 {len(tokens)} 个节点，无重复"


@check("起点父子里都传：不重复迁，按首次出现计")
def test_overlapping_roots():
    use_tree({
        "": [node("A", has_child=True)],
        "A": [node("A1", parent="A", has_child=True)],
        "A1": [node("A2", parent="A1")],
    })
    nodes, listed = sc.bfs_sources("sp", ["A", "A1"], "p")
    tokens = [n["node_token"] for _, n in nodes]

    assert tokens.count("A1") == 1, tokens
    assert set(tokens) == {"A", "A1", "A2"}, tokens
    return "重叠起点去重成功"


# ---------------------------------------------------------------------------
# 5. 参数解析
# ---------------------------------------------------------------------------

@check("--source-roots 支持逗号与 @file，并去重保序")
def test_resolve_roots():
    fd, path = tempfile.mkstemp(suffix=".txt")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# 注释行\nr1\nr2\nr2\n")
    try:
        args = type("A", (), {"source_root": "", "source_roots": [f"r3,@{path}"]})()
        roots = sc.resolve_roots(args)
        assert roots == ["r3", "r1", "r2"], roots
        return "顺序保留、重复去掉、注释忽略"
    finally:
        os.unlink(path)


@check("--source-root 与 --source-roots 互斥由 main 拦截")
def test_mutual_exclusion():
    import subprocess
    py = sys.executable
    r = subprocess.run(
        [py, os.path.join(ROOT, "share-copy.py"), "run",
         "--source-profile", "a", "--target-profile", "b",
         "--source-space", "s1", "--target-space", "s2",
         "--source-root", "x", "--source-roots", "y"],
        capture_output=True, text=True,
    )
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert "不能同时使用" in (r.stdout + r.stderr)
    return "同时传两个参数直接退出码 2"


# ---------------------------------------------------------------------------
# 6. 祖先链补齐
# ---------------------------------------------------------------------------

@check("祖先链：返回顺序为 [顶级, …, 直接父]，不含自身")
def test_ancestor_order():
    use_tree({
        "": [node("L1", has_child=True)],
        "L1": [node("L2", parent="L1", has_child=True)],
        "L2": [node("F", parent="L2")],
    })
    chain = sc.collect_ancestors(node("F", parent="L2"), "sp", "p")
    assert [c["node_token"] for c in chain] == ["L1", "L2"], chain
    return "L1 → L2，顶级在前"


@check("祖先链：共同祖先只查一次（缓存生效）")
def test_ancestor_cache():
    use_tree({
        "": [node("L1", has_child=True)],
        "L1": [node("F1", parent="L1"), node("F2", parent="L1")],
    })
    calls = {"n": 0}
    real_api = sc.api

    def counting_api(*a, **k):
        calls["n"] += 1
        return real_api(*a, **k)

    sc.api = counting_api
    cache = {}
    for tok in ("F1", "F2"):
        sc.collect_ancestors(node(tok, parent="L1"), "sp", "p", cache)
    assert calls["n"] == 1, f"共同祖先被查了 {calls['n']} 次，缓存没生效"
    return "两个文件同父，只发 1 次 get_node"


@check("祖先链：父指针成环时不死循环")
def test_ancestor_cycle():
    tree = {
        "": [],
        "A": [node("B", parent="A")],
        "B": [node("A", parent="B")],
    }
    by_token = {}
    for children in tree.values():
        for n in children:
            by_token[n["node_token"]] = n
    by_token["A"] = node("A", parent="B", has_child=True)
    by_token["B"] = node("B", parent="A", has_child=True)

    sc.list_children = lambda *a, **k: []
    sc.api = lambda method, path, params=None, profile=None, **kw: {"node": by_token[params["token"]]}
    sc.sleep_jitter = lambda *a, **k: None

    chain = sc.collect_ancestors(node("A", parent="B"), "sp", "p")
    assert len(chain) <= 2, chain
    return f"成环后只走出去 {len(chain)} 层就停"


@check("祖先节点排在孩子前面（稳定排序后仍先处理）")
def test_ancestor_ordering():
    use_tree({"": [node("L1", has_child=True)], "L1": [node("F", parent="L1")]})
    nodes, _ = sc.bfs_sources("sp", ["F"], "p")
    anc = sc.collect_ancestors(node("F", parent="L1"), "sp", "p")
    merged = [(0, a) for a in anc] + nodes
    merged.sort(key=lambda x: x[0])
    tokens = [n["node_token"] for _, n in merged]
    assert tokens == ["L1", "F"], tokens
    return "L1 先于 F，父节点一定先于孩子被 copy"


# ---------------------------------------------------------------------------
# 排除清单（页面上「跳过」的节点）
# ---------------------------------------------------------------------------

@check("★ 排除清单摘掉节点及其子孙")
def test_apply_excludes_subtree():
    nodes = [
        (0, node("D", "", True)),
        (1, node("A", "D")),
        (1, node("B", "D")),
        (2, node("B1", "B")),
    ]
    kept, dropped, excl = sc.apply_excludes(nodes, ["B"])
    tokens = [n["node_token"] for _, n in kept]
    assert tokens == ["D", "A"], tokens
    assert dropped == 2, dropped
    assert excl == {"B", "B1"}, excl
    return "排除 B → B 与 B1 一起摘掉，D/A 保留"


@check("★ 被排除的父节点若还有留下的子孙，必须留作结构父节点")
def test_apply_excludes_keeps_structural_parent():
    # 用户跳过目录 D，却勾了 D 下面的 A —— 祖先由 --ancestors 补进来
    nodes = [
        (0, node("D", "", True)),
        (1, node("A", "D")),
        (1, node("B", "D")),
    ]
    kept, dropped, _ = sc.apply_excludes(nodes, ["D"], roots=["A"])
    tokens = [n["node_token"] for _, n in kept]
    assert tokens == ["D", "A"], tokens
    assert dropped == 1, dropped
    return "D 留作结构父节点，A（显式勾中）保留，B 摘掉"


@check("排除清单为空时原样返回（不排序、不动顺序）")
def test_apply_excludes_noop():
    nodes = [(1, node("A")), (0, node("B", "", True))]
    kept, dropped, excl = sc.apply_excludes(nodes, [])
    assert kept is nodes and dropped == 0 and excl == set()


@check("成功复制后清掉该节点的旧失败记录（否则重试成功还红着）")
def test_clear_failure_on_success():
    m = _empty_mapping()
    m["failures"] = [
        {"node_token": "A", "stage": "copy", "error": "99991679"},
        {"node_token": "B", "stage": "copy", "error": "timeout"},
    ]
    sc._clear_failure(m, "A")
    tokens = [f["node_token"] for f in m["failures"]]
    assert tokens == ["B"], tokens
    sc._clear_failure(m, "C")          # 不存在的节点不该报错
    assert len(m["failures"]) == 1
    return "只删目标节点的那条，其它保留"


@check("★ 被排除的节点不判删除（否则一勾一跳过就把目标端副本回收了）")
def test_excluded_not_deleted():
    tree = {"": [node("D", "", True)], "D": [node("A", "D"), node("B", "D")]}
    use_tree(tree)
    m = _empty_mapping()
    for t in ("D", "A", "B"):
        m["node_mapping"][t] = "dst-" + t
        m["parents"][t] = {"D": "", "A": "D", "B": "D"}[t]
    # 本轮扫到了 D 和 A，B 在排除清单里
    nodes = [(0, node("D", "", True)), (1, node("A", "D"))]
    new, deleted, out_of_scope, changed, moved, judged = sc._classify_scoped(
        nodes, {"D"}, m, excluded={"B"})
    assert deleted == [], f"B 被误判为删除：{deleted}"
    assert "B" in out_of_scope, out_of_scope
    return "排除节点归入范围外，deleted 为空"


# ---------------------------------------------------------------------------
# prune（清理范围外副本）
#
# 这是唯一会「删东西」的命令，但目标端的文档不是真删，是移进 _迁移回收站。
# 所以测试重点不在搬得对不对，而在「不该动的时候一个都别动」。
# ---------------------------------------------------------------------------

_ORIG_PRUNE = {}


def prune_args(*flags):
    """从真实 parser 造参数 —— 顺带固定「prune 没有 domain 参数」这件事。"""
    return sc.build_parser().parse_args(
        ["prune", "--source-profile", "src", "--target-profile", "tgt",
         "--source-space", "S1", "--target-space", "T1", *flags])


def prune_fixture():
    """mapping：D/A/B/B1 在范围内，X（含子 Y）在范围外；回收动作只记录不执行。"""
    m = _empty_mapping()
    m["node_mapping"] = {"D": "dstD", "A": "dstA", "B": "dstB", "B1": "dstB1",
                         "X": "dstX", "Y": "dstY"}
    m["parents"] = {"D": "", "A": "D", "B": "D", "B1": "B", "X": "", "Y": "X"}
    m["titles"] = {t: "t-" + t for t in m["node_mapping"]}
    m["meta"]["target_root_node"] = "root"

    calls = {"trash": None, "saved": 0}
    for name in ("load_mapping", "save_mapping",
                 "_get_or_create_trash", "_do_trash_nodes"):
        _ORIG_PRUNE.setdefault(name, getattr(sc, name))

    sc.load_mapping = lambda *a, **k: m
    sc.save_mapping = lambda *a, **k: calls.__setitem__("saved", calls["saved"] + 1)
    sc._get_or_create_trash = lambda *a, **k: "trash-1"

    def fake_trash(top, outside, mm, space, trash_token, profile):
        calls["trash"] = (list(top), set(outside))
        return len(top)

    sc._do_trash_nodes = fake_trash
    return m, calls


def prune_restore():
    for name, fn in _ORIG_PRUNE.items():
        setattr(sc, name, fn)


def run_prune(args):
    """跑 cmd_prune，吃掉日志，捞出 PRUNE_JSON。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = sc.cmd_prune(args)
    payload = None
    for line in buf.getvalue().splitlines():
        if line.startswith("PRUNE_JSON "):
            payload = json.loads(line[len("PRUNE_JSON "):])
    return code, payload, buf.getvalue()


@check("prune：范围 = 起点及其子孙；起点为空表示整库（于是没有可清理的）")
def test_prune_scope_tokens():
    m, _ = prune_fixture()
    try:
        assert sc._scope_tokens(m, []) == set(m["node_mapping"])
        assert sc._scope_tokens(m, ["D"]) == {"D", "A", "B", "B1"}
        assert sc._scope_tokens(m, ["B"]) == {"B", "B1"}
        return "整库全保留；以 D 为起点 → 4 个在范围内"
    finally:
        prune_restore()


@check("★ prune 默认只预览：不建回收站、不搬节点、不写 mapping")
def test_prune_dry_run_changes_nothing():
    m, calls = prune_fixture()
    try:
        before = json.dumps(m, sort_keys=True, ensure_ascii=False)
        code, payload, _ = run_prune(prune_args("--source-roots", "D", "--dry-run", "--json"))
        assert code == 0, code
        assert calls["trash"] is None, "dry-run 竟然去动了目标端"
        assert calls["saved"] == 0, "dry-run 不该写 mapping"
        assert json.dumps(m, sort_keys=True, ensure_ascii=False) == before
        assert payload["outside"] == 2 and payload["dry_run"] is True, payload
        return "清单 2 个、顶层 1 个，目标端零改动"
    finally:
        prune_restore()


@check("★ 没给 --yes 一律不动，退出码非零（不给 --json 也一样）")
def test_prune_refuses_without_yes():
    m, calls = prune_fixture()
    try:
        code, payload, _ = run_prune(prune_args("--source-roots", "D"))
        assert code == 2, code
        assert calls["trash"] is None, "没确认就动目标端了"
        assert calls["saved"] == 0
        # 加了 --json 也必须非零，否则调用方会以为「已经清完了」
        code2, payload2, _ = run_prune(prune_args("--source-roots", "D", "--json"))
        assert code2 == 2, code2
        assert payload2["ok"] is False and payload2["error"], payload2
        assert payload2["outside"] == 2, "拒绝时也该把清单带回去"
        # --dry-run 与 --yes 同时给是拼错了，命令行层直接拦
        with contextlib.redirect_stdout(io.StringIO()) as quiet:
            code_cli = sc.main(["prune", "--source-profile", "s", "--target-profile", "t",
                                "--source-space", "S", "--target-space", "T",
                                "--dry-run", "--yes"])
        assert code_cli == 2, code_cli
        assert "矛盾" in quiet.getvalue(), quiet.getvalue()
        return "无 --yes / --json 无 --yes / 两个开关并存，三条都拦住"
    finally:
        prune_restore()


@check("--yes 才动手，且只回搬顶层（子孙跟着顶层走，不重复搬）")
def test_prune_yes_trashes_top_only():
    m, calls = prune_fixture()
    try:
        code, payload, _ = run_prune(prune_args("--source-roots", "D", "--yes", "--json"))
        assert code == 0, code
        assert calls["trash"] is not None, "--yes 却没动手"
        top, outside = calls["trash"]
        assert top == ["X"], top
        assert outside == {"X", "Y"}, outside
        assert calls["saved"] == 1, "搬完要落盘（mapping 里记着新位置）"
        assert payload["dry_run"] is False and payload["trashed"] == 1, payload
        assert [t["node_token"] for t in payload["top"]] == ["X"], payload["top"]
        return "回收 1 个顶层（含子节点共 2 个）"
    finally:
        prune_restore()


@check("整库范围下没有范围外的东西（不会因为忘传起点就清空目标端）")
def test_prune_whole_library_noop():
    m, calls = prune_fixture()
    try:
        code, payload, out = run_prune(prune_args("--yes", "--json"))
        assert code == 0, code
        assert calls["trash"] is None, "整库范围竟然回收了东西"
        assert payload["outside"] == 0 and payload["trashed"] == 0, payload
        assert "无需清理" in out
        return "outside=0，什么都没搬"
    finally:
        prune_restore()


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
        except Exception as e:
            fail += 1
            print(f"  FAIL  {name}")
            print(f"        {type(e).__name__}: {e}")
    print()
    print(f"{ok} passed, {fail} failed")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
