"""lark-cli 子进程封装（控制台专用）。

与 common.lark_cli 的分工：
  - common.lark_cli / common.api  面向「迁移业务」（带重试、错误码分类）
  - 本模块                        面向「账号管理」（config / auth / profile 子命令）

四条硬约定（均由 tests/test_console.py 断言）：

1. **App Secret 只走 stdin**，永不进 argv —— argv 在进程列表里对同机其他用户可见。
2. **Secret 永不进返回值、日志、异常字符串** —— 所有出口统一过 _redact()。
3. **不读 secret** —— lark-cli 把 secret 存在系统安全存储里，config.json 只有引用，
   本模块不尝试取回它（也取不到）。
4. **失败原样回传** —— 界面要能看到 lark-cli 的真实报错，不做「配置失败」式模糊提示。
"""

import base64
import json
import os
import shutil
import subprocess
import tempfile
import time

# ---------------------------------------------------------------------------
# 可执行文件定位
# ---------------------------------------------------------------------------

_CLI_NAME = "lark-cli"

# 常见安装位置兜底（PATH 未配置时仍能工作）
_FALLBACK_PATHS = [
    os.path.expanduser("~/.workbuddy/binaries/node/cli-connector-packages/lark-cli.cmd"),
    os.path.expanduser("~/.workbuddy/binaries/node/cli-connector-packages/lark-cli"),
    "/usr/local/bin/lark-cli",
    "/opt/homebrew/bin/lark-cli",
]

_cli_cache = None


class LarkCliUnavailable(RuntimeError):
    """找不到 lark-cli 可执行文件。"""


def _resolve_cli():
    """返回 lark-cli 的绝对路径。找不到则抛 LarkCliUnavailable。"""
    global _cli_cache
    if _cli_cache and os.path.exists(_cli_cache):
        return _cli_cache

    env = os.environ.get("LARK_CLI", "").strip()
    if env and os.path.exists(env):
        _cli_cache = env
        return _cli_cache

    found = shutil.which(_CLI_NAME)
    if found:
        _cli_cache = found
        return _cli_cache

    for p in _FALLBACK_PATHS:
        if os.path.exists(p):
            _cli_cache = p
            return _cli_cache

    raise LarkCliUnavailable(
        "找不到 lark-cli。请确认已安装，或设置环境变量 LARK_CLI 指向可执行文件。"
    )


def ensure_path():
    """把 lark-cli 所在目录补进 PATH。

    common.lark_cli 用 shutil.which 找它，控制台起服务时 PATH 里可能没有这个目录
    （例如从桌面快捷方式启动）。补一次，后续 common.api 才能正常工作。
    """
    try:
        cli = _resolve_cli()
    except LarkCliUnavailable:
        return False
    d = os.path.dirname(cli)
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if d not in parts:
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    return True


def cli_version():
    """只要版本号本身。lark-cli 输出是「lark-cli version 1.0.100」，
    调用方（页面徽标）已经写了 lark-cli 前缀，原样透出会显示成
    「lark-cli lark-cli version 1.0.100」。"""
    try:
        r = _run(["--version"], timeout=15)
        line = (r.out or r.err or "").strip().splitlines()[0][:80] if (r.out or r.err) else ""
        for prefix in ("lark-cli version ", "lark-cli v", "lark-cli "):
            if line.lower().startswith(prefix.strip().lower()):
                line = line[len(prefix.strip()):].strip()
                break
        return line
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 统一执行
# ---------------------------------------------------------------------------

class CliResult:
    """一次子进程调用的结果。不做异常化——调用方需要「原样回显 stderr」。"""

    __slots__ = ("rc", "out", "err", "timed_out")

    def __init__(self, rc, out="", err="", timed_out=False):
        self.rc = rc
        self.out = out or ""
        self.err = err or ""
        self.timed_out = timed_out

    @property
    def ok(self):
        return self.rc == 0 and not self.timed_out

    def json(self):
        """从 stdout 里取 JSON。取不到返回 None。

        lark-cli 有些子命令会先打一行人类可读文本再吐 JSON（如 config show
        末尾还有 `Config file path:`），所以不能直接 json.loads。
        """
        text = self.out.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            pass
        for opener, closer in (("[", "]"), ("{", "}")):
            start = text.find(opener)
            if start < 0:
                continue
            end = text.rfind(closer)
            if end <= start:
                continue
            try:
                return json.loads(text[start:end + 1])
            except (json.JSONDecodeError, ValueError):
                continue
        return None

    def error_text(self):
        """给用户看的一句话错误。优先用 CLI 自己说的。"""
        if self.timed_out:
            return "命令超时（lark-cli 无响应）"
        data = self.json()
        if isinstance(data, dict):
            e = data.get("error")
            if isinstance(e, dict) and e.get("message"):
                return str(e["message"])
            if isinstance(e, str) and e:
                return e
            if data.get("msg"):
                return str(data["msg"])
        text = (self.err or self.out or "").strip()
        if not text:
            return f"lark-cli 退出码 {self.rc}，无输出"
        return text.splitlines()[0][:400]


def _node_entry(cli):
    r"""若 cli 是 .cmd/.bat，返回可绕开 shell 的 (node_exe, run_js)，否则 None。

    为什么必须绕：.cmd 会把整条命令交给 cmd.exe 再解析一遍，而 cmd 把 `&`、`|`、
    `^` 当元字符。真实授权链接一定是
        https://accounts.feishu.cn/oauth/v1/device/verify?flow_id=xxx&user_code=yyy
    那个 `&` 会把 `user_code=...` 切成第二条命令，表现是「二维码生成失败」，
    而且只在真实链接上复现 —— 用不含 & 的假链接测试永远测不出来。

    实测结论（2026-11-27）：
      · subprocess 直接传 .cmd 完整路径：参数仍被 shell 二次解析，`&` 照坏
      · 自己套 ComSpec：同样坏
      · 直接调 `node run.js ...`：argv 数组直达进程，无 shell，稳定
    .cmd 的内容本来就是 `node "%dp0%\node_modules\@larksuite\cli\scripts\run.js" %*`，
    所以这个替换是等价的，不改变任何行为。
    """
    if not cli.lower().endswith((".cmd", ".bat")):
        return None
    base = os.path.dirname(cli)
    run_js = os.path.join(base, "node_modules", "@larksuite", "cli", "scripts", "run.js")
    if not os.path.exists(run_js):
        return None
    for cand in (os.path.join(base, "node.exe"), shutil.which("node"),
                 shutil.which("node.exe")):
        if cand and os.path.exists(cand):
            return cand, run_js
    return None


def _argv(args):
    """把 [子命令...] 变成可执行的 argv。"""
    cli = _resolve_cli()
    ne = _node_entry(cli)
    if ne:
        node, run_js = ne
        return [node, run_js] + list(args)
    return [cli] + list(args)


def _run(args, stdin_text=None, timeout=90, extra_env=None):
    """执行一条 lark-cli 命令。永不抛异常（找不到 CLI 除外），失败体现在 rc 上。"""
    argv = _argv(args)
    env = dict(os.environ)
    env.setdefault("LARK_NO_TELEMETRY", "1")
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.run(
            argv,
            input=stdin_text if stdin_text is not None else "",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return CliResult(-1, "", "", timed_out=True)
    except FileNotFoundError:
        raise LarkCliUnavailable("lark-cli 无法执行（文件不存在）")
    except OSError as e:
        return CliResult(-1, "", f"无法执行 lark-cli: {e}")
    _debug_dump(args, argv, proc)
    return CliResult(proc.returncode, proc.stdout, proc.stderr)


def _debug_dump(args, argv, proc):
    """排障用：设 LARK_DEBUG_LOG=<文件> 时把每次调用的真实 argv 与输出追加进去。

    只在环境变量存在时写，默认不产生任何副作用；用来回答「界面上只看到
    退出码 5、没有任何输出」这类问题 —— 猜测没用，argv 和 stderr 才是证据。
    """
    path = os.environ.get("LARK_DEBUG_LOG", "").strip()
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "args": list(args), "argv": argv, "rc": proc.returncode,
                "cwd": os.getcwd(),
                "out": (proc.stdout or "")[:400],
                "err": (proc.stderr or "")[:400],
            }, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _redact(text, *secrets):
    """把 secret 原文从文本里抹掉。所有对外出口都要过一遍。"""
    if not text:
        return text or ""
    out = text
    for s in secrets:
        if s and len(s) >= 4:
            out = out.replace(s, "***")
    return out


# ---------------------------------------------------------------------------
# 账号与登录态
# ---------------------------------------------------------------------------

def profile_list(timeout=25):
    """返回 (list, err)。

    每项 {name, appId, brand, active, effective, effectiveSource, user, tokenStatus}
    —— 一次调用就拿到账号 + 登录用户 + token 状态，比读 config.json 再 join 更稳
    （config.json 里根本没有 name 字段）。
    """
    r = _run(["profile", "list"], timeout=timeout)
    if not r.ok:
        return [], r.error_text()
    data = r.json()
    if isinstance(data, list):
        return data, ""
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"], ""
    return [], "profile list 返回格式无法解析"


def auth_list(timeout=25):
    """返回 (list, err)。每项 {appId, tokenStatus, userName, userOpenId}。"""
    r = _run(["auth", "list", "--json"], timeout=timeout)
    if not r.ok:
        return [], r.error_text()
    data = r.json()
    if isinstance(data, list):
        return data, ""
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"], ""
    return [], "auth list 返回格式无法解析"


def auth_status(profile, timeout=25):
    """返回归一化后的 dict：{appId, brand, scope, userOpenId, tokenStatus, userName}。

    lark-cli >= 1.0.100 把用户信息放进了 identities.user，旧版是顶层平铺。
    两版都认，调用方只管这四个字段。
    """
    r = _run(["auth", "status", "--profile", profile], timeout=timeout)
    if not r.ok:
        return None, r.error_text()
    raw = r.json()
    if not isinstance(raw, dict):
        return None, "auth status 返回格式无法解析"
    ids = raw.get("identities")
    user = ids.get("user") if isinstance(ids, dict) else None
    user = user if isinstance(user, dict) else {}
    return {
        "appId": raw.get("appId") or "",
        "brand": raw.get("brand") or "",
        "scope": raw.get("scope") or user.get("scope") or "",
        "userOpenId": raw.get("userOpenId") or user.get("openId") or "",
        "tokenStatus": raw.get("tokenStatus") or user.get("tokenStatus") or "",
        "userName": raw.get("userName") or user.get("userName") or "",
    }, ""


def auth_check(profile, scopes, timeout=25):
    """返回 (dict|None, err)。{"granted": [...], "missing": [...], "ok": bool}。

    注意：这是按 scope 字面逐条判断，不认「粗粒度 scope 覆盖细粒度」的关系。
    权限自检表格走 common.py 的 SCOPE_REQUIREMENTS 矩阵，这里只作为交叉验证。
    """
    scope_arg = " ".join(scopes) if isinstance(scopes, (list, tuple, set)) else str(scopes)
    r = _run(["auth", "check", "--profile", profile, "--scope", scope_arg, "--json"],
             timeout=timeout)
    if not r.ok:
        return None, r.error_text()
    data = r.json()
    if isinstance(data, dict):
        return data, ""
    return None, "auth check 返回格式无法解析"


def config_init(app_id, secret, name="", brand="feishu", timeout=120):
    """建/更新一个 profile。返回 (ok, err)。

    secret 只经 stdin 进入子进程（--app-secret-stdin），不进 argv。
    失败时把 stderr 原文（抹掉 secret 后）回传，供界面原样展示。
    """
    if not app_id or not secret:
        return False, "App ID 与 App Secret 都不能为空"

    args = ["config", "init", "--app-id", app_id,
            "--app-secret-stdin", "--brand", brand]
    # name 缺省用 appId：现有 profile 的 name 就等于 appId，保持一致，
    # 免得出现「profile list 里叫 A、accounts.json 里叫 B」的两套名字。
    args += ["--name", name or app_id]
    # 在 Agent 环境（OPENCLAW_HOME / HERMES_HOME）里 config init 默认拒绝执行。
    # 控制台是用户明确要建独立 app 的场景，加 --force-init 放行。
    args += ["--force-init"]

    r = _run(args, stdin_text=secret + "\n", timeout=timeout)
    if r.ok:
        return True, ""
    msg = _redact(r.error_text(), secret)
    if r.timed_out:
        msg = "config init 超时。若该 App 需要浏览器内完成初始化，请改用命令行执行一次。"
    return False, msg


def auth_login_start(profile, scopes, timeout=60):
    """发起 Device Flow，立刻返回。返回 (dict|None, err)。

    dict: {device_code, verification_url, expires_in}
    """
    scope_arg = " ".join(scopes) if isinstance(scopes, (list, tuple, set)) else str(scopes)
    r = _run(["auth", "login", "--profile", profile,
              "--scope", scope_arg, "--no-wait", "--json"], timeout=timeout)
    if not r.ok:
        return None, r.error_text()
    data = r.json()
    if not isinstance(data, dict) or not data.get("device_code"):
        return None, "登录发起失败：未返回 device_code"
    return data, ""


def auth_login_complete(profile, device_code, timeout=700):
    """用 device_code 完成授权。**这是阻塞调用**，必须在后台线程里跑。

    返回 (ok, err)。用户未在有效期内扫码 → 超时或返回错误。
    """
    r = _run(["auth", "login", "--profile", profile,
              "--device-code", device_code, "--json"], timeout=timeout)
    if r.ok:
        return True, ""
    return False, r.error_text()


def auth_logout(profile, timeout=40):
    """登出（只清该 profile 的 token，不动 app 配置）。返回 (ok, err)。"""
    r = _run(["auth", "logout", "--profile", profile], timeout=timeout)
    if r.ok:
        return True, ""
    return False, r.error_text()


def auth_qrcode_data_url(url, size=240, timeout=40):
    """把授权链接转成 base64 PNG data URL。返回 (data_url, err)。

    走 data URL 而不是 /api/qrcode 图片路由，有两个原因：
      1. <img> 标签没法带 X-Console-Token 头，图片路由会绕开鉴权
      2. 免掉「临时 png 文件何时删」的生命周期管理（生成即读、读完即删）
    """
    if not url:
        return "", "缺少 verification_url"
    fd, path = tempfile.mkstemp(prefix="qr-", suffix=".png")
    os.close(fd)
    try:
        r = _run(["auth", "qrcode", url, "-o", path, "--size", str(size)],
                 timeout=timeout)
        if not r.ok or not os.path.exists(path):
            return "", r.error_text() or "二维码生成失败"
        with open(path, "rb") as f:
            raw = f.read()
        if not raw:
            return "", "二维码文件为空"
        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii"), ""
    finally:
        # 设计约定：二维码文件不在磁盘留存
        try:
            os.unlink(path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 后台登录任务（--device-code 阻塞，必须离开请求线程）
# ---------------------------------------------------------------------------

_LOGIN = {}
"""profile -> {
    status: pending|authorized|expired|denied|error,
    device_code, verification_url, expires_at, error, started_at
}"""


def login_state(profile):
    st = _LOGIN.get(profile)
    if not st:
        return {"status": "idle"}
    out = {k: v for k, v in st.items() if k != "device_code"}
    if st.get("status") == "pending" and time.time() > st.get("expires_at", 0):
        st["status"] = "expired"
        out["status"] = "expired"
        out["error"] = "二维码已过期，请重新点击登录"
    return out


def login_begin(profile, scopes):
    """发起登录并在后台线程里等待授权。返回 (dict, err)，dict 可直接回给前端。"""
    info, err = auth_login_start(profile, scopes)
    if err:
        _LOGIN[profile] = {"status": "error", "error": err,
                           "started_at": time.time(), "expires_at": 0}
        return None, err

    qr, qr_err = auth_qrcode_data_url(info.get("verification_url") or "")
    expires_in = int(info.get("expires_in") or 600)
    state = {
        "status": "pending",
        "device_code": info["device_code"],
        "verification_url": info.get("verification_url") or "",
        "expires_at": time.time() + expires_in,
        "expires_in": expires_in,
        "error": "" if qr else (qr_err or "二维码生成失败，可直接打开链接授权"),
        "started_at": time.time(),
    }
    _LOGIN[profile] = state

    import threading

    def _worker():
        ok, err2 = auth_login_complete(profile, info["device_code"],
                                       timeout=expires_in + 60)
        cur = _LOGIN.get(profile) or {}
        # 期间用户重新点了一次登录：这次结果作废，不要覆盖新一轮状态
        if cur.get("device_code") != info["device_code"]:
            return
        if ok:
            cur["status"] = "authorized"
            cur["error"] = ""
        else:
            low = (err2 or "").lower()
            if any(k in low for k in ("expire", "timeout", "timed out", "已过期")):
                cur["status"] = "expired"
            elif any(k in low for k in ("denied", "deny", "拒绝", "cancel")):
                cur["status"] = "denied"
            else:
                cur["status"] = "error"
            cur["error"] = err2 or "授权未完成"
        _LOGIN[profile] = cur

    t = threading.Thread(target=_worker, name=f"login-{profile}", daemon=True)
    t.start()

    return {
        "status": "pending",
        "verification_url": state["verification_url"],
        "expires_in": expires_in,
        "qr_data_url": qr,
        "warning": state["error"],
    }, ""


def login_reset(profile):
    """丢弃某 profile 的内存登录状态（登出或重新发起时调用）。"""
    _LOGIN.pop(profile, None)
