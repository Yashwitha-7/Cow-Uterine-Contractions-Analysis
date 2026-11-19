import argparse
import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.bolus_cohort_analysis import run_bolus_cohort_analysis


def main():
    parser = argparse.ArgumentParser(
        description="Analyze bolus temperature drops and circadian rhythms around calving."
    )
    parser.add_argument("input_folder", type=Path)
    parser.add_argument(
        "--output-folder",
        type=Path,
        default=Path("../data/processed/bolus_cohort_2026"),
    )
    args = parser.parse_args()
    result = run_bolus_cohort_analysis(
        args.input_folder.resolve(), args.output_folder.resolve()
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
