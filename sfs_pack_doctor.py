#!/usr/bin/env python3
"""体检（doctor）+ 安全修复（fix）。

只做「能从数据里判定」的问题，不猜、不改代码：
  · 包内类名在 Toolkit 里找不到（进游戏会 Missing Script）
  · 包内组件指向的脚本对象不存在
  · [Required] 的引用字段为空（parachute / heatHitbox 这类）
  · PackData 的 ShowIcon 与 Icon 自相矛盾
  · 工程里 prefab 的 m_Script 指向不存在的 GUID
  · Assets 下同名托管程序集（Unity 会卸载其中一个）

fix 只做两种不会损坏数据的操作，且动手前先备份：
  · PackData 图标标志归一化
  · 同名程序集副本迁出 Assets
"""
from __future__ import annotations

import base64
import datetime
import json
import os
import re
import shutil
from collections import Counter, defaultdict
from pathlib import Path

import sfs_pack_core as core

META_GUID = re.compile(r"^guid:[ ]*([0-9a-f]{32})", re.M)
M_SCRIPT = re.compile(r"m_Script:[ ]*\{fileID:[ ]*11500000,[ ]*guid:[ ]*([0-9a-f]{32})")
GUID_ANY = re.compile(r"guid:[ ]*([0-9a-f]{32})")
# 源码里的 [Required] 字段，用来替代写死的必填清单
REQUIRED_FIELD = re.compile(
    r"^\s*\[[^\]]*\bRequired(?:Attribute)?\b[^\]]*\]\s*(?:\[[^\]]*\]\s*)*"
    r"(?:public|private|protected|internal)\s+[\w<>\[\],.\s]+?\s+(\w+)\s*[;=]",
    re.M)

# Unity 内置资源（Default-Material / 内置贴图等）不属于工程资产，别当悬空
BUILTIN_GUIDS = {
    "0000000000000000f000000000000000",
    "0000000000000000e000000000000000",
    "0000000000000000d000000000000000",
}
# 插件包按平台分目录放同名 dll，这是正常的，不算冲突
VARIANT_DIRS = {"noeditor", "noemitandnoeditor", "editor", "x86_64", "x86", "arm64"}

# 没给 Toolkit 时的兜底规则；给了 Toolkit 就按源码里的 [Required] 来
REQUIRED_REFS = {
    "ParachuteModule": ["parachute"],
    "EngineModule": ["heatHolder", "heatHitbox"],
    "BoosterModule": ["heatHolder", "heatHitbox"],
}

# 见过的老脚本 GUID -> 新脚本类，命中就说明导出时没重定向
LEGACY_SCRIPT_GUIDS = {
    "6e0bbbc4b950ebf3eadd1da4682c9180": "ShadowTexture",
}


def _issue(code: str, level: str, title: str, detail: list[str] | None = None) -> dict:
    """拼一条问题记录。"""
    items = detail or []
    return {"code": code, "level": level, "title": title, "count": len(items), "detail": items}


def _find_game_managed(game_dir: str = "") -> list[Path]:
    """找游戏的 Managed 目录，供类型核对用。"""
    bases: list[Path] = []
    for value in (game_dir, os.environ.get("SFS_GAME_DIR", "")):
        if value:
            bases.append(Path(value))
    for drive in ("C", "D", "E", "F", "G", "H"):
        bases.append(Path(f"{drive}:/Program Files (x86)/Steam/steamapps/common"))
        bases.append(Path(f"{drive}:/SteamLibrary/steamapps/common"))
    patterns = (
        "Spaceflight Simulator*/Spaceflight Simulator*/Spaceflight Simulator*_Data/Managed",
        "Spaceflight Simulator*/Spaceflight Simulator*_Data/Managed",
    )
    found: list[Path] = []
    for base in bases:
        if not base.is_dir():
            continue
        for pattern in patterns:
            for p in base.glob(pattern):
                if p.is_dir() and p not in found:
                    found.append(p)
    return found


def _dll_classes(pack: Path, game_dir: str = "") -> tuple[set[str], dict[str, str]]:
    """收集原版与包内 DLL 里的类名，返回（简单类名集合, 类名->来源）。"""
    import sfs_assembly_rename as rn
    sources: dict[str, str] = {}
    for folder in _find_game_managed(game_dir):
        for dll in folder.glob("*.dll"):
            try:
                names = rn.assembly_type_names(dll)
            except Exception:
                continue
            for full in names:
                sources.setdefault(full.rsplit(".", 1)[-1], f"原版 DLL {dll.name}")
    if pack.is_file():
        try:
            data = json.loads(pack.read_text(encoding="utf-8-sig"))
            raw = data.get("CodeAssembly")
            if isinstance(raw, str) and raw:
                for full in rn.assembly_type_names_blob(base64.b64decode(raw, validate=True)):
                    sources.setdefault(full.rsplit(".", 1)[-1], "包内 DLL")
        except Exception:
            pass
    return set(sources), sources


def _is_empty_pptr(node) -> bool:
    """PPtr 是否指向空：必须真的是 PPtr（有 m_PathID 键），别把普通结构体当空引用。"""
    return (isinstance(node, dict)
            and "m_PathID" in node
            and node.get("m_FileID", 0) == 0
            and node.get("m_PathID", 0) == 0)


def _required_from_scripts(toolkit_root: str) -> dict[str, list[str]]:
    """从 Toolkit 源码读 [Required] 字段，按脚本文件名归类。"""
    root = Path(toolkit_root)
    if not root.is_dir():
        return {}
    base = root / "Assets/Scripts" if (root / "Assets/Scripts").is_dir() else root / "Assets"
    out: dict[str, list[str]] = defaultdict(list)
    for cs in base.rglob("*.cs"):
        try:
            text = cs.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for name in REQUIRED_FIELD.findall(text):
            if name not in out[cs.stem]:
                out[cs.stem].append(name)
    return dict(out)


def _required_rules(toolkit_root: str = "") -> dict[str, list[str]]:
    """最终必填表：源码读到的优先，读不到才用兜底。"""
    rules = {k: list(v) for k, v in REQUIRED_REFS.items()}
    if toolkit_root:
        for cls, fields in _required_from_scripts(toolkit_root).items():
            rules[cls] = fields
    return rules


def _walk_required(node, cls: str, out: list[str],
                   rules: dict[str, list[str]] | None = None) -> None:
    """只看组件顶层字段，嵌套结构里的同名字段不算这个类的必填项。"""
    if not isinstance(node, dict):
        return
    rules = rules if rules is not None else REQUIRED_REFS
    for key in rules.get(cls, []):
        if _is_empty_pptr(node.get(key)):
            out.append(f"{cls}.{key}")


def inspect_pack(pack: Path, toolkit_root: str = "", game_dir: str = "") -> dict:
    """体检一个 .pack。"""
    pack = Path(pack)
    issues: list[dict] = []
    stats: dict = {}
    rules = _required_rules(toolkit_root)
    stats["required_rules"] = len(rules)
    try:
        data = json.loads(pack.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "kind": "pack", "target": str(pack),
                "issues": [_issue("read", "error", f"读不了这个包：{exc}")], "stats": {}}

    platforms = [k for k in ("WindowsBuild", "AndroidBuild", "MacBuild", "IOS_Build")
                 if isinstance(data.get(k), str) and data[k]]
    stats["platforms"] = platforms
    if not platforms:
        issues.append(_issue("no_platform", "error", "四个平台包都是空的"))

    # 缺哪些类的定义
    try:
        classes = core.collect_monoscript_classes(pack)
    except Exception as exc:
        classes = set()
        issues.append(_issue("class_read", "warn", f"读不出包内类名：{exc}"))
    stats["classes"] = len(classes)
    if toolkit_root:
        native = core.toolkit_script_classes(toolkit_root)
        if native:
            # mod 自带 dll 提供的类本来就不在 Toolkit 里，别算成“游戏缺”
            try:
                own = core.custom_monoscript_classes(pack)
            except Exception:
                own = set()
            dll_names, _dll_sources = _dll_classes(pack, game_dir)
            stats["dll_classes"] = len(dll_names)
            stats["game_dll_dirs"] = len(_find_game_managed(game_dir))
            covered = sorted((classes - native - own) & dll_names)
            stats["dll_covered"] = len(covered)
            unknown = sorted(classes - native - own - dll_names)
            if unknown:
                detail = [f"{c}（Toolkit 和程序集里都没有）" for c in unknown[:10]]
                issues.append(_issue(
                    "unknown_class", "error",
                    f"{len(unknown)} 个类在 Toolkit 和程序集里都找不到（游戏里很可能没有）",
                    detail))
        else:
            issues.append(_issue("no_toolkit_scripts", "warn",
                                 "Toolkit 里没有 Assets/Scripts，无法核对类名"))

    # 逐平台看 bundle 内部
    import UnityPy
    for key in platforms:
        try:
            env = UnityPy.load(base64.b64decode(data[key], validate=True))
        except Exception as exc:
            issues.append(_issue("bundle_read", "error", f"{key} 解析失败：{exc}"))
            continue
        scripts = {}
        for obj in env.objects:
            if obj.type.name == "MonoScript":
                try:
                    tt = obj.read_typetree()
                except Exception:
                    continue
                scripts[obj.path_id] = tt.get("m_ClassName") or ""
        orphan_scripts = []
        empty_refs: list[str] = []
        packdata_icon = []
        for obj in env.objects:
            if obj.type.name != "MonoBehaviour":
                continue
            try:
                tt = obj.read_typetree()
            except Exception:
                continue
            pid = (tt.get("m_Script") or {}).get("m_PathID")
            cls = scripts.get(pid)
            if pid not in scripts:
                orphan_scripts.append(f"{key}: 组件 &{obj.path_id} 指向不存在的脚本对象")
                continue
            _walk_required(tt, cls or "", empty_refs, rules=rules)
            if cls == "PackData":
                show = tt.get("ShowIcon")
                icon = tt.get("Icon") or {}
                if show and _is_empty_pptr(icon):
                    packdata_icon.append(f"{key}: {tt.get('m_Name')!r} ShowIcon=1 但 Icon 为空")
        if orphan_scripts:
            issues.append(_issue("orphan_script", "error",
                                 f"{key}: {len(orphan_scripts)} 个组件指向不存在的脚本",
                                 orphan_scripts[:10]))
        if empty_refs:
            counts = Counter(empty_refs)
            detail = [f"{name} ×{n}" for name, n in counts.most_common(10)]
            issues.append(_issue("empty_required", "warn",
                                 f"{key}: {len(empty_refs)} 个必填引用为空（{len(counts)} 种字段）",
                                 detail))
        if packdata_icon:
            issues.append(_issue("packdata_icon", "warn",
                                 f"{key}: PackData 图标标志自相矛盾", packdata_icon))

    return {"ok": True, "kind": "pack", "target": str(pack), "issues": issues, "stats": stats}


def inspect_project(root: Path, toolkit_root: str = "") -> dict:
    """体检一个 Unity 工程（给工程根或 Assets 都行）。"""
    root = Path(root)
    assets = root / "Assets" if (root / "Assets").is_dir() else root
    issues: list[dict] = []
    stats: dict = {"assets": str(assets)}

    known: set[str] = set()
    for meta in assets.rglob("*.meta"):
        try:
            hit = META_GUID.search(meta.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        if hit:
            known.add(hit.group(1))
    if toolkit_root:
        # 导出工程里的脚本常在宿主 Toolkit，不在导出目录内
        for guid in _toolkit_script_guids(toolkit_root).values():
            known.add(guid.lower())
    stats["guids"] = len(known)
    if not known:
        return {"ok": False, "kind": "project", "target": str(assets),
                "issues": [_issue("no_meta", "error", "没找到任何 .meta，路径可能给错了")],
                "stats": stats}

    dead_scripts: dict[str, list[str]] = defaultdict(list)
    # 旧版脚本 GUID 单独记，方便直接告诉用户该换成哪个类
    legacy_hits: dict[str, list[str]] = defaultdict(list)
    # prefab 和 .asset 都可能挂脚本，两边都要扫（ce6 的坏 GUID 全在 .asset 里）
    script_files = sorted(assets.rglob("*.prefab")) + sorted(assets.rglob("*.asset"))
    stats["script_files"] = len(script_files)
    for f in script_files:
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for guid in M_SCRIPT.findall(text):
            if guid in LEGACY_SCRIPT_GUIDS:
                legacy_hits[guid].append(f.name)
            elif guid not in known:
                dead_scripts[guid].append(f.name)
    if legacy_hits:
        detail = [f"{g} -> {LEGACY_SCRIPT_GUIDS[g]} ×{len(v)}（例：{v[0]}）"
                  for g, v in sorted(legacy_hits.items(), key=lambda x: -len(x[1]))]
        issues.append(_issue("legacy_script", "error",
                             "用了旧版脚本 GUID，导出时没重定向", detail))
    if dead_scripts:
        detail = [f"{g} ×{len(v)}（例：{v[0]}）" for g, v in
                  sorted(dead_scripts.items(), key=lambda x: -len(x[1]))[:10]]
        issues.append(_issue("dead_script", "error",
                             f"{len(dead_scripts)} 种脚本 GUID 指向不存在的脚本", detail))

    dead_assets: dict[str, list[str]] = defaultdict(list)
    for mat in assets.rglob("*.mat"):
        try:
            text = mat.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            # type: 3 是 Unity 内置资源（shader / 内置贴图），工程里没有 meta 是正常的
            if "guid:" not in line or "type: 3" in line:
                continue
            for guid in GUID_ANY.findall(line):
                if guid not in known and guid not in BUILTIN_GUIDS:
                    dead_assets[guid].append(mat.name)
    if dead_assets:
        detail = [f"{g} ×{len(v)}（例：{v[0]}）" for g, v in
                  sorted(dead_assets.items(), key=lambda x: -len(x[1]))[:10]]
        issues.append(_issue("dead_asset", "info",
                             f"{len(dead_assets)} 种资产 GUID 在工程里查不到（可能来自别的资源包）",
                             detail))

    asm: dict[str, list[str]] = defaultdict(list)
    for dll in assets.rglob("*.dll"):
        # 平台变体目录（Odin 等插件）里的同名 dll 是正常布局
        if any(part.lower() in VARIANT_DIRS for part in dll.parts[:-1]):
            continue
        try:
            import sfs_assembly_rename as rn
            name = rn.read_assembly_name(dll)
        except Exception:
            name = dll.name
        asm[name].append(dll.relative_to(assets).as_posix())
    dup = {k: v for k, v in asm.items() if len(v) > 1}
    if dup:
        issues.append(_issue("dup_assembly", "error",
                             f"{len(dup)} 组同名程序集（Unity 会卸载其中一个）",
                             [f"{k}: {', '.join(v)}" for k, v in dup.items()]))

    return {"ok": True, "kind": "project", "target": str(assets), "issues": issues, "stats": stats}


def _toolkit_script_guids(toolkit_root: str) -> dict[str, str]:
    """读 Toolkit 里脚本类名到 GUID 的对照。"""
    root = Path(toolkit_root)
    if not root.is_dir():
        return {}
    base = root / "Assets/Scripts" if (root / "Assets/Scripts").is_dir() else root / "Assets"
    out: dict[str, str] = {}
    for meta in base.rglob("*.cs.meta"):
        try:
            hit = META_GUID.search(meta.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        if hit:
            out[meta.name[:-len(".cs.meta")]] = hit.group(1)
    return out


def _backup_root(target: Path) -> Path:
    """备份放工程外，免得被 Unity 当资源导入。"""
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + os.urandom(4).hex()
    cur = target.resolve()
    proj: Path | None = None
    for p in [cur] + list(cur.parents):
        if p.name.lower() == "assets":
            proj = p.parent   # 取最外层，避免落在导出目录自己的 Assets 旁
    if proj is not None:
        return proj.parent / f"{proj.name}_doctor_backup_{stamp}"
    return cur.parent / f"{cur.name}_doctor_backup_{stamp}"


def _redirect_legacy_guids(target: Path, toolkit_root: str) -> list[str]:
    """把 .prefab / .asset 里已知的旧脚本 GUID 指向当前 Toolkit。"""
    assets = target / "Assets" if (target / "Assets").is_dir() else target
    tk_guids = _toolkit_script_guids(toolkit_root)
    mapping: dict[str, str] = {}
    for old, cls in LEGACY_SCRIPT_GUIDS.items():
        new = tk_guids.get(cls)
        if new and new != old:
            mapping[old] = new
    if not mapping:
        return []

    backup = _backup_root(target)
    done: list[str] = []
    files = sorted(assets.rglob("*.prefab")) + sorted(assets.rglob("*.asset"))
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        new_text = text
        for old, new in mapping.items():
            pattern = re.compile(
                r"(m_Script:\s*\{fileID:\s*11500000,\s*guid:\s*)" + re.escape(old))
            new_text = pattern.sub(lambda m: m.group(1) + new, new_text)
        if new_text == text:
            continue
        dst = backup / f.relative_to(assets)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dst)
        f.write_text(new_text, encoding="utf-8")
        done.append(f"{f.name}: 旧脚本 GUID 已指向当前 Toolkit（备份在工程外）")
    return done


def fix_safe(target: Path, toolkit_root: str = "") -> tuple[list[str], list[str]]:
    """只做不会损坏数据的修复，返回（做成的, 没做的原因）。"""
    target = Path(target)
    done: list[str] = []
    skipped: list[str] = []
    if target.is_dir():
        assets = target / "Assets" if (target / "Assets").is_dir() else target
        moved = core._relocate_duplicate_code_assemblies(assets, log=lambda m: None)
        if moved:
            done += [f"同名程序集副本已迁出 Assets：{m}" for m in moved]
        else:
            skipped.append("没有需要迁出的同名程序集副本")
        redirected = _redirect_legacy_guids(target, toolkit_root)
        if redirected:
            done += redirected
        elif toolkit_root:
            skipped.append("没有旧版脚本 GUID 需要重定向")
        return done, skipped

    # 包：只修 PackData 的图标标志
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return done, [f"读不了这个包：{exc}"]
    import UnityPy
    changed = False
    for key in ("WindowsBuild", "AndroidBuild", "MacBuild", "IOS_Build"):
        raw = data.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        env = UnityPy.load(base64.b64decode(raw, validate=True))
        touched = 0
        for obj in env.objects:
            if obj.type.name != "MonoBehaviour":
                continue
            try:
                tt = obj.read_typetree()
            except Exception:
                continue
            if tt.get("ShowIcon") and _is_empty_pptr(tt.get("Icon") or {}):
                tt["ShowIcon"] = 0
                obj.save_typetree(tt)
                touched += 1
        if touched:
            data[key] = base64.b64encode(env.file.save(packer="lz4")).decode("ascii")
            changed = True
            done.append(f"{key}: {touched} 个 PackData 的 ShowIcon 改成 0（图标本来就是空的）")
    if changed:
        backup = target.with_suffix(target.suffix + ".bak")
        if not backup.exists():
            shutil.copy2(target, backup)
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        done.append(f"已写回 {target}（原文件备份为 {backup.name}）")
    elif not done:
        skipped.append("这个包没有需要安全修复的问题")
    return done, skipped


# --------------------------------------------------------------------------- #
# 摘掉「游戏不认的脚本」：先列清单，由人勾选，再动手
# --------------------------------------------------------------------------- #

# 每个类被摘掉之后会失去什么（给人做决定用）
CONSEQUENCES = {
    "RenderSortingModule": "发光/光晕的渲染层级排序失效：光效可能穿透箭体，或前后遮挡顺序错乱",
    "MathModule": "依赖它的变量运算与条件判断不再执行，相关联动/自动化失效",
    "MultiStepToggleSequenceModule": "多段开关失效，只能停在默认状态（例如分级展开不再逐段推进）",
    "RepeatMoveModule": "循环移动动画失效，部件停在初始位置",
    "FlapModule": "襟翼/翼面开合动画失效",
    "BalloonModule": "气球膨胀/浮力表现失效",
    "GravityRingModule": "重力环效果失效",
    "SurfaceShadingModule": "表面明暗着色失效，外观可能偏平或偏暗",
    "AtmosphericFlameModule": "大气层内的火焰表现失效",
    "ExternalVariableModule": "对外暴露的变量失效，其他部件读不到它",
    "VariableConverterModule": "变量换算失效",
    "DisableOnNoFlow": "断流时自动禁用失效（部件可能一直保持启用）",
    "PartVisualizer": "编辑器里的部件外观可视化失效（不影响飞行）",
    "VariablesDrawer": "变量面板绘制失效（不影响飞行）",
    "PartContextMenu": "部件右键菜单项失效",
}
GENERIC_CONSEQUENCE = ("该组件对应的功能会完全失效；如果它正好是部件核心模块"
                       "（Part / 资源 / 引擎 / 碰撞），这个部件可能放不上或直接坏掉")


def consequence_for(name: str) -> str:
    """给一个类名，返回摘掉它的后果说明。"""
    return CONSEQUENCES.get(name, GENERIC_CONSEQUENCE)


def _script_class_map(env) -> dict[int, str]:
    """bundle 里 MonoScript pathID -> 类名。"""
    out: dict[int, str] = {}
    for obj in env.objects:
        if obj.type.name != "MonoScript":
            continue
        try:
            tt = obj.read_typetree()
        except Exception:
            continue
        out[obj.path_id] = tt.get("m_ClassName") or ""
    return out


def find_unknown_components(target: Path, toolkit_root: str = "", game_dir: str = "") -> list[dict]:
    """列出「游戏里没有的脚本组件」，包和工程都支持。

    包：按类名聚合（类名来自 MonoScript），附带挂载对象名。
    工程：按脚本 GUID 聚合（工程里没有 .cs 时拿不到类名）。
    """
    target = Path(target)
    entries: list[dict] = []
    if target.is_dir():
        assets = target / "Assets" if (target / "Assets").is_dir() else target
        known: set[str] = set()
        for meta in assets.rglob("*.meta"):
            try:
                hit = META_GUID.search(meta.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                continue
            if hit:
                known.add(hit.group(1))
        dead: dict[str, list[str]] = defaultdict(list)
        # prefab 和 .asset 都可能挂脚本，两边都要扫
        files = sorted(assets.rglob("*.prefab")) + sorted(assets.rglob("*.asset"))
        for f in files:
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for guid in M_SCRIPT.findall(text):
                if guid not in known:
                    dead[guid].append(f.relative_to(assets).as_posix())
        for guid, files in dead.items():
            entries.append({"key": guid, "label": f"未知脚本 {guid[:8]}…", "kind": "project",
                            "count": len(files), "where": sorted(set(files))})
        return entries

    # 包
    import UnityPy
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return entries
    native = core.toolkit_script_classes(toolkit_root) if toolkit_root else set()
    if not native:
        # 没有 Toolkit 就没法判断哪些是「游戏不认的」，不猜
        return entries
    try:
        own = core.custom_monoscript_classes(target)
    except Exception:
        own = set()
    dll_names, _dll_sources = _dll_classes(target, game_dir)

    agg: dict[str, dict] = {}
    for key in ("WindowsBuild", "AndroidBuild", "MacBuild", "IOS_Build"):
        raw = data.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            env = UnityPy.load(base64.b64decode(raw, validate=True))
        except Exception:
            continue
        scripts = _script_class_map(env)
        gos: dict[int, str] = {}
        for obj in env.objects:
            if obj.type.name == "GameObject":
                try:
                    gos[obj.path_id] = obj.read_typetree().get("m_Name") or ""
                except Exception:
                    continue
        for obj in env.objects:
            if obj.type.name != "MonoBehaviour":
                continue
            try:
                tt = obj.read_typetree()
            except Exception:
                continue
            cls = scripts.get((tt.get("m_Script") or {}).get("m_PathID"))
            if not cls or cls in native or cls in own or cls in dll_names:
                continue
            slot = agg.setdefault(cls, {"key": cls, "label": cls, "kind": "pack",
                                        "count": 0, "platforms": [], "where": []})
            slot["count"] += 1
            if key not in slot["platforms"]:
                slot["platforms"].append(key)
            name = gos.get((tt.get("m_GameObject") or {}).get("m_PathID"), "")
            if name and len(slot["where"]) < 8:
                slot["where"].append(name)
    entries = list(agg.values())
    entries.sort(key=lambda x: -x["count"])
    return entries


def strip_unknown(target: Path, keys: list[str]) -> tuple[list[str], list[str]]:
    """把选中的脚本组件摘掉。包改 bundle，工程改 prefab 文本；改前备份。"""
    target = Path(target)
    keys = [k for k in keys if k]
    done: list[str] = []
    errors: list[str] = []
    if not keys:
        return done, ["没有勾选任何项"]

    if target.is_dir():
        return _strip_project(target, keys)
    return _strip_pack(target, keys)


def _strip_pack(pack: Path, classes: list[str]) -> tuple[list[str], list[str]]:
    """包里摘组件：断开关联并清空槽位，组件对象留作孤儿。"""
    import UnityPy
    done: list[str] = []
    errors: list[str] = []
    try:
        data = json.loads(pack.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return done, [f"读不了这个包：{exc}"]

    total = 0
    for key in ("WindowsBuild", "AndroidBuild", "MacBuild", "IOS_Build"):
        raw = data.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            env = UnityPy.load(base64.b64decode(raw, validate=True))
        except Exception as exc:
            errors.append(f"{key} 解析失败：{exc}")
            continue
        scripts = _script_class_map(env)
        victims: dict[int, int] = {}
        for obj in env.objects:
            if obj.type.name != "MonoBehaviour":
                continue
            try:
                tt = obj.read_typetree()
            except Exception:
                continue
            cls = scripts.get((tt.get("m_Script") or {}).get("m_PathID"))
            if cls in classes:
                victims[obj.path_id] = (tt.get("m_GameObject") or {}).get("m_PathID")
        if not victims:
            continue
        for obj in env.objects:
            if obj.type.name != "GameObject":
                continue
            try:
                tt = obj.read_typetree()
            except Exception:
                continue
            comps = tt.get("m_Component") or []
            keep = [c for c in comps
                    if (c.get("component") or {}).get("m_PathID") not in victims]
            if len(keep) != len(comps):
                tt["m_Component"] = keep
                obj.save_typetree(tt)
        for pid in victims:
            for obj in env.objects:
                if obj.path_id != pid:
                    continue
                tt = obj.read_typetree()
                tt["m_GameObject"] = {"m_FileID": 0, "m_PathID": 0}
                obj.save_typetree(tt)
                break
        data[key] = base64.b64encode(env.file.save(packer="lz4")).decode("ascii")
        total += len(victims)
        done.append(f"{key}: 摘掉 {len(victims)} 个组件")

    if not total:
        return done, ["这个包里没找到要摘的组件"]
    backup = pack.with_suffix(pack.suffix + ".bak")
    if not backup.exists():
        shutil.copy2(pack, backup)
    pack.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    done.append(f"已写回 {pack}（备份 {backup.name}），共摘 {total} 个")
    return done, errors


def _strip_project(root: Path, guids: list[str]) -> tuple[list[str], list[str]]:
    """工程里摘组件：整段删掉 MonoBehaviour 文档，并清掉 GameObject 里的引用。"""
    assets = root / "Assets" if (root / "Assets").is_dir() else root
    done: list[str] = []
    errors: list[str] = []
    targets = set(guids)
    doc = re.compile(r"(?m)^--- !u!(\d+) &(-?\d+)[^\n]*\n")
    touched = 0
    files = sorted(assets.rglob("*.prefab")) + sorted(assets.rglob("*.asset"))
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        docs = list(doc.finditer(text))
        if not docs:
            continue
        kill: list[tuple[int, int, str]] = []
        for i, m in enumerate(docs):
            if m.group(1) != "114":
                continue
            start = m.start()
            # 段落在下一个任意文档头结束，别把中间的 GameObject 一起删了
            end = docs[i + 1].start() if i + 1 < len(docs) else len(text)
            hit = M_SCRIPT.search(text[start:end])
            if hit and hit.group(1) in targets:
                kill.append((start, end, m.group(2)))
        if not kill:
            continue
        # .asset 只有这一个文档时删了就变空文件，留给人工处理
        if f.suffix.lower() == ".asset" and len(kill) >= len(docs):
            errors.append(f"{f.name}: 整个资产只有这个组件，未摘除（会变空文件），请手工处理")
            continue
        pieces = []
        cursor = 0
        for start, end, _pid in kill:
            pieces.append(text[cursor:start])
            cursor = end
        pieces.append(text[cursor:])
        new_text = "".join(pieces)
        for _start, _end, pid in kill:
            new_text = re.sub(r"(?m)^\s*- component: \{fileID: %s\}\n" % re.escape(pid), "", new_text)
        backup = f.with_suffix(f.suffix + ".bak")
        if not backup.exists():
            shutil.copy2(f, backup)
        f.write_text(new_text, encoding="utf-8")
        touched += 1
        done.append(f"{f.relative_to(assets).as_posix()}: 摘掉 {len(kill)} 个组件")
    if not touched:
        errors.append("工程里没找到要摘的组件")
    return done, errors

