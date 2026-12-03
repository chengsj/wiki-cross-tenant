"""控制台 P1（账号与自检）回归测试。

不依赖 pytest，直接跑：
    python tests/test_console.py

重点固定三类容易回归的行为：
  1. App Secret 的流向 —— 只进 stdin，不进 argv / 日志 / 落盘文件 / 响应体
  2. 鉴权三件套 —— 令牌、Host、Origin
  3. 权限矩阵判定 —— 粗粒度 scope 覆盖细粒度，致命/非致命区分
"""
import http.client as httpclient
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "console"))

import accounts          # noqa: E402
import lark              # noqa: E402
import server            # noqa: E402

CHECKS = []
FAKE_SECRET = "s3cr3t-very-sensitive-value-9f2a"
FAKE_APP = "cli_test0000000001"


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------------------
# 隔离：绝不碰真实的 accounts.json / console.log
# ---------------------------------------------------------------------------

_TMP = tempfile.mkdtemp(prefix="console-test-")


def setup_isolation():
    d = os.path.join(_TMP, "console")
    os.makedirs(d, exist_ok=True)
    accounts.CONSOLE_DIR = d
    accounts.ACC_PATH = os.path.join(d, "accounts.json")
    server.LOG_DIR = os.path.join(d, "logs")


def reset_all():
    if os.path.exists(accounts.ACC_PATH):
        os.unlink(accounts.ACC_PATH)
    log = os.path.join(server.LOG_DIR, "console.log")
    if os.path.exists(log):
        os.unlink(log)


def acc_raw():
    if not os.path.exists(accounts.ACC_PATH):
        return ""
    with open(accounts.ACC_PATH, "r", encoding="utf-8") as f:
        return f.read()


def log_raw():
    p = os.path.join(server.LOG_DIR, "console.log")
    if not os.path.exists(p):
        return ""
    with open(p, "r", encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------------------
# 1. Secret 流向
# ---------------------------------------------------------------------------

@check("config_init：secret 进 stdin，不进 argv")
def test_secret_via_stdin():
    captured = {}

    class FakeProc:
        returncode = 0
        stdout = "{}"
        stderr = ""

    real_run = lark.subprocess.run

    def fake_run(argv, **kw):
        captured["argv"] = list(argv)
        captured["input"] = kw.get("input") or ""
        return FakeProc()

    lark.subprocess.run = fake_run
    try:
        ok, err = lark.config_init(FAKE_APP, FAKE_SECRET, name=FAKE_APP)
    finally:
        lark.subprocess.run = real_run

    assert ok, err
    joined = " ".join(captured["argv"])
    assert FAKE_SECRET not in joined, "secret 出现在 argv 里（会被进程列表看到）"
    assert "--app-secret-stdin" in captured["argv"], "没有用 --app-secret-stdin"
    assert FAKE_SECRET in captured["input"], "secret 没有经 stdin 传入"
    assert "--force-init" in captured["argv"], "Agent 环境下会被拒绝，必须带 --force-init"
    return "argv 无 secret；stdin 含 secret；带 --force-init"


@check("config_init：失败时 stderr 里的 secret 被打码")
def test_secret_redacted_in_error():
    class FakeProc:
        returncode = 1
        stdout = ""
        stderr = f'{{"error":{{"message":"invalid secret {FAKE_SECRET}"}}}}'

    real_run = lark.subprocess.run
    lark.subprocess.run = lambda argv, **kw: FakeProc()
    try:
        ok, err = lark.config_init(FAKE_APP, FAKE_SECRET, name=FAKE_APP)
    finally:
        lark.subprocess.run = real_run

    assert not ok
    assert FAKE_SECRET not in err, f"错误信息里泄漏了 secret: {err}"
    assert "invalid secret" in err, "真实报错被吞掉了，应该原样回传"
    return "报错原文保留，secret 替换为 ***"


@check("登录发起：scope 与 profile 正确拼进 argv")
def test_login_start_argv():
    captured = {}

    class FakeProc:
        returncode = 0
        stdout = json.dumps({"device_code": "dc-1",
                             "verification_url": "https://x/y",
                             "expires_in": 600})
        stderr = ""

    real_run = lark.subprocess.run
    lark.subprocess.run = lambda argv, **kw: (captured.setdefault("argv", list(argv)), FakeProc())[1]
    try:
        info, err = lark.auth_login_start("cli_abc", ["a:b", "c:d"])
    finally:
        lark.subprocess.run = real_run

    assert not err, err
    assert info["device_code"] == "dc-1"
    a = captured["argv"]
    assert "--no-wait" in a and "--json" in a
    assert "a:b c:d" in a, f"scope 应该空格拼接成一个参数: {a}"
    return "--no-wait + --json + scope 空格拼接"


@check("二维码：生成后临时 png 立即删除，返回值是 data URL")
def test_qrcode_cleanup():
    created = []

    class FakeProc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kw):
        path = argv[argv.index("-o") + 1]
        created.append(path)
        with open(path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"x" * 40)
        return FakeProc()

    real_run = lark.subprocess.run
    lark.subprocess.run = fake_run
    try:
        url, err = lark.auth_qrcode_data_url("https://x/y")
    finally:
        lark.subprocess.run = real_run

    assert not err, err
    assert url.startswith("data:image/png;base64,"), url[:40]
    assert created and not os.path.exists(created[0]), "临时二维码文件没有删除"
    return "data URL 返回，磁盘无残留"


@check("参数传递：含 & 的 URL 作为单个完整参数，不经 shell")
def test_ampersand_url_not_split():
    """真实授权链接一定含 ?flow_id=..&user_code=..。

    .cmd 会把命令交给 shell 再解析一遍，`&` 就成了命令分隔符 —— `user_code=...`
    被当成第二条命令，二维码生成失败，而且用不含 & 的假链接永远测不出来。
    这条断言固定住「URL 必须原样作为单个 argv 元素」。
    """
    url = ("https://accounts.feishu.cn/oauth/v1/device/verify"
           "?flow_id=ONCNWO7cvbLKOOOOOOOOOOObUnKoHQSO73FxjxEgKeq7&user_code=KJGG-GZFL")
    argv = lark._argv(["auth", "qrcode", url, "-o", "x.png"])
    assert url in argv, "URL 被拆开或转义了，会传给错误的东西"
    joined = " ".join(argv).lower()
    assert "cmd.exe" not in joined and "comspec" not in joined, \
        f"argv 里出现了 shell，& 会被二次解析: {argv}"
    assert not any(a.strip('"') != a for a in argv if url in a), "URL 被额外的引号包裹"
    tail = argv[-4:]
    assert tail[1] == url, f"URL 位置错乱: {tail}"
    return f"argv[0]={os.path.basename(argv[0])}，URL 完整保留"


@check("二维码：含 & 的真实形态链接能真跑通（无 lark-cli 则跳过）")
def test_qrcode_real_amp_url():
    try:
        lark._resolve_cli()
    except lark.LarkCliUnavailable:
        return "跳过：当前环境没有 lark-cli"
    url, err = lark.auth_qrcode_data_url(
        "https://accounts.feishu.cn/oauth/v1/device/verify?flow_id=TEST&user_code=ABCD",
        size=200)
    assert not err, f"含 & 的链接生成失败（参数又被 shell 拆开了）: {err}"
    assert url.startswith("data:image/png;base64,")
    return f"真实链接生成成功，data URL {len(url)} 字符"


# ---------------------------------------------------------------------------
# 2. 账号存储：白名单与不落 secret
# ---------------------------------------------------------------------------

@check("profile 名白名单：拒绝空格/引号/命令分隔符")
def test_profile_whitelist():
    bad = ["a b", "a;b", 'a"b', "a$b", "../etc", "", "a\nb"]
    for v in bad:
        try:
            accounts.validate_profile(v)
        except accounts.AccountError:
            continue
        raise AssertionError(f"应拒绝 profile 名: {v!r}")
    assert accounts.validate_profile("cli_aaf7a1a7a6785bb3")
    return f"{len(bad)} 种非法输入全部拒绝"


@check("accounts.json 里没有 secret 字段")
def test_accounts_file_has_no_secret():
    reset_all()
    accounts.upsert(FAKE_APP, display_name="demo", role="source",
                    space_id="690", domain="a.feishu.cn")
    raw = acc_raw()
    assert FAKE_APP in raw
    assert "secret" not in raw.lower(), f"accounts.json 出现 secret 字段: {raw}"
    assert accounts.cleared_secret_of(FAKE_APP) is None
    return "只存语义字段（角色/显示名/space/域名）"


@check("坏掉的 accounts.json 被备份而不是静默丢弃")
def test_broken_accounts_file():
    reset_all()
    with open(accounts.ACC_PATH, "w", encoding="utf-8") as f:
        f.write("{ 这不是 json")
    data = accounts.load()
    assert data == {"accounts": []}, data
    assert os.path.exists(accounts.ACC_PATH + ".broken"), "坏文件应备份为 .broken"
    return "备份为 .broken，不会让用户以为账号还在"


# ---------------------------------------------------------------------------
# 3. 权限矩阵
# ---------------------------------------------------------------------------

@check("权限矩阵：粗粒度 scope 覆盖细粒度")
def test_scope_coverage():
    real = None
    import preflight
    real = preflight.granted_scopes
    # 只给粗粒度 drive:drive，应该覆盖「协作者增删 / 评论读写 / 权限设置」
    preflight.granted_scopes = lambda p: ({"drive:drive", "wiki:wiki"}, "", "")
    try:
        rep = accounts.scope_report("cli_x", "source")
    finally:
        preflight.granted_scopes = real

    by_cap = {r["capability"]: r for r in rep["rows"]}
    for cap in ("添加协作者（跨租户 copy 强依赖）", "移除协作者（copy 完后清理）"):
        assert by_cap[cap]["ok"], f"{cap} 应被 drive:drive 覆盖"
    assert rep["missing_fatal"], "应当仍有缺失项（如 sheets 写权限）"
    assert rep["granted"] < rep["total"]
    return f"{rep['granted']}/{rep['total']} 就绪，粗粒度正确覆盖"


@check("权限矩阵：目标端不检查「添加协作者」")
def test_scope_target_skips_collaborator():
    import preflight
    src = {c for c, _s, _f, _side in preflight.scoped_requirements(False)}
    tgt = {c for c, _s, _f, _side in preflight.scoped_requirements(True)}
    assert any("协作者" in c for c in src), "源端应检查协作者"
    assert not any("添加协作者" in c for c in tgt), "目标端不该检查添加协作者"
    assert len(tgt) < len(src)
    return f"源端 {len(src)} 条 / 目标端 {len(tgt)} 条"


# ---------------------------------------------------------------------------
# 4. HTTP：鉴权三件套
# ---------------------------------------------------------------------------

_SRV = {}


def start_server():
    if _SRV.get("httpd"):
        return _SRV["httpd"]
    httpd = server.make_server("127.0.0.1", 0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    _SRV["httpd"] = httpd
    _SRV["port"] = httpd.server_address[1]
    _SRV["token"] = httpd.token
    return httpd


def http(method, path, token=None, body=None, host=None, origin=None):
    start_server()
    conn = httpclient.HTTPConnection("127.0.0.1", _SRV["port"], timeout=10)
    headers = {}
    if token is not None:
        headers["X-Console-Token"] = token
    if host is not None:
        headers["Host"] = host
    if origin is not None:
        headers["Origin"] = origin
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


@check("HTTP：无令牌 → 401")
def test_no_token():
    code, data = http("GET", "/api/state")
    assert code == 401, (code, data)
    assert "令牌" in data["error"]
    return "401 + 可读提示"


@check("HTTP：错误令牌 → 401")
def test_wrong_token():
    code, data = http("GET", "/api/state", token="x" * 20)
    assert code == 401, (code, data)
    return "假令牌被拒"


@check("HTTP：Host 不是回环地址 → 403（挡 DNS rebinding）")
def test_bad_host():
    start_server()
    code, data = http("GET", "/api/state", token=_SRV["token"], host="evil.example.com:80")
    assert code == 403, (code, data)
    return "Host=evil.example.com 被拒"


@check("HTTP：Origin 不是回环 → 403")
def test_bad_origin():
    start_server()
    code, data = http("GET", "/api/state", token=_SRV["token"], origin="https://evil.example.com")
    assert code == 403, (code, data)
    return "跨站 Origin 被拒"


@check("HTTP：正常令牌 → 200 且返回结构完整")
def test_state_ok():
    start_server()
    code, data = http("GET", "/api/state", token=_SRV["token"])
    assert code == 200, (code, data)
    for k in ("accounts", "orphans", "cli", "roles", "acc_path"):
        assert k in data, f"缺字段 {k}"
    return f"cli.ok={data['cli']['ok']} version={data['cli']['version']!r}"


@check("HTTP：静态资源路径穿越被拒")
def test_static_traversal():
    start_server()
    for p in ("/static/../server.py", "/static/..%2f..%2fetc/passwd"):
        code, _ = http("GET", p, token=_SRV["token"])
        assert code in (400, 404), (p, code)
    return ".. 路径 400/404"


@check("HTTP：首页注入令牌，不用令牌访问则注入空串")
def test_index_token():
    start_server()
    code, html = http("GET", f"/?t={_SRV['token']}")
    assert code == 200
    assert _SRV["token"] in html, "有效令牌应注入页面"
    code2, html2 = http("GET", "/?t=bogus")
    assert code2 == 200
    assert "content=\"\"" in html2 or 'content=""' in html2, "无效令牌应注入空串"


@check("版本号单一来源：页脚渲染出的就是 server.VERSION")
def test_version_single_source():
    start_server()
    code, html = http("GET", f"/?t={_SRV['token']}")
    assert code == 200, code
    assert "{{CONSOLE_VERSION}}" not in html, "占位符没被替换"
    assert f"v{server.VERSION}" in html, f"页脚没有 v{server.VERSION}"
    # /api/run 也带上，排查时 curl 一下就知道对方跑的是哪个版本
    code2, data = http("GET", "/api/run", token=_SRV["token"])
    assert code2 == 200 and data.get("version") == server.VERSION, (code2, data)
    return f"v{server.VERSION}（页面 + 接口一致）"
    return "有效注入 / 无效置空"


# ---------------------------------------------------------------------------
# 5. HTTP：添加账号的完整链路（含幽灵条目检测）
# ---------------------------------------------------------------------------

@check("POST /api/accounts：成功路径写入并回读校验")
def test_create_account_ok():
    reset_all()
    real_init = lark.config_init
    real_prof = lark.profile_list
    lark.config_init = lambda *a, **kw: (True, "")
    lark.profile_list = lambda timeout=25: ([{"name": FAKE_APP, "appId": FAKE_APP,
                                             "brand": "feishu", "tokenStatus": "none"}], "")
    try:
        start_server()
        code, data = http("POST", "/api/accounts", token=_SRV["token"],
                          body={"app_id": FAKE_APP, "secret": FAKE_SECRET,
                                "display_name": "demo", "role": "source"})
        code2, data2 = http("GET", "/api/state", token=_SRV["token"])
    finally:
        lark.config_init = real_init
        lark.profile_list = real_prof

    assert code == 200, (code, data)
    assert data["ok"] and data["account"]["profile"] == FAKE_APP
    assert FAKE_SECRET not in json.dumps(data, ensure_ascii=False), "响应体泄漏 secret"
    assert FAKE_SECRET not in acc_raw(), "accounts.json 泄漏 secret"
    assert FAKE_SECRET not in log_raw(), "审计日志泄漏 secret"
    assert any(a["profile"] == FAKE_APP for a in data2["accounts"])
    return "写入成功；响应/落盘/日志均无 secret"


@check("POST /api/accounts：config init 成功但回读没有 → 报幽灵条目")
def test_create_account_ghost():
    reset_all()
    real_init = lark.config_init
    real_prof = lark.profile_list
    lark.config_init = lambda *a, **kw: (True, "")
    lark.profile_list = lambda timeout=25: ([], "")      # 回读为空
    try:
        start_server()
        code, data = http("POST", "/api/accounts", token=_SRV["token"],
                          body={"app_id": FAKE_APP, "secret": FAKE_SECRET})
    finally:
        lark.config_init = real_init
        lark.profile_list = real_prof

    assert code == 500, (code, data)
    assert data.get("stage") == "verify", data
    assert acc_raw() == "", "幽灵条目不该写入 accounts.json"
    return "拒绝入库，stage=verify"


@check("POST /api/accounts：config init 失败 → 原样回显报错，且不入库")
def test_create_account_fail():
    reset_all()
    real_init = lark.config_init
    lark.config_init = lambda *a, **kw: (False, "App ID 或 App Secret 不正确")
    try:
        start_server()
        code, data = http("POST", "/api/accounts", token=_SRV["token"],
                          body={"app_id": FAKE_APP, "secret": FAKE_SECRET})
    finally:
        lark.config_init = real_init

    assert code == 400, (code, data)
    assert "App Secret 不正确" in data["error"], data
    assert data.get("stage") == "config_init"
    assert acc_raw() == ""
    return "报错原文回显，未落盘"


@check("审计日志只记字段名，不记值")
def test_audit_no_values():
    log = log_raw()
    assert "POST /api/accounts" in log, "没有记录操作"
    assert "keys=" in log, "应记录字段名"
    assert FAKE_SECRET not in log
    assert "demo" not in log or "display_name" in log, "不该记录字段值"
    return "记录了 app_id / keys，没有 secret 与显示名"


# ---------------------------------------------------------------------------
# 6. 登录状态机
# ---------------------------------------------------------------------------

@check("登录状态：超过有效期自动判 expired")
def test_login_state_expired():
    lark.login_reset("cli_exp")
    lark._LOGIN["cli_exp"] = {"status": "pending", "device_code": "d",
                              "expires_at": 1, "error": "", "started_at": 0}
    st = lark.login_state("cli_exp")
    assert st["status"] == "expired", st
    assert "重新" in st["error"]
    assert "device_code" not in st, "不该把 device_code 回给前端"
    lark.login_reset("cli_exp")
    return "过期自动翻转；device_code 不外泄"


@check("登录状态：未知 profile 返回 idle 而不是报错")
def test_login_state_idle():
    lark.login_reset("cli_nobody")
    assert lark.login_state("cli_nobody") == {"status": "idle"}
    return "idle 兜底"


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
    if _SRV.get("httpd"):
        _SRV["httpd"].shutdown()
        _SRV["httpd"].server_close()
    print()
    print(f"{ok} passed, {fail} failed")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
