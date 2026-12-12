"""Build the Phase 13 canonical universe from the Phase 12 audit snapshot. Offline, no credentials.

  uv run python scripts/build_canonical_universe.py
  uv run python scripts/build_canonical_universe.py --out reports/phase13_canonical_universe.json

Reads ``reports/phase12_universe_audit.json`` and ``config/instruments.json``. Writes a JSON snapshot
under ``reports/``, which is gitignored. No network and no orders.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.canonical_mapping import build_canonical_universe, render_text  # noqa: E402

DEFAULT_AUDIT = ROOT / "reports" / "phase12_universe_audit.json"
DEFAULT_CONFIG = ROOT / "config" / "instruments.json"
DEFAULT_OUT = ROOT / "reports" / "phase13_canonical_universe.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--audit", default=str(DEFAULT_AUDIT), help="Phase 12 audit JSON")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="verified instruments.json")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="Phase 13 JSON snapshot path")
    args = parser.parse_args(argv)
    audit_path, config_path, out = Path(args.audit), Path(args.config), Path(args.out)
    if not audit_path.is_file():
        print(f"missing phase 12 audit snapshot: {audit_path}", file=sys.stderr)
        return 1
    if not config_path.is_file():
        print(f"missing instruments config: {config_path}", file=sys.stderr)
        return 1
    audit = json.loads(audit_path.read_text())
    config = json.loads(config_path.read_text())
    report = build_canonical_universe(audit, config)
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
