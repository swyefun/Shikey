import asyncio
import time
import traceback
from typing import Dict, List

from . import __version__, __author__
from .constants import BANNER, CACHE_DIR
from .config import ConfigManager
from .logger import Logger
from .models import AppInfo, DepotInfo, ManifestResult
from .network.client import HttpClient
from .services.appinfo import AppInfoService
from .services.keystore import KeyStore
from .services.manifest import ManifestService
from .tools.greenluma import GreenLuma
from .tools.keysteam import KeySteamTool
from .tools.steamtools import SteamTools
from .utils.steam import (
    get_depot_cache_dir,
    get_lua_dir,
    get_stplug_dir,
    get_tool_display_name,
    is_keysteamtool,
)


class OnekeyApp:
    """Shikey 主应用（基于 Onekey 修改）"""

    def __init__(self):
        self.config = ConfigManager()
        self.logger = Logger(
            "Shikey",
            debug_mode=self.config.app_config.debug_mode,
            log_file=self.config.app_config.logging_files,
        )
        self.client = HttpClient(
            proxy=self.config.app_config.proxy, logger=self.logger
        )

    def show_banner(self):
        """显示横幅"""
        self.logger.info(BANNER)
        self.logger.info("Shikey - 基于 Onekey 修改 (GPL 2.0)")
        self.logger.info(f"作者: {__author__} | 版本: {__version__}")
        self.logger.info("项目仓库: GitHub: https://github.com/swyefun/Shikey")
        self.logger.info("原项目(原作者): GitHub: https://github.com/ikunshare/Onekey")
        self.logger.warning(
            "提示: 请确保已安装Windows 10/11并正确配置Steam;SteamTools/OpenSteamTool/KeySteamTool/GreenLuma"
        )
        if self.config.app_config.proxy:
            self.logger.info(f"已配置代理: {self.config.app_config.proxy}")
        if not self.config.app_config.manifesthub_api_key:
            self.logger.info(
                "未配置 ManifestHub_API_Key，将使用 请求码+Steam CDN 方式下载清单（无需 Key 也能用）"
            )

    # ------------------------------------------------------------- helpers
    def _build_depots(
        self,
        base: AppInfo,
        dlc_infos: List[AppInfo],
        key_store: KeyStore,
    ) -> List[DepotInfo]:
        """合并主游戏仓库与所有 DLC 仓库，并填入解密密钥"""
        depots: List[DepotInfo] = []
        for depot in base.depots:
            depot.decryption_key = key_store.get_depot_key(depot.depot_id)
            depots.append(depot)
        for dlc in dlc_infos:
            for depot in dlc.depots:
                depot.decryption_key = key_store.get_depot_key(depot.depot_id)
                depots.append(depot)
        return depots

    async def _download_manifests(
        self, depots: List[DepotInfo], manifest_service: ManifestService
    ) -> Dict[str, ManifestResult]:
        """并发（最多 3 个）下载缺失的清单"""
        unique: List[DepotInfo] = []
        seen = set()
        for depot in depots:
            if depot.depot_id in seen:
                continue
            seen.add(depot.depot_id)
            unique.append(depot)

        total = len(unique)
        semaphore = asyncio.Semaphore(3)
        results: Dict[str, ManifestResult] = {}

        async def worker(index: int, depot: DepotInfo) -> None:
            async with semaphore:
                res = await manifest_service.fetch(depot.depot_id, depot.manifest_id)
                if not res.ok:
                    # 整轮失败：多为瞬时限流/网络抖动，稍等后清空来源冷却再重试一次
                    await asyncio.sleep(2.0)
                    manifest_service.clear_cooldowns()
                    res = await manifest_service.fetch(depot.depot_id, depot.manifest_id)
                results[depot.depot_id] = res
                label = (
                    f"{depot.depot_id}_{depot.manifest_id}.manifest"
                    if depot.manifest_id
                    else depot.depot_id
                )
                tag = f"DLC {depot.app_id}" if depot.is_dlc else "本体"
                if res.ok and res.skipped:
                    self.logger.info(f"[{index}/{total}] [{tag}] 已存在清单: {label}")
                elif res.ok:
                    self.logger.info(
                        f"[{index}/{total}] [{tag}] 清单下载成功: {label} ({res.message})"
                    )
                else:
                    self.logger.error(
                        f"[{index}/{total}] [{tag}] 清单下载失败: {label} -> {res.message}"
                    )

        await asyncio.gather(
            *(worker(i, depot) for i, depot in enumerate(unique, 1))
        )
        return results

    # ---------------------------------------------------------------- main
    async def run(self, app_id: str):
        """运行主程序"""
        try:
            self.logger.info(f"正在处理游戏 {app_id}...")
            self.logger.info(f"Steam 目录: {self.config.steam_path}")

            tool_name = get_tool_display_name(self.config.steam_path)
            lua_dir = get_lua_dir(self.config.steam_path)
            depot_cache = get_depot_cache_dir(self.config.steam_path)
            self.logger.info(
                f"检测到解锁环境: {tool_name} | Lua目录: {lua_dir} | 清单目录: {depot_cache}"
            )

            # ---------- 第 1 步: 游戏 / DLC 信息 ----------
            self.logger.info("第 1/4 步: 查询游戏与 DLC 信息...")
            app_service = AppInfoService(self.client, self.logger)
            base, dlc_infos = await app_service.fetch_game_with_dlcs(app_id)
            if base is None:
                self.logger.error(
                    "获取游戏信息失败：请检查 AppID 是否正确，或稍后重试（api.steamcmd.net 可能暂时不可用）"
                )
                return

            self.logger.info(f"游戏名称: {base.name}")
            self.logger.info(
                f"主游戏仓库 {len(base.depots)} 个: "
                f"{', '.join(d.depot_id for d in base.depots) or '无'}"
            )
            if dlc_infos:
                self.logger.info(f"检测到 {len(dlc_infos)} 个 DLC:")
                for dlc in dlc_infos:
                    self.logger.info(
                        f"  - DLC {dlc.app_id} | {dlc.name} | 仓库 {len(dlc.depots)} 个: "
                        f"{', '.join(d.depot_id for d in dlc.depots) or '无'}"
                    )
            else:
                self.logger.info("该游戏没有 DLC（或 DLC 列表为空）")

            # ---------- 第 2 步: 密钥库 ----------
            self.logger.info("第 2/4 步: 加载 depot 解密密钥库...")
            key_store = KeyStore(self.client, self.logger, CACHE_DIR / "keystore")
            await key_store.ensure_loaded()

            main_key = key_store.get_depot_key(app_id)
            app_token = key_store.get_app_token(app_id)
            dlc_keys = {
                dlc.app_id: key_store.get_depot_key(dlc.app_id) for dlc in dlc_infos
            }
            dlc_tokens = {}
            for dlc in dlc_infos:
                token = key_store.get_app_token(dlc.app_id)
                if token:
                    dlc_tokens[dlc.app_id] = token

            depots = self._build_depots(base, dlc_infos, key_store)
            with_key = sum(1 for d in depots if d.decryption_key)
            self.logger.info(
                f"共 {len(depots)} 个仓库，其中 {with_key} 个已找到解密密钥"
            )
            missing_key = [d.depot_id for d in depots if not d.decryption_key]
            if missing_key:
                self.logger.warning(
                    f"密钥库中缺少以下仓库的解密密钥: {', '.join(missing_key)}"
                )

            # ---------- 第 3 步: 清单 ----------
            self.logger.info("第 3/4 步: 检查并下载清单 (depotcache)...")
            depot_cache.mkdir(parents=True, exist_ok=True)
            manifest_service = ManifestService(
                self.client,
                self.logger,
                depot_cache,
                api_key=self.config.app_config.manifesthub_api_key,
                steam_path=self.config.steam_path,
            )

            started = time.time()
            results = await self._download_manifests(depots, manifest_service)
            total = len(results)
            ok_count = sum(1 for r in results.values() if r.ok)
            skipped_count = sum(1 for r in results.values() if r.ok and r.skipped)
            failed = [(k, r.message) for k, r in results.items() if not r.ok]
            self.logger.info(
                f"清单检查完成: 共 {total} 个 | 新下载 {ok_count - skipped_count} 个 | "
                f"已存在 {skipped_count} 个 | 失败 {len(failed)} 个 | "
                f"耗时 {time.time() - started:.1f}s"
            )
            for depot_id, msg in failed:
                self.logger.error(f"  失败仓库 {depot_id}: {msg}")

            # ---------- 第 4 步: 写解锁配置 ----------
            self.logger.info("第 4/4 步: 生成解锁配置...")
            print("\n请选择解锁工具:")
            print(f"1. SteamTools / OpenSteamTool  (当前检测到: {tool_name})")
            print(f"2. KeySteamTool (.ks 配置)     (当前检测到: {'KeySteamTool' if is_keysteamtool(self.config.steam_path) else '未检测到'})")
            print("3. GreenLuma")
            choice = input("请输入选择 (1/2/3): ").strip()
            if choice not in ("1", "2", "3"):
                self.logger.error("无效的选择")
                return

            if choice == "1":
                lock_choice = input(
                    "是否锁定版本 (推荐, 将用 setManifestid 固定为本次清单)?(y/n): "
                ).strip().lower()
                version_lock = lock_choice in ("y", "yes")
                tool = SteamTools(self.config.steam_path, self.logger)
                success = await tool.setup(
                    depots,
                    app_id,
                    app_name=base.name,
                    main_key=main_key,
                    app_token=app_token,
                    dlc_infos=dlc_infos,
                    dlc_keys=dlc_keys,
                    dlc_tokens=dlc_tokens,
                    version_lock=version_lock,
                    lua_dir=lua_dir,
                )
            elif choice == "2":
                ks_file = get_stplug_dir(self.config.steam_path) / f"{app_id}.ks"
                overwrite = False
                if ks_file.exists():
                    overwrite = input(
                        f"已存在 {ks_file}\n是否用本次数据覆盖重新生成？(旧文件会备份为 .ks.bak) (y/n): "
                    ).strip().lower() in ("y", "yes")
                tool = KeySteamTool(self.config.steam_path, self.logger)
                success = await tool.setup(
                    depots,
                    app_id,
                    app_name=base.name,
                    main_key=main_key,
                    app_token=app_token,
                    dlc_infos=dlc_infos,
                    dlc_keys=dlc_keys,
                    dlc_tokens=dlc_tokens,
                    overwrite=overwrite,
                )
            else:
                tool = GreenLuma(self.config.steam_path, self.logger)
                success = await tool.setup(
                    depots,
                    app_id,
                    dlc_infos=dlc_infos,
                    dlc_keys=dlc_keys,
                )

            if success:
                if failed:
                    self.logger.warning(
                        "解锁配置已生成，但仍有清单下载失败；缺失清单的仓库可能无法正常下载游戏内容，"
                        "可稍后重新运行本程序补下（已存在的清单会自动跳过）"
                    )
                self.logger.info("游戏解锁配置成功！")
                self.logger.info("重启Steam后生效")
            else:
                self.logger.error("配置失败")

        except Exception:
            self.logger.error(f"运行错误:\n{traceback.format_exc()}")
        finally:
            await self.client.close()


async def main():
    """程序入口"""
    app = OnekeyApp()
    app.show_banner()

    raw = input("\n请输入游戏AppID: ").strip()
    app_id_list = [part for part in raw.replace(",", "-").replace(" ", "-").split("-") if part.isdigit()]
    if not app_id_list:
        app.logger.error("App ID无效")
        return

    await app.run(app_id_list[0])