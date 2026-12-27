#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to /output/PREDICTED.json.

Pure standard library, offline, deterministic bytes (raw copy).
"""
import json
import os
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "PREDICTED.json")
    if not os.path.exists(src):
        src = "/bot/PREDICTED.json"
    with open(src, "rb") as f:
        data = f.read()
    # Fail loudly on a malformed bind file instead of copying garbage:
    # the scorer needs handle + order + signed receipt.
    parsed = json.loads(data.decode("utf-8"))
    if not parsed.get("handle") or not parsed.get("order") \
            or not (parsed.get("receipt") or {}).get("signature"):
        raise ValueError("PREDICTED.json missing handle/order/receipt")
    out_dir = "/output"
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "PREDICTED.json")
    tmp = dst + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)
    os.chmod(dst, 0o644)
    return 0


if __name__ == "__main__":
    sys.exit(main())
