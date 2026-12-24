"""safe_fetch_mcp_server — 带 SSRF 防护的 fetch MCP server（G1 修复）.

背景（Paper Radar 2026-10-07，Protocol Pivoting / CVE-2026-14540 同类）:
    官方 mcp-server-fetch 的 ``fetch_url`` 用 ``httpx.get(url, follow_redirects=True)``
    直接抓模型给出的 URL，无目标 IP 校验、无每跳重定向校验 —— 模型被投毒后可打
    127.0.0.1（本地 Ollama/router）、169.254.169.254（云 metadata）、内网主机。

本 wrapper 的做法（接线优于新建）:
    保留官方 server 的工具协议/HTML 转换/分页语义，只把两个网络入口
    ``fetch_url`` / ``check_may_autonomously_fetch_url`` 换成
    ``core.network.safe_http.SafeHttpClient`` 实现 —— 与引擎 WebFetch 同一套
    每跳重定向校验（``validate_public_url``：仅公网地址、仅 80/443、禁 HTTPS→HTTP
    降级、禁 URL 内嵌凭据、PublicResolver 解析期拒私网）。

Fail-closed 约定:
    * 上游 API 漂移（缺关键属性）时拒绝启动，绝不退化成裸 fetch；
    * 非公网/被策略拒绝的 URL 返回 McpError，模型可读到原因；
    * 不支持 --proxy-url（SafeHttpClient 直连出站，trust_env=False）。
"""

import asyncio
import sys
from pathlib import Path

if __package__ in (None, ""):
    _ROOT = Path(__file__).resolve().parents[2]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))

import mcp_server_fetch.server as upstream
from mcp.shared.exceptions import McpError
from mcp.types import INTERNAL_ERROR, ErrorData
from protego import Protego

from core.network.safe_http import (
    HttpStatusError,
    SafeHttpClient,
    SafeHttpError,
    UnexpectedContentTypeError,
    UnsafeUrlError,
    validate_public_url,
)

# Windows 控制台默认 GBK，统一输出编码，防中文/特殊字符崩溃
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# SafeHttpPolicy 默认接受的类型：text/*、json、xhtml。其余（pdf/二进制等）
# 一律拒绝 —— 上游会把它们当原文塞回上下文，这里选择 fail-closed。
_client = SafeHttpClient()

_BLOCK_REASON = (
    "Only public http/https hosts on ports 80/443 may be fetched; "
    "localhost, private, loopback and link-local targets are refused."
)


def _blocked(url: str, exc: Exception) -> McpError:
    return McpError(
        ErrorData(
            code=INTERNAL_ERROR,
            message=(
                f"Fetch of {url} blocked by safe_http SSRF policy: {exc}. "
                f"{_BLOCK_REASON}"
            ),
        )
    )


async def _guarded_fetch_url(
    url: str,
    user_agent: str,
    force_raw: bool = False,
    proxy_url: str | None = None,  # 设计上不支持代理，见模块 docstring
) -> tuple[str, str]:
    """上游 ``fetch_url`` 的等价实现，网络层换成 SafeHttpClient。"""
    try:
        response = await _client.get(
            str(url),
            headers={"User-Agent": user_agent},
        )
    except UnsafeUrlError as exc:
        raise _blocked(str(url), exc) from exc
    except UnexpectedContentTypeError as exc:
        raise McpError(
            ErrorData(
                code=INTERNAL_ERROR,
                message=f"Fetch of {url} refused: {exc}. {_BLOCK_REASON}",
            )
        ) from exc
    except SafeHttpError as exc:
        raise McpError(
            ErrorData(code=INTERNAL_ERROR, message=f"Failed to fetch {url}: {exc}")
        ) from exc

    page_raw = response.text()
    content_type = response.content_type or ""
    is_page_html = (
        "<html" in page_raw[:100] or "text/html" in content_type or not content_type
    )
    if is_page_html and not force_raw:
        return upstream.extract_content_from_html(page_raw), ""
    return (
        page_raw,
        (
            f"Content type {content_type} cannot be simplified to markdown, "
            "but here is the raw content:\n"
        ),
    )


async def _guarded_check_robots(
    url: str,
    user_agent: str,
    proxy_url: str | None = None,  # 设计上不支持代理
) -> None:
    """上游 robots 检查的等价实现，URL 校验 + 抓取都走 safe_http。

    与上游的差异（robots.txt 是礼貌层不是安全层，安全由 URL 策略承担）:
      * 401/403 → 拒绝（与上游一致）；
      * 其余 4xx → 放行（与上游一致）；
      * 5xx → 显式放行（上游会把错误页当 robots 文本解析，效果近似放行）。
    """
    robots_url = upstream.get_robots_txt_url(str(url))
    try:
        validate_public_url(robots_url)
        response = await _client.get(
            robots_url,
            headers={"User-Agent": user_agent},
        )
    except UnsafeUrlError as exc:
        raise _blocked(str(url), exc) from exc
    except HttpStatusError as exc:
        if exc.status in (401, 403):
            raise McpError(
                ErrorData(
                    code=INTERNAL_ERROR,
                    message=(
                        f"When fetching robots.txt ({robots_url}), received status "
                        f"{exc.status} so assuming that autonomous fetching is not "
                        "allowed; ask the user to fetch manually."
                    ),
                )
            ) from exc
        return  # 其余 4xx/5xx：放行，见 docstring
    except SafeHttpError as exc:
        raise McpError(
            ErrorData(
                code=INTERNAL_ERROR,
                message=(
                    f"Failed to fetch robots.txt ({robots_url}) due to a "
                    f"connection issue: {exc}"
                ),
            )
        ) from exc

    processed = "\n".join(
        line
        for line in response.text().splitlines()
        if not line.strip().startswith("#")
    )
    if not Protego.parse(processed).can_fetch(str(url), user_agent):
        raise McpError(
            ErrorData(
                code=INTERNAL_ERROR,
                message=(
                    f"robots.txt at {robots_url} disallows autonomous fetching of "
                    f"{url}; tell the user and offer manual fetching instead."
                ),
            )
        ) from None


_REQUIRED_UPSTREAM_ATTRS = (
    "serve",
    "extract_content_from_html",
    "get_robots_txt_url",
    "Fetch",
)


def _install_guards() -> None:
    """把上游两个网络入口换成守卫版；API 漂移时拒绝启动（fail-closed）。"""
    missing = [name for name in _REQUIRED_UPSTREAM_ATTRS if not hasattr(upstream, name)]
    if missing:
        print(
            "[safe_fetch] upstream mcp-server-fetch API drift; "
            f"refusing to start unguarded: missing {missing}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # serve() 内的嵌套 handler 通过上游模块全局查找这两个名字，
    # 赋值即完成接线（call_tool / get_prompt 两个调用点都被覆盖）。
    upstream.check_may_autonomously_fetch_url = _guarded_check_robots
    upstream.fetch_url = _guarded_fetch_url


def main() -> None:
    _install_guards()
    asyncio.run(upstream.serve())


if __name__ == "__main__":
    main()
