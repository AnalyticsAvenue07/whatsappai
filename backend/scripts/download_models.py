#!/usr/bin/env python3
"""Pre-download BGE models into /app/models during Docker image build."""

import os
import sys

from huggingface_hub import snapshot_download

MODELS_DIR = os.getenv("MODELS_DIR", "/app/models")

MODELS = (
    ("BAAI/bge-m3", "5617a9f61b028005a4858fdac845db406aefb181"),
    ("BAAI/bge-reranker-base", "2cfc18c9415c912f9d8155881c133215df768a70"),
)

EXPECTED_SNAPSHOTS = (
    os.path.join(
        MODELS_DIR,
        "models--BAAI--bge-m3",
        "snapshots",
        "5617a9f61b028005a4858fdac845db406aefb181",
    ),
    os.path.join(
        MODELS_DIR,
        "models--BAAI--bge-reranker-base",
        "snapshots",
        "2cfc18c9415c912f9d8155881c133215df768a70",
    ),
)


def main() -> None:
    os.makedirs(MODELS_DIR, exist_ok=True)

    for repo_id, revision in MODELS:
        print(f"Downloading {repo_id} @ {revision} -> {MODELS_DIR}")
        snapshot_download(
            repo_id=repo_id,
            revision=revision,
            cache_dir=MODELS_DIR,
        )

    for snapshot_path in EXPECTED_SNAPSHOTS:
        if not os.path.isdir(snapshot_path):
            print(f"ERROR: expected snapshot missing: {snapshot_path}", file=sys.stderr)
            sys.exit(1)
        print(f"OK: {snapshot_path}")


if __name__ == "__main__":
    main()
