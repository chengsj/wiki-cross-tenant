"""跨租户迁移控制台（本地 Web）。

浏览器只跟本进程说话，本进程再通过 lark-cli 子进程跟飞书说话。
迁移逻辑（share-copy / fix-mentions / migrate-comments）原样复用，
控制台只负责「配置 → 浏览 → 触发 → 查看」四件事。
"""
