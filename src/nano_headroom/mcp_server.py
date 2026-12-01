"""Zero-dependency Model Context Protocol (MCP) JSON-RPC 2.0 server over stdio."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from .engine import HeadroomEngine, default_vault_path
from .store import CCRStore

PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "headroom_compress",
        "description": (
            "Reversibly compress bloated JSON arrays, JSONL, terminal logs, stack traces, CSV, or prose "
            "using SmartCrusher/LogCrusher/TracebackCrusher and cache the exact raw payload in the CCR vault."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Raw tool output or payload to compress."},
                "source": {"type": "string", "description": "Optional label (e.g. 'kubectl-pods' or 'pytest')."},
                "modality": {
                    "type": "string",
                    "enum": ["json", "jsonl", "traceback", "log", "csv", "text"],
                    "description": "Optional explicit modality override; omit for auto-detection.",
                },
                "force": {"type": "boolean", "default": False},
            },
            "required": ["content"],
        },
    },
    {
        "name": "headroom_retrieve",
        "description": (
            "Losslessly retrieve raw data from a ccr://<hash> vault entry: full restoration, "
            "line-range slice (start_line/end_line), JSON record slice (offset/limit), or json_path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "hash": {"type": "string", "description": "CCR hash ID or ccr://<hash> URI."},
                "start_line": {"type": "integer", "description": "1-based start line for log/text slices."},
                "end_line": {"type": "integer", "description": "1-based inclusive end line."},
                "offset": {"type": "integer", "description": "0-based start index for JSON/JSONL record slices."},
                "limit": {"type": "integer", "description": "Max records to return in slice."},
                "json_path": {"type": "string", "description": "JSON selector path such as 'items[137]' or '$.meta'."},
            },
            "required": ["hash"],
        },
    },
    {
        "name": "headroom_grep",
        "description": "Regex or keyword search inside a cached raw CCR payload without loading the full text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hash": {"type": "string", "description": "CCR hash ID or ccr://<hash> URI."},
                "pattern": {"type": "string", "description": "Regular expression or keyword to match."},
                "context_lines": {"type": "integer", "default": 1},
                "max_matches": {"type": "integer", "default": 15},
                "case_sensitive": {"type": "boolean", "default": False},
            },
            "required": ["hash", "pattern"],
        },
    },
    {
        "name": "headroom_align",
        "description": (
            "Stabilize a prompt for LLM KV-cache prefix hits by isolating volatile timestamps, "
            "UUIDs, and request IDs into a deterministic trailing block."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Raw system or tool prompt text."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "headroom_stats",
        "description": "Return cumulative token savings, modality compression ratios, and CCR vault size.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class HeadroomMCPServer:
    """JSON-RPC 2.0 MCP server supporting both newline-delimited JSON and Content-Length framing."""

    def __init__(self, engine: HeadroomEngine) -> None:
        self.engine = engine

    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method", "")
        req_id = message.get("id")
        params = message.get("params") or {}

        if req_id is None:
            return None

        try:
            if method == "initialize":
                client_proto = params.get("protocolVersion", PROTOCOL_VERSION)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "nano-headroom", "version": __version__},
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = params.get("arguments") or {}
                result_payload = self._dispatch_tool(tool_name, arguments)
                text_out = (
                    result_payload
                    if isinstance(result_payload, str)
                    else json.dumps(result_payload, ensure_ascii=False, indent=2)
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text_out}],
                        "isError": False,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "headroom_compress":
            res = self.engine.compress(
                str(args["content"]),
                source=str(args.get("source") or "mcp"),
                modality_hint=args.get("modality"),
                force=bool(args.get("force", False)),
            )
            return {
                "uri": res.uri,
                "hash_id": res.hash_id,
                "modality": res.modality,
                "bypassed": res.bypassed,
                "raw_tokens": res.raw_tokens,
                "compressed_tokens": res.compressed_tokens,
                "savings_pct": res.savings_pct,
                "compressed_text": res.compressed_text,
            }
        if name == "headroom_retrieve":
            return self.engine.retrieve(
                str(args["hash"]),
                start_line=args.get("start_line"),
                end_line=args.get("end_line"),
                offset=args.get("offset"),
                limit=args.get("limit"),
                json_path=args.get("json_path"),
            )
        if name == "headroom_grep":
            return self.engine.grep(
                str(args["hash"]),
                str(args["pattern"]),
                context_lines=int(args.get("context_lines", 1)),
                max_matches=int(args.get("max_matches", 15)),
                case_sensitive=bool(args.get("case_sensitive", False)),
            )
        if name == "headroom_align":
            aligned = self.engine.align_prompt(str(args["prompt"]))
            return {
                "prefix_sha256": aligned.prefix_sha256,
                "extracted_count": aligned.extracted_count,
                "stable_prefix_ratio": aligned.stable_prefix_ratio,
                "aligned_text": aligned.aligned_text,
            }
        if name == "headroom_stats":
            return self.engine.store.stats()
        raise ValueError(f"Unknown MCP tool: {name}")

    def serve_streams(self, reader: BinaryIO, writer: BinaryIO) -> None:
        """Serve MCP JSON-RPC requests over binary stdio streams."""
        while True:
            first_line = reader.readline()
            if not first_line:
                break
            stripped = first_line.strip()
            if not stripped:
                continue

            use_framing = False
            if stripped.lower().startswith(b"content-length:"):
                use_framing = True
                length = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = reader.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = reader.read(length)
                payload = json.loads(body.decode("utf-8"))
            else:
                payload = json.loads(stripped.decode("utf-8"))

            response = self.handle_request(payload)
            if response is not None:
                encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
                if use_framing:
                    writer.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
                else:
                    writer.write(encoded + b"\n")
                writer.flush()


def run_stdio_server(vault_path: str | Path) -> int:
    with CCRStore(vault_path) as store:
        engine = HeadroomEngine(store=store)
        server = HeadroomMCPServer(engine)
        server.serve_streams(sys.stdin.buffer, sys.stdout.buffer)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run nano-headroom stdio MCP server.")
    parser.add_argument(
        "--vault",
        default=str(default_vault_path()),
        help="Path to SQLite CCR vault (or ':memory:').",
    )
    args = parser.parse_args(argv)
    return run_stdio_server(args.vault)


if __name__ == "__main__":
    raise SystemExit(main())
