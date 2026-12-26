import vdf
from typing import Dict, List

from .base import UnlockTool
from ..models import AppInfo, DepotInfo


class GreenLuma(UnlockTool):
    """GreenLuma 解锁工具实现

    - AppList/*.txt：写入 主 AppID、所有 DLC AppID、所有仓库 DepotID（按序号命名）
    - config/config.vdf：InstallConfigStore/Software/Valve/Steam/depots 下写入
      各仓库的 DecryptionKey（修复旧版把 depots 写到 vdf 根节点导致不生效的问题）
    """

    async def setup(
        self,
        depot_data: List[DepotInfo],
        app_id: str,
        *,
        dlc_infos: List[AppInfo] = None,
        dlc_keys: Dict[str, str] = None,
        **kwargs,
    ) -> bool:
        dlc_infos = dlc_infos or []

        # ---- AppList ----
        applist_dir = self.steam_path / "AppList"
        applist_dir.mkdir(parents=True, exist_ok=True)
        for f in applist_dir.glob("*.txt"):
            f.unlink()

        ids: List[str] = []

        def add(value: str) -> None:
            value = str(value)
            if value and value not in ids:
                ids.append(value)

        add(app_id)
        for dlc in dlc_infos:
            add(dlc.app_id)
        for depot in depot_data:
            add(depot.depot_id)
        for dlc_id, key in (dlc_keys or {}).items():
            if key:
                add(dlc_id)

        for idx, entry_id in enumerate(ids, 1):
            (applist_dir / f"{idx}.txt").write_text(entry_id, encoding="utf-8")
        self.log_info(f"AppList 已写入 {len(ids)} 个 AppID: {applist_dir}")

        # ---- config.vdf 解密密钥 ----
        config_path = self.steam_path / "config" / "config.vdf"
        try:
            content = vdf.loads(config_path.read_text(encoding="utf-8", errors="ignore"))
            node = content
            for key in ("InstallConfigStore", "Software", "Valve", "Steam"):
                child = node.get(key)
                if not isinstance(child, dict):
                    child = {}
                    node[key] = child
                node = child
            depots = node.get("depots")
            if not isinstance(depots, dict):
                depots = {}
                node["depots"] = depots

            changed = False
            for depot in depot_data:
                if not depot.decryption_key:
                    continue
                entry = depots.get(depot.depot_id)
                if not isinstance(entry, dict):
                    entry = {}
                    depots[depot.depot_id] = entry
                if entry.get("DecryptionKey") != depot.decryption_key:
                    entry["DecryptionKey"] = depot.decryption_key
                    changed = True

            if changed:
                backup = config_path.with_name("config.vdf.bak_onekey")
                if not backup.exists():
                    backup.write_bytes(config_path.read_bytes())
                tmp = config_path.with_name("config.vdf.tmp")
                tmp.write_text(vdf.dumps(content), encoding="utf-8")
                tmp.replace(config_path)
                self.log_info(f"已将 {len(depot_data)} 个仓库的解密密钥写入 config.vdf")
            return True
        except Exception as e:
            self.log_error(f"写入 GreenLuma 配置失败: {e}")
            return False