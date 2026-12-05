#!/usr/bin/env python3
"""检查 CLI / TUI / PyQt 三端文案键是否对齐。"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import sfs_pack_tool_logic as logic  # noqa: E402


def load_text_module(name: str) -> dict:
    """从入口文件里取 TEXT 字典。"""
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.TEXT


def used_keys(files: list[str], patterns: list[re.Pattern]) -> set[str]:
    """从源码里找出所有实际引用的文案键。"""
    found: set[str] = set()
    for name in files:
        src = (HERE / name).read_text(encoding="utf-8", errors="ignore")
        for pattern in patterns:
            found.update(pattern.findall(src))
    return found


def report(label: str, missing: set[str]) -> bool:
    """打印一项检查结果。"""
    if missing:
        print(f"[FAIL] {label}: {len(missing)} 项 -> {', '.join(sorted(missing)[:12])}")
        return False
    print(f"[ OK ] {label}")
    return True


def main() -> int:
    """入口：全部对齐返回 0。"""
    zh = set(logic.TEXT.get("zh", {}))
    en = set(logic.TEXT.get("en", {}))
    tui_zh = set(load_text_module("sfs_pack_tui"))
    tui_en = set(load_text_module("sfs_pack_tui_en"))

    t_pat = re.compile(r'\bt\(\s*["\']([\w]+)["\']')
    self_t_pat = re.compile(r'\.t\(\s*["\']([\w]+)["\']')
    app_keys = used_keys(["sfs_pack_cli.py", "sfs_pack_tool_gui.py"], [self_t_pat, t_pat])
    tui_keys = used_keys(["sfs_pack_tui_core.py"], [
        re.compile(r'\bT\(\s*["\']([\w]+)["\']'),
        re.compile(r'\bTD\(\s*["\']([\w]+)["\']'),
        re.compile(r'"title":\s*"([\w]+)"'),
    ])

    ok = True
    ok &= report("GUI/CLI 中英键集合一致", zh ^ en)
    ok &= report("TUI 中英键集合一致", tui_zh ^ tui_en)
    ok &= report("GUI/CLI 引用的键都存在", app_keys - en)
    ok &= report("TUI 引用的键都存在", tui_keys - tui_en)
    print(f"键数：GUI/CLI {len(zh)}，TUI {len(tui_zh)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
