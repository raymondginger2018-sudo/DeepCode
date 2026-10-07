"""G1 修复回归：safe_fetch_mcp_server 的 SSRF 防护（Paper Radar 2026-10-07）。

验收口径（scan report §7 M1）：4 类拒绝（loopback / link-local metadata /
私网 / 重定向跳内网）+ 1 类公网放行；wrapper 不可回退裸 fetch。
"""

from __future__ import annotations

from typing import ClassVar

import pytest
from mcp.shared.exceptions import McpError

from core.mcp_servers import safe_fetch_mcp_server as wrapper
from core.network.safe_http import SafeHttpResponse, UnsafeUrlError

# --- 拒绝 1-4：模型给的非公网 URL（在建立任何连接前拒绝） -------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:11434/api/tags",  # 本地 Ollama
        "http://127.0.0.1:1919/v1/chat/completions",  # 本地 FreeToken
        "http://169.254.169.254/latest/meta-data/",  # 云 metadata
        "http://10.0.0.5/internal",  # RFC1918 私网
        "http://[::1]:80/",  # IPv6 loopback
        "http://192.168.1.1/router",  # 家用私网
    ],
)
async def test_guarded_fetch_rejects_non_public_targets(url: str) -> None:
    with pytest.raises(McpError) as excinfo:
        await wrapper._guarded_fetch_url(url, "SafeFetchTest/1.0")
    assert "safe_http SSRF policy" in str(excinfo.value)


@pytest.mark.asyncio
async def test_guarded_fetch_hostname_resolving_private_is_refused() -> None:
    """localhost 走域名路径：URL 校验通过，但解析期 PublicResolver 拒私网。"""
    with pytest.raises(McpError) as excinfo:
        await wrapper._guarded_fetch_url("http://localhost/", "SafeFetchTest/1.0")
    assert "Failed to fetch" in str(excinfo.value)


@pytest.mark.asyncio
async def test_guarded_fetch_nonstandard_port_is_refused() -> None:
    """非 80/443 端口（本地服务默认端口）在 URL 校验期即被拒。"""
    with pytest.raises(McpError) as excinfo:
        await wrapper._guarded_fetch_url("http://localhost:11434/", "SafeFetchTest/1.0")
    assert "safe_http SSRF policy" in str(excinfo.value)


@pytest.mark.asyncio
async def test_guarded_robots_check_rejects_non_public_target() -> None:
    """robots.txt 抓取也是模型控主机的出站请求，同样被守卫覆盖。"""
    with pytest.raises(McpError) as excinfo:
        await wrapper._guarded_check_robots(
            "http://169.254.169.254/", "SafeFetchTest/1.0"
        )
    assert "safe_http SSRF policy" in str(excinfo.value)


# --- 拒绝 4：重定向跳到内网（CVE-2026-14540 形态，每跳校验） -----------------


class _MetadataRedirect:
    status = 302
    headers: ClassVar[dict[str, str]] = {
        "Location": "http://169.254.169.254/latest/meta-data/"
    }

    def release(self) -> None:
        return None


class _RedirectSession:
    async def request(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return _MetadataRedirect()


@pytest.mark.asyncio
async def test_redirect_hop_to_metadata_is_refused() -> None:
    with pytest.raises(UnsafeUrlError):
        await wrapper._client._request_with_redirects(
            _RedirectSession(),  # type: ignore[arg-type]
            "https://example.com/start",
            params=None,
            headers={},
            allowed_domains=(),
            blocked_domains=(),
        )


# --- 放行 1：公网目标（stub 网络层，离线稳定） --------------------------------


class _StubClient:
    html = (
        b"<html><head><title>doc</title></head><body>"
        b"<article><p>hello safe fetch</p></article></body></html>"
    )

    async def get(self, url, **kwargs):  # type: ignore[no-untyped-def]
        return SafeHttpResponse(
            url=str(url),
            status=200,
            content_type="text/html",
            body=self.html,
        )


@pytest.mark.asyncio
async def test_guarded_fetch_passes_public_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wrapper, "_client", _StubClient())

    content, prefix = await wrapper._guarded_fetch_url(
        "https://example.com/docs", "SafeFetchTest/1.0"
    )
    assert prefix == ""
    assert content  # HTML 已交给上游 extract_content_from_html 转换


@pytest.mark.asyncio
async def test_guarded_fetch_raw_mode_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wrapper, "_client", _StubClient())

    content, prefix = await wrapper._guarded_fetch_url(
        "https://example.com/docs", "SafeFetchTest/1.0", force_raw=True
    )
    assert content == _StubClient.html.decode("utf-8")
    assert prefix.startswith("Content type text/html cannot be simplified")


# --- fail-closed：守卫安装 + 上游 API 漂移拒绝启动 ---------------------------


def test_install_guards_wires_upstream_entrypoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mcp_server_fetch.server as upstream

    original_fetch = upstream.fetch_url
    original_robots = upstream.check_may_autonomously_fetch_url
    try:
        wrapper._install_guards()
        assert upstream.fetch_url is wrapper._guarded_fetch_url
        assert (
            upstream.check_may_autonomously_fetch_url is wrapper._guarded_check_robots
        )
    finally:
        monkeypatch.setattr(upstream, "fetch_url", original_fetch)
        monkeypatch.setattr(
            upstream, "check_may_autonomously_fetch_url", original_robots
        )


def test_install_guards_refuses_on_api_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    import mcp_server_fetch.server as upstream

    monkeypatch.delattr(upstream, "get_robots_txt_url")
    with pytest.raises(SystemExit) as excinfo:
        wrapper._install_guards()
    assert excinfo.value.code == 2
