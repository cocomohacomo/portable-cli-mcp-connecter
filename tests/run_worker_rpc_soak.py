"""Dedicated-host Worker RPC soak runner using the synthetic load adapter."""
from __future__ import annotations

import argparse
import asyncio
import json

from test_p0_acceptance import run_worker_rpc_soak


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration-seconds", type=float, default=300.0)
    parser.add_argument("--concurrency", type=int, default=16)
    args = parser.parse_args()
    metrics = asyncio.run(run_worker_rpc_soak(args.duration_seconds, args.concurrency))
    print(json.dumps(metrics, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
