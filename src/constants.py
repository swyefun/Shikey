"""常量定义"""

from pathlib import Path

APP_NAME = "Shikey"
BANNER = r"""
   _____ __  ________ __ ________  __
  / ___// / / /  _/ //_// ____/\ \/ /
  \__ \/ /_/ // // ,<  / __/    \  / 
 ___/ / __  // // /| |/ /___    / /  
/____/_/ /_/___/_/ |_/_____/   /_/   
                                     
"""

# ---------------------------------------------------------------------------
# 游戏 / DLC 信息与仓库清单 gid
#   api.steamcmd.net 返回 Steam PICS 的公共信息：depots、各 depot 公共分支的
#   最新 manifest gid、extended.listofdlc（DLC appid 列表）。
# ---------------------------------------------------------------------------
STEAMCMD_API = "https://api.steamcmd.net/v1/info/{app_id}"
STEAMCMD_TIMEOUT = 20.0

# Steam 商店接口：仅在 steamcmd 未给出 DLC 列表时兜底补全。
# 固定 cc=us：部分锁区游戏在默认（CN）区域会直接返回 success=false。
STEAM_STORE_APPDETAILS = "https://store.steampowered.com/api/appdetails"
STEAM_STORE_TIMEOUT = 12.0

# ---------------------------------------------------------------------------
# 社区密钥库（depot 解密密钥 + app 访问令牌）
#   原 ManifestHub 仓库已不再为每个 AppID 建分支，密钥与令牌统一放在一个
#   大 JSON 里（源站 + GitHub main 分支镜像），这里按顺序尝试并本地缓存。
# ---------------------------------------------------------------------------
KEY_STORE_SOURCES = [
    {
        "name": "993499094",
        "depot_keys": "https://api.993499094.xyz/depotkeys.json",
        "app_tokens": "https://api.993499094.xyz/appaccesstokens.json",
    },
    {
        "name": "ManifestHub(ghproxy)",
        "depot_keys": "https://ghproxy.net/https://raw.githubusercontent.com/SteamAutoCracks/ManifestHub/main/depotkeys.json",
        "app_tokens": "https://ghproxy.net/https://raw.githubusercontent.com/SteamAutoCracks/ManifestHub/main/appaccesstokens.json",
    },
]

# 密钥库本地缓存有效期（秒），过期后重新下载
KEY_STORE_MAX_AGE = 24 * 3600

# ---------------------------------------------------------------------------
# ManifestHub 清单 API（可选）：配置了 24 小时有效的免费 API Key 时优先使用，
# 直接返回解包好的 manifest 文件，速度最快。
# ---------------------------------------------------------------------------
MANIFESTHUB_API = "https://api.manifesthub2.filegear-sg.me/manifest"
MANIFESTHUB_KEY_TTL = 24 * 3600

# ---------------------------------------------------------------------------
# 清单获取：请求码 + 官方 Steam CDN 下载
#   第 1 步向上游取 manifest_request_code，第 2 步用 code 去 SteamPipe CDN
#   下载 `depot/{depot}/manifest/{gid}/5/{code}`（返回 ZIP 套壳的 manifest）。
# ---------------------------------------------------------------------------
MANIFEST_CODE_SOURCES = [
    {
        "name": "20770407",
        "url": "https://20770407.xyz/manifest/{depot_id}/{manifest_id}",
        "kind": "plain",
        "user_agent": None,
    },
    {
        "name": "manifestdex",
        "url": "https://manifest.manifestdex.com/{depot_id}",
        "kind": "plain",
        "user_agent": "ManifestDeX/1.0",  # 该站只认自己的 UA，换成浏览器 UA 会吃 CF 质询
    },
    {
        "name": "wudrm",
        "url": "http://gmrc.wudrm.com/manifest/{depot_id}",
        "kind": "plain",
        "user_agent": None,
    },
    {
        "name": "steamrun",
        "url": "https://manifest.steam.run/api/manifest/{depot_id}",
        "kind": "steamrun",
        "user_agent": None,
    },
]

MANIFEST_CODE_TIMEOUT = 12.0
# 同一请求码来源的两次请求最小间隔（秒）：并发下载时同时打过去会被 20770407 限流返回 401
MANIFEST_CODE_SOURCE_MIN_INTERVAL = 0.6
# 单个请求码来源失败后的冷却时间（秒），避免每个 depot 都重复等超时
MANIFEST_CODE_SOURCE_COOLDOWN = 60.0

# 固定 CDN 主机：部分网络下 Steam 内容服务器列表接口不可用，它仍可用
CDN_HOSTS_FIXED = ["steampipe.akamaized.net"]
# Steam 官方内容服务器列表（匿名可调），拿到后按负载排序追加
CDN_HOST_LIST_API = (
    "https://api.steampowered.com/IContentServerDirectoryService/"
    "GetServersForSteamPipe/v1/?cell_id={cell_id}"
)
CDN_HOST_LIST_TIMEOUT = 10.0
CDN_MAX_DYNAMIC_HOSTS = 8
CDN_HOST_LIST_CACHE_SECONDS = 600

# 单个 CDN 主机下载超时：manifest 本体只有几 MB，但部分网络下 Akamai 首包/
# 传输极慢（实测 1~40s 都可能），给足余量避免误判失败
CDN_MANIFEST_TIMEOUT = 150.0

# manifest 文件校验：合法 depotcache 格式文件均以该魔数开头
MANIFEST_MAGIC = bytes([0xD0, 0x17, 0xF6, 0x71])
MANIFEST_MAX_BYTES = 200 * 1024 * 1024

# 地区探测接口（仅用于日志提示，不影响核心流程）
REGION_PROBES = [
    "https://mips.kugou.com/check/iscn?&format=json",
    "https://www.cloudflare.com/cdn-cgi/trace",
]

CACHE_DIR = Path("cache")
LOG_DIR = Path("logs")
CONFIG_FILE = Path("config.json")