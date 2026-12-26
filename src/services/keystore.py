"""社区密钥库

ManifestHub 仓库已不再为每个 AppID 建分支，depot 解密密钥与 app 访问令牌统一发布在
一个大 JSON 里：
  - depotkeys.json         { "<depot_id>": "<64位hex解密密钥>" }
  - appaccesstokens.json   { "<app_id>": "<access token>" }（可选，仅 token 保护的 app 需要）

这里按顺序尝试多个来源，流式下载到 cache/keystore/ 并缓存 24 小时（支持断点续传）。
"""

import json
import time
from pathlib import Path
from typing import Dict, Optional

from ..constants import KEY_STORE_MAX_AGE, KEY_STORE_SOURCES
from ..network.client import HttpClient, HttpError


class KeyStore:
    """depot 解密密钥 / app 访问令牌 的下载与缓存"""

    def __init__(self, client: HttpClient, logger, cache_dir: Path):
        self.client = client
        self.logger = logger
        self.cache_dir = Path(cache_dir)
        self.depot_keys_path = self.cache_dir / "depotkeys.json"
        self.app_tokens_path = self.cache_dir / "appaccesstokens.json"
        self.stamp_path = self.cache_dir / ".last_update"
        self.depot_keys: Dict[str, str] = {}
        self.app_tokens: Dict[str, str] = {}
        self._last_bucket: Dict[str, int] = {}

    # ------------------------------------------------------------- helpers
    def _is_fresh(self) -> bool:
        if not self.depot_keys_path.exists():
            return False
        if not self.stamp_path.exists():
            return False
        try:
            age = time.time() - self.stamp_path.stat().st_mtime
        except OSError:
            return False
        return age < KEY_STORE_MAX_AGE

    def _load_from_disk(self) -> bool:
        try:
            with open(self.depot_keys_path, "r", encoding="utf-8") as f:
                keys = json.load(f)
            if not isinstance(keys, dict) or not keys:
                return False
            tokens = {}
            if self.app_tokens_path.exists():
                try:
                    with open(self.app_tokens_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        tokens = loaded
                except (OSError, ValueError) as e:
                    self.logger.debug(f"appaccesstokens.json 解析失败，忽略: {e}")
            self.depot_keys = {str(k): str(v) for k, v in keys.items()}
            self.app_tokens = {str(k): str(v) for k, v in tokens.items()}
            return True
        except (OSError, ValueError) as e:
            self.logger.debug(f"读取本地密钥库失败: {e}")
            return False

    def _log_progress(self, label: str, done: int, total: Optional[int]) -> None:
        if not total:
            return
        percent = int(done * 100 / total)
        bucket = percent // 10
        last = self._last_bucket.get(label)
        if last != bucket:
            self._last_bucket[label] = bucket
            if percent < 100:
                self.logger.info(
                    f"正在下载{label}... {percent}% ({done / 1048576:.1f}/{total / 1048576:.1f} MB)"
                )

    # ------------------------------------------------------------- download
    async def _download_from_source(self, source: dict) -> bool:
        name = source.get("name", "unknown")
        keys_url = source["depot_keys"]
        tokens_url = source.get("app_tokens", "")

        self._last_bucket = {}
        tmp_keys = self.cache_dir / "depotkeys.downloading"
        try:
            await self.client.download_to_file(
                keys_url,
                tmp_keys,
                timeout=90.0,
                retries=3,
                resume=True,
                progress=lambda d, t: self._log_progress(" depot 密钥库", d, t),
            )
            with open(tmp_keys, "r", encoding="utf-8") as f:
                keys = json.load(f)
            if not isinstance(keys, dict) or not keys:
                raise ValueError("文件内容为空或格式不正确")
        except Exception as e:
            self.logger.warning(f"从 {name} 下载 depot 密钥库失败: {e}")
            # 同时清掉临时文件与续传分片，避免下一个来源接着错误分片续传
            for leftover in (tmp_keys, tmp_keys.with_name(tmp_keys.name + ".part")):
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass
            return False

        tmp_keys.replace(self.depot_keys_path)
        self.depot_keys = {str(k): str(v) for k, v in keys.items()}
        self.logger.info(f"depot 密钥库下载完成 ({len(self.depot_keys)} 条)")

        # app 访问令牌是可选数据：失败不阻塞主流程
        self.app_tokens = {}
        tmp_tokens = self.cache_dir / "appaccesstokens.downloading"
        if tokens_url:
            try:
                await self.client.download_to_file(
                    tokens_url,
                    tmp_tokens,
                    timeout=30.0,
                    retries=2,
                    resume=False,
                )
                with open(tmp_tokens, "r", encoding="utf-8") as f:
                    tokens = json.load(f)
                if isinstance(tokens, dict):
                    self.app_tokens = {str(k): str(v) for k, v in tokens.items()}
                tmp_tokens.replace(self.app_tokens_path)
                self.logger.info(f"app 访问令牌下载完成 ({len(self.app_tokens)} 条)")
            except Exception as e:
                self.logger.debug(f"从 {name} 下载 app 访问令牌失败(可忽略): {e}")
                try:
                    tmp_tokens.unlink(missing_ok=True)
                except OSError:
                    pass
        if not self.app_tokens_path.exists():
            self.app_tokens_path.write_text("{}", encoding="utf-8")

        self.stamp_path.write_text(str(int(time.time())), encoding="utf-8")
        return True

    async def ensure_loaded(self, force_refresh: bool = False) -> bool:
        """确保密钥库已加载：本地缓存新鲜则直接读，否则按来源顺序下载"""
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        if not force_refresh and self._is_fresh() and self._load_from_disk():
            self.logger.info(
                f"已加载本地密钥库缓存: {len(self.depot_keys)} 条 depot 密钥, "
                f"{len(self.app_tokens)} 条 app 令牌"
            )
            return True

        # 源站文件较大（~18MB），先看本地是否有可读旧缓存兜底
        for source in KEY_STORE_SOURCES:
            self.logger.info(f"尝试从密钥库来源 {source.get('name')} 下载...")
            if await self._download_from_source(source):
                return True

        self.logger.warning("所有密钥库来源均下载失败，尝试使用本地旧缓存")
        if self._load_from_disk():
            self.logger.warning(
                f"已回退到本地旧密钥库缓存: {len(self.depot_keys)} 条 depot 密钥"
            )
            return True
        return False

    # ------------------------------------------------------------- lookups
    def get_depot_key(self, depot_id: str) -> str:
        return self.depot_keys.get(str(depot_id), "")

    def get_app_token(self, app_id: str) -> str:
        return self.app_tokens.get(str(app_id), "")