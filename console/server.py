"""控制台 HTTP 服务。

安全模型（三道，缺一不可）：

  1. 只听 127.0.0.1      —— 局域网访问不到
  2. Host / Origin 校验   —— 挡 DNS rebinding：只有当请求确实指向 127.0.0.1 时才响应
  3. 启动令牌（X-Console-Token）
                         —— 挡「本机其他进程 / 恶意网页往 127.0.0.1:8765 发 POST」。
                            刻意不用 cookie：cookie 会被浏览器自动携带，正好绕过这层。

这个进程会经手 App Secret，所以还有一条铁律：
**请求体里的 secret 只进子进程 stdin，不进日志、不进返回值、不进任何落盘文件。**
审计日志只记 body 的字段名，不记值（tests/test_console.py 有断言）。
"""

import json
import hmac
import os
import re
import secrets
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, unquote

try:                                   # 以包方式导入：from console import server
    from . import accounts, lark, runner, store
except ImportError:                    # console/ 已在 sys.path 上（sync-console.py 的做法）
    import accounts
    import lark
    import runner
    import store

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(ROOT, "console", "static")
LOG_DIR = os.path.join(ROOT, "console", "logs")

# 版本只在这里定义一次：页脚、Server 头、/api/meta 都取它，避免三处各写一个数
VERSION = "1.0"

MAX_BODY = 256 * 1024          # 表单最多 256KB，超过直接断
_REQUEST_ID = 0


# ---------------------------------------------------------------------------
# 审计日志：只记「做了什么」，绝不记「值是什么」
# ---------------------------------------------------------------------------

_log_lock = threading.Lock()


def audit(msg):
    os.makedirs(LOG_DIR, exist_ok=True)
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}"
    with _log_lock:
        try:
            with open(os.path.join(LOG_DIR, "console.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def _body_keys(body):
    """只取字段名，供审计日志使用。"""
    if not isinstance(body, dict):
        return ""
    return ",".join(sorted(body.keys()))


# ---------------------------------------------------------------------------
# 服务器
# ---------------------------------------------------------------------------

class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, token, demo=False):
        super().__init__(addr, ConsoleHandler)
        self.token = token
        self.demo = demo
        self.port = self.server_address[1]
        self.started_at = time.time()


# ---------------------------------------------------------------------------
# 请求处理
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{8,128}$")


class ConsoleHandler(BaseHTTPRequestHandler):
    server_version = "wiki-console/" + VERSION
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ---- 日志：屏蔽掉默认的 stderr access log，改写审计日志 ----

    def log_message(self, fmt, *args):        # noqa: A003
        return

    def log_request(self, code="-", size="-"):
        return

    # ---- 基础工具 ----

    @property
    def ctoken(self):
        return getattr(self.server, "token", "")

    def _hostname(self):
        host = self.headers.get("Host") or ""
        if not host:
            return ""
        if host.startswith("["):                       # [::1]:8765
            end = host.find("]")
            return host[1:end] if end > 0 else host
        return host.split(":")[0]

    def _origin_allowed(self):
        """Host 必须是回环地址；带 Origin 时也必须是回环。"""
        if self._hostname() not in ("127.0.0.1", "localhost", "::1", ""):
            return False
        origin = self.headers.get("Origin")
        if not origin:
            return True                                # curl / 命令行客户端
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        return parts.scheme in ("http", "https") and parts.hostname in (
            "127.0.0.1", "localhost", "::1")

    def _token_ok(self):
        got = self.headers.get("X-Console-Token") or ""
        if not got:
            return False
        return hmac.compare_digest(got, self.ctoken)

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = body or b""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, code, obj):
        self._send(code, obj)

    def _err(self, code, msg, **kw):
        payload = {"ok": False, "error": msg}
        payload.update(kw)
        self._json(code, payload)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Content-Length 非法")
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    # ---- 分发 ----

    def do_GET(self):                              # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self):                             # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self):                             # noqa: N802
        self._dispatch("POST")

    def do_PATCH(self):                            # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self):                           # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method):
        parsed = urlsplit(self.path)
        path = parsed.path
        try:
            if not self._origin_allowed():
                audit(f"BLOCK host={self.headers.get('Host')} origin={self.headers.get('Origin')} {method} {path}")
                self._err(403, "只接受来自 127.0.0.1 / localhost 的请求")
                return

            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return
            if path in ("/", "/index.html"):
                self._serve_index(parse_qs(parsed.query))
                return
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            if not path.startswith("/api/"):
                self._err(404, "not found")
                return

            if not self._token_ok():
                audit(f"DENY  no-token {method} {path}")
                self._err(401, "缺少或无效的启动令牌。请用 python sync-console.py 启动，"
                               "并打开它打印的那个带 ?t= 的地址。")
                return

            self._route_api(method, path, parse_qs(parsed.query))
        except ValueError as e:
            self._err(400, str(e))
        except lark.LarkCliUnavailable as e:
            self._err(503, str(e))
        except accounts.AccountError as e:
            self._err(400, str(e))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:                     # noqa: BLE001
            audit(f"ERROR {method} {path}: {type(e).__name__}: {e}")
            traceback.print_exc()
            self._err(500, f"内部错误：{type(e).__name__}: {e}")

    # ---- 静态资源 ----

    def _serve_index(self, query):
        """首页。令牌从 URL 的 ?t= 读，由前端存进 sessionStorage。

        index.html 本身不含任何数据，所以这里不做令牌校验；
        真正的防护在后面所有 /api/* 上。
        """
        token = (query.get("t") or [""])[0]
        valid = bool(token) and hmac.compare_digest(token, self.ctoken)
        try:
            with open(os.path.join(STATIC_DIR, "index.html"), "r", encoding="utf-8") as f:
                html = f.read()
        except OSError as e:
            self._err(500, f"读取页面失败：{e}")
            return
        html = html.replace("{{CONSOLE_TOKEN_BOOTSTRAP}}", token if valid else "")
        html = html.replace("{{CONSOLE_VERSION}}", VERSION)
        self._send(200, html, "text/html; charset=utf-8",
                   extra={
                       "Referrer-Policy": "no-referrer",
                       "X-Frame-Options": "DENY",
                       "Content-Security-Policy":
                           "default-src 'none'; img-src data:; style-src 'self' 'unsafe-inline'; "
                           "script-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'; "
                           "form-action 'none'; frame-ancestors 'none'",
                   })

    def _serve_static(self, rel):
        rel = rel.replace("\\", "/").lstrip("/")
        if ".." in rel.split("/") or rel.startswith("/"):
            self._err(400, "非法路径")
            return
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not full.startswith(os.path.normpath(STATIC_DIR) + os.sep):
            self._err(400, "非法路径")
            return
        ctype = {
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".png": "image/png",
            ".svg": "image/svg+xml",
        }.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        try:
            with open(full, "rb") as f:
                self._send(200, f.read(), ctype)
        except OSError:
            self._err(404, "not found")

    # ---- API 路由 ----

    def _route_api(self, method, path, query):
        global _REQUEST_ID

        if path == "/api/state" and method in ("GET", "HEAD"):
            data = accounts.build_state()
            data["ok"] = True
            data["port"] = self.server.port
            data["demo"] = bool(getattr(self.server, "demo", False))
            self._json(200, data)
            return

        if path == "/api/accounts" and method == "POST":
            self._create_account()
            return

        m = re.match(r"^/api/accounts/([^/]+)(?:/([a-z\-]+))?$", path)
        if m:
            profile = unquote(m.group(1))
            action = m.group(2) or ""
            if not action:
                if method == "PATCH":
                    self._patch_account(profile)
                    return
                if method == "DELETE":
                    self._delete_account(profile)
                    return
            elif action == "login" and method == "POST":
                self._login(profile, only_missing=False)
                return
            elif action == "login-missing" and method == "POST":
                self._login(profile, only_missing=True)
                return
            elif action == "login-status" and method in ("GET", "HEAD"):
                self._json(200, {"ok": True, **lark.login_state(profile)})
                return
            elif action == "logout" and method == "POST":
                self._logout(profile)
                return
            elif action == "scopes" and method in ("GET", "HEAD"):
                self._scopes(profile)
                return

        if path == "/api/probe-member-id" and method == "POST":
            self._probe_member_id()
            return

        if path == "/api/tree" and method in ("GET", "HEAD"):
            self._tree(query)
            return
        if path == "/api/tree/select" and method == "POST":
            self._tree_select()
            return
        if path == "/api/tree/skip" and method == "POST":
            self._tree_skip()
            return
        if path == "/api/tree/refresh" and method == "POST":
            self._tree_refresh()
            return
        if path == "/api/tree/prune/preview" and method in ("GET", "HEAD"):
            self._tree_prune_preview()
            return
        if path == "/api/tree/prune" and method == "POST":
            self._tree_prune()
            return

        if path == "/api/run" and method in ("GET", "HEAD"):
            self._run_state(query)
            return
        if path == "/api/run/ready" and method in ("GET", "HEAD"):
            self._run_ready()
            return
        if path == "/api/run/start" and method == "POST":
            self._run_start()
            return
        if path == "/api/run/stop" and method == "POST":
            self._run_stop()
            return
        if path == "/api/run/retry" and method == "POST":
            self._run_retry()
            return

        if path == "/api/runs" and method in ("GET", "HEAD"):
            self._runs_list(query)
            return
        if path.startswith("/api/runs/") and method in ("GET", "HEAD"):
            self._runs_log(path[len("/api/runs/"):], query)
            return

        self._err(404, f"未知接口 {method} {path}")

    # ---- 账号：新建 ----

    def _create_account(self):
        body = self._read_json()
        app_id = str(body.get("app_id") or "").strip()
        secret = str(body.get("secret") or "")
        display_name = str(body.get("display_name") or "").strip()
        role = str(body.get("role") or "").strip()
        brand = str(body.get("brand") or "feishu").strip() or "feishu"
        space_id = str(body.get("space_id") or "").strip()
        domain = str(body.get("domain") or "").strip()

        # 审计只记字段名，绝不记值（secret 就在里面）
        audit(f"POST /api/accounts keys={_body_keys(body)} app_id={app_id}")

        if not app_id:
            self._err(400, "App ID 不能为空")
            return
        if not re.match(r"^cli_[A-Za-z0-9]+$", app_id):
            self._err(400, "App ID 格式应为 cli_ 开头的一串字母数字（飞书开放平台「凭证与基础信息」里可查）")
            return
        if not secret:
            self._err(400, "App Secret 不能为空")
            return
        if brand not in ("feishu", "lark"):
            self._err(400, "品牌只能是 feishu 或 lark")
            return

        # 1. 交给 lark-cli，secret 走 stdin
        ok, err = lark.config_init(app_id, secret, name=app_id, brand=brand)
        if not ok:
            # secret 已在 lark.config_init 内部抹掉
            audit(f"config init FAILED app_id={app_id}: {err[:200]}")
            self._err(400, f"写入 lark-cli 失败：{err}", stage="config_init")
            return

        # 2. 必须回读确认真的存在，否则会出现「控制台里有、CLI 里没有」的幽灵条目
        profiles, perr = lark.profile_list()
        names = {p.get("name") for p in profiles} | {p.get("appId") for p in profiles}
        if app_id not in names:
            audit(f"config init GHOST app_id={app_id}")
            self._err(500,
                      "lark-cli 报告成功，但回读 profile 列表里没有这个 App ID。"
                      "请检查是否被 lark-cli 写到了别的 profile 名下。",
                      stage="verify")
            return

        # 3. 写入控制台语义层
        try:
            acc = accounts.upsert(app_id, display_name=display_name, role=role,
                                  space_id=space_id, domain=domain)
        except accounts.AccountError as e:
            self._err(400, str(e))
            return

        audit(f"account created app_id={app_id} role={role or '-'}")
        self._json(200, {"ok": True, "account": acc,
                         "message": "账号已写入 lark-cli。下一步点「登录」扫码授权。"})

    def _patch_account(self, profile):
        body = self._read_json()
        audit(f"PATCH /api/accounts/{profile} keys={_body_keys(body)}")
        acc = accounts.upsert(profile, **{k: body.get(k) for k in body})
        self._json(200, {"ok": True, "account": acc})

    def _delete_account(self, profile):
        """只删控制台映射。lark-cli 的 config remove 没有 --name，一执行会清空全部。"""
        audit(f"DELETE /api/accounts/{profile}")
        removed = accounts.remove(profile)
        lark.login_reset(profile)
        self._json(200, {
            "ok": True, "removed": removed,
            "message": "已从控制台移除。lark-cli 里的 profile 与登录态未动；"
                       "如需彻底清除，只能手动执行 lark-cli config remove（会清空所有账号）。",
        })

    # ---- 账号：登录 ----

    def _login(self, profile, only_missing):
        acc = accounts.get(profile)
        if not acc:
            self._err(404, "控制台里没有这个账号，请先添加")
            return
        role = acc.get("role") or "source"

        if only_missing:
            # 只申请缺失的致命 scope：从权限矩阵里取候选第一条
            try:
                rep = accounts.scope_report(profile, role)
            except Exception as e:                 # noqa: BLE001
                self._err(500, f"读取权限状态失败：{e}")
                return
            missing = rep.get("missing_fatal") or []
            if not missing:
                self._json(200, {"ok": True, "nothing_missing": True,
                                 "message": "没有缺失的必需权限，无需重新登录"})
                return
            scopes = " ".join(missing)
            audit(f"login(only-missing) profile={profile} n={len(missing)}")
        else:
            scopes = accounts.login_scopes(role)
            audit(f"login profile={profile} role={role}")

        info, err = lark.login_begin(profile, scopes)
        if err:
            audit(f"login FAILED profile={profile}: {err[:200]}")
            self._err(400, err)
            return
        self._json(200, {"ok": True, **info})

    def _logout(self, profile):
        audit(f"logout profile={profile}")
        lark.login_reset(profile)
        ok, err = lark.auth_logout(profile)
        if not ok:
            self._err(400, f"登出失败：{err}")
            return
        self._json(200, {"ok": True, "message": "已登出（app 配置保留，可重新扫码）"})

    def _scopes(self, profile):
        acc = accounts.get(profile)
        if not acc:
            self._err(404, "控制台里没有这个账号")
            return
        rep = accounts.scope_report(profile, acc.get("role") or "source")
        self._json(200, {"ok": True, "scope_report": rep})

    # ---- 目录树（页面 2） ----

    @staticmethod
    def _tree_params(query):
        def one(name):
            return (query.get(name) or [""])[0]
        return {
            "status": one("status"),
            "q": one("q"),
            "obj_type": one("type"),
            "trashed": one("trashed") in ("1", "true", "yes"),
        }

    def _tree_payload(self, data, params):
        tree, matched = store.build_view(data, **params)
        return {
            "ok": True,
            "tree": tree,
            "matched": matched,
            "summary": store.summary(data),
            "types": store.obj_types(data),
            "meta": store.space_meta(data),
            "has_facts": store.has_facts(),
            "demo": bool(getattr(self.server, "demo", False)),
        }

    def _tree(self, query):
        params = self._tree_params(query)
        data = store.ready()
        audit(f"GET /api/tree status={params['status'] or '-'} type={params['obj_type'] or '-'}")
        self._json(200, self._tree_payload(data, params))

    def _tree_select(self):
        body = self._read_json()
        raw = body.get("tokens")
        if not isinstance(raw, list) or not raw:
            self._err(400, "tokens 必须是非空数组")
            return
        tokens = [str(t) for t in raw][:20000]
        selected = bool(body.get("selected", True))
        subtree = bool(body.get("subtree", False))
        res = store.set_selected(tokens, selected=selected, subtree=subtree)
        data = store.load_nodes()
        audit(f"POST /api/tree/select n={len(tokens)} selected={selected} "
              f"subtree={subtree} changed={res['changed']}")
        self._json(200, {
            "ok": True,
            "changed": res["changed"],
            "touched": res["touched"],
            "summary": store.summary(data),
            "states": store.snapshot(data, res["tokens"]),
        })

    def _tree_skip(self):
        body = self._read_json()
        token = str(body.get("token") or "").strip()
        if not token:
            self._err(400, "token 不能为空")
            return
        skipped = bool(body.get("skipped", True))
        if not store.set_skipped(token, skipped):
            self._err(404, "树里没有这个节点，请先刷新目录")
            return
        data = store.load_nodes()
        audit(f"POST /api/tree/skip token={token} skipped={skipped}")
        self._json(200, {
            "ok": True,
            "skipped": skipped,
            "summary": store.summary(data),
            "states": store.snapshot(data, [token]),
        })

    def _tree_refresh(self):
        if not store.has_facts():
            self._err(400,
                      "还没有源端目录快照（source-tree.json 为空）。"
                      "请先跑一次 share-copy.py，或用 python sync-console.py --demo 看演示。")
            return
        data = store.refresh()
        audit(f"POST /api/tree/refresh nodes={len(data.get('nodes') or {})}")
        self._json(200, self._tree_payload(data, {}))

    # ---- 清理范围外副本 ----

    def _state_dir_problem(self):
        """share-copy.py 只写 ROOT/state；事实目录另指时两边不是同一份账本。"""
        if self._demo:
            return ""
        default_state = os.path.join(ROOT, "state")
        if os.path.abspath(store.STATE_DIR) != os.path.abspath(default_state):
            return (f"当前事实目录是 {store.STATE_DIR}，但 share-copy.py 只会写 "
                    f"{default_state} —— 页面看到的状态与运行结果不是同一份账本，"
                    f"先统一目录再用界面操作")
        return ""

    def _tree_prune_preview(self):
        problem = self._state_dir_problem()
        if problem:
            self._err(400, problem)
            return
        data, err = runner.prune_preview(
            state_dir=store.STATE_DIR if self._demo else "")
        audit(f"GET /api/tree/prune/preview outside={(data or {}).get('outside', '-')} {err}")
        if err:
            self._err(400, err)
            return
        self._json(200, {"ok": True, **data})

    def _tree_prune(self):
        problem = self._state_dir_problem()
        if problem:
            self._err(400, problem)
            return
        audit("POST /api/tree/prune")
        job, err = runner.start_prune(
            state_dir=store.STATE_DIR if self._demo else "")
        if err:
            self._err(409 if "在跑" in err else 400, err)
            return
        snap = job.snapshot()
        audit(f"prune started id={snap['id']}")
        self._json(200, {"ok": True, "job": snap, "lines": [], "next": 0, "first": 0})

    # ---- 同步执行（页面 3） ----

    @property
    def _demo(self):
        return bool(getattr(self.server, "demo", False))

    def _run_state(self, query):
        since = (query.get("since") or ["0"])[0]
        try:
            since_n = max(0, int(since))
        except ValueError:
            since_n = 0
        data = runner.state(since=since_n, demo=self._demo)
        data["version"] = VERSION          # 排查时先问「哪个版本」，接口里带上省事
        self._json(200, data)

    def _run_ready(self):
        ready = runner.readiness(demo=self._demo)
        job = runner.current()
        running = bool(job and job.alive())
        problems = list(ready.get("problems") or [])
        if running:
            problems.append("已有一次同步在跑")
        # share-copy.py 只会写 ROOT/state：事实目录另指时，页面显示的账本与真正被写的
        # 账本不是同一份，跑出来的状态会自相矛盾。这种「看着对、其实错」必须先拦住。
        problem = self._state_dir_problem()
        if problem:
            problems.append(problem)
        # 注意：信封的 ok 表示「这次请求成功」，能不能开跑用 can_run ——
        # 两者共用 ok 会让前端的统一错误处理把「还不能开始」当成请求失败。
        self._json(200, {
            "ok": True,
            "can_run": bool(ready.get("ok")) and not running,
            "problems": problems,
            "warnings": list(ready.get("warnings") or []),
            "source": ready.get("source"),
            "target": ready.get("target"),
            "scope": ready.get("scope") or {},
            "cmd": ready.get("cmd") or "",
            "demo": self._demo,
            "running": running,
        })

    def _run_start(self):
        body = self._read_json()
        scope = str(body.get("scope") or "selected").strip().lower()
        if scope not in ("selected", "all"):
            self._err(400, f"scope 只能是 selected 或 all（收到 {scope!r}）")
            return
        audit(f"POST /api/run/start demo={self._demo} scope={scope} keys={_body_keys(body)}")
        job, err = runner.start(demo=self._demo, scope=scope)
        if err:
            self._err(409 if "在跑" in err else 400, err)
            return
        snap = job.snapshot()
        audit(f"run started id={snap['id']} scope={snap['scope']} "
              f"roots={len(snap['roots'])} demo={snap['demo']} cmd={snap['cmd'][:300]}")
        self._json(200, {"ok": True, "job": snap, "lines": [], "next": 0, "first": 0})

    def _run_retry(self):
        """单篇重试：只把这一篇当起点重跑一次。

        只允许对「失败」节点用 —— 对成功节点重跑会复制出第二份副本，
        对已跳过的节点重跑则与用户的排除意图冲突。
        """
        body = self._read_json()
        token = str(body.get("token") or "").strip()
        audit(f"POST /api/run/retry token={token[:12]}")
        if not token:
            self._err(400, "缺少 token")
            return
        data = store.ready()
        node = (data.get("nodes") or {}).get(token)
        if not node:
            self._err(404, "树里没有这个节点，请先刷新目录")
            return
        if node.get("status") != "failed":
            self._err(400, f"只有「失败」节点能单独重试（当前是 {node.get('status_label') or node.get('status')}）")
            return
        job, err = runner.start(demo=self._demo, tokens=[token])
        if err:
            self._err(409 if "在跑" in err else 400, err)
            return
        snap = job.snapshot()
        audit(f"retry started id={snap['id']} token={token[:12]}")
        self._json(200, {"ok": True, "job": snap, "lines": [], "next": 0, "first": 0})

    def _run_stop(self):
        audit("POST /api/run/stop")
        ok, msg = runner.stop()
        if not ok:
            self._err(409, msg)
            return
        job = runner.current()
        self._json(200, {"ok": True, "message": msg,
                         "job": job.snapshot() if job else None})

    # ---- 运行历史 ----

    def _runs_list(self, query):
        limit = (query.get("limit") or ["50"])[0]
        try:
            limit_n = max(1, min(500, int(limit)))
        except ValueError:
            limit_n = 50
        data = runner.history(limit=limit_n)
        data.pop("dir", None)          # 目录路径不必给前端，避免把本机路径带进页面
        self._json(200, {"ok": True, **data})

    def _runs_log(self, run_id, query):
        run_id = unquote(run_id)
        tail = (query.get("tail") or ["3000"])[0]
        try:
            tail_n = max(10, min(20000, int(tail)))
        except ValueError:
            tail_n = 3000
        data, err = runner.read_log(run_id, tail=tail_n)
        if err:
            audit(f"GET /api/runs/{run_id} 404 {err}")
            self._err(404, err)
            return
        self._json(200, {"ok": True, **data})

    # ---- member-id 探测 ----

    def _probe_member_id(self):
        """只读探测「目标用户在源租户视角的 open_id」。

        做法：拿目标端登录用户的显示名 → 列源端知识库空间成员 → 按名字匹配。
        全程只调用 GET，不向源端写任何数据。
        """
        body = self._read_json()
        audit(f"probe-member-id keys={_body_keys(body)}")

        src_p = str(body.get("source_profile") or "").strip()
        tgt_p = str(body.get("target_profile") or "").strip()
        space = str(body.get("source_space") or "").strip()

        if not src_p or not tgt_p:
            self._err(400, "需要同时提供源端和目标端 profile")
            return

        # 目标端登录用户名：profile list 的 user 字段就是（一次调用即可，不必再 join）
        plist, _ = lark.profile_list()
        pinfo = next((p for p in plist if p.get("name") == tgt_p), None) or {}
        tgt_name = pinfo.get("user") or ""
        tgt_open_id = ""
        for a in lark.auth_list()[0]:
            if a.get("appId") == pinfo.get("appId"):
                tgt_open_id = a.get("userOpenId") or ""
                tgt_name = tgt_name or a.get("userName") or ""
                break

        if not space:
            self._err(400, "需要源端 Space ID 才能列出空间成员（在知识库「设置 → 成员」里可查）")
            return

        try:
            from common import api, LarkCliError
        except Exception as e:                     # noqa: BLE001
            self._err(500, f"无法加载迁移模块：{e}")
            return

        members = []
        page_token = ""
        try:
            for _ in range(20):                    # 最多 20 页，防死循环
                params = {"page_size": 50}
                if page_token:
                    params["page_token"] = page_token
                d = api("GET", f"/open-apis/wiki/v2/spaces/{space}/members",
                        params=params, profile=src_p, timeout=30)
                items = d.get("items") or []
                members.extend(items)
                page_token = d.get("page_token") or ""
                if not d.get("has_more") or not page_token:
                    break
        except LarkCliError as e:
            self._err(400, f"列出源端空间成员失败：{e}",
                      hint="需要 wiki:space:read。若源知识库成员很多或权限受限，请手动填写 open_id。")
            return

        candidates = []
        for m in members:
            mid = m.get("member_id") or ""
            mtype = m.get("member_type") or ""
            if not mid:
                continue
            candidates.append({
                "member_id": mid,
                "member_type": mtype,
                "role": m.get("member_role") or "",
                "is_external": mtype == "external" or m.get("type") == "external",
                "name": m.get("name") or "",
            })

        matched = [c for c in candidates if tgt_name and c.get("name") == tgt_name]
        if not matched and tgt_name:
            matched = [c for c in candidates
                       if tgt_name in (c.get("name") or "") or (c.get("name") or "") in tgt_name]

        if len(matched) == 1:
            self._json(200, {
                "ok": True, "member_id": matched[0]["member_id"],
                "matched_by": "name", "target_user": tgt_name,
                "message": f"按显示名「{tgt_name}」唯一命中",
                "candidates": candidates[:50],
            })
            return

        self._json(200, {
            "ok": True, "member_id": "",
            "matched_by": "" if not matched else "name-ambiguous",
            "target_user": tgt_name,
            "target_open_id_self": tgt_open_id,
            "message": (f"「{tgt_name}」匹配到 {len(matched)} 个成员，请手动选择"
                        if matched else
                        f"源端空间成员里没有匹配「{tgt_name}」的人，请手动填写或先把目标账号加为空间成员"),
            "candidates": candidates[:50],
        })


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

def make_server(host="127.0.0.1", port=8765, demo=False):
    token = secrets.token_urlsafe(24)
    httpd = ConsoleServer((host, port), token, demo=demo)
    return httpd


def serve(host="127.0.0.1", port=8765, open_browser=True, demo=False):
    lark.ensure_path()
    httpd = make_server(host, port, demo=demo)
    real_port = httpd.server_address[1]
    url = f"http://127.0.0.1:{real_port}/?t={httpd.token}"
    audit(f"console started port={real_port} demo={demo} state={store.STATE_DIR}")
    # 显式 flush：stdout 被重定向到文件/管道时是块缓冲，
    # 不 flush 的话用户看不到那条带令牌的地址。
    print()
    print("  跨租户迁移控制台")
    print(f"  → {url}")
    print()
    if demo:
        print(f"  演示模式：事实文件取自 {store.STATE_DIR}")
        print("  这里的勾选与状态都是构造数据，不会碰到真实迁移账本。")
        print()
    print("  令牌已嵌入上面的地址，请用这条链接打开（直接访问根路径会被拒绝）。")
    print(f"  只监听 {host}，Ctrl+C 停止。")
    print(flush=True)
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:                          # noqa: BLE001
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止。")
    finally:
        httpd.server_close()
        # 同步任务不跟着控制台一起死：中途杀掉脚本会留下未记账的副本。
        # 只提示，不替用户做决定。
        job = runner.current()
        if job and job.alive():
            print()
            print("  注意：同步任务仍在后台运行（控制台已退出，脚本不受影响）。")
            print(f"  实时日志：{job.log_path}")
            print("  要停它：在任务管理器里结束对应的 python 进程（控制台重启后不再管得住它）。")
            print(flush=True)
    return httpd
