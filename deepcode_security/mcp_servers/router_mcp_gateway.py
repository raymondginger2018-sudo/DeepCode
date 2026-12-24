#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
router-mcp OpenAI 兼容 HTTP Gateway — dsh LLM 路由桥

让 deepseek-harness (dsh) 的 LLM 调用走 router-mcp 的智能路由：
- 简单问答 → deepseek-v4-flash  ⚡
- 复杂分析 → deepseek-v4-pro    🧠
- 缠论推演 → deepseek-v4-pro    📐
- 数据查询 → 本地计算（无 LLM，降级 flash）💻
- 深度推理 → deepseek-r1        🔴

模型选择规则（resolve_model）：
- 请求 model ∈ MODEL_ID_MAP（deepseek-v4-flash/pro/r1）→ 尊重（force-model）
- 请求 model 为 'auto' / 'deepseek-v4-auto' / 未知 → classify() 自动路由

实现策略：Gateway 只做「选模型 + 字节级透传」——
dsh 的请求体（thinking/reasoning_effort/tools/stream/usage 等）原样转发给
DeepSeek 官方 API，响应（SSE 流或 JSON）逐字节回传。零解析、零兼容风险。

端点：
- POST /v1/chat/completions   OpenAI 兼容（流式 SSE 透传 + 非流式 JSON 透传）
- GET  /v1/models             模型发现
- GET  /healthz               健康检查

用法：
    python router_mcp_gateway.py            # 默认 127.0.0.1:8090
    ROUTER_GATEWAY_PORT=8091 python router_mcp_gateway.py
"""

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import httpx

if __package__ in (None, ""):
    _ROOT = Path(__file__).resolve().parents[2]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))

HOST = "127.0.0.1"
PORT = int(os.environ.get("ROUTER_GATEWAY_PORT", "8090"))

# ════════════════════════════════════════════════════════════════
# DEEPSEEK_API_KEY 解析（必须在 import router_mcp_server 之前设置，
# 否则其 import 期 RuntimeError 检查会失败）
# ════════════════════════════════════════════════════════════════


def _load_api_key() -> str:
    """解析 DEEPSEEK_API_KEY：环境变量 → 项目 .env → settings.json"""
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key:
        return key

    project_root = Path(__file__).resolve().parent.parent.parent  # C:/DEEPCODE

    # 1) 项目根 .env
    env_file = project_root / ".env"
    if env_file.exists():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    if k.strip() == "DEEPSEEK_API_KEY":
                        key = v.strip().strip('"').strip("'")
                        if key:
                            return key
        except OSError:
            pass

    # 2) .deepcode/settings.json 中 router-mcp 的 env
    settings_file = project_root / ".deepcode" / "settings.json"
    if settings_file.exists():
        try:
            data = json.loads(settings_file.read_text(encoding="utf-8"))
            env = data.get("mcpServers", {}).get("router-mcp", {}).get("env", {})
            key = str(env.get("DEEPSEEK_API_KEY", "")).strip()
            if key:
                return key
        except (OSError, json.JSONDecodeError):
            pass

    return ""


_api_key = _load_api_key()
if not _api_key:
    print(
        "[router-gateway] FATAL: DEEPSEEK_API_KEY 未找到（环境变量 / C:/DEEPCODE/.env / settings.json）",
        flush=True,
    )
    sys.exit(1)
os.environ.setdefault("DEEPSEEK_API_KEY", _api_key)

# 复用 router-mcp 的路由核心（classify / MODEL_ID_MAP / DEEPSEEK_BASE / API_KEY）
from deepcode_security.mcp_servers.router_mcp_server import (  # noqa: E402
    API_KEY,
    DEEPSEEK_BASE,
    MODEL_ID_MAP,
    classify,
)

# ════════════════════════════════════════════════════════════════
# 模型路由
# ════════════════════════════════════════════════════════════════

# Gateway 接受的「自动路由」模型标识（不在 MODEL_ID_MAP 中，触发 classify）
_AUTO_MODELS = {"auto", "deepseek-v4-auto", ""}

# dsh 侧声明的模型目录（/v1/models 返回）
_GATEWAY_MODELS = [
    {"id": "deepseek-v4-auto", "object": "model", "owned_by": "router-mcp"},
    {"id": "deepseek-v4-flash", "object": "model", "owned_by": "router-mcp"},
    {"id": "deepseek-v4-pro", "object": "model", "owned_by": "router-mcp"},
    {"id": "deepseek-r1", "object": "model", "owned_by": "router-mcp"},
]


def _last_user_text(messages: list) -> str:
    """取最后一条 user 消息文本（classify 的输入）"""
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            return "".join(parts)
    return ""


def resolve_model(request_model: str, messages: list) -> str:
    """决定实际调用的 router 模型 key（classify 结果或显式指定）"""
    if request_model in MODEL_ID_MAP:
        return request_model  # force-model：尊重显式指定
    decision = classify(_last_user_text(messages))
    model = decision.get("model")
    if not model or decision.get("local"):
        return "deepseek-v4-flash"  # data_query / 无 LLM → 降级 flash
    return model


# ════════════════════════════════════════════════════════════════
# HTTP Handler
# ════════════════════════════════════════════════════════════════


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # 每请求后关闭连接，SSE 流式安全
    server_version = "router-mcp-gateway/0.1"

    # ---- 安全配置 ----
    # 允许的客户端 IP（仅本地回环）
    ALLOWED_IPS = {"127.0.0.1", "::1"}
    # 需要验证的 API 密钥（从环境变量读取）
    REQUIRED_API_KEY = os.environ.get("ROUTER_GATEWAY_API_KEY")

    # ---- 工具方法 ----

    def _json_response(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        """检查请求是否已授权"""
        # 检查客户端 IP
        client_ip = self.client_address[0]
        if client_ip not in self.ALLOWED_IPS:
            print(
                f"[router-gateway] WARN 未授权的 IP 访问: {client_ip}",
                file=sys.stderr,
                flush=True,
            )
            return False

        # 检查 API 密钥（如果配置了）
        if self.REQUIRED_API_KEY:
            auth_header = self.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                print(
                    "[router-gateway] WARN 缺少 Authorization 头",
                    file=sys.stderr,
                    flush=True,
                )
                return False

            token = auth_header[7:]  # 去掉 "Bearer " 前缀
            if token != self.REQUIRED_API_KEY:
                print(
                    "[router-gateway] WARN API 密钥验证失败",
                    file=sys.stderr,
                    flush=True,
                )
                return False

        return True

    def _proxy(self, payload: dict) -> None:
        """字节级透传到 DeepSeek 官方 API（流式/非流式统一处理）"""
        headers = {
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
            "Accept": payload.get("stream", False)
            and "text/event-stream"
            or "application/json",
        }
        try:
            with httpx.Client(timeout=None) as client:
                with client.stream(
                    "POST",
                    f"{DEEPSEEK_BASE}/chat/completions",
                    json=payload,
                    headers=headers,
                ) as resp:
                    self.send_response(resp.status_code)
                    self.send_header(
                        "Content-Type",
                        resp.headers.get("content-type", "application/json"),
                    )
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    for chunk in resp.iter_bytes():
                        self.wfile.write(chunk)
                        self.wfile.flush()
        except Exception as e:  # noqa: BLE001 — 响应头已发出，只能尽力补写错误
            try:
                err = json.dumps(
                    {"error": {"message": str(e)[:300]}}, ensure_ascii=False
                ).encode("utf-8")
                self.wfile.write(b"\n\ndata: " + err + b"\n\n")
            except Exception:  # noqa: BLE001
                pass

    # ---- 路由 ----

    def do_GET(self) -> None:
        # 健康检查端点不需要鉴权
        path = urlparse(self.path).path
        if path == "/healthz":
            self._json_response(
                200, {"status": "ok", "service": "router-mcp-gateway", "port": PORT}
            )
            return

        # 其他端点需要鉴权
        if not self._check_auth():
            self._json_response(
                401,
                {"error": {"message": "未授权访问", "type": "authentication_error"}},
            )
            return

        if path == "/v1/models":
            self._json_response(200, {"object": "list", "data": _GATEWAY_MODELS})
        else:
            self._json_response(
                404,
                {
                    "error": {
                        "message": f"not found: {path}",
                        "type": "invalid_request_error",
                    }
                },
            )

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/v1/chat/completions":
            self._json_response(
                404,
                {
                    "error": {
                        "message": f"not found: {path}",
                        "type": "invalid_request_error",
                    }
                },
            )
            return

        # 检查鉴权
        if not self._check_auth():
            self._json_response(
                401,
                {"error": {"message": "未授权访问", "type": "authentication_error"}},
            )
            return

        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            # 兼容非 UTF-8 编码（如 Windows 中文 curl 的 GBK）请求体
            try:
                text = raw.decode("gbk")
                payload = json.loads(text)
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                self._json_response(
                    400,
                    {
                        "error": {
                            "message": "invalid JSON body",
                            "type": "invalid_request_error",
                        }
                    },
                )
                return
        if not isinstance(payload, dict):
            self._json_response(
                400,
                {
                    "error": {
                        "message": "body must be a JSON object",
                        "type": "invalid_request_error",
                    }
                },
            )
            return

        messages = (
            payload.get("messages", [])
            if isinstance(payload.get("messages"), list)
            else []
        )
        request_model = payload.get("model", "auto")
        resolved = resolve_model(request_model, messages)
        wire_model = MODEL_ID_MAP.get(resolved, resolved)

        # 透传前改写 model 为真实 wire id
        payload["model"] = wire_model

        print(
            f"[router-gateway] POST /v1/chat/completions  req_model={request_model!r} "
            f"route={resolved} wire={wire_model} stream={bool(payload.get('stream'))} "
            f"messages={len(messages)}",
            flush=True,
        )

        self._proxy(payload)

    def log_message(self, fmt: str, *args) -> None:  # 精简访问日志
        print(f"[router-gateway] {self.address_string()} {fmt % args}", flush=True)


# ════════════════════════════════════════════════════════════════
# 入口
# ════════════════════════════════════════════════════════════════


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), GatewayHandler)
    print(
        f"[router-gateway] listening on http://{HOST}:{PORT} (backend={DEEPSEEK_BASE})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[router-gateway] shutting down", flush=True)
        server.shutdown()


if __name__ == "__main__":
    main()
