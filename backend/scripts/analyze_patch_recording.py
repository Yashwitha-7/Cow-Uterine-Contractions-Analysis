"""Analyse a second-generation (6-second, per-sample time) patch recording.

Examples (run from backend/):

    python scripts/analyze_patch_recording.py 6338 ../data/raw/cow_6338/patch_v2 \
        --format v2_csv --output-folder ../data/processed/cow_6338/patch_analysis

    python scripts/analyze_patch_recording.py 3194 ../data/raw/cow_3194/patch_widget_exports \
        --format widget_xlsx --output-folder ../data/processed/cow_3194/patch_analysis

Add --calving-utc "YYYY-MM-DD HH:MM" once the farm calving time is known.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.patch_recording import run_patch_recording_analysis  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cow_id")
    parser.add_argument("raw_folder", type=Path)
    parser.add_argument("--format", choices=["v2_csv", "widget_xlsx"], default="v2_csv")
    parser.add_argument("--output-folder", type=Path, required=True)
    parser.add_argument("--calving-utc", default=None)
    args = parser.parse_args()
    summary = run_patch_recording_analysis(
        args.cow_id, args.raw_folder, args.output_folder, args.format, args.calving_utc
    )
    print(json.dumps({k: v for k, v in summary.items() if k != "patches"}, indent=2, default=str))


if __name__ == "__main__":
    main()
