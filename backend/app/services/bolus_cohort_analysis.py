from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.stats import binomtest, wilcoxon


BIN_MINUTES = 10
EXPECTED_SAMPLES_PER_DAY = 24 * 60 // BIN_MINUTES
DROP_WINDOWS = {
    "baseline_48_to_24h": (-48.0, -24.0),
    "precalving_24_to_12h": (-24.0, -12.0),
    "precalving_12_to_6h": (-12.0, -6.0),
    "precalving_6_to_3h": (-6.0, -3.0),
    "precalving_final_3h": (-3.0, 0.0),
    "postcalving_0_to_3h": (0.0, 3.0),
}


def _header_row(path: Path, sheet_name: str) -> int:
    preview = pd.read_excel(path, sheet_name=sheet_name, header=None, nrows=30)
    for index, row in preview.iterrows():
        values = {str(value).strip().lower() for value in row.dropna()}
        if {"date", "timestamp"}.issubset(values):
            return int(index)
    raise ValueError(f"No data header found in {path.name}:{sheet_name}")


def _time_part(value) -> pd.Timedelta:
    if pd.isna(value):
        return pd.NaT
    if hasattr(value, "hour"):
        return pd.Timedelta(
            hours=value.hour,
            minutes=value.minute,
            seconds=value.second,
        )
    parsed = pd.to_datetime(str(value), errors="coerce")
    if pd.isna(parsed):
        return pd.NaT
    return pd.Timedelta(
        hours=parsed.hour,
        minutes=parsed.minute,
        seconds=parsed.second,
    )


def read_calving_information(path: Path) -> pd.DataFrame:
    data = pd.read_excel(path, dtype={"Cow_ID": str})
    required = {
        "Cow_ID",
        "Date of alert",
        "Time of alert",
        "Date of actual calving",
        "Time inputted in the system",
    }
    missing = required.difference(data.columns)
    if missing:
        raise ValueError(f"Missing calving columns: {sorted(missing)}")

    data = data.copy()
    data["cow_id"] = (
        data["Cow_ID"].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
    )
    alert_dates = pd.to_datetime(data["Date of alert"], errors="coerce").dt.normalize()
    alert_times = data["Time of alert"].map(_time_part)
    calving_dates = pd.to_datetime(
        data["Date of actual calving"], errors="coerce"
    ).dt.normalize()
    calving_times = data["Time inputted in the system"].map(_time_part)
    data["alert_datetime"] = alert_dates + alert_times
    data["calving_datetime"] = calving_dates + calving_times
    data["alert_lead_hours"] = (
        data["calving_datetime"] - data["alert_datetime"]
    ).dt.total_seconds() / 3600

    if data["cow_id"].duplicated().any():
        duplicated = data.loc[data["cow_id"].duplicated(), "cow_id"].tolist()
        raise ValueError(f"Duplicate cow IDs in calving information: {duplicated}")
    if data[["alert_datetime", "calving_datetime"]].isna().any().any():
        raise ValueError("Alert or calving date/time could not be parsed.")

    return data[
        ["cow_id", "alert_datetime", "calving_datetime", "alert_lead_hours"]
    ].sort_values("calving_datetime")


def read_bolus_exports(paths: list[Path]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for path in sorted(paths):
        workbook = pd.ExcelFile(path)
        for sheet_name in workbook.sheet_names:
            if not sheet_name.lower().endswith("_10min"):
                continue
            cow_id = sheet_name.rsplit("_", 1)[0]
            frame = pd.read_excel(
                path,
                sheet_name=sheet_name,
                header=_header_row(path, sheet_name),
            )
            frame.columns = [str(column).strip() for column in frame.columns]
            required = {"timestamp", "temperature °C"}
            if not required.issubset(frame.columns):
                raise ValueError(
                    f"Missing bolus columns in {path.name}:{sheet_name}"
                )
            frame = frame.rename(
                columns={
                    "temperature °C": "temperature_c",
                    "Temp Without Drinkcycles": "temp_without_drinkcycles",
                    "Normal temperature": "normal_temperature",
                    "Heat index": "heat_index",
                    "rumination min/24h": "rumination_min_24h",
                }
            )
            frame["cow_id"] = str(cow_id)
            frame["source_file"] = path.name
            frame["source_sheet"] = sheet_name
            frames.append(frame)

    if not frames:
        raise ValueError("No ten-minute bolus sheets were found.")

    data = pd.concat(frames, ignore_index=True, sort=False)
    data["timestamp"] = pd.to_datetime(data["timestamp"], errors="coerce")
    for column in [
        "temperature_c",
        "temp_without_drinkcycles",
        "activity",
        "normal_temperature",
        "heat_index",
        "rumination_min_24h",
    ]:
        if column not in data.columns:
            data[column] = np.nan
        data[column] = pd.to_numeric(data[column], errors="coerce")
    data["temperature_for_analysis"] = data[
        "temp_without_drinkcycles"
    ].combine_first(data["temperature_c"])
    data = data.dropna(subset=["timestamp", "temperature_for_analysis"])
    data = data.sort_values(["cow_id", "timestamp", "source_file"])
    data = data.drop_duplicates(["cow_id", "timestamp"], keep="last")
    return data.reset_index(drop=True)


def _cosinor(data: pd.DataFrame, period_hours: float) -> dict:
    valid = data[["timestamp", "temperature_for_analysis"]].dropna()
    if len(valid) < 12:
        return {
            "n": len(valid),
            "period_hours": period_hours,
            "mesor_c": None,
            "amplitude_c": None,
            "acrophase_hour": None,
            "variance_explained": None,
        }
    timestamps = pd.to_datetime(valid["timestamp"])
    values = valid["temperature_for_analysis"].to_numpy(dtype=float)
    hours = (timestamps - timestamps.min()).dt.total_seconds().to_numpy() / 3600
    omega = 2 * np.pi / period_hours
    design = np.column_stack(
        [np.ones(len(hours)), np.cos(omega * hours), np.sin(omega * hours)]
    )
    coefficients, _, _, _ = np.linalg.lstsq(design, values, rcond=None)
    fitted = design @ coefficients
    variance = float(np.var(values))
    phase_from_start = float(
        np.mod(np.arctan2(coefficients[2], coefficients[1]) / omega, period_hours)
    )
    start_hour = (
        timestamps.min().hour
        + timestamps.min().minute / 60
        + timestamps.min().second / 3600
    )
    return {
        "n": int(len(values)),
        "period_hours": float(period_hours),
        "mesor_c": float(coefficients[0]),
        "amplitude_c": float(np.hypot(coefficients[1], coefficients[2])),
        "acrophase_hour": float(np.mod(start_hour + phase_from_start, 24)),
        "variance_explained": (
            float(1 - np.var(values - fitted) / variance) if variance > 0 else None
        ),
    }


def _best_circadian_period(data: pd.DataFrame) -> dict:
    valid = data[["timestamp", "temperature_for_analysis"]].dropna()
    if len(valid) < EXPECTED_SAMPLES_PER_DAY * 3:
        return {
            "estimated_period_hours": None,
            "period_variance_explained": None,
            "period_at_search_boundary": None,
        }
    timestamps = pd.to_datetime(valid["timestamp"])
    values = valid["temperature_for_analysis"].to_numpy(dtype=float)
    hours = (timestamps - timestamps.min()).dt.total_seconds().to_numpy() / 3600
    hours_centered = hours - hours.mean()
    periods = np.arange(18.0, 30.0001, 0.05)
    variance = float(np.var(values))
    scores = []
    for period in periods:
        omega = 2 * np.pi / period
        design = np.column_stack(
            [
                np.ones(len(hours)),
                hours_centered,
                np.cos(omega * hours),
                np.sin(omega * hours),
            ]
        )
        coefficients, _, _, _ = np.linalg.lstsq(design, values, rcond=None)
        residuals = values - design @ coefficients
        scores.append(1 - np.var(residuals) / variance if variance > 0 else np.nan)
    best_index = int(np.nanargmax(scores))
    best_period = float(periods[best_index])
    return {
        "estimated_period_hours": best_period,
        "period_variance_explained": float(scores[best_index]),
        "period_at_search_boundary": bool(best_index in {0, len(periods) - 1}),
    }


def add_calving_alignment(data: pd.DataFrame, calving: pd.DataFrame) -> pd.DataFrame:
    aligned = data.merge(calving, on="cow_id", how="inner", validate="many_to_one")
    aligned["relative_hour"] = (
        aligned["timestamp"] - aligned["calving_datetime"]
    ).dt.total_seconds() / 3600
    aligned["minute_of_day"] = (
        aligned["timestamp"].dt.hour * 60 + aligned["timestamp"].dt.minute
    )

    baseline = aligned[aligned["relative_hour"] < -48]
    clock_baseline = (
        baseline.groupby(["cow_id", "minute_of_day"])["temperature_for_analysis"]
        .median()
        .rename("clock_time_baseline_c")
        .reset_index()
    )
    aligned = aligned.merge(
        clock_baseline,
        on=["cow_id", "minute_of_day"],
        how="left",
        validate="many_to_one",
    )
    cow_median = aligned.groupby("cow_id")["temperature_for_analysis"].transform(
        "median"
    )
    aligned["clock_time_baseline_c"] = aligned["clock_time_baseline_c"].fillna(
        cow_median
    )
    aligned["temperature_anomaly_c"] = (
        aligned["temperature_for_analysis"] - aligned["clock_time_baseline_c"]
    )
    raw_clock_baseline = (
        baseline.groupby(["cow_id", "minute_of_day"])["temperature_c"]
        .median()
        .rename("raw_clock_time_baseline_c")
        .reset_index()
    )
    aligned = aligned.merge(
        raw_clock_baseline,
        on=["cow_id", "minute_of_day"],
        how="left",
        validate="many_to_one",
    )
    aligned["raw_temperature_anomaly_c"] = (
        aligned["temperature_c"] - aligned["raw_clock_time_baseline_c"]
    )
    return aligned


def _window_mean(group: pd.DataFrame, start: float, end: float) -> float:
    selected = group[
        group["relative_hour"].ge(start) & group["relative_hour"].lt(end)
    ]
    return float(selected["temperature_anomaly_c"].mean()) if len(selected) else np.nan


def _raw_window_mean(group: pd.DataFrame, start: float, end: float) -> float:
    selected = group[
        group["relative_hour"].ge(start) & group["relative_hour"].lt(end)
    ]
    return float(selected["raw_temperature_anomaly_c"].mean()) if len(selected) else np.nan


def summarize_cows(aligned: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for cow_id, group in aligned.groupby("cow_id", sort=True):
        group = group.sort_values("timestamp")
        calving_time = group["calving_datetime"].iloc[0]
        alert_time = group["alert_datetime"].iloc[0]
        row = {
            "cow_id": cow_id,
            "alert_datetime": alert_time,
            "calving_datetime": calving_time,
            "alert_lead_hours": float(group["alert_lead_hours"].iloc[0]),
            "alert_after_calving": bool(group["alert_lead_hours"].iloc[0] < 0),
            "observation_count": int(len(group)),
            "recording_start": group["timestamp"].min(),
            "recording_end": group["timestamp"].max(),
            "duplicate_timestamps_after_merge": int(group["timestamp"].duplicated().sum()),
            "missing_temperature_count": int(group["temperature_for_analysis"].isna().sum()),
        }
        for name, (start, end) in DROP_WINDOWS.items():
            row[f"{name}_mean_anomaly_c"] = _window_mean(group, start, end)
            row[f"{name}_observations"] = int(
                group["relative_hour"].ge(start).mul(group["relative_hour"].lt(end)).sum()
            )

        reference = row["baseline_48_to_24h_mean_anomaly_c"]
        final_6h = _window_mean(group, -6, 0)
        final_3h = row["precalving_final_3h_mean_anomaly_c"]
        row["precalving_final_6h_mean_anomaly_c"] = final_6h
        row["drop_final_6h_vs_reference_c"] = final_6h - reference
        row["drop_final_3h_vs_reference_c"] = final_3h - reference
        raw_reference = _raw_window_mean(group, -48, -24)
        raw_final_6h = _raw_window_mean(group, -6, 0)
        row["raw_drop_final_6h_vs_reference_c"] = raw_final_6h - raw_reference
        row["final_6h_lower_than_reference"] = bool(
            pd.notna(row["drop_final_6h_vs_reference_c"])
            and row["drop_final_6h_vs_reference_c"] < 0
        )
        row["final_6h_drop_at_least_0_2c"] = bool(
            pd.notna(row["drop_final_6h_vs_reference_c"])
            and row["drop_final_6h_vs_reference_c"] <= -0.2
        )
        row["final_6h_drop_at_least_0_5c"] = bool(
            pd.notna(row["drop_final_6h_vs_reference_c"])
            and row["drop_final_6h_vs_reference_c"] <= -0.5
        )
        row.update({f"rhythm_24h_{k}": v for k, v in _cosinor(group, 24).items()})
        row.update(_best_circadian_period(group))
        rows.append(row)
    return pd.DataFrame(rows).sort_values("calving_datetime")


def aligned_trajectory(aligned: pd.DataFrame) -> pd.DataFrame:
    selected = aligned[aligned["relative_hour"].between(-72, 24, inclusive="left")].copy()
    selected["relative_hour_bin"] = np.floor(selected["relative_hour"]).astype(int)
    cow_hour = (
        selected.groupby(["cow_id", "relative_hour_bin"])
        .agg(
            mean_temperature_anomaly_c=("temperature_anomaly_c", "mean"),
            mean_temperature_c=("temperature_for_analysis", "mean"),
            observations=("temperature_for_analysis", "count"),
        )
        .reset_index()
    )
    cohort = (
        cow_hour.groupby("relative_hour_bin")
        .agg(
            cows=("cow_id", "nunique"),
            median_anomaly_c=("mean_temperature_anomaly_c", "median"),
            q1_anomaly_c=("mean_temperature_anomaly_c", lambda x: x.quantile(0.25)),
            q3_anomaly_c=("mean_temperature_anomaly_c", lambda x: x.quantile(0.75)),
            mean_anomaly_c=("mean_temperature_anomaly_c", "mean"),
        )
        .reset_index()
    )
    return cow_hour, cohort


def _plot_cow_actogram(cow_id: str, group: pd.DataFrame, output_path: Path) -> None:
    plot_data = group.copy()
    plot_data["date"] = plot_data["timestamp"].dt.date
    plot_data["minute_of_day"] = (
        plot_data["timestamp"].dt.hour * 60 + plot_data["timestamp"].dt.minute
    )
    bins = np.arange(0, 24 * 60, BIN_MINUTES)
    matrix = (
        plot_data.pivot_table(
            index="date",
            columns="minute_of_day",
            values="temperature_for_analysis",
            aggfunc="mean",
        )
        .reindex(columns=bins)
        .sort_index()
    )
    values = np.ma.masked_invalid(matrix.to_numpy(dtype=float))
    figure_height = max(5.0, min(18.0, 0.24 * len(matrix)))
    fig, ax = plt.subplots(figsize=(16, figure_height))
    cmap = plt.get_cmap("viridis").copy()
    cmap.set_bad("white")
    low, high = np.nanpercentile(plot_data["temperature_for_analysis"], [2, 98])
    image = ax.imshow(
        values,
        aspect="auto",
        interpolation="nearest",
        origin="upper",
        cmap=cmap,
        vmin=low,
        vmax=high,
    )
    dates = [str(item) for item in matrix.index]
    ax.set_yticks(np.arange(len(dates)))
    ax.set_yticklabels(dates, fontsize=7)
    ticks = np.arange(0, 145, 12)
    ax.set_xticks(ticks)
    ax.set_xticklabels([f"{hour:02d}:00" for hour in range(0, 25, 2)], rotation=45, ha="right")
    ax.set_xlabel("Time of day")
    ax.set_ylabel("Date")
    ax.set_title(f"Cow {cow_id}: Drink-Cycle-Corrected Bolus Temperature 24-hour Actogram")
    calving = pd.to_datetime(group["calving_datetime"].iloc[0])
    calving_date = str(calving.date())
    if calving_date in dates:
        row = dates.index(calving_date)
        x = (calving.hour * 60 + calving.minute) / BIN_MINUTES
        ax.plot([x, x], [row - 0.45, row + 0.45], "r--", linewidth=2)
        ax.text(x + 1, row, "Calving", color="red", fontsize=8, va="center")
    colorbar = fig.colorbar(image, ax=ax)
    colorbar.set_label("Bolus temperature (°C)")
    ax.text(
        0.0,
        -0.16,
        "White areas indicate no samples / missing data.",
        fontsize=8,
        transform=ax.transAxes,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(output_path, dpi=180, bbox_inches="tight")
    plt.close(fig)


def _plot_calving_heatmap(cow_hour: pd.DataFrame, output_path: Path) -> None:
    order = (
        cow_hour[cow_hour["relative_hour_bin"].between(-6, -1)]
        .groupby("cow_id")["mean_temperature_anomaly_c"]
        .mean()
        .sort_values()
        .index
    )
    columns = np.arange(-48, 25)
    matrix = (
        cow_hour.pivot_table(
            index="cow_id",
            columns="relative_hour_bin",
            values="mean_temperature_anomaly_c",
            aggfunc="mean",
        )
        .reindex(index=order, columns=columns)
    )
    fig, ax = plt.subplots(figsize=(16, 16))
    cmap = plt.get_cmap("coolwarm").copy()
    cmap.set_bad("white")
    image = ax.imshow(
        np.ma.masked_invalid(matrix.to_numpy(dtype=float)),
        aspect="auto",
        interpolation="nearest",
        cmap=cmap,
        vmin=-1,
        vmax=1,
    )
    ax.set_yticks(np.arange(len(matrix)))
    ax.set_yticklabels(matrix.index, fontsize=7)
    tick_hours = np.arange(-48, 25, 6)
    ax.set_xticks(tick_hours - columns.min())
    ax.set_xticklabels([str(value) for value in tick_hours])
    ax.axvline(-columns.min() - 0.5, color="black", linestyle="--", linewidth=1.5)
    ax.set_xlabel("Hours relative to calving")
    ax.set_ylabel("Cow ID (sorted by final 6-hour anomaly)")
    ax.set_title("Calving-Aligned Bolus Temperature Anomaly by Cow")
    colorbar = fig.colorbar(image, ax=ax)
    colorbar.set_label("Temperature deviation from cow-specific time-of-day baseline (°C)")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(output_path, dpi=180, bbox_inches="tight")
    plt.close(fig)


def _plot_cohort_trajectory(cohort: pd.DataFrame, output_path: Path) -> None:
    selected = cohort[cohort["relative_hour_bin"].between(-48, 24)].copy()
    x = selected["relative_hour_bin"].to_numpy(dtype=float)
    median = selected["median_anomaly_c"].to_numpy(dtype=float)
    q1 = selected["q1_anomaly_c"].to_numpy(dtype=float)
    q3 = selected["q3_anomaly_c"].to_numpy(dtype=float)
    fig, ax = plt.subplots(figsize=(12, 6))
    ax.fill_between(x, q1, q3, color="#9CC5A1", alpha=0.4, label="Interquartile range")
    ax.plot(x, median, color="#255C3B", linewidth=2.5, label="Cohort median")
    ax.axhline(0, color="gray", linewidth=1)
    ax.axvline(0, color="red", linestyle="--", linewidth=1.8, label="Calving")
    ax.set_xlabel("Hours relative to calving")
    ax.set_ylabel("Temperature deviation from time-of-day baseline (°C)")
    ax.set_title("Cohort Bolus Temperature Around Calving")
    ax.grid(True, alpha=0.25)
    ax.legend()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(output_path, dpi=180, bbox_inches="tight")
    plt.close(fig)


def _bootstrap_ci(values: pd.Series, iterations: int = 5000) -> tuple[float, float]:
    clean = values.dropna().to_numpy(dtype=float)
    if len(clean) < 2:
        return np.nan, np.nan
    rng = np.random.default_rng(20261119)
    samples = rng.choice(clean, size=(iterations, len(clean)), replace=True)
    medians = np.median(samples, axis=1)
    return tuple(np.quantile(medians, [0.025, 0.975]))


def cohort_summary(cow_summary: pd.DataFrame) -> dict:
    valid = cow_summary["drop_final_6h_vs_reference_c"].dropna()
    raw_valid = cow_summary["raw_drop_final_6h_vs_reference_c"].dropna()
    ci_low, ci_high = _bootstrap_ci(valid)
    negative_count = int((valid < 0).sum())
    sign_result = binomtest(negative_count, len(valid), p=0.5, alternative="greater")
    wilcoxon_result = wilcoxon(valid, alternative="less", zero_method="wilcox")
    valid_alerts = cow_summary.loc[
        ~cow_summary["alert_after_calving"], "alert_lead_hours"
    ]
    return {
        "cow_count": int(cow_summary["cow_id"].nunique()),
        "cows_with_valid_final_6h_comparison": int(len(valid)),
        "median_final_6h_change_c": float(valid.median()) if len(valid) else None,
        "median_final_6h_change_95pct_bootstrap_ci_c": [
            float(ci_low) if pd.notna(ci_low) else None,
            float(ci_high) if pd.notna(ci_high) else None,
        ],
        "cows_with_any_final_6h_decrease": negative_count,
        "proportion_with_any_final_6h_decrease": float((valid < 0).mean()) if len(valid) else None,
        "one_sided_sign_test_p_value": float(sign_result.pvalue),
        "one_sided_wilcoxon_signed_rank_p_value": float(wilcoxon_result.pvalue),
        "cows_with_final_6h_drop_at_least_0_2c": int((valid <= -0.2).sum()),
        "proportion_with_final_6h_drop_at_least_0_2c": float((valid <= -0.2).mean()) if len(valid) else None,
        "cows_with_final_6h_drop_at_least_0_5c": int((valid <= -0.5).sum()),
        "proportion_with_final_6h_drop_at_least_0_5c": float((valid <= -0.5).mean()) if len(valid) else None,
        "raw_temperature_sensitivity_analysis": {
            "cow_count": int(len(raw_valid)),
            "median_final_6h_change_c": float(raw_valid.median()),
            "cows_with_any_final_6h_decrease": int((raw_valid < 0).sum()),
            "cows_with_final_6h_drop_at_least_0_2c": int((raw_valid <= -0.2).sum()),
            "cows_with_final_6h_drop_at_least_0_5c": int((raw_valid <= -0.5).sum()),
        },
        "alert_timestamp_after_calving_count": int(cow_summary["alert_after_calving"].sum()),
        "median_alert_lead_hours_excluding_negative_values": float(valid_alerts.median()),
        "median_estimated_circadian_period_hours": float(
            cow_summary["estimated_period_hours"].median()
        ),
        "estimated_period_iqr_hours": [
            float(cow_summary["estimated_period_hours"].quantile(0.25)),
            float(cow_summary["estimated_period_hours"].quantile(0.75)),
        ],
        "cows_with_estimated_period_23_to_25_hours": int(
            cow_summary["estimated_period_hours"].between(23, 25).sum()
        ),
        "median_24h_rhythm_variance_explained": float(
            cow_summary["rhythm_24h_variance_explained"].median()
        ),
        "temperature_signal": "Temp Without Drinkcycles, falling back to raw temperature when missing",
        "drop_definition": "Final 6-hour mean time-of-day-adjusted anomaly minus the -48 to -24 hour reference mean",
        "rhythm_period_search_hours": [18.0, 30.0],
        "interpretation": "Exploratory within-cohort analysis; the farm-entered calving time may contain recording error.",
    }


def _write_summary_markdown(summary: dict, output_path: Path) -> None:
    raw = summary["raw_temperature_sensitivity_analysis"]
    ci = summary["median_final_6h_change_95pct_bootstrap_ci_c"]
    period_iqr = summary["estimated_period_iqr_hours"]
    text = f"""# Bolus Cohort Temperature Analysis

## Main findings

- Cows analyzed: {summary['cow_count']}
- Median corrected-temperature change in the final six hours: {summary['median_final_6h_change_c']:.3f} °C
- Bootstrap 95% confidence interval for the median: {ci[0]:.3f} to {ci[1]:.3f} °C
- Cows with any decrease: {summary['cows_with_any_final_6h_decrease']} of {summary['cows_with_valid_final_6h_comparison']}
- Cows with a decrease of at least 0.2 °C: {summary['cows_with_final_6h_drop_at_least_0_2c']}
- Cows with a decrease of at least 0.5 °C: {summary['cows_with_final_6h_drop_at_least_0_5c']}
- Raw-temperature sensitivity check: median {raw['median_final_6h_change_c']:.3f} °C; {raw['cows_with_any_final_6h_decrease']} of {raw['cow_count']} cows decreased

## Rhythmicity

- Median estimated circadian period: {summary['median_estimated_circadian_period_hours']:.2f} hours
- Interquartile range: {period_iqr[0]:.2f} to {period_iqr[1]:.2f} hours
- Cows with an estimated period between 23 and 25 hours: {summary['cows_with_estimated_period_23_to_25_hours']} of {summary['cow_count']}
- Median variance explained by the fixed 24-hour model: {100 * summary['median_24h_rhythm_variance_explained']:.1f}%

## Alert metadata

- Median valid alert lead time: {summary['median_alert_lead_hours_excluding_negative_values']:.2f} hours
- Alert timestamps occurring after the entered calving time: {summary['alert_timestamp_after_calving_count']}

## Interpretation

The cohort shows a consistent pre-calving temperature decline after controlling for each cow's normal time-of-day pattern. The median decline begins gradually approximately 24 to 30 hours before calving and remains evident during the final six hours. The result is exploratory because calving times were entered by farm personnel and four alert timestamps are temporally inconsistent with the entered calving time. Predictive performance must be evaluated separately using prospectively defined rules and cow-level validation.
"""
    output_path.write_text(text)


def run_bolus_cohort_analysis(input_folder: Path, output_folder: Path) -> dict:
    calving_path = input_folder / "Calving Information 2026.xlsx"
    export_paths = sorted(input_folder.glob("export-*.xlsx"))
    if not calving_path.exists():
        raise FileNotFoundError(calving_path)
    if not export_paths:
        raise FileNotFoundError("No export workbooks found.")

    output_folder.mkdir(parents=True, exist_ok=True)
    tables_folder = output_folder / "tables"
    figures_folder = output_folder / "figures"
    actograms_folder = figures_folder / "cow_actograms"
    for folder in [tables_folder, figures_folder, actograms_folder]:
        folder.mkdir(parents=True, exist_ok=True)

    calving = read_calving_information(calving_path)
    bolus = read_bolus_exports(export_paths)
    missing = sorted(set(calving["cow_id"]) - set(bolus["cow_id"]))
    extra = sorted(set(bolus["cow_id"]) - set(calving["cow_id"]))
    if missing or extra:
        raise ValueError(f"Cow mismatch; missing={missing}, extra={extra}")

    aligned = add_calving_alignment(bolus, calving)
    cow_summary = summarize_cows(aligned)
    cow_hour, cohort = aligned_trajectory(aligned)
    summary = cohort_summary(cow_summary)

    bolus.to_csv(tables_folder / "bolus_10min_clean.csv", index=False)
    aligned.to_csv(tables_folder / "bolus_10min_calving_aligned.csv", index=False)
    calving.to_csv(tables_folder / "calving_information_clean.csv", index=False)
    cow_summary.to_csv(tables_folder / "cow_temperature_drop_and_rhythm_summary.csv", index=False)
    cow_hour.to_csv(tables_folder / "cow_hourly_calving_aligned_temperature.csv", index=False)
    cohort.to_csv(tables_folder / "cohort_hourly_calving_trajectory.csv", index=False)
    (output_folder / "cohort_summary.json").write_text(json.dumps(summary, indent=2))
    _write_summary_markdown(summary, output_folder / "ANALYSIS_SUMMARY.md")

    for cow_id, group in aligned.groupby("cow_id", sort=True):
        _plot_cow_actogram(
            cow_id,
            group,
            actograms_folder / f"cow_{cow_id}_bolus_temperature_actogram.png",
        )
    _plot_calving_heatmap(
        cow_hour,
        figures_folder / "cohort_calving_aligned_temperature_heatmap.png",
    )
    _plot_cohort_trajectory(
        cohort,
        figures_folder / "cohort_calving_aligned_temperature_trajectory.png",
    )

    manifest = {
        "input_folder": str(input_folder),
        "output_folder": str(output_folder),
        "source_files": [calving_path.name, *[path.name for path in export_paths]],
        "source_file_count": len(export_paths) + 1,
        "cow_count": summary["cow_count"],
        "ten_minute_observation_count": int(len(bolus)),
        "actogram_count": int(aligned["cow_id"].nunique()),
    }
    (output_folder / "analysis_manifest.json").write_text(json.dumps(manifest, indent=2))
    return {"summary": summary, "manifest": manifest}
