#!/bin/bash
# Token Saver v2 命令行包装脚本
# 完全取代 HEADROOM，零外部依赖
#
# 用法:
#   ts.sh <tool> [arguments...]
#
# 工具:
#   status              — 服务器状态概览
#   token_report <text> — Token 使用统计报告
#   compress_context <text> [mode] — TextRank 语义压缩
#   set_budget <max>    — 设置 Token 预算
#   auto_compress <text> [enable] — 自动压缩检测
#   memory <action> [...] — 跨会话记忆管理
#   savings_report [days] — 节省历史报告
#
# 示例:
#   ts.sh token_report "你好世界"
#   ts.sh compress_context "$(cat long.txt)" deep
#   ts.sh memory save RELIANCE '{"分析":"看涨"}' 7
#   ts.sh memory load RELIANCE
#   ts.sh savings_report 7

SERVER="C:/Users/raymo/.agents/skills/token-saver/token_saver_server.py"

if [ $# -lt 1 ]; then
    echo "用法: ts.sh <tool> [arguments...]"
    echo ""
    echo "可用工具:"
    echo "  status                         — 服务器状态概览"
    echo "  token_report <text>            — Token 使用统计报告"
    echo "  compress_context <text> [mode] — TextRank 语义压缩 (auto/light/deep/extreme)"
    echo "  set_budget <max_tokens>        — 设置 Token 预算"
    echo "  auto_compress <text>           — 自动压缩检测"
    echo "  memory <action> [...]          — 记忆管理 (save/load/list/delete)"
    echo "  savings_report [days]          — 节省历史报告"
    echo ""
    echo "记忆管理示例:"
    echo '  ts.sh memory save SH600519 "股价突破前高" 7 "茅台,白酒"'
    echo '  ts.sh memory load SH600519'
    echo '  ts.sh memory list'
    echo '  ts.sh memory clear_expired'
    exit 0
fi

TOOL="$1"
shift

# 用 Python 构建安全的 JSON 请求，避免 shell 转义问题
build_request() {
    PYTHONIOENCODING=utf-8 python3 -c "
import json, sys
tool = sys.argv[1]
args = {}

if tool == 'status':
    pass
elif tool == 'token_report':
    args = {'text': sys.argv[2]}
elif tool == 'compress_context':
    argv = sys.argv[2:]
    args = {'text': argv[0], 'mode': argv[1] if len(argv) > 1 else 'auto'}
elif tool == 'set_budget':
    args = {'max_tokens': int(sys.argv[2])}
elif tool == 'auto_compress':
    argv = sys.argv[2:]
    args = {'text': argv[0] if len(argv) > 0 else ''}
    if len(argv) > 1:
        args['enable'] = argv[1].lower() in ('true', '1', 'yes')
elif tool == 'memory':
    action = sys.argv[2] if len(sys.argv) > 2 else 'list'
    args = {'action': action}
    if action == 'save' and len(sys.argv) >= 5:
        args['code'] = sys.argv[3]
        args['data'] = sys.argv[4]
        args['ttl_days'] = int(sys.argv[5]) if len(sys.argv) > 5 else 7
        args['tags'] = sys.argv[6] if len(sys.argv) > 6 else ''
    elif action == 'load' and len(sys.argv) > 3:
        args['code'] = sys.argv[3]
    elif action == 'delete' and len(sys.argv) > 3:
        args['id'] = sys.argv[3]
    elif action == 'list':
        args['limit'] = int(sys.argv[3]) if len(sys.argv) > 3 else 20
    elif action == 'clear_expired':
        pass
elif tool == 'savings_report':
    args = {'days': int(sys.argv[2]) if len(sys.argv) > 2 else 30}

print(json.dumps({'method': 'call_tool', 'tool': tool, 'arguments': args}))
" "$@"
}

call_server() {
    echo "$REQUEST" | PYTHONIOENCODING=utf-8 python3 "$SERVER" 2>/dev/null | PYTHONIOENCODING=utf-8 python3 -c "
import sys, json
data = json.loads(sys.stdin.read())
content = data['content'][0]['text']
parsed = json.loads(content)
# 如果输出包含 compressed 文本，截断显示
if 'compressed' in parsed and len(parsed['compressed']) > 200:
    parsed = dict(parsed)
    parsed['compressed'] = parsed['compressed'][:200] + '...(截断显示)'
print(json.dumps(parsed, ensure_ascii=False, indent=2))
"
}

case "$TOOL" in
    status|token_report|compress_context|set_budget|auto_compress|savings_report)
        REQUEST=$(build_request "$TOOL" "$@")
        call_server
        ;;
    memory)
        REQUEST=$(build_request "$TOOL" "$@")
        call_server
        ;;
    --help|-h)
        echo "用法: ts.sh <tool> [arguments...]"
        echo "工具: status, token_report, compress_context, set_budget, auto_compress, memory, savings_report"
        ;;
    *)
        echo "未知工具: $TOOL"
        echo "可用工具: status, token_report, compress_context, set_budget, auto_compress, memory, savings_report"
        exit 1
        ;;
esac
