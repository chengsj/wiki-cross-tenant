"""页面 3（同步执行）回归测试。

不依赖 pytest，直接跑：
    python tests/test_run.py

重点固定四类容易回归的行为：

  1. **参数口径**：`run` 的 argv 来自账号配置 + 勾选集；scope=all 时才不带起点，
     起点走 `@state/run-roots.txt`（长清单不进命令行），且空勾选**不自动退化成整库**
  2. **单飞**：同一时刻只允许一个任务，第二次启动必须是 409 而不是排队
  3. **进程边界**：输出逐行回传、退出码→状态、日志双写（内存 + 文件 + 摘要）
  4. **演示模式不碰真实世界**：不拉起子进程、不要求账号、不写目标端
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

import accounts     # noqa: E402
import demo         # noqa: E402
import runner       # noqa: E402
import server       # noqa: E402
import store        # noqa: E402

CHECKS = []
_TMP = tempfile.mkdtemp(prefix="run-test-")


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------------------
# 隔离
# ---------------------------------------------------------------------------

def setup_isolation():
    d = os.path.join(_TMP, "console")
    os.makedirs(d, exist_ok=True)
    accounts.CONSOLE_DIR = d
    accounts.ACC_PATH = os.path.join(d, "accounts.json")
    runner.RUN_DIR = os.path.join(d, "runs")
    os.makedirs(runner.RUN_DIR, exist_ok=True)
    runner.ROOTS_FILE = os.path.join(_TMP, "state", "run-roots.txt")
    runner.EXCL_FILE = os.path.join(_TMP, "state", "run-excludes.txt")
    # `@清单` 在子进程里按 ROOT 解析（prune 会真的拉子进程去读）
    # 测试把清单挪到了临时目录，所以这里用绝对路径，免得子进程去读真实的
    # state/run-roots.txt —— 那里面是上一轮真实运行的残留，会让断言随环境飘
    runner.ROOTS_REL = runner.ROOTS_FILE
    runner.EXCL_REL = runner.EXCL_FILE
    server.LOG_DIR = os.path.join(d, "logs")
    runner._CURRENT = None


def reset():
    if os.path.exists(accounts.ACC_PATH):
        os.unlink(accounts.ACC_PATH)
    runner._CURRENT = None


def save_accounts(*items):
    accounts.save({"accounts": list(items)})


def acc(profile, role, space, member=""):
    return {"profile": profile, "display_name": profile.upper(), "role": role,
            "space_id": space, "domain": "x.feishu.cn", "target_member_id": member}


def fake_login(mapping):
    """替换 profile list，模拟「这些 profile 的 token 有效」。"""
    def _list(timeout=25):
        return [{"name": k, "appId": k, "tokenStatus": v} for k, v in mapping.items()], ""
    return _list


class patch:
    """临时替换属性，退出时还原。"""

    def __init__(self, obj, name, value):
        self.obj, self.name, self.value = obj, name, value
        self.old = getattr(obj, name)

    def __enter__(self):
        setattr(self.obj, self.name, self.value)
        return self

    def __exit__(self, *a):
        setattr(self.obj, self.name, self.old)
        return False


# ---------------------------------------------------------------------------
# 1. 前置检查
# ---------------------------------------------------------------------------

@check("没有账号：拦下来，并说清缺什么")
def test_ready_no_accounts():
    reset()
    r = runner.readiness()
    assert not r["ok"]
    assert any("账号" in p for p in r["problems"]), r["problems"]
    assert r["source"] is None and r["target"] is None
    return r["problems"][0]


@check("两端齐备 + 已登录：可以开始，命令行只含账号参数")
def test_ready_ok():
    reset()
    save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1", "ou_x"))
    with patch(runner.lark, "profile_list", fake_login({"src": "valid", "tgt": "valid"})):
        r = runner.readiness()
    assert r["ok"], r["problems"]
    assert r["source"]["space_id"] == "S1" and r["target"]["space_id"] == "T1"
    cmd = r["cmd"]
    assert "--source-space S1" in cmd and "--target-space T1" in cmd, cmd
    assert "--target-member-id ou_x" in cmd, cmd
    return cmd


@check("两个源端账号：明确报「恰好 1 个」，不猜哪个对")
def test_ready_two_sources():
    reset()
    save_accounts(acc("s1", "source", "S1"), acc("s2", "source", "S2"),
                  acc("t", "target", "T1"))
    with patch(runner.lark, "profile_list", fake_login({"s1": "valid", "s2": "valid", "t": "valid"})):
        r = runner.readiness()
    assert not r["ok"]
    assert any("恰好 1 个" in p and "源租户" in p for p in r["problems"]), r["problems"]
    return "；".join(r["problems"])


@check("源与目标是同一个 profile：拒绝（会复制进自己）")
def test_ready_same_profile():
    reset()
    save_accounts(acc("same", "source", "S1"), acc("same", "target", "T1"))
    with patch(runner.lark, "profile_list", fake_login({"same": "valid"})):
        r = runner.readiness()
    assert not r["ok"]
    assert any("同一个 profile" in p for p in r["problems"]), r["problems"]
    return r["problems"][0]


@check("没填 Space / 没登录：分别给出可执行的提示")
def test_ready_missing_space_and_login():
    reset()
    save_accounts(acc("src", "source", ""), acc("tgt", "target", "T1"))
    with patch(runner.lark, "profile_list", fake_login({"src": "expired", "tgt": "valid"})):
        r = runner.readiness()
    assert not r["ok"]
    joined = " ".join(r["problems"])
    assert "Space ID" in joined, joined
    assert "未登录" in joined and "expired" in joined, joined
    return joined


@check("没填 target_member_id：只警告不拦（脚本自己会 WARN 继续跑）")
def test_ready_member_warn():
    reset()
    save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1"))
    with patch(runner.lark, "profile_list", fake_login({"src": "valid", "tgt": "valid"})):
        r = runner.readiness()
    assert r["ok"], r["problems"]
    assert any("target_member_id" in w for w in r["warnings"]), r["warnings"]
    return r["warnings"][0][:40]


@check("演示模式：没账号也能开始，且标明用的是构造账号")
def test_ready_demo_no_accounts():
    reset()
    r = runner.readiness(demo=True)
    assert r["ok"], r["problems"]
    assert r["source"]["synthetic"] and r["target"]["synthetic"]
    assert "演示" in r["cmd"], r["cmd"]
    return r["cmd"]


# ---------------------------------------------------------------------------
# 2. 参数口径
# ---------------------------------------------------------------------------

def use_demo_state():
    """把 store 指到演示数据上（有快照、有勾选），返回目录。"""
    out = os.path.join(_TMP, "demo-state")
    if os.path.isdir(out):
        shutil.rmtree(out, ignore_errors=True)
    demo.write(out)
    store.set_state_dir(out)
    return out


def drop_facts():
    """指向一个没有快照的空目录（模拟首次运行）。"""
    out = os.path.join(_TMP, "empty-state")
    os.makedirs(out, exist_ok=True)
    store.set_state_dir(out)
    return out


def fake_real_start():
    """把 _real_start 换成「只记 argv，不真起进程」。"""
    box = {}

    def _fake(job):
        box["argv"] = list(job.argv)
        box["scope"] = job.scope
        box["roots"] = list(job.roots)
        job.finish("succeeded", 0)
        return job

    return box, patch(runner, "_real_start", _fake)


@check("★ 按勾选：argv 传 @state/run-roots.txt，文件里是最上层起点")
def test_argv_scope_selected():
    reset()
    use_demo_state()
    try:
        save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1", "ou_x"))
        box, pat = fake_real_start()
        with pat, patch(runner.lark, "profile_list",
                        fake_login({"src": "valid", "tgt": "valid"})):
            job, err = runner.start(scope="selected")
        assert job and not err, err
        assert box["scope"] == "selected", box
        assert "--source-roots" in box["argv"], box["argv"]
        assert box["argv"][box["argv"].index("--source-roots") + 1] == \
            "@" + runner.ROOTS_REL, box["argv"]

        with open(runner.ROOTS_FILE, encoding="utf-8") as f:
            lines = [x.strip() for x in f if x.strip() and not x.startswith("#")]
        assert lines, "起点清单是空的"
        assert lines == box["roots"], (lines[:5], box["roots"][:5])
        assert "--ancestors" not in box["argv"], "不该由界面指定祖先策略，用脚本默认"
        return f"{len(box['roots'])} 个起点写进 {runner.ROOTS_REL}"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("★ 跳过 = 排除清单，随 argv 传给脚本（否则勾了目录照样复制过去）")
def test_argv_passes_excludes():
    reset()
    use_demo_state()
    try:
        data = store.load_nodes()
        skipped = [t for t, n in data["nodes"].items() if n["status"] == "skipped"]
        assert skipped, "演示数据里应当有跳过节点，否则这条测不到"
        save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1"))
        box, pat = fake_real_start()
        with pat, patch(runner.lark, "profile_list",
                        fake_login({"src": "valid", "tgt": "valid"})):
            job, err = runner.start(scope="all")     # 整库也要遵守跳过
        assert job and not err, err
        assert "--exclude-nodes" in box["argv"], box["argv"]
        assert box["argv"][box["argv"].index("--exclude-nodes") + 1] == \
            "@" + runner.EXCL_REL, box["argv"]
        with open(runner.EXCL_FILE, encoding="utf-8") as f:
            lines = [x.strip() for x in f if x.strip() and not x.startswith("#")]
        assert set(lines) == set(skipped), (lines, skipped)
        return f"{len(lines)} 个跳过节点进排除清单（整库模式也生效）"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("整库：argv 不带任何起点参数")
def test_argv_scope_all():
    reset()
    use_demo_state()
    try:
        save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1"))
        box, pat = fake_real_start()
        with pat, patch(runner.lark, "profile_list",
                        fake_login({"src": "valid", "tgt": "valid"})):
            job, err = runner.start(scope="all")
        assert job and not err, err
        assert box["scope"] == "all", box
        for flag in ("--source-root", "--source-roots", "--ancestors", "--use-cached-tree"):
            assert flag not in box["argv"], f"整库模式下混进了 {flag}"
        assert box["roots"] == [], box["roots"]
        return "argv 只有账号与 space 参数"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("★ 有快照但一个都没勾：拒绝启动，不偷偷整库")
def test_start_refuses_empty_selection():
    reset()
    use_demo_state()
    try:
        data = store.load_nodes()
        store.set_selected(list(data["nodes"]), selected=False)
        save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1"))
        box, pat = fake_real_start()
        with pat, patch(runner.lark, "profile_list",
                        fake_login({"src": "valid", "tgt": "valid"})):
            job, err = runner.start(scope="selected")
        assert job is None, "空勾选竟然启动了"
        assert "勾选" in err and "整库" in err, err
        assert not box, "拒绝之前就拼了 argv"
        return err[:50]
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("首次运行（没有快照）：自动整库，并说明是首扫")
def test_start_first_run_falls_back_to_all():
    reset()
    drop_facts()
    try:
        save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1"))
        box, pat = fake_real_start()
        with pat, patch(runner.lark, "profile_list",
                        fake_login({"src": "valid", "tgt": "valid"})):
            job, err = runner.start(scope="selected")
        assert job and not err, err
        assert box["scope"] == "all", box
        assert "--source-roots" not in box["argv"], box["argv"]
        return "没有快照时按整库首扫（这是唯一允许的退化）"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


# ---------------------------------------------------------------------------
# 3. 日志解析与任务对象
# ---------------------------------------------------------------------------

@check("进度与计数从日志行里解析（格式变了最多让进度停住，不影响运行）")
def test_job_parse():
    job = runner.Job([], title="t")
    job.emit("=== 增量模式 ===")
    job.emit("[3/12] depth=1 docx: 供应商清单")
    assert job.progress == {"done": 3, "total": 12}, job.progress
    job.emit("  COPY FAIL: 99991679")
    assert job._lines[-1]["level"] == "err", job._lines[-1]
    job.emit("WARN: target_member_id 未设置")
    assert job._lines[-1]["level"] == "warn"
    job.emit("[4/12] depth=1 docx: 选品规范")
    assert job.progress == {"done": 4, "total": 12}
    job.emit("done. copied=4 resumed_skip=2 failures=1")
    assert job.counts["ok"] == 4 and job.counts["skipped"] == 2 and job.counts["failed"] == 1
    return "进度 4/12，计数 4/2/1"


@check("增量摘要行覆盖计数口径")
def test_job_parse_incremental():
    job = runner.Job([], title="t")
    job.emit("增量完成. new_copied=7 deleted=2 out_of_scope=5 changed=3 moved=1 skipped=4")
    c = job.counts
    assert (c["ok"], c["deleted"], c["changed"], c["skipped"]) == (7, 2, 3, 4), c
    return str(c)


@check("lines_since 增量返回，且老行被裁掉时能报告缺口")
def test_lines_since_and_trim():
    job = runner.Job([], title="t")
    for i in range(5):
        job.emit(f"line {i}")
    lines, first, last = job.lines_since(2)
    assert [x["n"] for x in lines] == [3, 4, 5], lines
    assert first == 1 and last == 5

    old = runner.MAX_LINES
    runner.MAX_LINES = 3
    try:
        job2 = runner.Job([], title="t")
        for i in range(6):
            job2.emit(f"l{i}")
        lines2, first2, last2 = job2.lines_since(0)
        assert len(lines2) == 3 and first2 == 4 and last2 == 6, (len(lines2), first2, last2)
    finally:
        runner.MAX_LINES = old
    return "增量正确；超出上限只留最新 3 行"


@check("空闲时 state() 是空壳，不会 500")
def test_state_idle():
    reset()
    s = runner.state(since=0, demo=True)
    assert s["ok"] and s["job"] is None and s["lines"] == [] and s["next"] == 0
    return "job=None"


# ---------------------------------------------------------------------------
# 4. 真子进程（用一个假脚本冒充 share-copy.py）
# ---------------------------------------------------------------------------

def stub(name, body):
    p = os.path.join(_TMP, name)
    with open(p, "w", encoding="utf-8") as f:
        f.write(body)
    return p


STUB_OK = """import sys, time
for i in range(1, 4):
    print("[%d/3] depth=0 docx: 文档%d" % (i, i), flush=True)
    time.sleep(0.05)
    print("  → node=wikcn%d" % i, flush=True)
print("done. copied=3 resumed_skip=0 failures=0", flush=True)
"""

STUB_FAIL = """import sys
print("ERROR: 扫描源知识库失败，已中止", flush=True)
sys.exit(3)
"""

STUB_LONG = """import sys, time
i = 0
while True:
    i += 1
    print("[%d/999] depth=0 docx: 长任务" % i, flush=True)
    time.sleep(0.1)
"""


def wait_done(timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        job = runner.current()
        if job and job.status != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("任务没有在 %.1fs 内结束：%s" % (
        timeout, runner.current().snapshot() if runner.current() else None))


@check("跑完退出 0：状态 succeeded，日志进内存 + 落盘 + 写摘要")
def test_real_run_ok():
    reset()
    job, err = runner.start(_argv=[sys.executable, stub("ok.py", STUB_OK)])
    assert job and not err, err
    done = wait_done()
    assert done.status == "succeeded", done.snapshot()
    assert done.counts["ok"] == 3, done.counts
    assert done.progress == {"done": 3, "total": 3}, done.progress

    lines, _first, last = done.lines_since(0)
    assert last == len(lines), (last, len(lines))
    assert any("done. copied=3" in x["text"] for x in lines)

    assert os.path.exists(done.log_path), "日志没有落盘"
    with open(done.log_path, "r", encoding="utf-8") as f:
        body = f.read()
    assert "done. copied=3" in body, body[-200:]

    snap_json = done.log_path[:-4] + ".json"
    assert os.path.exists(snap_json), "摘要 json 没有写"
    with open(snap_json, "r", encoding="utf-8") as f:
        meta = json.load(f)
    assert meta["status"] == "succeeded" and meta["counts"]["ok"] == 3, meta
    return "3 条成功；日志与摘要都在 %s" % os.path.basename(done.log_path)


@check("非 0 退出码：状态 failed，错误写进快照")
def test_real_run_fail():
    reset()
    job, err = runner.start(_argv=[sys.executable, stub("fail.py", STUB_FAIL)])
    assert job and not err, err
    done = wait_done()
    assert done.status == "failed", done.snapshot()
    assert done.exit_code == 3, done.exit_code
    assert "退出码 3" in (done.error or ""), done.error
    return done.error


@check("运行历史：列出摘要、新的在前，并带上是哪次范围")
def test_history_list():
    reset()
    job, err = runner.start(_argv=[sys.executable, stub("ok_h.py", STUB_OK)])
    assert job and not err, err
    done = wait_done()
    data = runner.history(limit=20)
    ids = [r["id"] for r in data["runs"]]
    assert done.id in ids, (done.id, ids[:5])
    assert ids[0] == done.id, ("最新的不在最前", ids[:3])
    row = data["runs"][0]
    assert row["status"] == "succeeded" and row["counts"]["ok"] == 3, row
    assert row["has_log"] is True and row["roots_count"] == 0, row
    assert data["total"] >= 1, data
    return f"共 {data['total']} 条，最新 {done.id}"


@check("运行日志：解析时间戳，run_id 不合法一律拒绝（防路径穿越）")
def test_history_log():
    reset()
    job, err = runner.start(_argv=[sys.executable, stub("ok_l.py", STUB_OK)])
    assert job and not err, err
    done = wait_done()
    data, err2 = runner.read_log(done.id, tail=50)
    assert not err2, err2
    assert data["total"] >= 3, data["total"]
    for line in data["lines"]:
        assert len(line["ts"]) == 8 and line["ts"][2] == ":", line
        assert line["level"] in ("info", "warn", "err"), line
    assert any("done. copied=3" in l["text"] for l in data["lines"]), data["lines"][-2:]

    bad, e = runner.read_log("../../etc/passwd")
    assert bad is None and "格式" in e, (bad, e)
    missing, e2 = runner.read_log("20260101-000000-abcd")
    assert missing is None and "没有日志" in e2, e2
    return "解析 %d 行；非法 id 与不存在的日志都拦住" % len(data["lines"])


@check("同一时刻只能跑一个：第二次启动直接拒绝")
def test_single_flight():
    reset()
    job, err = runner.start(_argv=[sys.executable, stub("long1.py", STUB_LONG)])
    assert job and not err, err
    time.sleep(0.2)
    job2, err2 = runner.start(_argv=[sys.executable, stub("long2.py", STUB_LONG)])
    assert job2 is None and "在跑" in err2, err2

    ok, msg = runner.stop()
    assert ok, msg
    done = wait_done(timeout=20)
    assert done.status == "stopped", done.snapshot()
    return "第二次被拒；中止后状态 stopped"


@check("中止：先 terminate，进程真的退了，状态 stopped 而不是 failed")
def test_stop_marks_stopped():
    reset()
    job, err = runner.start(_argv=[sys.executable, stub("long3.py", STUB_LONG)])
    assert job and not err, err
    time.sleep(0.5)
    assert job.status == "running"
    ok, msg = runner.stop()
    assert ok, msg
    done = wait_done(timeout=20)
    assert done.status == "stopped", done.snapshot()
    lines, _f, _l = done.lines_since(0)
    assert any("中止" in x["text"] for x in lines), [x["text"] for x in lines[-3:]]
    return "状态 stopped，日志留了中止说明"


@check("没在跑时点中止：给 409 口径的提示，不报「成功」")
def test_stop_when_idle():
    reset()
    ok, msg = runner.stop()
    assert not ok and "没有" in msg, msg
    return msg


@check("演示模式绝不拉起子进程")
def test_demo_never_spawns():
    reset()
    real = runner.subprocess.Popen

    def boom(*a, **kw):
        raise AssertionError("演示模式不该启动真实进程")

    # 先掐掉 lark-cli 那次真实调用（它自己会 spawn），再看演示路径有没有 spawn
    runner.subprocess.Popen = boom
    try:
        with patch(runner.lark, "profile_list", fake_login({})):
            job, err = runner.start(demo=True)
            assert job and not err, err
            assert job.demo and job.command_line().startswith("（演示）"), job.command_line()
            assert job.proc is None, "演示任务竟然有子进程句柄"
            done = wait_done(timeout=30)
        assert done.status == "succeeded", done.snapshot()
        assert done.counts["ok"] > 0, done.counts
    finally:
        runner.subprocess.Popen = real
    return "模拟跑完 %d 篇，未启动任何进程" % done.counts["ok"]


# ---------------------------------------------------------------------------
# 5. HTTP 接口
# ---------------------------------------------------------------------------

_SRV = {}


def http(method, path, token=None, body=None):
    if not _SRV.get("httpd"):
        httpd = server.make_server("127.0.0.1", 0, demo=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _SRV["httpd"] = httpd
        _SRV["port"] = httpd.server_address[1]
        _SRV["token"] = httpd.token
    conn = httpclient.HTTPConnection("127.0.0.1", _SRV["port"], timeout=10)
    headers = {}
    if token is not None:
        headers["X-Console-Token"] = token
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:                              # noqa: BLE001
        data = raw.decode("utf-8", "replace")
    conn.close()
    return resp.status, data


@check("接口层：运行相关接口都要令牌")
def test_http_token_required():
    for path, method in (("/api/run", "GET"), ("/api/run/ready", "GET"),
                         ("/api/run/start", "POST"), ("/api/run/stop", "POST")):
        code, data = http(method, path)
        assert code == 401, (path, code, data)
    return "4 个接口无令牌一律 401"


@check("接口层：开始 → 轮询 → 重复启动 409 → 中止")
def test_http_run_flow():
    reset()
    tok = _SRV.get("token")
    if tok is None:
        http("GET", "/api/run")
        tok = _SRV["token"]

    code, r = http("GET", "/api/run/ready", token=tok)
    # 信封 ok 恒为 True；能不能开跑看 can_run（两者共用 ok 会让「还不能开始」被当成请求失败）
    assert code == 200 and r["ok"] and r["can_run"], r

    code, r = http("POST", "/api/run/start", token=tok, body={})
    assert code == 200 and r["job"]["status"] == "running", r

    code, r2 = http("POST", "/api/run/start", token=tok, body={})
    assert code == 409, (code, r2)

    time.sleep(2.0)                 # 演示脚本前 5 行是准备阶段，约 0.9s 后才出进度
    code, s = http("GET", "/api/run?since=0", token=tok)
    assert code == 200 and s["lines"], s
    assert any("BFS" in x["text"] for x in s["lines"]), [x["text"] for x in s["lines"][:5]]

    code, r3 = http("POST", "/api/run/stop", token=tok, body={})
    assert code == 200, r3

    for _ in range(60):
        time.sleep(0.2)
        code, s = http("GET", "/api/run?since=%d" % s["next"], token=tok)
        if s["job"] and s["job"]["status"] != "running":
            break
    assert s["job"]["status"] in ("stopped", "succeeded"), s["job"]
    return "start/409/stop 全通，最终 %s" % s["job"]["status"]


@check("接口层：事实目录不是 state/ 时禁止开跑（否则账本与页面不一致）")
def test_http_state_dir_guard():
    reset()
    # 必须是非演示服务：演示模式本来就不写任何账本，这条守卫对它不适用
    httpd = server.make_server("127.0.0.1", 0, demo=False)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port, tok = httpd.server_address[1], httpd.token
    old = store.STATE_DIR
    store.set_state_dir(os.path.join(_TMP, "elsewhere"))
    try:
        conn = httpclient.HTTPConnection("127.0.0.1", port, timeout=15)
        conn.request("GET", "/api/run/ready", headers={"X-Console-Token": tok})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        code = resp.status
        conn.close()
    finally:
        store.set_state_dir(old)
        httpd.shutdown()
        httpd.server_close()
    assert code == 200 and data["ok"], data
    assert data["can_run"] is False, data
    assert any("state" in p for p in data["problems"]), data["problems"]
    return data["problems"][-1][:70]


@check("接口层：跑不了时信封 ok 仍为 True，阻断项放在 can_run/problems")
def test_http_ready_blocked():
    reset()
    tok = _SRV.get("token") or (http("GET", "/api/run") or [None, {}])[1].get("token")
    # 演示模式下永远能跑，所以这里直接调 runner 覆盖掉账号来源，验证信封口径
    with patch(runner, "readiness",
               lambda demo=False: {"ok": False, "problems": ["缺少目标端账号"],
                                   "warnings": [], "source": None, "target": None,
                                   "cmd": "", "demo": demo}):
        code, r = http("GET", "/api/run/ready", token=tok)
    assert code == 200, (code, r)
    assert r["ok"] is True, "信封 ok 表示请求成功，不该被业务状态带成 False"
    assert r["can_run"] is False and r["problems"] == ["缺少目标端账号"], r
    return "ok=True / can_run=False / problems 原样回传"


@check("接口层：/api/tree 与 /api/run 互不影响（同一份令牌）")
def test_http_tree_untouched():
    tok = _SRV.get("token")
    code, t = http("GET", "/api/tree", token=tok)
    assert code == 200 and t["ok"], t
    code, r = http("GET", "/api/run", token=tok)
    assert code == 200 and r["ok"], r
    return "tree 与 run 各自正常"


@check("★ 单篇重试：只把这一篇当起点，scope=retry")
def test_start_retry_single_token():
    reset()
    use_demo_state()
    try:
        data = store.load_nodes()
        failed = [t for t, n in data["nodes"].items() if n["status"] == "failed"]
        assert failed, "演示数据里应当有失败节点"
        save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1"))
        box, pat = fake_real_start()
        with pat, patch(runner.lark, "profile_list",
                        fake_login({"src": "valid", "tgt": "valid"})):
            job, err = runner.start(tokens=[failed[0]])
        assert job and not err, err
        assert box["scope"] == "retry", box
        assert box["roots"] == [failed[0]], box
        with open(runner.ROOTS_FILE, encoding="utf-8") as f:
            lines = [x.strip() for x in f if x.strip() and not x.startswith("#")]
        assert lines == [failed[0]], lines
        # 重试也只跑这一篇：不带整库的其它起点
        assert len(lines) == 1, lines
        return "起点只有那一篇"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("接口层：/api/run/retry 只认「失败」节点；成功后状态要能刷新")
def test_http_retry_guard():
    reset()
    use_demo_state()
    try:
        tok = _SRV.get("token") or http("GET", "/api/run")[1].get("token")
        data = store.load_nodes()
        failed = next(t for t, n in data["nodes"].items() if n["status"] == "failed")
        synced = next(t for t, n in data["nodes"].items() if n["status"] == "synced")

        code, e = http("POST", "/api/run/retry", token=tok, body={"token": synced})
        assert code == 400 and "失败" in e["error"], (code, e)
        code, e2 = http("POST", "/api/run/retry", token=tok, body={"token": "nope"})
        assert code == 404, (code, e2)
        code, e3 = http("POST", "/api/run/retry", token=tok, body={})
        assert code == 400, (code, e3)

        code, p = http("POST", "/api/run/retry", token=tok, body={"token": failed})
        assert code == 200 and p["job"]["scope"] == "retry", (code, p)
        assert p["job"]["roots"] == [failed], p["job"]["roots"]

        t0 = time.time()
        while time.time() - t0 < 20:
            job = runner.current()
            if not job or not job.alive():
                break
            time.sleep(0.1)
        return "成功节点 400 / 不存在 404 / 失败节点 200（scope=retry）"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("接口层：/api/runs 要令牌；坏 run_id 给 404 而不是 500")
def test_http_runs():
    tok = _SRV.get("token")
    code, _ = http("GET", "/api/runs")                  # 无令牌
    assert code == 401, code
    code, p = http("GET", "/api/runs?limit=5", token=tok)
    assert code == 200 and p["ok"] and isinstance(p["runs"], list), p
    assert "dir" not in p, "本机路径不该回给前端"
    code, e = http("GET", "/api/runs/..%2F..%2Fetc%2Fpasswd", token=tok)
    assert code == 404, (code, e)
    return f"列表 {len(p['runs'])} 条；穿越路径 404"


# ---------------------------------------------------------------------------
# 5. 清理范围外副本（prune）
# ---------------------------------------------------------------------------

@check("★ finish 先落摘要再改状态（否则「刚跑完打开历史」读到空摘要）")
def test_finish_writes_summary_before_status():
    job = runner.Job([], title="收尾顺序")
    seen = {}
    orig = job._write_summary

    def spy(**kw):
        seen["status_in_memory"] = job.status
        return orig(**kw)

    job._write_summary = spy
    job.finish("succeeded", 0)
    assert seen.get("status_in_memory") == "running", "状态先变了，竞态窗口又回来了"
    assert job.status == "succeeded", job.status
    with open(os.path.join(runner.RUN_DIR, job.id + ".json"), encoding="utf-8") as f:
        data = json.load(f)
    assert data["status"] == "succeeded" and data["exit_code"] == 0, data
    # 重复 finish 不该覆盖第一次的结果（stop 与 worker 同时收尾时会撞上）
    job.finish("failed", 1, error="later")
    assert job.status == "succeeded", job.status
    return "摘要先写盘；重复收尾被忽略"

@check("prune：argv 只带账号与起点，--dry-run / --yes 二选一，且不传 domain")
def test_prune_argv():
    ready = {"source": acc("src", "source", "S1"),
             "target": acc("tgt", "target", "T1"),
             "scope": {"roots": ["D", "A"]}}
    prev = runner._prune_argv(ready, dry_run=True)
    assert "prune" in prev, prev
    assert "--dry-run" in prev and "--yes" not in prev, prev
    # prune 不构造任何 URL，子命令也没有这些参数，传了会直接 argparse 报错
    for bad in ("--source-domain", "--target-domain", "--target-member-id"):
        assert bad not in prev, f"{bad} 不该出现在 prune 的 argv 里"
    assert prev[prev.index("--source-roots") + 1] == "@" + runner.ROOTS_REL, prev
    with open(runner.ROOTS_FILE, encoding="utf-8") as f:
        lines = [x.strip() for x in f if x.strip() and not x.startswith("#")]
    assert lines == ["D", "A"], lines

    real = runner._prune_argv(ready, dry_run=False)
    assert "--yes" in real and "--dry-run" not in real, real

    # 整库范围（scope.roots 为空）时不带起点：此时没有范围外的东西，等于空操作
    noroots = runner._prune_argv({"source": ready["source"], "target": ready["target"],
                                  "scope": {"roots": []}}, dry_run=True)
    assert "--source-roots" not in noroots, noroots
    return "预览/执行只差一个开关；起点走 @清单文件"


@check("接口层：prune 预览在演示数据上能出清单（真的拉子进程跑 --dry-run）")
def test_http_prune_preview():
    reset()
    use_demo_state()
    try:
        tok = _SRV.get("token") or http("GET", "/api/run")[1].get("token")
        code, _ = http("GET", "/api/tree/prune/preview")
        assert code == 401, code
        code, p = http("GET", "/api/tree/prune/preview", token=tok)
        assert code == 200 and p["ok"], (code, p)
        assert p["dry_run"] is True, p
        assert isinstance(p["top"], list) and isinstance(p["outside"], int), p
        assert p["outside"] >= len(p["top"]), p
        assert sys.executable not in (p.get("cmd") or ""), "命令行是给人看的，不该带解释器全路径"
        return f"范围外 {p['outside']} 个（顶层 {len(p['top'])} 个）"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("接口层：prune 真清理走任务队列，跑完进运行历史（演示模式不动目标端）")
def test_http_prune_run():
    reset()
    use_demo_state()
    try:
        tok = _SRV.get("token") or http("GET", "/api/run")[1].get("token")
        code, p = http("POST", "/api/tree/prune", token=tok)
        assert code == 200 and "job" in p, (code, p)
        assert p["job"]["scope"] == "prune", p
        job_id = p["job"]["id"]

        t0 = time.time()
        while time.time() - t0 < 30:
            j = runner.current()
            if not j or not j.alive():
                break
            time.sleep(0.1)
        code, r = http("GET", f"/api/runs/{job_id}", token=tok)
        assert code == 200, (code, r)
        assert r["run"]["status"] == "succeeded", r["run"]
        text = r["lines"] if isinstance(r.get("lines"), str) else json.dumps(r, ensure_ascii=False)
        assert "未做任何改动" in text or "_迁移回收站" in text, text[-300:]

        code, r2 = http("GET", "/api/runs?limit=5", token=tok)
        assert any(x["id"] == job_id for x in r2["runs"]), "清理没进运行历史"
        return f"{job_id} 跑完 succeeded，已在历史里"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("接口层：先跑一次同步、再清理预览，两步不能互相干扰")
def test_http_prune_after_run():
    """真实顺序就是「先同步、发现清多了、再清理」。

    这里固定住两件事：跑完的 job 不该把 _CURRENT 卡住（否则清理报 409），
    跑完留下的 state/run-roots.txt 也不该让预览读错范围。
    """
    reset()
    use_demo_state()
    try:
        save_accounts(acc("src", "source", "S1"), acc("tgt", "target", "T1"))
        tok = _SRV.get("token") or http("GET", "/api/run")[1].get("token")
        code, p = http("POST", "/api/run/start", token=tok, body={"scope": "selected"})
        assert code == 200, (code, p)
        t0 = time.time()
        while time.time() - t0 < 40:
            j = runner.current()
            if not j or not j.alive():
                break
            time.sleep(0.1)
        code, pv = http("GET", "/api/tree/prune/preview", token=tok)
        assert code == 200 and pv["ok"], (code, pv)
        assert pv["outside"] >= 1, pv
        return f"同步结束后预览仍可用（范围外 {pv['outside']} 个）"
    finally:
        store.set_state_dir(os.path.join(ROOT, "state"))


@check("接口层：prune 也受「事实目录必须是 state/」守卫（非演示服务）")
def test_http_prune_state_dir_guard():
    reset()
    httpd = server.make_server("127.0.0.1", 0, demo=False)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port, tok = httpd.server_address[1], httpd.token
    old = store.STATE_DIR
    store.set_state_dir(os.path.join(_TMP, "elsewhere"))
    results = {}
    try:
        for method, path in (("GET", "/api/tree/prune/preview"),
                             ("POST", "/api/tree/prune")):
            conn = httpclient.HTTPConnection("127.0.0.1", port, timeout=15)
            conn.request(method, path, body=b"{}" if method == "POST" else None,
                         headers={"X-Console-Token": tok,
                                  "Content-Type": "application/json"})
            resp = conn.getresponse()
            results[path] = (resp.status, json.loads(resp.read().decode("utf-8")))
            conn.close()
    finally:
        store.set_state_dir(old)
        httpd.shutdown()
        httpd.server_close()
    for path, (code, data) in results.items():
        assert code == 400, (path, code, data)
        assert "账本" in data["error"], data
    return "预览与执行都被拦，错误里写明两边不是同一份账本"


# ---------------------------------------------------------------------------

def main():
    setup_isolation()
    print(f"  临时目录: {_TMP}")
    print()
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
    runner._CURRENT = None
    if _SRV.get("httpd"):
        _SRV["httpd"].shutdown()
        _SRV["httpd"].server_close()
    print()
    print(f"{ok} passed, {fail} failed")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
