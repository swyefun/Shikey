from abc import ABC, abstractmethod
from typing import List
from pathlib import Path

from ..models import DepotInfo


class UnlockTool(ABC):
    """解锁工具基类"""

    def __init__(self, steam_path: Path, logger=None):
        self.steam_path = steam_path
        self.logger = logger

    def log_info(self, msg: str) -> None:
        if self.logger is not None:
            self.logger.info(msg)

    def log_warning(self, msg: str) -> None:
        if self.logger is not None:
            self.logger.warning(msg)

    def log_error(self, msg: str) -> None:
        if self.logger is not None:
            self.logger.error(msg)

    @abstractmethod
    async def setup(self, depot_data: List[DepotInfo], app_id: str, **kwargs) -> bool:
        """设置解锁"""
        pass