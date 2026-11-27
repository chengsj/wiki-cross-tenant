"""验证 lark.py 对「含 & 的真实授权链接」的处理。

单独跑：python tests/manual_qr_check.py
（这是手工验证脚本，不在自动测试里——它会真的调 lark-cli 生成二维码。）
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "console"))

import lark  # noqa: E402

# 真实授权链接的形态：?flow_id=...&user_code=...
URL = ("https://accounts.feishu.cn/oauth/v1/device/verify"
       "?flow_id=ONCNWO7cvbLKOOOOOOOOOOObUNKoHQSO73FxjxEgKeq7&user_code=KJGG-GZFL")

data_url, err = lark.auth_qrcode_data_url(URL, size=240)
print("err      :", repr(err))
print("data_url :", (data_url[:48] + "...") if data_url else "(空)")
print("长度     :", len(data_url))
assert not err, f"二维码生成失败: {err}"
assert data_url.startswith("data:image/png;base64,")

# 确认没有临时文件残留
leftovers = [f for f in os.listdir(tempfile.gettempdir()) if f.startswith("qr-") and f.endswith(".png")]
print("临时 png 残留:", leftovers)

# 顺带验证 scope 归一化
import time
t0 = time.time()
st, serr = lark.auth_status("cli_aaf7a1a7a6785bb3")
print("auth_status:", {k: (v[:20] if isinstance(v, str) and k == "scope" else v)
                      for k, v in (st or {}).items()})
print("耗时: %.1fs" % (time.time() - t0))
print("\nOK")
