#!/usr/bin/env python3
"""
Bun Binary Analyzer — DEEPCODE 辅助脚本
========================================
一键分析 Bun 编译的 standalone binary。

用法:
  python analyze_bun.py /path/to/claude.exe [--output /tmp/out] [--max 50]
"""
import sys, os, json, argparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../../../tools/ghidra-mcp/python"))

def main():
    ap = argparse.ArgumentParser(description="Analyze Bun-compiled binary")
    ap.add_argument("pe_path", help="Path to Bun-compiled .exe")
    ap.add_argument("-o", "--output", default="", help="Output directory")
    ap.add_argument("-n", "--max", type=int, default=50, help="Max functions")
    ap.add_argument("--overview", action="store_true", help="Overview only")
    ap.add_argument("--min-ratio", type=float, default=0.75, help="Opcode density")
    ap.add_argument("--regions", type=int, default=5, help="Region limit")
    ap.add_argument("--json", action="store_true", help="Output JSON")
    args = ap.parse_args()

    from bridge_mcp_ghidra.bun_standalone_parser import bun_scan_bytecode
    result = json.loads(bun_scan_bytecode(
        pe_path=args.pe_path,
        output_dir=args.output,
        max_functions=args.max,
        min_ratio=args.min_ratio,
        region_limit=args.regions,
        overview_only=args.overview,
    ))

    if args.json:
        print(json.dumps(result, indent=2))
        return

    # Pretty print
    print(f"=== Bun Binary Analyzer ===")
    print(f"File: {args.pe_path}")
    print(f"   .bun size: {result.get('bun_size_mb', '?')} MB")
    
    ov = result.get("overview", {})
    print(f"   Bytecode: {ov.get('total_bc_mb', '?')} MB in {ov.get('total_regions', '?')} regions")
    
    if not args.overview:
        print(f"   Functions: {result.get('functions_found', 0)}")
        print(f"   Exported: {result.get('exported', 0)}")
        stats = result.get("stats", {})
        print(f"   Large (500+ B): {stats.get('large_functions_500+', 0)}")
        print(f"   Size range: {stats.get('min_bytes', 0)} - {stats.get('max_bytes', 0)} bytes")
        print(f"   Output: {result.get('output_dir', '')}")
        
        if result.get("sample"):
            print(f"\nTop functions:")
            for s in result["sample"][:5]:
                print(f"   0x{s['offset']}: {s['size']:5d}B {s['instructions']:3d} instrs q={s['quality']:.2f}")

if __name__ == "__main__":
    main()
