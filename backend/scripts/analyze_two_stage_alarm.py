"""Activity-rise onset and two-stage (temperature, then activity) calving alarm.

Run from backend/:
    python scripts/analyze_two_stage_alarm.py ../data/raw/bolus_cohort_2026 \
        --output-folder ../data/processed/bolus_cohort_2026_extended
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.bolus_two_stage_alarm import run_two_stage_analysis  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_folder", type=Path)
    parser.add_argument("--output-folder", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run_two_stage_analysis(args.input_folder, args.output_folder), indent=2, default=float))


if __name__ == "__main__":
    main()
