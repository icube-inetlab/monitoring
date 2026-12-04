"""Regenerate the golden-master expectation from the recorded fixtures.

Run this **only** when the reference output is meant to change (a new capture,
or a deliberate, reviewed change to the measurement output). Regenerating it to
make a failing test pass defeats the purpose of ADR 0003.

Usage (from the repository root)::

    uv run python tests/tools/make_golden.py            # refuses to overwrite
    uv run python tests/tools/make_golden.py --force    # overwrites
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from golden_support import (  # noqa: E402
    COLLECTOR_FIXTURES,
    FIXTURES,
    GOLDEN_PATH,
    compute_collector_digests,
    compute_digests,
    read_fixture,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true",
                        help="overwrite an existing expectation file")
    parser.add_argument("--out", type=Path, default=GOLDEN_PATH)
    args = parser.parse_args()

    if args.out.exists() and not args.force:
        raise SystemExit(
            f"{args.out} already exists. Regenerating it changes the reference "
            f"output of the measurement core; pass --force only if that is the "
            f"reviewed intent (see docs/adr/0003-freeze-measurement-core.md)."
        )

    missing = [name for name, path in {**FIXTURES, **COLLECTOR_FIXTURES}.items()
               if not path.exists()]
    if missing:
        raise SystemExit(
            f"missing fixture(s): {', '.join(missing)}. Record the bench capture "
            f"with tests/tools/capture_raw_fixture.py (pps60: --seconds 60 "
            f"--read-times) and generate the synthetic one with "
            f"tests/tools/make_synthetic_fixture.py."
        )

    expectations = {"fixtures": {}}
    for name, path in FIXTURES.items():
        header, chunks = read_fixture(path)
        digests = compute_digests(header, chunks)
        digests["fixture"] = {
            "path": path.name,
            "captured_at": header.get("captured_at"),
            "device_serial": header.get("device_serial"),
            "chunk_count": len(chunks),
        }
        expectations["fixtures"][name] = digests
        print(f"{name}: {digests['sample_count']} samples")

    expectations["collector"] = {}
    for name, path in COLLECTOR_FIXTURES.items():
        header, chunks = read_fixture(path)
        expectations["collector"][name] = {
            "fixture": {
                "path": path.name,
                "captured_at": header.get("captured_at"),
                "device_serial": header.get("device_serial"),
                "chunk_count": len(chunks),
                "read_times": "recorded" if "read_times" in header else "derived",
            },
            "rates": compute_collector_digests(header, chunks),
        }
        print(f"{name}: collector rows pinned")

    args.out.write_text(json.dumps(expectations, indent=2, sort_keys=True) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
