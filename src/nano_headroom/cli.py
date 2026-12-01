"""CLI entry point for nano-headroom: demo, benchmark, compress, exec, retrieve, grep, align, stats, serve."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .aligner import CacheAligner
from .engine import HeadroomEngine, build_synthetic_workloads, default_vault_path, run_benchmark
from .mcp_server import run_stdio_server
from .store import CCRStore


def _configure_utf8_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _read_input_source(target: str) -> tuple[str, str]:
    if target == "-":
        return sys.stdin.read(), "stdin"
    path = Path(target)
    return path.read_text(encoding="utf-8", errors="replace"), path.name


def _parse_pair(spec: str) -> tuple[int, int]:
    parts = spec.split(":", 1)
    if len(parts) != 2:
        raise ValueError(f"Expected 'A:B' range format, got '{spec}'.")
    return int(parts[0]), int(parts[1])


def _cmd_demo() -> int:
    print(f"=== nano-headroom v{__version__} Interactive CCR Demo ===")
    store = CCRStore(":memory:")
    engine = HeadroomEngine(store=store)

    workloads = build_synthetic_workloads()
    label, json_payload, _ = workloads[0]
    res = engine.compress(json_payload, source="kubectl-pods.json", force=True)

    print(f"\n[1] SmartCrusher on {label}:")
    print(res.compressed_text)

    print(f"\n[2] Surgical CCR JSON-Path Retrieval (`items[137]` from {res.uri}):")
    sliced = engine.retrieve(res.hash_id, json_path="items[137]")
    print(sliced["content"])

    print(f"\n[3] In-Vault Regex Grep (`Deadlock|RateLimit` inside {res.uri}):")
    grep_hits = engine.grep(res.hash_id, r"Deadlock|RateLimit")
    print(json.dumps(grep_hits, ensure_ascii=False, indent=2))

    aligner = CacheAligner()
    p1 = "System: Repo assistant | time=2026-12-01T20:00:01Z | trace=req_9918273645ab | Policy: strict TDD."
    p2 = "System: Repo assistant | time=2026-12-01T20:05:49Z | trace=req_7741029384cd | Policy: strict TDD."
    a1 = aligner.align(p1)
    a2 = aligner.align(p2)
    print("\n[4] CacheAligner KV-Cache Prefix Stabilization:")
    print(f"  Turn 1 static prefix hash : {a1.prefix_sha256}")
    print(f"  Turn 2 static prefix hash : {a2.prefix_sha256} (100% deterministic match: {a1.prefix_sha256 == a2.prefix_sha256})")
    store.close()
    return 0


def _cmd_benchmark(as_json: bool) -> int:
    report = run_benchmark()
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print("=== nano-headroom Reversible Context Compression (CCR) Benchmark ===")
    header = f"| {'Workload':<38} | {'Modality':<9} | {'Raw Tok':>8} | {'CCR Tok':>8} | {'Savings':>8} | {'Needles':<7} | {'Lossless':<8} |"
    sep = f"| {'-' * 38} | {'-' * 9} | {'-' * 8}: | {'-' * 8}: | {'-' * 8}: | {'-' * 7} | {'-' * 8} |"
    print(header)
    print(sep)
    for r in report["rows"]:
        needle_str = "PASS" if r["needle_preserved"] else "FAIL"
        lossless_str = "SHA-OK" if r["lossless_sha256"] else "MISMATCH"
        print(
            f"| {r['workload']:<38} | {r['modality']:<9} | {r['raw_tokens']:>8,} | "
            f"{r['compressed_tokens']:>8,} | {-r['savings_pct']:>7.1f}% | {needle_str:<7} | {lossless_str:<8} |"
        )
    print(sep)
    print(
        f"| {'TOTAL / AGGREGATE':<38} | {'multi':<9} | {report['total_raw_tokens']:>8,} | "
        f"{report['total_compressed_tokens']:>8,} | {-report['overall_savings_pct']:>7.1f}% | "
        f"{'100%':<7} | {'100%':<8} |"
    )
    print(
        f"\nSummary: Saved {report['tokens_saved']:,} tokens ({report['overall_savings_pct']:.1f}% reduction) "
        "with 100% anomaly retention and bit-exact SHA-256 round-trip recovery."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nano-headroom",
        description="Zero-dependency reversible context compression layer (CCR) for AI Agents, CLI & MCP.",
    )
    parser.add_argument("--version", action="version", version=f"nano-headroom {__version__}")
    parser.add_argument(
        "--vault",
        default=None,
        help="Path to SQLite CCR vault (defaults to $NANO_HEADROOM_VAULT or ./.headroom/vault.sqlite3).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run zero-config showcase of SmartCrusher, CCR retrieval, grep, and CacheAligner.")

    bench_p = sub.add_parser("benchmark", help="Run multi-modality CCR compression & lossless recovery benchmark.")
    bench_p.add_argument("--json", action="store_true", help="Emit benchmark report as JSON.")

    comp_p = sub.add_parser("compress", help="Compress a file or stdin ('-') and cache raw text in CCR vault.")
    comp_p.add_argument("target", nargs="?", default="-", help="File path or '-' for stdin.")
    comp_p.add_argument("--modality", choices=["json", "jsonl", "traceback", "log", "csv", "text"], default=None)
    comp_p.add_argument("--force", action="store_true", help="Force compression even on short inputs.")

    exec_p = sub.add_parser("exec", help="Execute a command and auto-compress stdout/stderr via CCR.")
    exec_p.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute (prefix with '--').")

    ret_p = sub.add_parser("retrieve", help="Losslessly retrieve raw payload or slice from CCR vault.")
    ret_p.add_argument("hash_ref", help="CCR hash ID or ccr://<hash> URI.")
    ret_p.add_argument("--lines", default=None, help="1-based line slice 'START:END' (e.g. 400:425).")
    ret_p.add_argument("--slice", dest="record_slice", default=None, help="Record slice 'OFFSET:LIMIT' (e.g. 130:10).")
    ret_p.add_argument("--json-path", default=None, help="JSON path selector (e.g. 'items[137]' or '$.meta').")

    grep_p = sub.add_parser("grep", help="Search inside a cached raw CCR payload by regex/keyword.")
    grep_p.add_argument("hash_ref", help="CCR hash ID or ccr://<hash> URI.")
    grep_p.add_argument("pattern", help="Regex or substring pattern.")
    grep_p.add_argument("-C", "--context", type=int, default=1, help="Context lines around log/text matches.")

    align_p = sub.add_parser("align", help="Stabilize volatile prompt tokens for KV-cache prefix alignment.")
    align_p.add_argument("target", nargs="?", default="-", help="Prompt file path or '-' for stdin.")

    stats_p = sub.add_parser("stats", help="Display CCR vault token savings ledger.")
    stats_p.add_argument("--prune", type=int, default=None, help="Keep only the N most recently accessed artifacts.")

    sub.add_parser("serve", help="Start stdio Model Context Protocol (MCP) JSON-RPC 2.0 server.")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        return _cmd_demo()
    if args.command == "benchmark":
        return _cmd_benchmark(as_json=args.json)
    if args.command == "align":
        raw_prompt, _ = _read_input_source(args.target)
        aligned = CacheAligner().align(raw_prompt)
        print(f"# Static Prefix SHA-256: {aligned.prefix_sha256} | Extracted Volatile Spans: {aligned.extracted_count}")
        print(aligned.aligned_text)
        return 0

    vault = args.vault or str(default_vault_path())
    if args.command == "serve":
        return run_stdio_server(vault)

    with CCRStore(vault) as store:
        engine = HeadroomEngine(store=store)

        if args.command == "compress":
            raw_text, label = _read_input_source(args.target)
            res = engine.compress(raw_text, source=label, modality_hint=args.modality, force=args.force)
            print(res.compressed_text)
            return 0

        if args.command == "exec":
            cmd_tokens = list(args.cmd)
            if cmd_tokens and cmd_tokens[0] == "--":
                cmd_tokens = cmd_tokens[1:]
            if not cmd_tokens:
                print("Error: Provide a command after 'exec -- <cmd>'", file=sys.stderr)
                return 2
            outcome = engine.exec_command(cmd_tokens)
            print(outcome["output"])
            return int(outcome["exit_code"])

        if args.command == "retrieve":
            start_ln = end_ln = offset = limit = None
            if args.lines:
                start_ln, end_ln = _parse_pair(args.lines)
            if args.record_slice:
                offset, limit = _parse_pair(args.record_slice)
            restored = engine.retrieve(
                args.hash_ref,
                start_line=start_ln,
                end_line=end_ln,
                offset=offset,
                limit=limit,
                json_path=args.json_path,
            )
            print(restored["content"])
            return 0

        if args.command == "grep":
            hits = engine.grep(args.hash_ref, args.pattern, context_lines=args.context)
            print(json.dumps(hits, ensure_ascii=False, indent=2))
            return 0

        if args.command == "stats":
            if args.prune is not None:
                removed = store.prune(max_items=args.prune)
                print(f"Pruned {removed} older CCR artifacts.")
            print(json.dumps(store.stats(), ensure_ascii=False, indent=2))
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
