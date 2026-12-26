"""Steam 目录与解锁工具配置探测"""

import re
from pathlib import Path
from typing import List

import vdf  # noqa: F401  (保留依赖，供外部脚本复用)


def is_opensteamtool(steam_path: Path) -> bool:
    """是否安装了 OpenSteamTool（新版 SteamTools 生态，Lua 放 config/lua，清单放 config/depotcache）"""
    sp = Path(steam_path)
    return (
        (sp / "opensteamtool.toml").exists()
        or (sp / "OpenSteamTool.dll").exists()
        or (sp / "config" / "lua").is_dir()
    )


def _lua_paths_from_toml(steam_path: Path) -> List[Path]:
    """读取 opensteamtool.toml 里 [lua] paths = [...] 自定义的 Lua 目录"""
    toml = Path(steam_path) / "opensteamtool.toml"
    if not toml.exists():
        return []
    try:
        text = toml.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    section = re.search(r"(?ms)^\s*\[lua\]\s*(.*?)(?=^\s*\[|\Z)", text)
    if not section:
        return []
    arr = re.search(r"(?ms)^\s*paths\s*=\s*\[(.*?)\]", section.group(1))
    if not arr:
        return []
    paths: List[Path] = []
    for m in re.finditer(r'"([^"]+)"|\'([^\']+)\'', arr.group(1)):
        raw = m.group(1) or m.group(2)
        if raw:
            paths.append(Path(raw))
    return paths


def get_lua_dir(steam_path: Path) -> Path:
    """Lua 清单输出目录"""
    sp = Path(steam_path)
    if is_opensteamtool(sp):
        for p in _lua_paths_from_toml(sp):
            if str(p).strip():
                return p
        return sp / "config" / "lua"
    return sp / "config" / "stplug-in"


def get_depot_cache_dir(steam_path: Path) -> Path:
    """depotcache 清单目录"""
    sp = Path(steam_path)
    if is_opensteamtool(sp):
        return sp / "config" / "depotcache"
    return sp / "depotcache"


def get_stplug_dir(steam_path: Path) -> Path:
    """KeySteamTool / 经典 SteamTools 的 stplug-in 目录（.ks / .lua 插件目录）"""
    return Path(steam_path) / "config" / "stplug-in"


def is_keysteamtool(steam_path: Path) -> bool:
    """是否安装了 KeySteamTool（keysteamtool 目录 / bin\\shikieiki.dll / 已有 .ks 文件）"""
    sp = Path(steam_path)
    if (sp / "keysteamtool").is_dir() or (sp / "bin" / "shikieiki.dll").exists():
        return True
    stplug = get_stplug_dir(sp)
    return stplug.is_dir() and any(stplug.glob("*.ks"))


def get_tool_display_name(steam_path: Path) -> str:
    names: List[str] = []
    if is_opensteamtool(steam_path):
        names.append("OpenSteamTool")
    else:
        names.append("SteamTools")
    if is_keysteamtool(steam_path):
        names.append("KeySteamTool")
    return " + ".join(names)