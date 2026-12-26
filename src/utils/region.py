from typing import Tuple

from ..constants import REGION_PROBES
from ..network.client import HttpClient
from ..logger import Logger


class RegionDetector:
    """地区检测器（仅用于提示，不影响核心流程）"""

    def __init__(self, client: HttpClient, logger: Logger):
        self.client = client
        self.logger = logger

    async def check_cn(self) -> Tuple[bool, str]:
        """检查是否在中国大陆；探测失败时默认按中国大陆处理"""
        for url in REGION_PROBES:
            try:
                req = await self.client.get(url, timeout=8.0, retries=0)
                if req.status_code != 200:
                    continue
                if "kugou" in url:
                    body = req.json()
                    return bool(body.get("flag", True)), body.get("country", "Unknown")
                if "cloudflare" in url:
                    for line in req.text.splitlines():
                        if line.startswith("loc="):
                            loc = line.split("=", 1)[1].strip()
                            return loc.upper() == "CN", loc
            except Exception:
                continue
        self.logger.debug("检查服务器位置失败，自动认为你在中国大陆")
        return True, "CN"