"""清单（manifest）下载

获取途径（按优先级）：
  1. ManifestHub API（仅在配置了 `ManifestHub_API_Key` 时启用）：直接返回裸 manifest
  2. 请求码 + Steam 官方 CDN：
       a. 依次向多个上游取 manifest_request_code（20770407 / manifestdex / wudrm / steamrun）
       b. 用请求码去 SteamPipe CDN 下载 `depot/{depot}/manifest/{gid}/5/{code}`
          （返回的是 ZIP 套壳，entry 名为 "z"，解开后才是 depotcache 格式清单）
       c. 校验魔数 D0-17-F6-71 后 临时文件 + 原子改名 落到 depotcache 目录
     - 某个请求码来源失败后冷却 60 秒（避免每个 depot 重复等超时）
     - 所有 CDN 主机都 401/403 → 判定请求码失效，换下一个请求码来源
     - 单个 CDN 下载超时给足 150s：由用户网络到 Akamai 的实测速度决定，
       1~40s 都可能，固定 25s 超时正是旧工具下不动 DLC 清单的直接原因
"""

import asyncio
import io
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from ..constants import (
    CDN_HOSTS_FIXED,
    CDN_HOST_LIST_API,
    CDN_HOST_LIST_CACHE_SECONDS,
    CDN_HOST_LIST_TIMEOUT,
    CDN_MANIFEST_TIMEOUT,
    CDN_MAX_DYNAMIC_HOSTS,
    MANIFESTHUB_API,
    MANIFEST_CODE_SOURCES,
    MANIFEST_CODE_SOURCE_COOLDOWN,
    MANIFEST_CODE_SOURCE_MIN_INTERVAL,
    MANIFEST_CODE_TIMEOUT,
    MANIFEST_MAGIC,
)
from ..models import ManifestResult
from ..network.client import HttpClient, HttpError


def is_valid_manifest(data: bytes) -> bool:
    """合法 depotcache 清单必须 >=32 字节且以固定魔数开头"""
    return len(data) >= 32 and data[: len(MANIFEST_MAGIC)] == MANIFEST_MAGIC


def unwrap_manifest(data: bytes) -> bytes:
    """CDN 返回的可能是 ZIP 套壳（单 entry，一般叫 z），里面才是清单本体"""
    if data[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            entries = zf.infolist()
            entry = next((e for e in entries if e.filename.lower() == "z"), None)
            if entry is None and len(entries) == 1:
                entry = entries[0]
            if entry is None or entry.file_size <= 0:
                raise ValueError("清单压缩包内没有有效条目")
            return zf.read(entry)
    return data


def _as_str(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float, str)):
        return str(value).strip()
    return ""


class ManifestService:
    """清单检查与下载"""

    def __init__(
        self,
        client: HttpClient,
        logger,
        depot_cache_dir: Path,
        *,
        api_key: str = "",
        steam_path: Optional[Path] = None,
    ):
        self.client = client
        self.logger = logger
        self.depot_cache_dir = Path(depot_cache_dir)
        self.api_key = (api_key or "").strip()
        self.steam_path = Path(steam_path) if steam_path else None
        self._source_dead_until: Dict[str, float] = {}
        self._source_locks: Dict[str, asyncio.Lock] = {}
        self._source_next_at: Dict[str, float] = {}
        self._cdn_hosts: List[str] = []
        self._cdn_hosts_at: float = 0.0
        self._cdn_hosts_lock = asyncio.Lock()
        self._hub_key_invalid = False

    def clear_cooldowns(self) -> None:
        """清空请求码来源冷却（用于整轮失败后的重试）"""
        self._source_dead_until.clear()

    # ------------------------------------------------------------- local fs
    def manifest_path(self, depot_id: str, manifest_id: str) -> Path:
        return self.depot_cache_dir / f"{depot_id}_{manifest_id}.manifest"

    def check_existing(self, depot_id: str, manifest_id: str) -> str:
        """missing / ok / corrupt"""
        path = self.manifest_path(depot_id, manifest_id)
        if not path.exists():
            return "missing"
        try:
            if path.stat().st_size >= 32:
                with open(path, "rb") as f:
                    if f.read(len(MANIFEST_MAGIC)) == MANIFEST_MAGIC:
                        return "ok"
        except OSError:
            pass
        return "corrupt"

    def _save_manifest(self, depot_id: str, manifest_id: str, data: bytes) -> Path:
        dest = self.manifest_path(depot_id, manifest_id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + f".tmp_{os.getpid()}_{time.time_ns()}")
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, dest)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return dest

    # --------------------------------------------------------- ManifestHub
    async def _fetch_from_manifesthub(
        self, depot_id: str, manifest_id: str
    ) -> Tuple[Optional[bytes], str]:
        if not self.api_key or self._hub_key_invalid:
            return None, ""
        url = (
            f"{MANIFESTHUB_API}?apikey={quote(self.api_key)}"
            f"&depotid={quote(str(depot_id))}&manifestid={quote(str(manifest_id))}"
        )
        try:
            resp = await self.client.get(url, timeout=60.0, retries=2, backoff=2.0)
        except HttpError as e:
            return None, f"ManifestHub={e}"

        if resp.status_code in (401, 403):
            self._hub_key_invalid = True
            self.logger.warning(
                "ManifestHub API Key 无效或已过期（免费 Key 24 小时有效），已停用该来源"
            )
            return None, "ManifestHub=Key无效"
        if resp.status_code in (400, 404):
            return None, f"ManifestHub=无此清单(HTTP {resp.status_code})"
        if resp.status_code != 200:
            return None, f"ManifestHub=HTTP {resp.status_code}"

        data = resp.content
        try:
            if data[:4] == b"PK\x03\x04":
                data = unwrap_manifest(data)
        except Exception as e:
            return None, f"ManifestHub=内容解析失败({e})"
        if not is_valid_manifest(data):
            return None, "ManifestHub=返回内容不是合法清单"
        return data, ""

    # -------------------------------------------------------- code + CDN
    def _resolve_cell_id(self) -> str:
        if not self.steam_path:
            return "0"
        config_path = self.steam_path / "config" / "config.vdf"
        try:
            text = config_path.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'CellIDServerOverride"\s+"(\d+)"', text)
            if m:
                return m.group(1)
        except OSError:
            pass
        return "0"

    async def _fetch_dynamic_cdn_hosts(self) -> List[str]:
        url = CDN_HOST_LIST_API.format(cell_id=self._resolve_cell_id())
        try:
            payload = await self.client.get_json(
                url, timeout=CDN_HOST_LIST_TIMEOUT, retries=0
            )
        except HttpError as e:
            self.logger.debug(f"获取 Steam 内容服务器列表失败(使用固定 CDN): {e}")
            return []

        servers = []
        if isinstance(payload, dict):
            servers = (payload.get("response") or {}).get("servers") or []
        scored = []
        seen = set()
        for s in servers if isinstance(servers, list) else []:
            if not isinstance(s, dict):
                continue
            host = _as_str(s.get("host"))
            if not host or host.lower() in seen:
                continue
            if s.get("use_as_proxy") is True:
                continue
            if _as_str(s.get("type")).lower() == "opencache":
                continue
            if _as_str(s.get("https_support")).lower() == "unavailable":
                continue
            try:
                load = float(s.get("weighted_load"))
            except (TypeError, ValueError):
                load = float("inf")
            seen.add(host.lower())
            scored.append((load, host))
        scored.sort(key=lambda x: x[0])
        return [h for _, h in scored]

    async def _get_cdn_hosts(self) -> List[str]:
        hosts = list(CDN_HOSTS_FIXED)
        now = time.time()
        if self._cdn_hosts_at == 0.0 or now - self._cdn_hosts_at >= CDN_HOST_LIST_CACHE_SECONDS:
            async with self._cdn_hosts_lock:
                if self._cdn_hosts_at == 0.0 or time.time() - self._cdn_hosts_at >= CDN_HOST_LIST_CACHE_SECONDS:
                    self._cdn_hosts = await self._fetch_dynamic_cdn_hosts()
                    self._cdn_hosts_at = time.time()
        lower_seen = {h.lower() for h in hosts}
        for h in self._cdn_hosts:
            if len(hosts) >= len(CDN_HOSTS_FIXED) + CDN_MAX_DYNAMIC_HOSTS:
                break
            if h.lower() not in lower_seen:
                hosts.append(h)
                lower_seen.add(h.lower())
        return hosts

    async def _get_code(
        self, source: dict, depot_id: str, manifest_id: str
    ) -> Tuple[Optional[str], str]:
        url = source["url"].format(depot_id=depot_id, manifest_id=manifest_id)
        headers = {}
        if source.get("user_agent"):
            headers["User-Agent"] = source["user_agent"]

        name = source["name"]
        lock = self._source_locks.setdefault(name, asyncio.Lock())
        async with lock:
            # 同一来源串行 + 限速，避免并发触发 401/429 限流
            wait = self._source_next_at.get(name, 0.0) - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                for attempt in range(2):
                    try:
                        resp = await self.client.get(
                            url,
                            headers=headers or None,
                            timeout=MANIFEST_CODE_TIMEOUT,
                            retries=0,
                        )
                    except HttpError as e:
                        return None, str(e)
                    if resp.status_code == 200:
                        break
                    # 401/403/429/5xx 多为限流或上游临时故障：稍等重试一次再判死
                    if resp.status_code in (401, 403, 429, 500, 502, 503, 504) and attempt == 0:
                        await asyncio.sleep(1.2)
                        continue
                    return None, f"HTTP {resp.status_code}"
                else:
                    return None, "请求码来源无响应"
            finally:
                self._source_next_at[name] = time.time() + MANIFEST_CODE_SOURCE_MIN_INTERVAL

        try:
            if source.get("kind") == "steamrun":
                payload = resp.json()
                code = _as_str(payload.get("content")) if isinstance(payload, dict) else ""
            else:
                code = resp.text.strip()
        except ValueError:
            return None, "响应不是合法 JSON"
        if not code.isdigit() or int(code) == 0:
            return None, "响应中没有有效请求码"
        return code, ""

    async def _download_from_cdn(
        self, depot_id: str, manifest_id: str, code: str
    ) -> Tuple[Optional[bytes], str, bool]:
        """返回 (manifest 数据, 失败信息/成功主机, 请求码是否被 CDN 整体拒绝)"""
        hosts = await self._get_cdn_hosts()
        failures: List[str] = []
        auth_failures = 0
        for host in hosts:
            url = f"https://{host}/depot/{depot_id}/manifest/{manifest_id}/5/{code}"
            try:
                resp = await self.client.get(
                    url, timeout=CDN_MANIFEST_TIMEOUT, retries=1, backoff=1.0
                )
            except HttpError as e:
                failures.append(f"{host}={e}")
                continue
            if resp.status_code != 200:
                failures.append(f"{host}=HTTP {resp.status_code}")
                if resp.status_code in (401, 403):
                    auth_failures += 1
                continue
            data = resp.content
            if not data:
                failures.append(f"{host}=空响应")
                continue
            try:
                manifest = unwrap_manifest(data)
            except Exception as e:
                failures.append(f"{host}=解包失败({e})")
                continue
            if not is_valid_manifest(manifest):
                failures.append(f"{host}=返回内容不是合法清单")
                continue
            return manifest, host, False
        all_auth = bool(failures) and auth_failures == len(failures)
        return None, ", ".join(failures), all_auth

    async def _try_code_cdn(self, depot_id: str, manifest_id: str) -> ManifestResult:
        errors: List[str] = []
        for source in MANIFEST_CODE_SOURCES:
            name = source["name"]
            if self._source_dead_until.get(name, 0.0) > time.time():
                errors.append(f"{name}=冷却中")
                continue
            code, err = await self._get_code(source, depot_id, manifest_id)
            if not code:
                self._source_dead_until[name] = time.time() + MANIFEST_CODE_SOURCE_COOLDOWN
                errors.append(f"{name}={err}")
                self.logger.debug(f"[{depot_id}] 请求码来源 {name} 不可用: {err}")
                continue
            self._source_dead_until.pop(name, None)

            manifest, info, code_rejected = await self._download_from_cdn(
                depot_id, manifest_id, code
            )
            if manifest is not None:
                self._save_manifest(depot_id, manifest_id, manifest)
                return ManifestResult(True, f"来自 {name}+{info}", f"{name}+{info}")
            if code_rejected:
                # 所有 CDN 主机都 401/403：请求码已失效，冷却该来源并换下一个
                self._source_dead_until[name] = time.time() + MANIFEST_CODE_SOURCE_COOLDOWN
                errors.append(f"{name}=CDN拒绝请求码({info})")
                continue
            errors.append(f"{name}=CDN下载失败({info})")
            return ManifestResult(False, "; ".join(errors))
        return ManifestResult(False, "; ".join(errors) or "没有可用的清单来源")

    # ---------------------------------------------------------------- fetch
    async def fetch(self, depot_id: str, manifest_id: str) -> ManifestResult:
        """下载单个清单到 depotcache；已存在且合法则跳过"""
        if not manifest_id:
            return ManifestResult(False, "缺少清单 gid")

        state = self.check_existing(depot_id, manifest_id)
        if state == "ok":
            return ManifestResult(True, "已存在", "local", skipped=True)
        if state == "corrupt":
            self.logger.warning(
                f"本地清单文件损坏，重新下载: {depot_id}_{manifest_id}.manifest"
            )
            try:
                self.manifest_path(depot_id, manifest_id).unlink(missing_ok=True)
            except OSError:
                pass

        errors: List[str] = []
        if self.api_key and not self._hub_key_invalid:
            hub_data, hub_err = await self._fetch_from_manifesthub(depot_id, manifest_id)
            if hub_data is not None:
                self._save_manifest(depot_id, manifest_id, hub_data)
                return ManifestResult(True, "来自 ManifestHub API", "ManifestHub")
            if hub_err:
                errors.append(hub_err)

        result = await self._try_code_cdn(depot_id, manifest_id)
        if result.ok:
            return result
        if errors:
            return ManifestResult(False, "; ".join(errors + [result.message]))
        return result