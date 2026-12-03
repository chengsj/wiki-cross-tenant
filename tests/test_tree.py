"""页面 2（目录与勾选）回归测试。

不依赖 pytest，直接跑：
    python tests/test_tree.py

固定住四件事：
  1. 演示数据与真实 state/ 严格隔离（绝不覆盖真实账本）
  2. 状态派生正确 —— 六种状态都能在构造数据里出现
  3. 勾选语义：勾父节点 = 全选子孙；半选态由全量树算，不受筛选影响
  4. 接口面：/api/tree、select、skip、refresh 的入参与回包
"""
import http.client as httpclient
import json
import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "console"))

import demo     # noqa: E402
import server   # noqa: E402
import store    # noqa: E402

CHECKS = []
_TMP = tempfile.mkdtemp(prefix="tree-test-")
_SRV = {}


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

def setup():
    """演示数据落到临时目录，并把 store 指过去。"""
    out = os.path.join(_TMP, "demo")
    demo.write(out)
    store.set_state_dir(out)
    server.LOG_DIR = os.path.join(_TMP, "logs")
    return out


def start_server():
    if _SRV.get("httpd"):
        return
    httpd = server.make_server("127.0.0.1", 0, demo=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    _SRV["httpd"] = httpd
    _SRV["port"] = httpd.server_address[1]
    _SRV["token"] = httpd.token


def http(method, path, body=None):
    start_server()
    conn = httpclient.HTTPConnection("127.0.0.1", _SRV["port"], timeout=10)
    headers = {"X-Console-Token": _SRV["token"]}
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=raw, headers=headers)
    res = conn.getresponse()
    data = json.loads(res.read().decode("utf-8"))
    conn.close()
    return res.status, data


def walk(nodes):
    for n in nodes:
        yield n
        for c in walk(n.get("children") or []):
            yield c


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------

@check("演示数据：六种状态都出现，总数为正")
def test_demo_states():
    out = setup()
    data = store.load_nodes()
    s = store.summary(data)
    assert s["total"] >= 25, s
    for st in ("synced", "stale", "pending", "failed", "skipped"):
        assert s[st] > 0, f"{st} 计数为 0：{s}"
    assert s["trashed"] == 1, s
    for f in ("source-tree.json", "mapping.json", "nodes.json"):
        assert os.path.exists(os.path.join(out, f)), f
    return f"total={s['total']} actionable={s['actionable']} trashed={s['trashed']}"


@check("★ 演示数据不碰真实 state/：真实账本在就拒绝写入")
def test_demo_guard():
    d = os.path.join(_TMP, "guard")
    os.makedirs(d, exist_ok=True)
    real = os.path.join(d, "mapping.json")
    with open(real, "w", encoding="utf-8") as f:
        json.dump({"meta": {"source_space_id": "REAL_SPACE"}, "node_mapping": {"x": "y"}}, f)
    before = open(real, encoding="utf-8").read()
    try:
        demo.write(d)
    except SystemExit as e:
        assert "拒绝写入" in str(e), e
    else:
        raise AssertionError("覆盖了真实账本却没有报错")
    assert open(real, encoding="utf-8").read() == before, "文件被改动了"
    return "检测到真实 source_space_id 就停下"


@check("状态派生：stale 的源端时间晚于快照")
def test_stale_derivation():
    setup()
    data = store.load_nodes()
    stale = [n for n in data["nodes"].values() if n["status"] == "stale"]
    assert stale, "演示数据里没有 stale"
    for n in stale:
        assert int(n["src_edit_time"]) > int(n["synced_edit_time"]), n["title"]
    return f"{len(stale)} 个 stale，源端时间均晚于快照"


# ---------------------------------------------------------------------------
# 勾选
# ---------------------------------------------------------------------------

@check("勾父节点 = 全选子孙（subtree）")
def test_select_subtree():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()
    parent = next(t for t, n in data["nodes"].items() if n.get("has_child"))
    kids = store.subtree_tokens(data, parent)
    assert len(kids) > 1, kids

    res = store.set_selected([parent], selected=True, subtree=True)
    assert res["touched"] == len(kids), (res["touched"], len(kids))
    after = store.load_nodes()
    assert all(after["nodes"][t]["selected"] for t in kids), "有子孙没被选上"
    assert res["summary"]["selected_docs"] + res["summary"]["selected_dirs"] == res["summary"]["selected"]
    return f"{parent} 及其 {len(kids) - 1} 个子孙一起选中"


@check("只勾单个文件（subtree=false）不动兄弟节点")
def test_select_leaf():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()
    kids = [t for t, n in data["nodes"].items() if n.get("has_child")]
    parent = kids[0]
    leaves = [t for t in store.subtree_tokens(data, parent)
              if t != parent and not data["nodes"][t].get("has_child")]
    target = leaves[0]
    before = {t: data["nodes"][t]["selected"] for t in leaves}

    store.set_selected([target], selected=True, subtree=False)
    after = store.load_nodes()
    changed = [t for t in leaves if after["nodes"][t]["selected"] != before[t]]
    assert changed == [target], changed
    return f"只改了 {target}"


@check("★ 半选态基于全量树：筛选后父节点仍是 part")
def test_check_state_ignores_filter():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()
    parent = next(t for t, n in data["nodes"].items() if n.get("title") == "运营手册")
    kids = store.subtree_tokens(data, parent)
    store.set_selected(kids, selected=False)
    store.set_selected([kids[-1]], selected=True)      # 只选一个子孙

    full = store.annotate(store.load_nodes())
    assert full[parent]["check"] == "part", full[parent]["check"]
    assert full[parent]["agg"]["selected"] == 1, full[parent]["agg"]

    # 用关键字把该父节点的子孙筛光，只剩父节点自己
    # （build_view 先在**全量**树上算 agg/check，再套筛选）
    view, n = store.build_view(store.load_nodes(), q="运营手册")
    assert [x["token"] for x in view] == [parent], [x["title"] for x in view]
    assert view[0]["children"] == []
    assert view[0]["check"] == "part", f"筛选后父节点被算成 {view[0]['check']}"
    return "只选 1/N 时 check=part，筛选不改变它"


@check("取消勾选不会删目标端副本（mapping 不动）")
def test_deselect_keeps_mapping():
    out = setup()
    store.set_state_dir(out)
    before = store.read_json(store.MAPPING_PATH, {})
    data = store.load_nodes()
    synced = next(t for t, n in data["nodes"].items() if n["status"] == "synced")
    store.set_selected([synced], selected=False)
    after = store.read_json(store.MAPPING_PATH, {})
    assert before == after, "取消勾选动了 mapping"
    assert store.load_nodes()["nodes"][synced]["status"] == "synced"
    return "只改 selected 字段，mapping 与状态不变"


@check("跳过 → 状态 skipped 且自动取消勾选；恢复 → 回到原状态")
def test_skip_roundtrip():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()
    token = next(t for t, n in data["nodes"].items() if n["status"] == "stale")
    original_status = data["nodes"][token]["status"]

    assert store.set_skipped(token, True)
    n = store.load_nodes()["nodes"][token]
    assert n["status"] == "skipped" and n["selected"] is False, n

    assert store.set_skipped(token, False)
    n = store.load_nodes()["nodes"][token]
    assert n["status"] == original_status, f"恢复后应回到 {original_status}，实际 {n['status']}"
    return f"{token}: stale → skipped → stale"


@check("selected_tokens 排除跳过与已删除")
def test_selected_tokens():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()
    trashed = [t for t, n in data["nodes"].items() if n["status"] == "trashed"]
    skipped = [t for t, n in data["nodes"].items() if n["status"] == "skipped"]

    # 接口层根本不让墓碑被选中；跳过则会被「勾选」自动解除，所以直接改盘模拟脏数据
    store.set_selected(trashed, selected=True)
    assert all(not store.load_nodes()["nodes"][t]["selected"] for t in trashed), \
        "墓碑节点被勾上了"
    data = store.load_nodes()
    for t in skipped:
        data["nodes"][t]["selected"] = True
    store.save_nodes(data)

    picked = store.selected_tokens(store.load_nodes())
    assert not set(picked) & set(trashed + skipped), "墓碑/跳过节点混进了待同步清单"
    return f"{len(picked)} 个可执行节点，脏 selected 被过滤"


# ---------------------------------------------------------------------------
# 筛选 / 视图
# ---------------------------------------------------------------------------

@check("筛选：状态、关键字、类型")
def test_filters():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()

    view, n = store.build_view(data, status="failed")
    assert n == store.summary(data)["failed"], n
    assert all(x["status"] == "failed" for x in walk(view))

    view, n = store.build_view(data, q="FAQ")
    assert n == 1 and view[0]["title"] == "FAQ 汇总", (n, [x["title"] for x in view])

    view, n = store.build_view(data, obj_type="sheet")
    assert n == 3, n

    view, n = store.build_view(data, status="actionable")
    assert n == store.summary(data)["actionable"], n
    return "status / q / type / actionable 四种筛选都对"


@check("已删除默认不出现，勾了才出现")
def test_trashed_hidden():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()
    _, n = store.build_view(data)
    assert n == store.summary(data)["total"] - 1, n
    view, n2 = store.build_view(data, trashed=True)
    assert n2 == store.summary(data)["total"], n2
    assert any(x["status"] == "trashed" for x in walk(view))
    return "墓碑默认隐藏，避免「共 N 篇」对不上源端"


@check("父节点被筛掉时子节点上提为根")
def test_promote():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()
    view, n = store.build_view(data, q="FAQ")
    assert len(view) == 1 and view[0]["view_depth"] == 0
    return "只命中子节点时它自己当根，不会整棵消失"


@check("空树不炸，页面能给出引导")
def test_empty_tree():
    d = os.path.join(_TMP, "empty")
    os.makedirs(d, exist_ok=True)
    old = (store.STATE_DIR, store.TREE_PATH, store.MAPPING_PATH, store.NODES_PATH)
    store.set_state_dir(d)
    try:
        assert store.has_facts() is False
        view, n = store.build_view(store.ready())
        assert view == [] and n == 0
        assert store.summary(store.ready())["total"] == 0
    finally:
        store.STATE_DIR, store.TREE_PATH, store.MAPPING_PATH, store.NODES_PATH = old
    return "没有快照时返回空视图，不抛异常"


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------

@check("GET /api/tree：带 summary / types / meta")
def test_api_tree():
    out = setup()
    store.set_state_dir(out)
    code, p = http("GET", "/api/tree")
    assert code == 200 and p["ok"], p
    assert p["demo"] is True and p["has_facts"] is True
    assert p["summary"]["total"] >= 25
    assert p["meta"]["src_domain"] == demo.SRC_DOMAIN
    assert p["meta"]["state_dir"] == os.path.abspath(out)
    assert [r["title"] for r in p["tree"]][0] == "选品规范"
    assert "docx" in p["types"]
    return f"{p['matched']} 个节点、{len(p['types'])} 种类型"


@check("GET /api/tree?status=failed 只回失败项")
def test_api_filter():
    setup()
    code, p = http("GET", "/api/tree?status=failed")
    assert code == 200 and p["matched"] == 2, p["matched"]
    assert all(x["status"] == "failed" for x in walk(p["tree"]))
    return "2 个失败节点"


@check("POST /api/tree/select：父节点带上子孙，回包只给受影响的节点")
def test_api_select():
    out = setup()
    store.set_state_dir(out)
    _, p = http("GET", "/api/tree")
    parent = p["tree"][0]
    kids = [x["token"] for x in walk([parent])]

    code, r = http("POST", "/api/tree/select",
                   {"tokens": [parent["token"]], "selected": True, "subtree": True})
    assert code == 200 and r["ok"], r
    assert r["touched"] == len(kids), (r["touched"], len(kids))
    assert set(r["states"].keys()) <= set(kids), "回包带了无关节点"
    assert all(s["selected"] for s in r["states"].values())
    assert r["summary"]["selected"] >= len(kids)
    return f"touched={r['touched']}，回包 {len(r['states'])} 条"


@check("POST /api/tree/select：空 tokens 报 400")
def test_api_select_bad():
    setup()
    code, r = http("POST", "/api/tree/select", {"tokens": [], "selected": True})
    assert code == 400 and "tokens" in r["error"], r
    return "空数组被挡在入口"


@check("POST /api/tree/skip 与恢复")
def test_api_skip():
    out = setup()
    store.set_state_dir(out)
    data = store.load_nodes()
    token = next(t for t, n in data["nodes"].items() if n["status"] == "synced")

    code, r = http("POST", "/api/tree/skip", {"token": token, "skipped": True})
    assert code == 200 and r["states"][token]["status"] == "skipped", r
    code, r = http("POST", "/api/tree/skip", {"token": token, "skipped": False})
    assert code == 200 and r["states"][token]["status"] == "synced", r

    code, r = http("POST", "/api/tree/skip", {"token": "不存在", "skipped": True})
    assert code == 404, code
    return "跳过 / 恢复 / 不存在三种情况都对"


@check("POST /api/tree/refresh 重建 nodes.json")
def test_api_refresh():
    out = setup()
    store.set_state_dir(out)
    nodes_p = os.path.join(out, "nodes.json")
    os.unlink(nodes_p)
    code, p = http("POST", "/api/tree/refresh")
    assert code == 200 and p["ok"], p
    assert os.path.exists(nodes_p), "刷新后没落盘"
    return "删掉 nodes.json 也能一键重算"


@check("无快照时 refresh 给 400 而不是 500")
def test_api_refresh_nofacts():
    d = os.path.join(_TMP, "nofacts")
    os.makedirs(d, exist_ok=True)
    old = (store.STATE_DIR, store.TREE_PATH, store.MAPPING_PATH, store.NODES_PATH)
    store.set_state_dir(d)
    try:
        code, r = http("POST", "/api/tree/refresh")
        assert code == 400 and "快照" in r["error"], (code, r)
        code, r = http("GET", "/api/tree")
        assert code == 200 and r["has_facts"] is False
    finally:
        store.STATE_DIR, store.TREE_PATH, store.MAPPING_PATH, store.NODES_PATH = old
    return "前端据此显示引导块"


@check("目录接口仍要令牌")
def test_api_requires_token():
    start_server()
    conn = httpclient.HTTPConnection("127.0.0.1", _SRV["port"], timeout=10)
    conn.request("GET", "/api/tree")
    res = conn.getresponse()
    assert res.status == 401, res.status
    conn.close()
    return "无令牌 401"


# ---------------------------------------------------------------------------
# 6. 勾选集 → 起点集（share-copy --source-roots）
# ---------------------------------------------------------------------------

@check("★ 勾选集折叠成最上层起点")
def test_sync_roots_collapse():
    setup()
    data = store.load_nodes()
    parent = next(t for t, n in data["nodes"].items() if n.get("title") == "运营手册")
    kids = store.subtree_tokens(data, parent)
    store.set_selected(list(data["nodes"]), selected=False)
    store.set_selected([parent], selected=True, subtree=True)   # 父 + 全部子孙都勾

    info = store.sync_roots(store.load_nodes())
    assert parent in info["roots"], info["roots"]
    assert not (set(info["roots"]) & (set(kids) - {parent})), \
        f"子孙也出现在起点里，会白跑 {len(kids) - 1} 次 list_children"
    assert info["nodes"] == len(kids), (info["nodes"], len(kids))
    return f"{info['nodes']} 个勾中 → 折叠为 {len(info['roots'])} 个起点"


@check("只勾一个深层文件时，起点就是它自己（祖先由 --ancestors 补）")
def test_sync_roots_deep_file():
    setup()
    data = store.load_nodes()
    parent = next(t for t, n in data["nodes"].items() if n.get("title") == "运营手册")
    kids = [t for t in store.subtree_tokens(data, parent) if t != parent]
    leaf = next(t for t in kids if not data["nodes"][t].get("has_child"))

    store.set_selected(list(data["nodes"]), selected=False)
    store.set_selected([leaf], selected=True)

    info = store.sync_roots(store.load_nodes())
    assert info["roots"] == [leaf], info["roots"]
    assert info["docs"] == 1 and info["dirs"] == 0, info
    return "起点 = 那一篇本身，docs=1"


@check("跳过与墓碑永远不进起点集")
def test_sync_roots_excludes_skipped():
    setup()
    data = store.load_nodes()
    trashed = [t for t, n in data["nodes"].items() if n["status"] == "trashed"]
    skipped = [t for t, n in data["nodes"].items() if n["status"] == "skipped"]
    store.set_selected(list(data["nodes"]), selected=True)
    for t in skipped:
        store.set_skipped(t, True)

    info = store.sync_roots(store.load_nodes())
    picked = set(info["roots"])
    # 被跳过的节点若还有勾中的子孙，子孙会顶上来当起点（父节点不再覆盖它们）
    assert not (picked & set(trashed)), "墓碑进了起点集"
    assert not (picked & set(skipped)), "跳过节点进了起点集"
    assert info["nodes"] <= len(data["nodes"]) - len(trashed), info["nodes"]
    return f"排除 {len(trashed)} 个墓碑、{len(skipped)} 个跳过"


@check("全部取消勾选时返回空集（由执行层拦住，不自动退化成整库）")
def test_sync_roots_empty():
    setup()
    data = store.load_nodes()
    store.set_selected(list(data["nodes"]), selected=False)
    info = store.sync_roots(store.load_nodes())
    assert info["roots"] == [], info["roots"]
    assert info["empty"] is True, info
    return "roots=[], empty=True"


@check("★ mapping 比视图新时自动重算（跑完一轮界面不该还是旧状态）")
def test_ready_autorefresh():
    setup()
    data = store.load_nodes()
    token = next(iter((store.read_json(store.MAPPING_PATH, {}) or {}).get("node_mapping") or {}))
    before = data["nodes"][token].get("selected")

    mp = store.read_json(store.MAPPING_PATH, {})
    mp["node_mapping"][token] = "dst-CHANGED"
    store.atomic_write(store.MAPPING_PATH, mp)
    # 显式把 mtime 推到未来，避免同一秒内文件系统时间精度导致比较失败
    future = time.time() + 5
    os.utime(store.MAPPING_PATH, (future, future))

    fresh = store.ready()
    assert fresh["nodes"][token]["dst_node_token"] == "dst-CHANGED", \
        fresh["nodes"][token].get("dst_node_token")
    assert fresh["nodes"][token].get("selected") == before, "重算把用户勾选弄丢了"
    return "视图跟着 mapping 走，勾选保留"


@check("nodes.json 不存在时先派生再算起点（否则会被当成空勾选）")
def test_sync_roots_without_nodes_json():
    setup()
    if os.path.exists(store.NODES_PATH):
        os.unlink(store.NODES_PATH)
    info = store.sync_roots()          # 不传 data，走 ready()
    assert info["roots"], "有 source-tree.json 却算出空起点"
    assert os.path.exists(store.NODES_PATH), "没有顺手把视图派生出来"
    return f"自动派生后 {len(info['roots'])} 个起点"


# ---------------------------------------------------------------------------

def main():
    try:
        ok, fail = 0, 0
        for name, fn in CHECKS:
            try:
                note = fn()
                ok += 1
                print(f"  PASS  {name}")
                if note:
                    print(f"        → {note}")
            except Exception as e:                 # noqa: BLE001
                fail += 1
                print(f"  FAIL  {name}")
                print(f"        {type(e).__name__}: {e}")
        print()
        print(f"{ok} passed, {fail} failed")
        return 1 if fail else 0
    finally:
        if _SRV.get("httpd"):
            _SRV["httpd"].shutdown()
        shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
