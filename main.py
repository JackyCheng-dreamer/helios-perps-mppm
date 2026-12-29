"""Sandbox entrypoint for predicted-perps-week-01 (Python 3.13, stdlib only)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

MAX_RECEIPT_BYTES = 16384


def main() -> int:
    root_dir = Path(os.environ.get("MAKEFUN_BOT_DIR") or Path(__file__).resolve().parent)
    out_dir = Path(
        os.environ.get("MAKEFUN_OUTPUT_DIR") or os.environ.get("PREDICTED_OUT_DIR") or "/output"
    )
    src = root_dir / "PREDICTED.json"
    try:
        if not src.is_file():
            raise ValueError(f"PREDICTED.json not found as regular file: {src}")
        size = src.stat().st_size
        if not (1 <= size <= MAX_RECEIPT_BYTES):
            raise ValueError(f"PREDICTED.json size out of bounds: {size} bytes")
        raw = src.read_bytes()
        if not (1 <= len(raw) <= MAX_RECEIPT_BYTES):
            raise ValueError(f"PREDICTED.json size out of bounds: {len(raw)} bytes")
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("PREDICTED.json root must be a JSON object")
        handle, order, receipt = doc.get("handle"), doc.get("order"), doc.get("receipt")
        if not isinstance(handle, str) or not handle.strip():
            raise ValueError("PREDICTED.json missing non-empty string 'handle'")
        if not isinstance(order, dict) or not isinstance(receipt, dict):
            raise ValueError("PREDICTED.json requires object 'order' and 'receipt'")
        sig = receipt.get("signature")
        if not isinstance(sig, str) or not sig.strip():
            raise ValueError("PREDICTED.json missing non-empty string 'receipt.signature'")
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "PREDICTED.json").write_bytes(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"copied PREDICTED.json ({len(raw)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
