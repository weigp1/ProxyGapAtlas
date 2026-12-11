#!/usr/bin/env python3
"""Download the 597 audited raw execution archives from HuggingFace CodeTraceBench.

Uses `artifact_path` in `data/trajectory_labels.json` to fetch only the exact `.tar.zst` archives
corresponding to the 597 retained Terminal-Bench trajectories from upstream
`NJU-LINK/CodeTraceBench`.

Requires: `pip install huggingface_hub`
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LABELS = ROOT / "data" / "trajectory_labels.json"
DEFAULT_OUTDIR = ROOT / "external" / "codetracebench"
REPO_ID = "NJU-LINK/CodeTraceBench"
DEFAULT_REVISION = "aa213b84ffb6690fc37ca15766d6ca174ec36d4d"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--labels", type=Path, default=DEFAULT_LABELS,
                    help="Path to data/trajectory_labels.json")
    ap.add_argument("--outdir", type=Path, default=DEFAULT_OUTDIR)
    ap.add_argument("--revision", type=str, default=DEFAULT_REVISION,
                    help="Upstream HuggingFace dataset git commit SHA or branch (pinned by default for strict reproducibility)")
    ap.add_argument("--limit", type=int, default=None, help="Optional limit for quick smoke test")
    args = ap.parse_args()
    if args.limit is not None and args.limit < 0:
        ap.error("--limit must be non-negative")

    try:
        from huggingface_hub import hf_hub_download
    except ImportError as exc:
        raise SystemExit("Please install huggingface_hub first: pip install huggingface_hub") from exc

    labels = json.loads(args.labels.read_text(encoding="utf-8"))
    items = labels[:args.limit]
    args.outdir.mkdir(parents=True, exist_ok=True)

    downloaded = 0
    for rec in items:
        rel_path = rec["artifact_path"]
        hf_hub_download(
            repo_id=REPO_ID,
            repo_type="dataset",
            filename=rel_path,
            revision=args.revision,
            local_dir=str(args.outdir),
        )
        downloaded += 1
        if downloaded % 50 == 0 or downloaded == len(items):
            print(f"[{downloaded}/{len(items)}] synced up to {rec['traj_id']}", flush=True)

    print(f"Done. Archives available under {args.outdir / 'bench_artifacts' / 'full'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
