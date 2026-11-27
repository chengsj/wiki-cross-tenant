"""控制台的账号模型。

分两层，不混在一起：

  事实层（lark-cli 持有）
      profile / appId / brand / 登录用户 / token 状态 / 已授权 scope
      —— 唯一真相，控制台只读不写（除 config init / auth login 这类显式动作）

  语义层（本模块持有一份 console/accounts.json）
      显示名、角色（source/target）、space_id、域名、target_member_id
      —— lark-cli 里没有「源/目标」这个概念，这层只在控制台存在

**accounts.json 里绝不允许出现 App Secret 或任何 token。**

另外负责「权限自检」：把 lark-cli 的 scope 事实，映射成业务能力的
「就绪 / 缺失」表格，数据源是 preflight.SCOPE_REQUIREMENTS（单一来源）。
"""

import json
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONSOLE_DIR = os.path.join(ROOT, "console")
ACC_PATH = os.path.join(CONSOLE_DIR, "accounts.json")

if ROOT not in sys.path:                 # preflight / common 在项目根目录
    sys.path.insert(0, ROOT)

try:                                     # 以包方式导入
    from . import lark
except ImportError:                      # console/ 已在 sys.path 上
    import lark

ROLES = ("source", "target")
ROLE_LABEL = {"source": "源租户（迁出）", "target": "目标租户（迁入）"}

# profile 名会被作为 --profile 的参数值传进 argv。Windows 下经 cmd.exe 时
# 空格/引号/& 会被二次解析，所以只允许保守字符集。这也是防注入的边界。
_PROFILE_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")


class AccountError(ValueError):
    """账号操作参数不合法。"""


def validate_profile(name):
    name = (name or "").strip()
    if not name:
        raise AccountError("profile 名不能为空")
    if not _PROFILE_RE.match(name):
        raise AccountError("profile 名只允许字母、数字、下划线、点、冒号、连字符（≤128 字符）")
    return name


def validate_role(role):
    role = (role or "").strip()
    if role not in ROLES:
        raise AccountError(f"角色只能是 {' / '.join(ROLES)}")
    return role


# ---------------------------------------------------------------------------
# 落盘（原子写，失败不留半份 JSON）
# ---------------------------------------------------------------------------

def _empty():
    return {"accounts": []}


def load():
    if not os.path.exists(ACC_PATH):
        return _empty()
    try:
        with open(ACC_PATH, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        # 坏文件不静默丢弃：备份后重来，避免用户以为账号还在
        try:
            os.replace(ACC_PATH, ACC_PATH + ".broken")
        except OSError:
            pass
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        return _empty()
    base = _empty()
    base.update(data)
    return base


def save(data):
    os.makedirs(CONSOLE_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CONSOLE_DIR, prefix=".accounts-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ACC_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get(profile):
    for a in load()["accounts"]:
        if a.get("profile") == profile:
            return a
    return None


_ALLOWED_FIELDS = ("display_name", "role", "space_id", "domain", "target_member_id")


def upsert(profile, **fields):
    """新增或局部更新一条账号映射。未提供的字段保持不变。"""
    profile = validate_profile(profile)
    data = load()
    item = next((a for a in data["accounts"] if a.get("profile") == profile), None)
    if item is None:
        item = {"profile": profile, "display_name": "", "role": "",
                "space_id": "", "domain": "", "target_member_id": ""}
        data["accounts"].append(item)

    for k, v in fields.items():
        if k not in _ALLOWED_FIELDS or v is None:
            continue
        v = str(v).strip()
        if k == "role":
            if not v:
                continue          # 允许暂不指定角色
            v = validate_role(v)
        if k == "display_name":
            v = v[:60]
        if k in ("space_id", "domain"):
            v = v[:200]
        if k == "target_member_id":
            v = v[:100]
        item[k] = v

    save(data)
    return item


def remove(profile):
    """只从控制台移除映射，不动 lark-cli 里的 profile。

    lark-cli 的 `config remove` 没有 --name，一执行会清空所有 app 配置与 token，
    所以控制台故意不提供「彻底删除」。
    """
    data = load()
    before = len(data["accounts"])
    data["accounts"] = [a for a in data["accounts"] if a.get("profile") != profile]
    if len(data["accounts"]) != before:
        save(data)
        return True
    return False


def cleared_secret_of(profile):
    """占位：控制台从不持有 secret，这里恒为 None。

    保留这个函数是为了让「控制台拿不到 secret」这件事在代码里显式可查——
    tests/test_console.py 会断言它恒返回 None。
    """
    return None


# ---------------------------------------------------------------------------
# 权限自检
# ---------------------------------------------------------------------------

def scope_report(profile, role):
    """返回 {"rows": [...], "granted": n, "total": m, "missing_fatal": [...], "err": ""}。

    rows: {capability, scopes, ok, fatal, side}
    missing_fatal: 缺失的致命能力所对应的「申请用 scope」列表（每项取候选第一条）
    """
    import preflight

    is_target = (role == "target")
    granted, _open_id, err = preflight.granted_scopes(profile)
    rows = []
    missing_fatal = []
    for capability, candidates, fatal, side in preflight.scoped_requirements(is_target):
        hit = any(c in granted for c in candidates)
        rows.append({
            "capability": capability,
            "scopes": candidates,
            "ok": hit,
            "fatal": fatal,
            "side": side or "",
        })
        if not hit and fatal:
            missing_fatal.append(candidates[0])
    total = len(rows)
    ok_count = sum(1 for r in rows if r["ok"])
    return {
        "rows": rows,
        "granted": ok_count,
        "total": total,
        "missing_fatal": list(dict.fromkeys(missing_fatal)),
        "err": err,
    }


def login_scopes(role):
    """登录时该带的完整 scope 串。直接取 preflight 的常量，不另写一份。"""
    import preflight
    return preflight._TARGET_SCOPES if role == "target" else preflight._SOURCE_SCOPES


# ---------------------------------------------------------------------------
# 合并视图：把「lark-cli 事实」和「控制台语义」拼成卡片数据
# ---------------------------------------------------------------------------

def build_state():
    """返回给前端 /api/state 的完整数据。"""
    cli_ok, cli_err = True, ""
    try:
        version = lark.cli_version()
    except lark.LarkCliUnavailable as e:
        cli_ok, cli_err, version = False, str(e), ""

    profiles, prof_err = ([], "") if not cli_ok else lark.profile_list()
    auths, _ = ([], "") if not cli_ok else lark.auth_list()
    by_app = {}
    for a in auths:
        if a.get("appId"):
            by_app[a["appId"]] = a

    saved = load()
    saved_by_profile = {a.get("profile"): a for a in saved["accounts"]}
    prof_by_name = {p.get("name"): p for p in profiles}

    cards = []
    for acc in saved["accounts"]:
        profile = acc.get("profile") or ""
        p = prof_by_name.get(profile) or {}
        app_id = p.get("appId") or profile
        auth = by_app.get(app_id) or {}
        token_status = p.get("tokenStatus") or auth.get("tokenStatus") or "unknown"
        logged_in = token_status == "valid"
        user_name = p.get("user") or auth.get("userName") or ""

        card = {
            "profile": profile,
            "display_name": acc.get("display_name") or profile,
            "role": acc.get("role") or "",
            "role_label": ROLE_LABEL.get(acc.get("role") or "", "未指定"),
            "app_id": app_id,
            "brand": p.get("brand") or "",
            "exists": bool(p),
            "logged_in": logged_in,
            "token_status": token_status,
            "user_name": user_name,
            "space_id": acc.get("space_id") or "",
            "domain": acc.get("domain") or "",
            "target_member_id": acc.get("target_member_id") or "",
            "open_id": auth.get("userOpenId") or "",
            "scope_report": None,
        }
        if logged_in:
            try:
                card["scope_report"] = scope_report(profile, acc.get("role") or "source")
            except Exception as e:                      # noqa: BLE001
                card["scope_report"] = {
                    "rows": [], "granted": 0, "total": 0,
                    "missing_fatal": [], "err": f"权限检查失败: {e}",
                }
        cards.append(card)

    # lark-cli 里有、控制台没登记的 profile：给用户一个「纳管」入口，
    # 否则命令行建过的账号在界面里完全看不见。
    orphans = []
    for p in profiles:
        name = p.get("name") or ""
        if name and name not in saved_by_profile:
            orphans.append({
                "profile": name,
                "app_id": p.get("appId") or name,
                "brand": p.get("brand") or "",
                "logged_in": (p.get("tokenStatus") == "valid"),
                "user_name": p.get("user") or "",
            })

    return {
        "cli": {"ok": cli_ok, "version": version, "error": cli_err},
        "profile_error": prof_err,
        "accounts": cards,
        "orphans": orphans,
        "roles": [{"value": k, "label": v} for k, v in ROLE_LABEL.items()],
        "acc_path": ACC_PATH,
    }
