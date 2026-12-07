# -*- coding: utf-8 -*-
"""素材库必须有可见上传入口，上传完自动刷新。

真机问题：素材库空态写着“上传视频或图片后会出现在这里”，但面板里没有上传按钮，
用户只能去找底部输入框的“＋素材”。这里钉住前端接线与后端入口。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT.parent / "frontend" / "src" / "App.vue"
SERVER = ROOT / "agent_framework" / "server.py"

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def main() -> int:
    app = APP.read_text(encoding="utf-8")
    server = SERVER.read_text(encoding="utf-8")
    check('<label class="lib-add-btn"' in app
          and 'accept="video/*,image/*"' in app,
          "素材库用原生 label 文件选择器，避免程序化 click 被浏览器拦截")
    check("上传视频/图片" in app and "@change=\"onLibraryFiles\"" in app,
          "素材库顶部有可见上传入口并接到上传处理")
    check('@drop.prevent.stop="onLibraryDrop"' in app
          and "async function onLibraryDrop" in app,
          "素材库面板本身支持拖放上传，不冒泡到聊天附件")
    check("uploadFiles(files, { attach: false })" in app
          and "await loadMaterials()" in app,
          "素材库上传只入库，并在完成后自动刷新列表")
    check('@app.post("/upload")' in server
          and 'kinds=("video", "image")' in server,
          "后端上传入口存在，素材库只列视频/图片")
    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
