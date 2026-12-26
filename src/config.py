import json
import sys
import winreg
from pathlib import Path
from typing import Dict, Optional

from .constants import CONFIG_FILE
from .models import AppConfig

DEFAULT_CONFIG = {
    "Github_Personal_Token": "",
    "ManifestHub_API_Key": "",
    "Custom_Steam_Path": "",
    "Proxy": "",
    "Debug_Mode": False,
    "Logging_Files": True,
    "Help": (
        "ManifestHub_API_Key: ManifestHub 清单 API 的可选密钥(24小时有效)，不填则走 请求码+Steam CDN; "
        "Custom_Steam_Path: 留空自动检测; "
        "Proxy: 留空使用系统代理/环境变量代理, 例 http://127.0.0.1:7890"
    ),
}


class ConfigManager:
    """配置管理器"""

    def __init__(self):
        self.config_path = CONFIG_FILE
        self._config_data: Dict = {}
        self.app_config: AppConfig = AppConfig()
        self.steam_path: Optional[Path] = None
        self._load_config()

    def _generate_config(self) -> None:
        """生成默认配置文件"""
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, indent=2, ensure_ascii=False)
            print("已生成默认配置文件 config.json（可直接使用，也可按需填写 ManifestHub_API_Key / Proxy 等项）")
        except IOError as e:
            print(f"配置文件创建失败: {str(e)}")
            sys.exit(1)

    def _load_config(self) -> None:
        """加载配置文件"""
        if not self.config_path.exists():
            self._generate_config()

        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                self._config_data = json.load(f)
        except json.JSONDecodeError:
            print("配置文件损坏，正在重新生成...")
            self._generate_config()
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    self._config_data = json.load(f)
            except Exception as e:
                print(f"配置加载失败: {str(e)}")
                sys.exit(1)
        except Exception as e:
            print(f"配置加载失败: {str(e)}")
            sys.exit(1)

        self.app_config = AppConfig(
            github_token=self._config_data.get("Github_Personal_Token", "") or "",
            custom_steam_path=self._config_data.get("Custom_Steam_Path", "") or "",
            debug_mode=bool(self._config_data.get("Debug_Mode", False)),
            logging_files=bool(self._config_data.get("Logging_Files", True)),
            manifesthub_api_key=self._config_data.get("ManifestHub_API_Key", "") or "",
            proxy=self._config_data.get("Proxy", "") or "",
        )

        self.steam_path = self._get_steam_path()

    def _get_steam_path(self) -> Path:
        """获取 Steam 安装路径：优先自定义路径，其次注册表 HKCU / HKLM"""
        if self.app_config.custom_steam_path:
            return Path(self.app_config.custom_steam_path)

        attempts = [
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ]
        for hive, subkey, value in attempts:
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    path = Path(winreg.QueryValueEx(key, value)[0])
                    if path.exists():
                        return path
            except OSError:
                continue

        print("Steam 路径获取失败：请安装/运行一次 Steam，或在 config.json 中填写 Custom_Steam_Path")
        sys.exit(1)

    @property
    def github_headers(self) -> Optional[Dict[str, str]]:
        """（保留兼容）GitHub 请求头；新流程已不再调用 GitHub API"""
        if self.app_config.github_token:
            return {"Authorization": f"Bearer {self.app_config.github_token}"}
        return None