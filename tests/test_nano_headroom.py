"""Comprehensive unit & integration test suite for nano-headroom."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import sys
import unittest
from pathlib import Path

from nano_headroom import (
    CacheAligner,
    CCRStore,
    ContentRouter,
    HeadroomEngine,
    LogCrusher,
    Modality,
    SmartCrusher,
    TableCrusher,
    TracebackCrusher,
)
from nano_headroom.cli import main as cli_main
from nano_headroom.engine import run_benchmark
from nano_headroom.mcp_server import HeadroomMCPServer


class TestContentRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = ContentRouter()

    def test_detects_all_modalities(self) -> None:
        self.assertEqual(self.router.detect('[{"id": 1}, {"id": 2}]'), Modality.JSON)
        jsonl = "\n".join(json.dumps({"seq": i, "ok": True}) for i in range(5))
        self.assertEqual(self.router.detect(jsonl), Modality.JSONL)

        tb = (
            "Traceback (most recent call last):\n"
            '  File "main.py", line 10, in run\n'
            "    boom()\n"
            "ValueError: invalid shard\n"
        )
        self.assertEqual(self.router.detect(tb), Modality.TRACEBACK)

        js_tb = (
            "TypeError: Cannot read properties of undefined\n"
            "    at execute (/app/index.js:12:9)\n"
            "    at processTicks (/app/runner.js:44:15)\n"
            "    at async main (/app/cli.js:8:3)\n"
        )
        self.assertEqual(self.router.detect(js_tb), Modality.TRACEBACK)

        logs = "\n".join(
            f"\x1b[32m2026-12-01T10:00:0{i}Z INFO [worker] processed item={i}\x1b[0m"
            for i in range(6)
        )
        self.assertEqual(self.router.detect(logs), Modality.LOG)

        csv_data = "id,service,latency_ms,status\n1,auth,12.4,200\n2,auth,13.1,200\n3,pay,980.0,503\n4,auth,11.8,200"
        self.assertEqual(self.router.detect(csv_data), Modality.CSV)

        prose = "# Architecture Notes\n\nThis document describes the design philosophy in plain paragraphs."
        self.assertEqual(self.router.detect(prose), Modality.TEXT)
        self.assertEqual(self.router.detect(prose, hint="log"), Modality.LOG)


class TestCrushers(unittest.TestCase):
    def test_smart_crusher_preserves_anomalies_and_envelope(self) -> None:
        items = [
            {"id": i, "status": 503 if i == 142 else 200, "latency_ms": 4200 if i == 142 else 15, "error": "BackendDown" if i == 142 else None}
            for i in range(250)
        ]
        payload = json.dumps({"cursor": "nxt_882", "total": 250, "results": items})
        out = SmartCrusher().crush_json(payload)
        self.assertIn("nxt_882", out.text)
        self.assertIn("BackendDown", out.text)
        self.assertIn("503", out.text)
        self.assertEqual(out.summary_meta["total_items"], 250)
        self.assertGreaterEqual(out.summary_meta["anomalies_pinned"], 1)

    def test_smart_crusher_handles_jsonl_with_malformed_line(self) -> None:
        lines = [json.dumps({"idx": i, "ok": i != 19}) for i in range(40)]
        lines.insert(10, "{corrupted-json-line")
        out = SmartCrusher().crush_jsonl("\n".join(lines))
        self.assertEqual(out.summary_meta["total_items"], 40)
        self.assertEqual(out.summary_meta["malformed_lines"], 1)
        self.assertIn("ok=false", out.text)

    def test_log_crusher_pins_severe_lines_and_folds_repeats(self) -> None:
        lines = [
            f"2026-12-01T12:00:{i % 60:02d}Z INFO [ingestor] heartbeat seq={i} dur=5ms"
            for i in range(200)
        ]
        lines[88] = "2026-12-01T12:01:28Z ERROR [ingestor] DiskQuotaExceeded on volume /data/wal"
        out = LogCrusher().crush("\n".join(lines))
        self.assertIn("DiskQuotaExceeded", out.text)
        self.assertIn("L89:", out.text)
        self.assertEqual(out.summary_meta["severe_lines"], 1)
        self.assertLess(len(out.text), len("\n".join(lines)) // 4)

    def test_traceback_crusher_folds_recursion_and_duplicates(self) -> None:
        tb = ["Traceback (most recent call last):", '  File "entry.py", line 4, in start', "    step_a()"]
        for _ in range(20):
            tb.extend(
                [
                    '  File "cycle.py", line 10, in step_a',
                    "    return step_b()",
                    '  File "cycle.py", line 14, in step_b',
                    "    return step_a()",
                ]
            )
        tb.append("RecursionError: cycle limit reached")
        batch = "\n\n".join(["\n".join(tb) for _ in range(4)])
        out = TracebackCrusher().crush(batch)
        self.assertIn("4 tracebacks collapsed into 1 unique root causes", out.text)
        self.assertIn("mutual recursion cycle", out.text)
        self.assertIn("RecursionError", out.text)

    def test_table_crusher_detects_csv_outliers(self) -> None:
        rows = ["epoch,loss,grad_norm,status"] + [
            f"{i},0.24,1.1,ok" if i != 55 else f"{i},99.4,842.0,error"
            for i in range(100)
        ]
        out = TableCrusher().crush("\n".join(rows))
        self.assertIn("842", out.text)
        self.assertIn("status=error", out.text)


class TestCacheAligner(unittest.TestCase):
    def test_prefix_hash_remains_identical_across_volatile_turns(self) -> None:
        aligner = CacheAligner()
        turn_a = (
            "You are a coding agent.\n"
            "Current time: 2026-12-01T09:15:02Z\n"
            "Session UUID: 123e4567-e89b-12d3-a456-426614174000\n"
            "Trace: req_abcdef0123456789\n"
            "Epoch: 1764580502123\n"
            "Always run unit tests before committing."
        )
        turn_b = (
            "You are a coding agent.\n"
            "Current time: 2026-12-01T19:44:59Z\n"
            "Session UUID: 987fcdeb-51a2-43d7-9876-554433221100\n"
            "Trace: req_9988776655443322\n"
            "Epoch: 1764618299999\n"
            "Always run unit tests before committing."
        )
        res_a = aligner.align(turn_a)
        res_b = aligner.align(turn_b)
        self.assertEqual(res_a.extracted_count, 4)
        self.assertEqual(res_a.prefix_sha256, res_b.prefix_sha256)
        self.assertIn("123e4567-e89b-12d3-a456-426614174000", res_a.dynamic_tail)
        self.assertIn("987fcdeb-51a2-43d7-9876-554433221100", res_b.dynamic_tail)


class TestEngineAndPersistentVault(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(__file__).resolve().parent.parent / ".tmp_test_vault"
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.vault_file = self.tmp_dir / "test_vault.sqlite3"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_short_input_bypasses_compression(self) -> None:
        engine = HeadroomEngine(CCRStore(":memory:"))
        short_msg = '{"status": "ok", "count": 2}'
        res = engine.compress(short_msg)
        self.assertTrue(res.bypassed)
        self.assertEqual(res.compressed_text, short_msg)

    def test_lossless_roundtrip_slicing_grep_and_persistence(self) -> None:
        records = [
            {"idx": i, "service": "billing", "status": 504 if i == 77 else 200, "msg": "GatewayStall" if i == 77 else "nominal"}
            for i in range(180)
        ]
        raw_json = json.dumps({"cluster": "eu-west", "items": records}, indent=2)

        with CCRStore(self.vault_file) as store:
            engine = HeadroomEngine(store=store)
            comp = engine.compress(raw_json, source="billing-api")
            self.assertFalse(comp.bypassed)
            self.assertGreater(comp.savings_pct, 75.0)
            self.assertIn("GatewayStall", comp.compressed_text)
            hash_id = comp.hash_id

        # Re-open from disk to verify SQLite WAL persistence
        with CCRStore(self.vault_file) as store2:
            engine2 = HeadroomEngine(store=store2)
            full = engine2.retrieve(f"ccr://{hash_id[:8]}")
            self.assertEqual(
                hashlib.sha256(full["content"].encode("utf-8")).hexdigest(),
                hashlib.sha256(raw_json.encode("utf-8")).hexdigest(),
            )

            by_path = engine2.retrieve(hash_id, json_path="$.items[77].msg")
            self.assertEqual(json.loads(by_path["content"]), "GatewayStall")

            by_slice = engine2.retrieve(hash_id, offset=75, limit=4)
            sliced_arr = json.loads(by_slice["content"])
            self.assertEqual(len(sliced_arr), 4)
            self.assertEqual(sliced_arr[2]["idx"], 77)

            grep_res = engine2.grep(hash_id, "GatewayStall")
            self.assertEqual(grep_res["total_matches"], 1)
            self.assertEqual(grep_res["matches"][0]["__idx__"], 77)

            stats = store2.stats()
            self.assertEqual(stats["total_artifacts"], 1)
            self.assertGreaterEqual(stats["total_retrievals"], 4)
            pruned = store2.prune(max_items=0)
            self.assertEqual(pruned, 1)

    def test_exec_command_and_benchmark(self) -> None:
        engine = HeadroomEngine(CCRStore(":memory:"))
        cmd = [
            sys.executable,
            "-c",
            "import json; print(json.dumps([{'row': i, 'status': 200} for i in range(120)]))",
        ]
        outcome = engine.exec_command(cmd)
        self.assertEqual(outcome["exit_code"], 0)
        self.assertEqual(outcome["modality"], "json")
        self.assertTrue(outcome["uri"].startswith("ccr://"))

        bench = run_benchmark()
        self.assertTrue(bench["all_needles_preserved"])
        self.assertTrue(bench["all_lossless_verified"])
        self.assertGreater(bench["overall_savings_pct"], 85.0)


class TestMCPServerAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(__file__).resolve().parent.parent / ".tmp_test_vault"
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.vault_file = self.tmp_dir / "cli_vault.sqlite3"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_mcp_json_lines_and_content_length_framing(self) -> None:
        engine = HeadroomEngine(CCRStore(":memory:"))
        server = HeadroomMCPServer(engine)

        # 1. JSON-lines mode
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "headroom_compress",
                    "arguments": {
                        "content": json.dumps([{"k": i, "status": 500 if i == 9 else 200} for i in range(100)]),
                        "force": True,
                    },
                },
            },
        ]
        in_buf = io.BytesIO("".join(json.dumps(r) + "\n" for r in requests).encode("utf-8"))
        out_buf = io.BytesIO()
        server.serve_streams(in_buf, out_buf)

        responses = [json.loads(ln) for ln in out_buf.getvalue().decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(responses), 3)
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "nano-headroom")
        self.assertEqual(len(responses[1]["result"]["tools"]), 5)
        comp_payload = json.loads(responses[2]["result"]["content"][0]["text"])
        hash_id = comp_payload["hash_id"]
        self.assertTrue(hash_id)

        # 2. Content-Length framed mode for retrieve & stats
        ret_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "headroom_retrieve", "arguments": {"hash": hash_id, "json_path": "$[9]"}},
            }
        ).encode("utf-8")
        framed_in = io.BytesIO(f"Content-Length: {len(ret_req)}\r\n\r\n".encode("ascii") + ret_req)
        framed_out = io.BytesIO()
        server.serve_streams(framed_in, framed_out)
        raw_reply = framed_out.getvalue()
        self.assertTrue(raw_reply.startswith(b"Content-Length:"))
        body = raw_reply.split(b"\r\n\r\n", 1)[1]
        parsed_reply = json.loads(body.decode("utf-8"))
        inner = json.loads(parsed_reply["result"]["content"][0]["text"])
        self.assertEqual(json.loads(inner["content"])["status"], 500)

    def test_cli_end_to_end(self) -> None:
        sample_file = self.tmp_dir / "sample.log"
        lines = [f"2026-12-01T10:00:{i % 60:02d}Z INFO worker step={i}" for i in range(150)]
        lines[42] = "2026-12-01T10:00:42Z FATAL worker SegfaultInKernel panic=true"
        sample_file.write_text("\n".join(lines), encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--vault", str(self.vault_file), "compress", str(sample_file)])
        self.assertEqual(rc, 0)
        comp_out = buf.getvalue()
        self.assertIn("SegfaultInKernel", comp_out)

        buf_bench = io.StringIO()
        with contextlib.redirect_stdout(buf_bench):
            rc_bench = cli_main(["benchmark", "--json"])
        self.assertEqual(rc_bench, 0)
        bench_data = json.loads(buf_bench.getvalue())
        self.assertTrue(bench_data["all_lossless_verified"])


if __name__ == "__main__":
    unittest.main()
