"""HTTP 客户端模块

统一封装：
  - 浏览器指纹头（避免 Cloudflare 等 CDN 对空 UA / 无头请求下 5 秒质询页）
  - 连接/读取超时分离（慢速 Akamai CDN 给足读取时间）
  - 连接级异常与 429/5xx 自动退避重试（尊重 Retry-After）
  - 系统代理 / 环境变量代理（trust_env=True，Windows 注册表代理也会被读取）
  - 断点续传的大文件流式下载（密钥库 18MB+，慢速网络下一旦断流不用从头再来）
"""

import asyncio
import random
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import httpx

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class HttpError(Exception):
    """HTTP 请求/下载失败"""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def _parse_retry_after(resp: httpx.Response) -> Optional[float]:
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


class HttpClient:
    """带重试 / 超时 / 代理 / 续传支持的异步 HTTP 客户端"""

    def __init__(
        self,
        proxy: str = "",
        logger=None,
        max_connections: int = 16,
        connect_timeout: float = 10.0,
        read_timeout: float = 60.0,
    ):
        self._logger = logger
        self._default_timeout = httpx.Timeout(
            connect=connect_timeout,
            read=read_timeout,
            write=30.0,
            pool=30.0,
        )
        proxy = (proxy or "").strip() or None
        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_connections,
        )
        kwargs: Dict[str, Any] = dict(
            verify=True,
            follow_redirects=True,
            limits=limits,
            timeout=self._default_timeout,
            trust_env=True,  # 读取 HTTP(S)_PROXY 环境变量与 Windows 系统代理
        )
        if proxy:
            kwargs["proxy"] = proxy
        self._proxy = proxy
        self._client = httpx.AsyncClient(**kwargs)

    # ------------------------------------------------------------------ utils
    def _debug(self, msg: str) -> None:
        if self._logger is not None:
            try:
                self._logger.debug(msg)
            except Exception:
                pass

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = dict(DEFAULT_HEADERS)
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _backoff(attempt: int, base: float = 1.0, cap: float = 8.0) -> float:
        delay = min(cap, base * (2 ** attempt))
        return delay + random.uniform(0.0, 0.4)

    # ------------------------------------------------------------------ GET
    async def get(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        retries: int = 2,
        backoff: float = 1.0,
    ) -> httpx.Response:
        """GET 请求：连接异常 / 429 / 5xx 自动退避重试；返回最终响应（调用方判断状态码）"""
        req_timeout = self._default_timeout if timeout is None else httpx.Timeout(
            connect=min(10.0, timeout), read=timeout, write=30.0, pool=30.0
        )
        last_error: Optional[Exception] = None

        for attempt in range(retries + 1):
            try:
                resp = await self._client.get(
                    url, headers=self._headers(headers), timeout=req_timeout
                )
            except httpx.HTTPError as e:
                last_error = e
                if attempt < retries:
                    delay = self._backoff(attempt, backoff)
                    self._debug(f"请求 {url} 失败({type(e).__name__}: {e})，{delay:.1f}s 后重试")
                    await asyncio.sleep(delay)
                    continue
                raise HttpError(f"网络请求失败: {type(e).__name__}: {e}") from e

            if resp.status_code in RETRYABLE_STATUS and attempt < retries:
                retry_after = _parse_retry_after(resp)
                delay = retry_after if retry_after is not None else self._backoff(attempt, backoff)
                delay = max(0.5, min(delay, 30.0))
                self._debug(f"请求 {url} 返回 HTTP {resp.status_code}，{delay:.1f}s 后重试")
                await resp.aclose()
                await asyncio.sleep(delay)
                continue

            return resp

        raise HttpError(f"网络请求失败: {last_error}")

    async def get_text(self, url: str, **kwargs) -> str:
        resp = await self.get(url, **kwargs)
        if resp.status_code != 200:
            raise HttpError(f"HTTP {resp.status_code}", resp.status_code)
        return resp.text

    async def get_json(self, url: str, **kwargs) -> Any:
        resp = await self.get(url, **kwargs)
        if resp.status_code != 200:
            raise HttpError(f"HTTP {resp.status_code}", resp.status_code)
        try:
            return resp.json()
        except ValueError as e:
            raise HttpError(f"响应不是合法 JSON: {e}") from e

    # ------------------------------------------------------------- download
    async def download_to_file(
        self,
        url: str,
        dest: Path,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        retries: int = 2,
        resume: bool = True,
        progress: Optional[Callable[[int, Optional[int]], None]] = None,
    ) -> Path:
        """流式下载到文件：`.part` 临时文件 + Range 续传 + 完成后原子改名"""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        read_timeout = timeout or self._default_timeout.read
        req_timeout = httpx.Timeout(
            connect=min(10.0, read_timeout), read=read_timeout, write=30.0, pool=30.0
        )
        last_error: Optional[Exception] = None

        for attempt in range(retries + 1):
            existing = part.stat().st_size if (resume and part.exists()) else 0
            req_headers = self._headers(headers)
            if existing > 0:
                req_headers["Range"] = f"bytes={existing}-"
            try:
                async with self._client.stream(
                    "GET", url, headers=req_headers, timeout=req_timeout
                ) as resp:
                    status = resp.status_code
                    if status == 416 and existing > 0:
                        # 续传位置已到文件末尾或服务端不接受该 Range：删掉重下
                        part.unlink(missing_ok=True)
                        continue
                    if status in RETRYABLE_STATUS:
                        retry_after = _parse_retry_after(resp)
                        delay = retry_after if retry_after is not None else self._backoff(attempt)
                        delay = max(0.5, min(delay, 30.0))
                        self._debug(f"下载 {url} 返回 HTTP {status}，{delay:.1f}s 后重试")
                        last_error = HttpError(f"HTTP {status}", status)
                        if attempt < retries:
                            await asyncio.sleep(delay)
                        continue
                    if status not in (200, 206):
                        raise HttpError(f"HTTP {status}", status)

                    if status == 200:
                        existing = 0  # 服务端忽略了 Range，整个重写
                        mode = "wb"
                    else:
                        mode = "ab"

                    total: Optional[int] = None
                    content_length = resp.headers.get("content-length")
                    content_range = resp.headers.get("content-range")
                    if content_range and "/" in content_range:
                        tail = content_range.rsplit("/", 1)[-1].strip()
                        if tail.isdigit():
                            total = int(tail)
                    elif content_length and content_length.isdigit():
                        total = existing + int(content_length)

                    done = existing
                    if progress:
                        progress(done, total)
                    with open(part, mode) as f:
                        async for chunk in resp.aiter_bytes(256 * 1024):
                            if not chunk:
                                continue
                            f.write(chunk)
                            done += len(chunk)
                            if progress:
                                progress(done, total)
                    part.replace(dest)
                    return dest
            except HttpError as e:
                # 非重试类状态码（404/403 等）直接抛出
                if e.status_code not in RETRYABLE_STATUS:
                    raise
                last_error = e
                if attempt >= retries:
                    raise
            except httpx.HTTPError as e:
                last_error = e
                if attempt < retries:
                    delay = self._backoff(attempt)
                    self._debug(f"下载 {url} 中断({type(e).__name__}: {e})，{delay:.1f}s 后继续")
                    await asyncio.sleep(delay)
                    continue
                raise HttpError(f"下载失败: {type(e).__name__}: {e}") from e

        raise HttpError(f"下载失败: {last_error}")

    async def close(self) -> None:
        """关闭客户端"""
        await self._client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()