"""Deterministic offline entrypoint for helios-perps-mppm (predicted-perps-week-01)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

MAX_RECEIPT_BYTES = 16_384


def validate_receipt(raw: bytes) -> None:
    if not raw or len(raw) > MAX_RECEIPT_BYTES:
        raise ValueError(f"PREDICTED.json size {len(raw)} out of bounds (1..{MAX_RECEIPT_BYTES})")
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json root must be a JSON object")
    handle = doc.get("handle")
    if not isinstance(handle, str) or not handle.strip():
        raise ValueError("PREDICTED.json missing non-empty handle")
    if not isinstance(doc.get("order"), dict):
        raise ValueError("PREDICTED.json missing order object")
    receipt = doc.get("receipt")
    if not isinstance(receipt, dict) or not isinstance(receipt.get("signature"), str) or not receipt["signature"].strip():
        raise ValueError("PREDICTED.json missing receipt.signature")


def main() -> int:
    root_dir = Path(os.environ.get("MAKEFUN_BOT_DIR") or Path(__file__).resolve().parent)
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or os.environ.get("PREDICTED_OUT_DIR") or "/output")
    src = root_dir / "PREDICTED.json"
    dst = out_dir / "PREDICTED.json"
    try:
        raw = src.read_bytes()
        validate_receipt(raw)
        out_dir.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"failed to export PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    print(f"copied PREDICTED.json ({len(raw)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
