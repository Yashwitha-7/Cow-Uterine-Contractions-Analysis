import numpy as np
import pandas as pd

from app.services.bolus_cohort_extended import _intradaily_variability, hinge_onset
from app.services.patch_recording import (
    _deduplicate,
    event_agreement,
    flag_stuck_strain,
    merge_patches,
    preprocess_patch,
)


def _patch(n=600, seed=0, name="patch_01"):
    rng = np.random.default_rng(seed)
    t = pd.date_range("2026-11-01 00:00", periods=n, freq="6s", tz="UTC")
    return pd.DataFrame(
        {
            "patch": name,
            "timestamp_utc": t,
            "strain": rng.normal(0, 2, n),
            "accel_magnitude": 9.8 + rng.normal(0, 0.1, n),
            "gyro_magnitude": 0.1,
            "motion_flag": 0,
            "skin_temperature_c": 30.0,
            "battery_percent": 50,
            "main_battery_percent": 50,
            "source_file": "x.csv",
        }
    )


def test_stuck_strain_flags_runs_of_identical_values():
    s = pd.Series([1.0, 71.56, 71.56, 71.56, 2.0, 0.0, 0.0, 3.0])
    assert flag_stuck_strain(s).tolist() == [False, True, True, True, False, False, False, False]


def test_duplicate_timestamps_are_dropped_and_counted():
    data = _patch(10)
    data = pd.concat([data, data.iloc[[3]]], ignore_index=True)
    out, info = _deduplicate(data, {})
    assert len(out) == 10
    assert info["duplicate_timestamps_dropped"] == 1


def test_gap_starts_new_segment_and_timestamps_are_utc():
    data = _patch(100)
    data.loc[50:, "timestamp_utc"] += pd.Timedelta(minutes=10)
    out = preprocess_patch(data)
    assert out["segment_id"].nunique() == 2
    assert str(out["timestamp_utc"].dt.tz) == "UTC"


def test_event_agreement_detects_shared_events_above_chance():
    a, b = preprocess_patch(_patch(6000, 1)), preprocess_patch(_patch(6000, 2, "patch_02"))
    merged = merge_patches(a, b)
    times = a["timestamp_utc"].iloc[::200].reset_index(drop=True)
    ev_a = pd.DataFrame({"peak_time_utc": times, "event_label": "candidate_contraction"})
    ev_b = pd.DataFrame({"peak_time_utc": times + pd.Timedelta(seconds=6), "event_label": "candidate_contraction"})
    result = event_agreement(ev_a, ev_b, merged, permutations=50)
    assert result["fraction_a_matched_in_b"] == 1.0
    assert result["chance_fraction_median"] < 0.5


def test_three_phase_onset_recovers_known_breakpoint():
    hours = np.arange(-72, 0)
    y = np.where(hours < -30, 0.0, np.where(hours < -18, -0.05 * (hours + 30), -0.6))
    cow_hour = pd.DataFrame({"cow_id": "1", "relative_hour_bin": hours, "temperature_anomaly": y})
    fit = hinge_onset(cow_hour).iloc[0]
    assert abs(fit["onset_hour"] - (-30.5)) <= 1.5
    assert fit["slope_c_per_hour"] < 0


def test_intradaily_variability_higher_for_fragmented_signal():
    smooth = np.sin(np.linspace(0, 2 * np.pi, 24))
    choppy = np.tile([1.0, -1.0], 12)
    assert _intradaily_variability(choppy) > _intradaily_variability(smooth)


def test_activity_rise_onset_recovers_known_breakpoint():
    from app.services.bolus_two_stage_alarm import activity_rise_onset

    hours = np.arange(-72, 0)
    y = np.where(hours < -10, 0.0, 1.0 * (hours + 10))
    cow_hour = pd.DataFrame({"cow_id": "1", "relative_hour_bin": hours, "activity_anomaly": y})
    fit = activity_rise_onset(cow_hour).iloc[0]
    assert abs(fit["activity_onset_hour"] - (-10.5)) <= 1.5
    assert fit["rising_fit"]
