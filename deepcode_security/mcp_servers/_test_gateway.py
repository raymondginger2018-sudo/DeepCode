# -*- coding: utf-8 -*-
"""临时测试脚本：验证 router-mcp Gateway 的 /v1/chat/completions"""

import json
import sys
import urllib.request

GATEWAY = "http://127.0.0.1:8090/v1/chat/completions"


def post(payload, timeout=180):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        GATEWAY,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        ct = resp.headers.get("Content-Type", "")
        return ct, raw


def test_nonstream(label, content, model="deepseek-v4-auto"):
    print(f"=== TEST: 非流式 [{label}] ===")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "stream": False,
    }
    try:
        ct, raw = post(payload)
        print("Content-Type:", ct)
        obj = json.loads(raw.decode("utf-8"))
        if "error" in obj:
            print("ERROR:", json.dumps(obj["error"], ensure_ascii=False)[:300])
            return None
        choices = obj.get("choices") or []
        msg = choices[0].get("message", {}) if choices else {}
        print("model:", obj.get("model"))
        print("content:", (msg.get("content") or "")[:150])
        print("finish_reason:", choices[0].get("finish_reason") if choices else None)
        print("usage:", obj.get("usage"))
        return obj
    except Exception as e:  # noqa: BLE001
        print("EXCEPTION:", type(e).__name__, str(e)[:300])
        try:
            print("RAW:", raw.decode("utf-8", errors="replace")[:500])
        except Exception:  # noqa: BLE001
            pass
        return None


def test_stream(label, content, model="deepseek-v4-auto"):
    print(f"=== TEST: 流式(SSE) [{label}] ===")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "stream": True,
    }
    try:
        ct, raw = post(payload, timeout=240)
        print("Content-Type:", ct)
        text = raw.decode("utf-8", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.startswith("data: ")]
        print("SSE data 行数:", len(lines))
        for ln in lines[:3]:
            print("  ", ln[:200])
        print("  ...")
        for ln in lines[-2:]:
            print("  ", ln[:200])
        has_done = any(ln.strip() == "data: [DONE]" for ln in text.splitlines())
        print("含 [DONE]:", has_done)
        return has_done
    except Exception as e:  # noqa: BLE001
        print("EXCEPTION:", type(e).__name__, str(e)[:300])
        return False


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    if mode in ("all", "simple"):
        test_nonstream("简单问答", "你好，请用一句话介绍你自己")
    if mode in ("all", "complex"):
        test_nonstream(
            "复杂分析",
            "请对 A 股市场当前宏观经济环境进行深入的多维度综合分析，包括货币政策、财政政策、产业周期、资金面与情绪面五个维度，并给出投资策略建议",
        )
    if mode in ("all", "stream"):
        test_stream("简单流式", "你好，请用一句话介绍你自己")
    if mode == "force":
        test_nonstream("强制模型 deepseek-r1", "1+1 等于几？", model="deepseek-r1")
    print("\nDONE")
