from dataclasses import dataclass, field
from typing import List


@dataclass
class DepotInfo:
    """仓库信息（主游戏仓库或 DLC 仓库）"""

    depot_id: str
    decryption_key: str = ""
    manifest_id: str = ""
    app_id: str = ""  # 所属 app（主游戏或某个 DLC）
    app_name: str = ""
    is_dlc: bool = False


@dataclass
class AppInfo:
    """App 信息（主游戏或 DLC）"""

    app_id: str
    name: str = ""
    depots: List[DepotInfo] = field(default_factory=list)
    dlc_ids: List[str] = field(default_factory=list)
    is_dlc: bool = False
    parent_id: str = ""


@dataclass
class AppConfig:
    """应用配置"""

    github_token: str = ""
    custom_steam_path: str = ""
    debug_mode: bool = False
    logging_files: bool = True
    manifesthub_api_key: str = ""
    proxy: str = ""


@dataclass
class ManifestResult:
    """单个清单的下载结果"""

    ok: bool
    message: str = ""
    source: str = ""
    skipped: bool = False