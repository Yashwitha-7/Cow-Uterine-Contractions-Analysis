"""Assemble the curated ``Calving/`` folder (requested by Dr. Hoffmann for MTRAC).

Copies figures and key tables from the verified analysis outputs under
data/processed/ into Calving/. Re-run after any analysis rerun so the folder
never drifts from the source outputs. Run from backend/:

    python scripts/build_calving_folder.py
"""

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROCESSED = ROOT / "data" / "processed"
OUT = ROOT / "Calving"

COPIES = {
    "01_temperature_cohort_n74": [
        "bolus_cohort_2026_extended/figures/fig1_temperature_trajectory_-72_to_72h.png",
        "bolus_cohort_2026_extended/figures/fig1_temperature_trajectory_-72_to_72h.pdf",
        "bolus_cohort_2026_extended/figures/fig2_final6h_drop_by_cow.png",
        "bolus_cohort_2026_extended/figures/fig2_final6h_drop_by_cow.pdf",
        "bolus_cohort_2026_extended/figures/fig3_temperature_heatmap_by_cow.png",
        "bolus_cohort_2026_extended/figures/fig6_temperature_decline_onset_by_cow.png",
        "bolus_cohort_2026_extended/figures/fig7_forward_alarm_threshold_scan.png",
    ],
    "02_activity_rumination_n74": [
        "bolus_cohort_2026_extended/figures/fig4_activity_trajectory_-72_to_72h.png",
        "bolus_cohort_2026_extended/figures/fig4_activity_trajectory_-72_to_72h.pdf",
        "bolus_cohort_2026_extended/figures/fig5_rumination_trajectory_-72_to_72h.png",
        "bolus_cohort_2026_extended/figures/fig8_daily_activity_fragmentation_rumination.png",
        "bolus_cohort_2026_extended/figures/fig8_daily_activity_fragmentation_rumination.pdf",
        "bolus_cohort_2026_extended/figures/fig9_activity_heatmap_by_cow.png",
    ],
    "03_contractions_cow_6263": [
        "cow_6263/figures/cow_6263_actogram_clean_candidate_peak_count.png",
        "cow_6263/figures/cow_6263_parallel_bolus_contraction_daily.png",
        "cow_6263/figures/cow_6263_full_clean_corrected_strain_trace.png",
        "cow_6263/figures/cow_6263_bolus_temperature_actogram.png",
    ],
    "04_contractions_cow_6269": [
        "cow_6269/figures/cow_6269_actogram_clean_candidate_peak_count.png",
        "cow_6269/figures/cow_6269_parallel_bolus_contraction_daily.png",
        "cow_6269/figures/cow_6269_bolus_temperature_actogram.png",
    ],
    "05_two_patches_cow_6338": [
        "cow_6338/patch_analysis/figures/cow_6338_two_patches_one_timeline.png",
        "cow_6338/patch_analysis/figures/cow_6338_event_raster_by_patch.png",
        "cow_6338/patch_analysis/figures/cow_6338_patch_coverage.png",
        "cow_6338/patch_analysis/figures/cow_6338_patch_clock_alignment.png",
        "cow_6338/patch_analysis/figures/cow_6338_daily_strain_rows_both_patches.png",
        "cow_6338/patch_analysis/cow_6338_patch_analysis_summary.json",
    ],
    "06_two_patches_cow_3194": [
        "cow_3194/patch_analysis/figures/cow_3194_two_patches_one_timeline.png",
        "cow_3194/patch_analysis/figures/cow_3194_event_raster_by_patch.png",
        "cow_3194/patch_analysis/figures/cow_3194_patch_coverage.png",
        "cow_3194/patch_analysis/figures/cow_3194_daily_strain_rows_both_patches.png",
        "cow_3194/patch_analysis/figures/cow_3194_patch_01_actogram_clean_candidate_peak_count.png",
        "cow_3194/patch_analysis/figures/cow_3194_patch_02_actogram_clean_candidate_peak_count.png",
        "cow_3194/patch_analysis/figures/cow_3194_signals_around_calving.png",
        "cow_3194/patch_analysis/figures/cow_3194_calving_aligned_event_rates.png",
        "cow_3194/patch_analysis/cow_3194_calving_aligned_hourly_rates.csv",
        "cow_3194/patch_analysis/cow_3194_patch_analysis_summary.json",
    ],
    "08_temperature_activity_combined_n74": [
        "bolus_cohort_2026_extended/figures/fig10_temperature_then_activity_onsets.png",
        "bolus_cohort_2026_extended/figures/fig10_temperature_then_activity_onsets.pdf",
        "bolus_cohort_2026_extended/figures/fig11_alarm_comparison_leave_one_cow_out.png",
        "bolus_cohort_2026_extended/figures/fig11_alarm_comparison_leave_one_cow_out.pdf",
        "bolus_cohort_2026_extended/figures/fig12_two_stage_alarm_example_cows.png",
        "bolus_cohort_2026_extended/two_stage_alarm_summary.json",
        "bolus_cohort_2026_extended/tables/cow_temperature_and_activity_onsets.csv",
        "bolus_cohort_2026_extended/tables/alarm_leave_one_cow_out_summary.csv",
        "bolus_cohort_2026_extended/tables/alarm_threshold_scan_in_sample.csv",
    ],
    "09_contractions_calved_cows_compared": [
        "calving_contraction_comparison/calving_aligned_clean_candidates_three_cows.png",
        "calving_contraction_comparison/calving_aligned_clean_candidates_three_cows.pdf",
        "calving_contraction_comparison/calving_aligned_clean_candidates_by_cow.csv",
        "calving_contraction_comparison/summary.json",
        "cow_6263/figures/cow_6263_actogram_clean_candidate_peak_count.png",
        "cow_6269/figures/cow_6269_actogram_clean_candidate_peak_count.png",
        "cow_3194/patch_analysis/figures/cow_3194_patch_01_actogram_clean_candidate_peak_count.png",
    ],
    "07_tables": [
        "bolus_cohort_2026/cohort_summary.json",
        "bolus_cohort_2026/tables/cow_temperature_drop_and_rhythm_summary.csv",
        "bolus_cohort_2026_extended/extended_summary.json",
        "bolus_cohort_2026_extended/tables/cohort_hourly_trajectories_-72_to_72h.csv",
        "bolus_cohort_2026_extended/tables/cow_window_means_pre_and_post_calving.csv",
        "bolus_cohort_2026_extended/tables/cow_temperature_decline_onset.csv",
        "bolus_cohort_2026_extended/tables/calving_time_sensitivity.csv",
        "bolus_cohort_2026_extended/tables/forward_alarm_summary.csv",
        "bolus_cohort_2026_extended/tables/cohort_daily_activity_metrics.csv",
    ],
}


FOLDERS = {
    # whole folders copied as-is: the 74 individual temperature actograms
    "01_temperature_cohort_n74/cow_actograms": "bolus_cohort_2026/figures/cow_actograms",
}


def main() -> None:
    missing = []
    for target_rel, src_rel in FOLDERS.items():
        src = PROCESSED / src_rel
        if src.exists():
            shutil.copytree(src, OUT / target_rel, dirs_exist_ok=True)
        else:
            missing.append(src_rel)
    for folder, files in COPIES.items():
        target = OUT / folder
        target.mkdir(parents=True, exist_ok=True)
        for rel in files:
            src = PROCESSED / rel
            if src.exists():
                shutil.copy2(src, target / src.name)
            else:
                missing.append(rel)
    print(f"Calving folder refreshed at {OUT}")
    if missing:
        print("Missing sources:\n  " + "\n  ".join(missing))


if __name__ == "__main__":
    main()
