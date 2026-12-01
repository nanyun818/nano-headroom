---
name: nano-headroom
description: Reversibly compress huge CLI outputs, JSON API payloads, logs, and stack traces via Compress-Cache-Retrieve (CCR) so context windows stay lean without losing anomalies or raw details.
---

# nano-headroom Skill

Use `nano-headroom` whenever a shell command, test suite, log dump, or JSON API call produces noisy output (>150 lines or >2,000 tokens).

## Core Workflow

1. **Wrap noisy shell commands directly**:
   ```bash
   nano-headroom exec -- pytest -vv
   nano-headroom exec -- kubectl get pods -A -o json
   ```
2. **Pipe arbitrary files or streams into CCR**:
   ```bash
   cat build.log | nano-headroom compress -
   ```
3. **Inspect exact details on-demand (100% lossless)**:
   Every compressed response ends with a `[CCR Vault ccr://<hash> ...]` footer. Never re-run expensive commands just to inspect omitted rows—retrieve slices directly from the local SQLite vault:
   ```bash
   # Search inside the cached raw payload by regex
   nano-headroom grep <hash> "Timeout|ERROR|502"

   # Extract a specific JSON path or array window
   nano-headroom retrieve <hash> --json-path "items[137]"
   nano-headroom retrieve <hash> --slice 130:10

   # Read exact log/traceback line spans
   nano-headroom retrieve <hash> --lines 405:425
   ```
