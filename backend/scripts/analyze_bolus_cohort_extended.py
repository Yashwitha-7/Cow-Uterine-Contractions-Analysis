"""Extended 74-cow bolus analysis: -72..+72 h, activity, rumination, onset,
calving-time sensitivity, forward-only alarm scan, daily activity metrics.

Run from backend/:
    python scripts/analyze_bolus_cohort_extended.py ../data/raw/bolus_cohort_2026 \
        --output-folder ../data/processed/bolus_cohort_2026_extended
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.bolus_cohort_extended import run_extended_cohort_analysis  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_folder", type=Path)
    parser.add_argument("--output-folder", type=Path, required=True)
    args = parser.parse_args()
    summary = run_extended_cohort_analysis(args.input_folder, args.output_folder)
    print(json.dumps(summary, indent=2, default=float))


if __name__ == "__main__":
    main()
