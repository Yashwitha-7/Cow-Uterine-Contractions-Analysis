from datetime import time

import numpy as np
import pandas as pd

from app.services.bolus_cohort_analysis import add_calving_alignment, summarize_cows


def test_alignment_controls_for_time_of_day_and_detects_final_drop():
    timestamps = pd.date_range("2026-01-01", periods=7 * 144, freq="10min")
    calving_time = pd.Timestamp("2026-01-07 12:00")
    hour = timestamps.hour + timestamps.minute / 60
    temperature = 39 + 0.2 * np.cos(2 * np.pi * hour / 24)
    temperature = np.asarray(temperature)
    final_six = (timestamps >= calving_time - pd.Timedelta(hours=6)) & (
        timestamps < calving_time
    )
    temperature[final_six] -= 0.4
    bolus = pd.DataFrame(
        {
            "cow_id": "test",
            "timestamp": timestamps,
            "temperature_for_analysis": temperature,
            "temperature_c": temperature,
        }
    )
    calving = pd.DataFrame(
        {
            "cow_id": ["test"],
            "alert_datetime": [calving_time - pd.Timedelta(hours=12)],
            "calving_datetime": [calving_time],
            "alert_lead_hours": [12.0],
        }
    )
    aligned = add_calving_alignment(bolus, calving)
    summary = summarize_cows(aligned).iloc[0]
    assert summary["drop_final_6h_vs_reference_c"] < -0.35
    assert summary["raw_drop_final_6h_vs_reference_c"] < -0.35
    assert bool(summary["final_6h_drop_at_least_0_2c"])
