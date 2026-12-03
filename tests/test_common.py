"""lark-cli 返回形状的兼容性回归测试。

不依赖 pytest，直接跑：
    python tests/test_common.py

背景（2026-12-03 实测）：
    lark-cli 1.0.100 的 `api` 子命令返回 {"ok": true, "identity": ..., "data": ...}，
    **没有 code 字段**。早期代码用 `res.get("code") != 0` 判断成败，
    于是每一次成功调用都被判成失败，报 `[None] `（连错误信息都没有），
    表现为「真实租户上一个接口都调不通，但演示模式全绿」。

这组用例把两种形状都钉住：只有真的失败才算失败。
"""
import importlib.util
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import common
from common import LarkCliError, _unwrap


CHECKS = []


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------------------
# _unwrap：两种返回形状
# ---------------------------------------------------------------------------

@check("新版形状 {ok:true,data} 判成功（没有 code 字段）")
def test_new_shape_ok():
    ok, code, msg = _unwrap({"ok": True, "identity": "user", "data": {"items": [1]}})
    assert ok is True, (ok, code, msg)
    assert code == 0


@check("旧版形状 {code:0,data} 判成功")
def test_old_shape_ok():
    ok, code, msg = _unwrap({"code": 0, "data": {"items": []}, "msg": "success"})
    assert ok is True, (ok, code)


@check("新版失败 {ok:false,error:{code,message}} 判失败并带出 code 与 message")
def test_new_shape_fail():
    ok, code, msg = _unwrap({
        "ok": False,
        "error": {"code": 99991679, "message": "permission denied"},
    })
    assert ok is False
    assert code == 99991679, code
    assert "permission" in msg, msg


@check("旧版失败 {code:1254002,msg} 判失败")
def test_old_shape_fail():
    ok, code, msg = _unwrap({"code": 1254002, "msg": "space not found"})
    assert ok is False
    assert code == 1254002
    assert "space" in msg


@check("ok:false 但没有 error 细节时，至少有一句可读的失败理由")
def test_fail_without_detail():
    ok, code, msg = _unwrap({"ok": False})
    assert ok is False
    assert msg, "不能返回空消息，界面上会显示成空白错误"


# ---------------------------------------------------------------------------
# _api_once：用假的 lark_cli 验证「成功不再抛异常」「失败仍抛」
# ---------------------------------------------------------------------------

def _patched_api_once(fake):
    """把 common.lark_cli 换成 fake，跑一次 _api_once。"""
    orig = common.lark_cli
    common.lark_cli = fake
    try:
        return common._api_once("GET", "/open-apis/x", profile="p")
    finally:
        common.lark_cli = orig


@check("_api_once：新版成功形状原样返回 data")
def test_api_once_new_shape():
    data = _patched_api_once(
        lambda *a, **k: {"ok": True, "data": {"items": [{"a": 1}]}})
    assert data == {"items": [{"a": 1}]}, data


@check("_api_once：失败时抛 LarkCliError，且 code/message 可读")
def test_api_once_fail():
    try:
        _patched_api_once(lambda *a, **k: {
            "ok": False, "error": {"code": 1063002, "message": "no external access"}})
    except LarkCliError as e:
        assert e.code == 1063002, e.code
        assert "external" in str(e), str(e)
        return "抛了 LarkCliError(1063002)"
    raise AssertionError("失败形状必须抛异常，不能当成成功")


@check("_api_once：结果为空 dict 时返回 {}（不误判为失败）")
def test_api_once_empty_data():
    data = _patched_api_once(lambda *a, **k: {"ok": True, "data": None})
    assert data == {}, data


# ---------------------------------------------------------------------------
# console.lark.cli_version：页头徽标不要重复前缀
# ---------------------------------------------------------------------------

@check("cli_version 去掉「lark-cli version」前缀（避免显示两个 lark-cli）")
def test_cli_version_strip():
    sys.path.insert(0, os.path.join(ROOT, "console"))
    spec = importlib.util.spec_from_file_location(
        "console_lark", os.path.join(ROOT, "console", "lark.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class R:
        rc = 0
        out = "lark-cli version 1.0.100\n"
        err = ""

    orig = mod._run
    mod._run = lambda *a, **k: R()
    try:
        v = mod.cli_version()
    finally:
        mod._run = orig
    assert v == "1.0.100", repr(v)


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
