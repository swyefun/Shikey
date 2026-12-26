"""App 信息与 DLC 列表查询

数据来源：
  1. api.steamcmd.net/v1/info/{appid}  —— Steam PICS 公共信息（depots / 最新 gid / listofdlc）
  2. store.steampowered.com/appdetails  —— 仅当上面缺少 DLC 列表时兜底补全
"""

import asyncio
from typing import Any, Dict, List, Optional

from ..constants import (
    STEAMCMD_API,
    STEAMCMD_TIMEOUT,
    STEAM_STORE_APPDETAILS,
    STEAM_STORE_TIMEOUT,
)
from ..models import AppInfo, DepotInfo
from ..network.client import HttpClient, HttpError


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float, str)):
        return str(value).strip()
    return ""


def _parse_dlc_ids(app: Dict[str, Any]) -> List[str]:
    """从 extended.listofdlc 与 depot 的 dlcappid 字段收集 DLC AppID（保持顺序去重）"""
    ids: List[str] = []

    def add(raw: Any) -> None:
        text = _as_str(raw)
        if text.isdigit() and text not in ids:
            ids.append(text)

    extended = app.get("extended") or {}
    if isinstance(extended, dict):
        dlc_node = extended.get("listofdlc")
        if isinstance(dlc_node, list):
            for item in dlc_node:
                add(item)
        elif isinstance(dlc_node, str):
            for part in dlc_node.split(","):
                add(part.strip())

    # PICS 的 listofdlc 超过 64 条会被服务端截断，用 depot 上的 dlcappid 补齐
    depots = app.get("depots")
    if isinstance(depots, dict):
        for key, depot in depots.items():
            if not str(key).isdigit() or not isinstance(depot, dict):
                continue
            if depot.get("dlcappid") is not None:
                add(depot.get("dlcappid"))

    return ids


def _parse_depots(app_id: str, app: Dict[str, Any], app_name: str, is_dlc: bool) -> List[DepotInfo]:
    result: List[DepotInfo] = []
    depots = app.get("depots")
    if not isinstance(depots, dict):
        return result

    for key, depot in depots.items():
        if not str(key).isdigit() or not isinstance(depot, dict):
            continue  # branches / privatebranches / hasdepotsindlc 等非仓库节点
        if depot.get("depotfromapp") is not None:
            continue  # 指向其他 app 的共享仓库，不属于本 app

        manifest_id = ""
        manifests = depot.get("manifests")
        if isinstance(manifests, dict):
            public = manifests.get("public")
            if isinstance(public, dict):
                manifest_id = _as_str(public.get("gid"))

        result.append(
            DepotInfo(
                depot_id=str(key),
                manifest_id=manifest_id,
                app_id=app_id,
                app_name=app_name,
                is_dlc=is_dlc,
            )
        )
    return result


class AppInfoService:
    """通过 Steam PICS 公共接口查询 App 与 DLC 信息"""

    def __init__(self, client: HttpClient, logger):
        self.client = client
        self.logger = logger

    async def fetch_app_info(self, app_id: str, *, is_dlc: bool = False) -> Optional[AppInfo]:
        """查询单个 app 的仓库、最新清单 gid、DLC 列表；失败返回 None"""
        url = STEAMCMD_API.format(app_id=app_id)
        try:
            payload = await self.client.get_json(
                url, timeout=STEAMCMD_TIMEOUT, retries=2, backoff=1.5
            )
        except HttpError as e:
            self.logger.warning(f"查询 {app_id} 信息失败: {e}")
            return None

        data = payload.get("data") if isinstance(payload, dict) else None
        app = data.get(str(app_id)) if isinstance(data, dict) else None
        if not isinstance(app, dict):
            self.logger.warning(f"steamcmd 未返回 {app_id} 的数据")
            return None

        common = app.get("common") if isinstance(app.get("common"), dict) else {}
        name = _as_str(common.get("name")) or f"App {app_id}"
        app_type = _as_str(common.get("type")).lower()
        parent_id = _as_str(common.get("parent"))
        if app_type == "dlc" or is_dlc:
            is_dlc = True

        info = AppInfo(
            app_id=str(app_id),
            name=name,
            depots=_parse_depots(str(app_id), app, name, is_dlc),
            dlc_ids=[] if is_dlc else _parse_dlc_ids(app),
            is_dlc=is_dlc,
            parent_id=parent_id,
        )
        return info

    async def fetch_store_dlc_ids(self, app_id: str) -> List[str]:
        """Steam 商店接口补全 DLC 列表（cc=us，避免锁区游戏返回 success=false）"""
        url = (
            f"{STEAM_STORE_APPDETAILS}?appids={app_id}&cc=us&l=english"
        )
        try:
            payload = await self.client.get_json(
                url, timeout=STEAM_STORE_TIMEOUT, retries=1, backoff=1.0
            )
        except HttpError as e:
            self.logger.debug(f"商店 DLC 列表查询失败({app_id}): {e}")
            return []

        entry = payload.get(str(app_id)) if isinstance(payload, dict) else None
        if not isinstance(entry, dict) or not entry.get("success"):
            return []
        data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
        ids: List[str] = []
        for item in data.get("dlc") or []:
            text = _as_str(item)
            if text.isdigit() and text not in ids:
                ids.append(text)
        return ids

    async def fetch_game_with_dlcs(self, app_id: str):
        """查询主游戏 + 所有 DLC 的信息

        返回 (主游戏 AppInfo 或 None, DLC AppInfo 列表)。某个 DLC 查询失败时
        仍保留一个只有 AppID 的占位 AppInfo，Lua 里至少会写 addappid(dlc_id)。
        """
        base = await self.fetch_app_info(app_id)
        if base is None:
            return None, []

        # steamcmd 没给 DLC 列表时，用 Steam 商店接口补全
        if not base.dlc_ids:
            store_ids = await self.fetch_store_dlc_ids(app_id)
            if store_ids:
                base.dlc_ids = store_ids
                self.logger.info(f"从 Steam 商店补全 DLC 列表: {', '.join(store_ids)}")

        if not base.dlc_ids:
            return base, []

        semaphore = asyncio.Semaphore(6)
        dlc_infos: List[AppInfo] = [None] * len(base.dlc_ids)  # type: ignore[list-item]

        async def fetch_one(index: int, dlc_id: str) -> None:
            async with semaphore:
                info = await self.fetch_app_info(dlc_id, is_dlc=True)
            if info is None:
                info = AppInfo(app_id=dlc_id, name=f"DLC {dlc_id}", is_dlc=True, parent_id=app_id)
            if not info.parent_id:
                info.parent_id = app_id
            dlc_infos[index] = info

        await asyncio.gather(
            *(fetch_one(i, dlc_id) for i, dlc_id in enumerate(base.dlc_ids))
        )
        return base, dlc_infos