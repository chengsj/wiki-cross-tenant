"""同步执行器：把 `share-copy.py run` 变成一个有状态、可中止、可追溯的后台任务。

为什么不让浏览器直接调脚本：那样「跑到一半页面关了」就没人管了，日志也没了。
所以执行放在服务进程里，任务状态活到服务停止，页面只是它的一个观察窗口。

四条约定：

1. **同一时刻只跑一个任务**。两个 run 并发写同一个 mapping.json 会互相覆盖，
   这不是「偶尔出问题」，是必然丢账。
2. **不经 shell**。argv 数组直达进程：Windows 下 cmd.exe 会把 `&`、`|` 当元字符
   二次解析，profile 名里带这些字符时整条命令会被截断（二维码那次已经踩过）。
3. **子进程 stdin 接 DEVNULL**。万一脚本里有 input() 或等待确认，宁可让它读到 EOF
   立刻报错，也不要挂在那里让用户以为「同步卡住了」。
4. **日志双写**：内存里留最近 MAX_LINES 行给页面轮询，同时落盘到
   console/logs/runs/<run_id>.log，跑完再写一份 <run_id>.json 摘要。
   页面关掉、服务重启都不影响事后查账。

演示模式（--demo）**绝不拉起真实子进程**：构造一段节奏相似的输出，让页面的
进度条、日志滚动、中止按钮都能被验证，同时不碰任何真实知识库。
"""

import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "share-copy.py")
RUN_DIR = os.path.join(ROOT, "console", "logs", "runs")

MAX_LINES = 4000               # 内存里保留的日志行数，超出丢最老的（文件里是全的）
STOP_GRACE = 10                # 中止时给子进程的收尾时间（秒），超过就强杀

try:                           # 以包方式导入
    from . import accounts, lark
except ImportError:            # console/ 已在 sys.path 上
    import accounts
    import lark


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

_PROGRESS_RE = re.compile(r"\[(\d+)/(\d+)\]")
_DONE_RE = re.compile(r"done\. copied=(\d+) resumed_skip=(\d+) failures=(\d+)")
_INCR_RE = re.compile(r"增量完成\. new_copied=(\d+) deleted=(\d+) out_of_scope=(\d+) "
                      r"changed=(\d+) moved=(\d+) skipped=(\d+)")


def _level(text):
    up = text.upper()
    if "ERROR" in up or "FAIL" in up or "TRACEBACK" in up:
        return "err"
    if "WARN" in up:
        return "warn"
    return "info"


def _now_str():
    return datetime.now().isoformat(timespec="seconds")


def _date_span(start, end=None):
    if not start:
        return ""
    end = end or time.time()
    s = max(0, int(end - start))
    if s < 60:
        return f"{s} 秒"
    m, s2 = divmod(s, 60)
    if m < 60:
        return f"{m} 分 {s2} 秒"
    h, m2 = divmod(m, 60)
    return f"{h} 时 {m2} 分"


# ---------------------------------------------------------------------------
# 一次运行
# ---------------------------------------------------------------------------

class Job:
    """一次同步的完整生命周期。所有可变字段都在 _lock 里改。"""

    def __init__(self, argv, title="", demo=False):
        self.id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
        self.argv = list(argv or [])
        self.title = title
        self.demo = bool(demo)
        self.status = "running"            # running | succeeded | failed | stopped
        self.started_at = time.time()
        self.ended_at = 0.0
        self.exit_code = None
        self.error = ""
        self.proc = None
        self.log_path = os.path.join(RUN_DIR, self.id + ".log")
        self._lock = threading.Lock()
        self._seq = 0
        self._lines = []
        self._fh = None
        self._stop_flag = False
        self.progress = {"done": 0, "total": 0}
        self.counts = {"ok": 0, "failed": 0, "skipped": 0, "deleted": 0, "changed": 0}
        os.makedirs(RUN_DIR, exist_ok=True)

    # ---- 日志 ----

    def emit(self, text, stream="out"):
        text = str(text).rstrip("\r\n")
        with self._lock:
            self._seq += 1
            lv = _level(text)
            if stream == "sys" and lv == "info":
                lv = "sys"
            item = {"n": self._seq, "ts": time.strftime("%H:%M:%S"),
                    "text": text, "level": lv, "stream": stream}
            self._lines.append(item)
            if len(self._lines) > MAX_LINES:
                del self._lines[:len(self._lines) - MAX_LINES]
            self._absorb(text)
            if self._fh:
                try:
                    self._fh.write(f"{item['ts']} {text}\n")
                    self._fh.flush()
                except OSError:
                    pass

    def _absorb(self, text):
        """从日志行里抓进度与计数。脚本的输出格式变了只会让进度条停住，不影响运行。"""
        m = _PROGRESS_RE.search(text)
        if m:
            self.progress = {"done": int(m.group(1)), "total": int(m.group(2))}
        m = _DONE_RE.search(text)
        if m:
            self.counts["ok"] = int(m.group(1))
            self.counts["skipped"] = int(m.group(2))
            self.counts["failed"] = int(m.group(3))
        m = _INCR_RE.search(text)
        if m:
            self.counts["ok"] = int(m.group(1))
            self.counts["deleted"] = int(m.group(2))
            self.counts["changed"] = int(m.group(4))
            self.counts["skipped"] = int(m.group(6))

    def lines_since(self, since=0):
        with self._lock:
            first = self._lines[0]["n"] if self._lines else self._seq + 1
            out = [x for x in self._lines if x["n"] > since]
            return out, first, self._seq

    # ---- 生命周期 ----

    def alive(self):
        return self.status == "running"

    def open_log(self):
        try:
            self._fh = open(self.log_path, "w", encoding="utf-8")
        except OSError:
            self._fh = None

    def close_log(self):
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def finish(self, status, exit_code=None, error=""):
        with self._lock:
            if self.status != "running":
                return
            self.status = status
            self.ended_at = time.time()
            self.exit_code = exit_code
            self.error = error
        self.close_log()
        self._write_summary()

    def _write_summary(self):
        """落一份摘要，给「运行日志」页面（P4）和事后排查用。"""
        try:
            with open(os.path.join(RUN_DIR, self.id + ".json"), "w", encoding="utf-8") as f:
                json.dump({
                    "run_id": self.id,
                    "status": self.status,
                    "demo": self.demo,
                    "argv": self.argv,
                    "title": self.title,
                    "started_at": datetime.fromtimestamp(self.started_at).isoformat(timespec="seconds"),
                    "ended_at": (datetime.fromtimestamp(self.ended_at).isoformat(timespec="seconds")
                                 if self.ended_at else ""),
                    "elapsed_sec": int((self.ended_at or time.time()) - self.started_at),
                    "exit_code": self.exit_code,
                    "error": self.error,
                    "counts": self.counts,
                    "log_path": self.log_path,
                }, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def snapshot(self):
        with self._lock:
            return {
                "id": self.id,
                "status": self.status,
                "demo": self.demo,
                "title": self.title,
                "cmd": self.command_line(),
                "started_at": datetime.fromtimestamp(self.started_at).isoformat(timespec="seconds"),
                "ended_at": (datetime.fromtimestamp(self.ended_at).isoformat(timespec="seconds")
                             if self.ended_at else ""),
                "elapsed": _date_span(self.started_at, self.ended_at or None),
                "elapsed_sec": int((self.ended_at or time.time()) - self.started_at),
                "exit_code": self.exit_code,
                "error": self.error,
                "progress": dict(self.progress),
                "counts": dict(self.counts),
                "log_path": self.log_path,
                "stop_requested": self._stop_flag,
            }

    def command_line(self):
        """给界面看的命令行（可复制到终端复现）。"""
        if self.demo:
            return "（演示）不会真的执行 share-copy.py"
        parts = []
        for a in self.argv:
            if a == sys.executable:
                parts.append("python")
            elif a == SCRIPT:
                parts.append("share-copy.py")
            elif a and (" " in a):
                parts.append('"' + a + '"')
            else:
                parts.append(a)
        return " ".join(parts)


# ---------------------------------------------------------------------------
# 真正跑起来（真实 / 模拟）
# ---------------------------------------------------------------------------

def _pump(job):
    """读子进程输出直到 EOF，然后落最终状态。"""
    proc = job.proc
    try:
        for line in proc.stdout:                 # 逐行阻塞读，脚本每条日志都 flush 过
            if line:
                job.emit(line)
    except (ValueError, OSError):
        pass
    finally:
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
        rc = proc.wait()
        if job._stop_flag:
            job.emit("--- 已按请求中止（已完成的节点已记账，下次运行会续跑）", "sys")
            job.finish("stopped", rc)
        elif rc == 0:
            job.finish("succeeded", rc)
        else:
            job.emit(f"--- 进程退出码 {rc}", "sys")
            job.finish("failed", rc, error=f"退出码 {rc}")


def _real_start(job):
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"               # 否则管道里是块缓冲，日志会一批批地来
    env["PYTHONIOENCODING"] = "utf-8"           # Windows 默认 GBK，中文会乱码
    env.setdefault("LARK_NO_TELEMETRY", "1")
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000     # CREATE_NO_WINDOW，别弹黑框
    job.open_log()
    job.emit(f"$ {job.command_line()}", "sys")
    try:
        job.proc = subprocess.Popen(
            job.argv, cwd=ROOT,
            stdin=subprocess.DEVNULL,            # 见模块注释第 3 条
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            env=env, **kwargs)
    except FileNotFoundError as e:
        job.close_log()
        job.finish("failed", None, error=f"无法启动进程：{e}")
        return job
    except OSError as e:
        job.close_log()
        job.finish("failed", None, error=f"无法启动进程：{e}")
        return job
    threading.Thread(target=_pump, args=(job,), name=f"run-{job.id}", daemon=True).start()
    return job


DEMO_SCRIPT = [
    ("=== 本次为演示运行：不会调用飞书接口，也不会写目标端 ===", 0.0),
    ("BFS source space=7xxxxxxxxxxxxxxx roots=(top)", 0.25),
    ("got 29 nodes, listed_parents=9", 0.3),
    ("=== 增量模式 ===", 0.2),
    ("分类结果: 新增={new} 消失=1 范围外=0 变更={changed} 移动=0", 0.3),
    ("范围外 0 个节点保持不动（父节点本轮未扫描，不据此判删除）", 0.15),
]


def _pace():
    """演示节奏倍率。默认 1.0；DEMO_PACE=3 会把模拟放慢 3 倍，
    便于截图或当场演示时看清「进行中」的样子。"""
    try:
        v = float(os.environ.get("DEMO_PACE") or 1)
    except ValueError:
        v = 1.0
    return min(10.0, max(0.2, v))


def _demo_start(job, pending, changed):
    """模拟一次运行：节奏、进度、统计都跟真跑一样，只是不碰网络。"""
    pace = _pace()

    def worker():
        try:
            job.open_log()
            job.emit(f"$ {job.command_line()}", "sys")
            for tpl, delay in DEMO_SCRIPT:
                if job._stop_flag:
                    break
                time.sleep(delay * pace)
                job.emit(tpl.format(new=len(pending), changed=len(changed)))

            idx = 0
            total = len(pending)
            for i, title in enumerate(pending):
                if job._stop_flag:
                    break
                time.sleep(0.22 * pace)
                idx = i + 1
                job.emit(f"[{idx}/{total}] depth={i % 3} docx: {title}")
                time.sleep(0.12 * pace)
                job.emit(f"  → node=wikcnDEMO{idx:04d} obj=doxcnDEMO{idx:04d} type=docx")
                job.counts["ok"] = idx

            if job._stop_flag:
                job.emit("--- 已按请求中止（已完成的节点已记账，下次运行会续跑）", "sys")
                job.finish("stopped", 0)
                return
            for j, title in enumerate(changed):
                time.sleep(0.3 * pace)
                job.emit(f"  更新: docx {title}")
                job.emit(f"    → node=wikcnDEMO9{idx:03d} obj=doxcnDEMO9{idx:03d}")
                job.counts["changed"] += 1
                idx += 1
            time.sleep(0.2)
            job.emit(f"增量完成. new_copied={len(pending)} deleted=1 out_of_scope=0 "
                     f"changed={job.counts['changed']} moved=0 skipped=0")
            job.emit("--- 演示运行结束：目标端未做任何改动，目录状态也不会变", "sys")
            job.finish("succeeded", 0)
        except Exception as e:                    # noqa: BLE001
            job.finish("failed", None, error=f"{type(e).__name__}: {e}")
        finally:
            job.close_log()

    threading.Thread(target=worker, name=f"demo-{job.id}", daemon=True).start()
    return job


def stop():
    """请求中止。真实任务先 terminate，宽限期内没退再 kill。"""
    job = _CURRENT
    if not job or not job.alive():
        return False, "当前没有正在运行的同步"
    job._stop_flag = True
    proc = job.proc
    if not proc:
        return True, "已请求中止（演示任务）"
    if proc.poll() is not None:
        return True, "进程已退出"
    try:
        proc.terminate()
    except OSError:
        pass

    def _kill():
        deadline = time.time() + STOP_GRACE
        while time.time() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.3)
        if proc.poll() is None:
            job.emit(f"--- {STOP_GRACE} 秒内未退出，强制结束", "sys")
            try:
                proc.kill()
            except OSError:
                pass

    threading.Thread(target=_kill, name=f"kill-{job.id}", daemon=True).start()
    return True, "已请求中止，正在收尾（已完成的节点会保留）"


# ---------------------------------------------------------------------------
# 前置检查与参数组装
# ---------------------------------------------------------------------------

def _account_brief(a, tokens):
    return {
        "profile": a.get("profile") or "",
        "display_name": a.get("display_name") or a.get("profile") or "",
        "space_id": a.get("space_id") or "",
        "domain": a.get("domain") or "",
        "member_id": a.get("target_member_id") or "",
        "logged_in": (tokens.get(a.get("profile") or "") == "valid"),
        "token_status": tokens.get(a.get("profile") or "") or "unknown",
        "synthetic": bool(a.get("synthetic")),
    }


def _demo_accounts():
    """演示模式用的构造账号：取演示数据里的 space id，让页面看起来像真的。"""
    src_space = dst_space = ""
    try:
        try:
            from . import store
        except ImportError:
            import store
        meta = store.space_meta(store.ready())
        src_space = (meta.get("src_space") or "")[:24] or "7DEMO_SRC_SPACE"
        dst_space = (meta.get("dst_space") or "")[:24] or "7DEMO_DST_SPACE"
    except Exception:                          # noqa: BLE001
        src_space, dst_space = "7DEMO_SRC_SPACE", "7DEMO_DST_SPACE"
    return (
        {"profile": "demo-source", "display_name": "演示源租户", "space_id": src_space,
         "domain": "demo.feishu.cn", "target_member_id": "", "synthetic": True},
        {"profile": "demo-target", "display_name": "演示目标租户", "space_id": dst_space,
         "domain": "demo.feishu.cn", "target_member_id": "ou_demo_member", "synthetic": True},
    )


def readiness(demo=False):
    """能不能开跑。返回 {ok, problems, warnings, source, target, cmd, demo}。

    只在这里判「明确跑不起来」的事（缺账号、缺 Space、没登录）；
    「可能有问题但能试」的（没填 target_member_id）降级为警告 —— 拦得太狠
    会让人以为工具坏了，实际脚本自己会 WARN 并继续。

    演示模式把所有阻断项降级为警告（它本来就不连网、不写目标端），
    没有账号时用构造账号把页面填满 —— 否则「想先看看长什么样」的人
    会卡在「还没有任何账号」上，什么也验证不了。
    """
    out = {"ok": False, "problems": [], "warnings": [], "source": None,
           "target": None, "cmd": "", "demo": bool(demo)}

    saved = (accounts.load() or {}).get("accounts") or []
    srcs = [a for a in saved if a.get("role") == "source"]
    tgts = [a for a in saved if a.get("role") == "target"]

    # 登录态：一次 profile list 就够，读不到不影响其它检查
    tokens, tok_err = {}, ""
    try:
        profiles, tok_err = lark.profile_list()
        for p in profiles:
            tokens[p.get("name") or p.get("appId") or ""] = p.get("tokenStatus") or "unknown"
    except lark.LarkCliUnavailable as e:
        tok_err = str(e)

    if demo and (not srcs or not tgts):
        ds, dt = _demo_accounts()
        srcs, tgts = [ds], [dt]
        out["warnings"].append("演示模式：用的是构造账号，与真实租户无关")
        saved = [ds, dt]

    if not saved:
        out["problems"].append("还没有任何账号，请先到「账号」页添加源端与目标端应用")
        out["token_error"] = tok_err
        return out

    if len(srcs) != 1:
        out["problems"].append(
            "需要恰好 1 个「源租户（迁出）」账号，当前 %d 个" % len(srcs))
    if len(tgts) != 1:
        out["problems"].append(
            "需要恰好 1 个「目标租户（迁入）」账号，当前 %d 个" % len(tgts))
    if len(srcs) == 1 and len(tgts) == 1 and srcs[0].get("profile") == tgts[0].get("profile"):
        out["problems"].append("源端和目标端不能是同一个 profile（会复制进自己）")

    if len(srcs) == 1:
        out["source"] = _account_brief(srcs[0], tokens)
    if len(tgts) == 1:
        out["target"] = _account_brief(tgts[0], tokens)

    for key, label in (("source", "源端"), ("target", "目标端")):
        a = out.get(key)
        if not a:
            continue
        if not a["space_id"]:
            out["problems"].append(f"{label}账号「{a['display_name']}」还没填 Space ID")
        if not a["logged_in"] and not demo:
            # 演示模式不校验登录：它根本不连网，卡在这里只会让人以为工具坏了
            out["problems"].append(
                f"{label}账号「{a['display_name']}」未登录（token={a['token_status']}），请先扫码授权")

    if out["target"] and not out["target"]["member_id"]:
        out["warnings"].append(
            "目标账号还没填「源端 ID」（target_member_id）：协作者步骤会被跳过，"
            "带密码的文档可能复制失败")
    if tok_err:
        out["warnings"].append(f"读取登录态失败：{tok_err}")

    if demo:
        out["warnings"].append("演示模式：点开始只会模拟一次运行，不会调用飞书接口，也不写目标端")
        # 演示下「缺账号/缺 Space」不该拦住看效果，一律降级成警告
        out["warnings"].extend(out["problems"])
        out["problems"] = []

    out["ok"] = not out["problems"]
    out["cmd"] = (_preview_cmd(out["source"], out["target"])
                  if not demo or not (out["source"] or {}).get("synthetic")
                  else "（演示）不会真的执行 share-copy.py")
    return out


def _preview_cmd(src, tgt):
    if not src or not tgt:
        return ""
    parts = ["python", "share-copy.py", "run",
             "--source-profile", src["profile"],
             "--target-profile", tgt["profile"],
             "--source-space", src["space_id"] or "<source-space>",
             "--target-space", tgt["space_id"] or "<target-space>"]
    if tgt["member_id"]:
        parts += ["--target-member-id", tgt["member_id"]]
    return " ".join(parts)


def build_argv(ready):
    """从 readiness 的结果组装 argv。**不含任何 scope/勾选集参数** —— 整库同步。"""
    src, tgt = ready["source"], ready["target"]
    argv = [sys.executable, SCRIPT, "run",
            "--source-profile", src["profile"],
            "--target-profile", tgt["profile"],
            "--source-space", src["space_id"],
            "--target-space", tgt["space_id"]]
    if src["domain"]:
        argv += ["--source-domain", src["domain"]]
    if tgt["domain"]:
        argv += ["--target-domain", tgt["domain"]]
    if tgt["member_id"]:
        argv += ["--target-member-id", tgt["member_id"]]
    return argv


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

_CURRENT = None
_START_LOCK = threading.Lock()


def current():
    return _CURRENT


def start(demo=False, _argv=None):
    """开跑。返回 (job|None, err)。

    _argv 只给测试用：传一段自定义命令冒充 share-copy.py，验证读取、停止、
    退出码这几条路径，不用真去连飞书。
    """
    global _CURRENT
    with _START_LOCK:
        if _CURRENT and _CURRENT.alive():
            return None, "已有一次同步在跑，等它结束或先点「中止」"

        if _argv:
            job = Job(_argv, title="(test)", demo=False)
            _CURRENT = job
            return _real_start(job), ""

        ready = readiness(demo=demo)
        if not ready["ok"]:
            return None, "；".join(ready["problems"]) or "前置检查未通过"

        if demo:
            pending, changed = _demo_plan()
            job = Job([], title="演示运行（源 → 目标）", demo=True)
            _CURRENT = job
            return _demo_start(job, pending, changed), ""

        job = Job(build_argv(ready),
                  title=f"{ready['source']['display_name']} → {ready['target']['display_name']}")
        _CURRENT = job
        return _real_start(job), ""


def _demo_plan():
    """从演示数据里挑几篇当「待迁」和「变更」，让模拟输出看起来像真的。"""
    try:
        try:
            from . import store
        except ImportError:
            import store
        data = store.load_nodes()
        nodes = data.get("nodes") or {}
        pend = [n.get("title") or "?" for n in nodes.values() if n.get("status") == "pending"]
        chg = [n.get("title") or "?" for n in nodes.values() if n.get("status") == "stale"]
    except Exception:                              # noqa: BLE001
        pend, chg = [], []
    if len(pend) < 3:
        pend = (pend + [f"演示文档 {i}" for i in range(1, 8)])
    return pend[:8], chg[:3]


def state(since=0, demo=False):
    """给页面的一份快照。since 之后的日志行增量返回。"""
    job = _CURRENT
    if not job:
        return {"ok": True, "job": None, "lines": [], "next": 0, "first": 0,
                "demo": bool(demo)}
    lines, first, last = job.lines_since(int(since or 0))
    payload = {"ok": True, "job": job.snapshot(), "lines": lines,
               "next": last, "first": first, "demo": bool(demo)}
    if since and lines and first > int(since) + 1:
        payload["trimmed"] = first - int(since) - 1
    return payload
