"""Second-generation contraction patch recordings (6-second sampling, per-sample time).

Two input formats are supported:

* ``v2_csv`` - firmware CSV batches (``COW_PATCH_<nn>_<YYYY-MM-DD_HH-MM-SS>.csv``)
  with one row per sample and a per-sample ``sample_time_unix`` (UTC seconds).
* ``widget_xlsx`` - dashboard "widget" Excel exports with a text timestamp and
  one value column (strain or acceleration magnitude), one workbook per patch
  and channel.

Unlike the legacy TXT files, no sample period has to be reconstructed: every
sample carries its own clock time. Timestamps are UTC (confirmed by the device
team); figures use local barn time (America/Detroit), which switches from EDT
to EST on 1 Nov 2026.

The workflow is descriptive. Strain peaks are candidate events, not confirmed
uterine contractions.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.signal import find_peaks

LOCAL_TZ = "America/Detroit"
NOMINAL_PERIOD_S = 6.0
SEGMENT_GAP_S = 30.0  # a gap longer than this starts a new continuous segment
DETREND_WINDOW_S = 30 * 60  # rolling-median baseline removed from strain
STUCK_RUN = 3  # >= this many identical consecutive strain values = stuck / clipped
MOTION_WINDOW_S = 60
FLAT_STD = 0.05
PEAK_MIN_DISTANCE_S = 45
PEAK_MIN_WIDTH_S = 12
EVENT_CONTEXT_S = 12
AGREEMENT_TOLERANCE_S = 30

STANDARD_COLUMNS = [
    "patch",
    "timestamp_utc",
    "strain",
    "accel_magnitude",
    "gyro_magnitude",
    "motion_flag",
    "skin_temperature_c",
    "battery_percent",
    "main_battery_percent",
    "source_file",
]


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #
def read_v2_patch_folder(folder: Path) -> tuple[pd.DataFrame, dict]:
    files = sorted(folder.glob("*.csv"))
    if not files:
        raise FileNotFoundError(f"No CSV batches in {folder}")
    frames = []
    for path in files:
        frame = pd.read_csv(path)
        frame["source_file"] = path.name
        frames.append(frame)
    raw = pd.concat(frames, ignore_index=True)
    required = {"patch_id", "sample_time_unix", "strain", "accel_magnitude", "motion"}
    missing = required.difference(raw.columns)
    if missing:
        raise ValueError(f"{folder.name}: missing columns {sorted(missing)}")

    data = pd.DataFrame(
        {
            "patch": raw["patch_id"].astype(str),
            "timestamp_utc": pd.to_datetime(raw["sample_time_unix"], unit="s", utc=True),
            "strain": pd.to_numeric(raw["strain"], errors="coerce"),
            "accel_magnitude": pd.to_numeric(raw["accel_magnitude"], errors="coerce"),
            "gyro_magnitude": pd.to_numeric(raw.get("gyro_magnitude"), errors="coerce"),
            "motion_flag": pd.to_numeric(raw["motion"], errors="coerce"),
            "skin_temperature_c": pd.to_numeric(raw.get("temperature_c"), errors="coerce"),
            "battery_percent": pd.to_numeric(raw.get("battery_percent"), errors="coerce"),
            "main_battery_percent": pd.to_numeric(
                raw.get("main_battery_percent"), errors="coerce"
            ),
            "source_file": raw["source_file"],
        }
    )
    if "strain_valid" in raw.columns:
        data.loc[pd.to_numeric(raw["strain_valid"], errors="coerce") != 1, "strain"] = np.nan

    unique_values = {
        column: sorted(pd.Series(raw[column]).dropna().unique().tolist())[:10]
        for column in ["motion", "strain_valid", "user_contact", "user_motion"]
        if column in raw.columns
    }
    info = {
        "format": "v2_csv",
        "folder": str(folder),
        "file_count": len(files),
        "raw_rows": int(len(raw)),
        "observed_unique_values": unique_values,
    }
    return _deduplicate(data, info)


def _widget_timestamp(series: pd.Series) -> pd.Series:
    text = series.astype(str).str.replace("'", "", regex=False).str.strip()
    return pd.to_datetime(text, errors="coerce", utc=True)


def read_widget_exports(strain_path: Path, accel_path: Path | None, patch: str) -> tuple[pd.DataFrame, dict]:
    strain = pd.read_excel(strain_path)
    strain = pd.DataFrame(
        {
            "timestamp_utc": _widget_timestamp(strain.iloc[:, 0]),
            "strain": pd.to_numeric(strain.iloc[:, 1], errors="coerce"),
        }
    ).dropna(subset=["timestamp_utc"])
    data = strain
    if accel_path is not None and accel_path.exists():
        accel = pd.read_excel(accel_path)
        accel = pd.DataFrame(
            {
                "timestamp_utc": _widget_timestamp(accel.iloc[:, 0]),
                "accel_magnitude": pd.to_numeric(accel.iloc[:, 1], errors="coerce"),
            }
        ).dropna(subset=["timestamp_utc"])
        accel = accel.drop_duplicates("timestamp_utc", keep="first")
        data = data.drop_duplicates("timestamp_utc", keep="first").merge(
            accel, on="timestamp_utc", how="outer"
        )
    for column in STANDARD_COLUMNS:
        if column not in data.columns:
            data[column] = np.nan
    data["patch"] = patch
    data["source_file"] = strain_path.name
    # The dashboard pads the export with zero strain before the patch was attached.
    # Keep only the span where at least one channel carries signal.
    active = data["strain"].fillna(0).ne(0) | data["accel_magnitude"].notna()
    if active.any():
        first = data.loc[active, "timestamp_utc"].min()
        data = data[data["timestamp_utc"] >= first]
    info = {
        "format": "widget_xlsx",
        "strain_file": strain_path.name,
        "accel_file": accel_path.name if accel_path is not None else None,
        "raw_rows": int(len(strain)),
        "timezone_assumption": "UTC (as for the v2 firmware); confirm with the device team",
    }
    return _deduplicate(data[STANDARD_COLUMNS], info)


def _deduplicate(data: pd.DataFrame, info: dict) -> tuple[pd.DataFrame, dict]:
    data = data.sort_values(["timestamp_utc", "source_file"], kind="stable")
    duplicated = data["timestamp_utc"].duplicated(keep="first")
    info["duplicate_timestamps_dropped"] = int(duplicated.sum())
    data = data[~duplicated].reset_index(drop=True)
    return data, info


# --------------------------------------------------------------------------- #
# QC and preprocessing
# --------------------------------------------------------------------------- #
def _samples(seconds: float) -> int:
    return max(1, int(round(seconds / NOMINAL_PERIOD_S)))


def add_segments(data: pd.DataFrame) -> pd.DataFrame:
    data = data.sort_values("timestamp_utc").reset_index(drop=True)
    step = data["timestamp_utc"].diff().dt.total_seconds()
    data["gap_before_s"] = step
    data["segment_id"] = (step.isna() | (step > SEGMENT_GAP_S)).cumsum().astype(int)
    data["timestamp_local"] = data["timestamp_utc"].dt.tz_convert(LOCAL_TZ)
    return data


def flag_stuck_strain(strain: pd.Series, run: int = STUCK_RUN) -> pd.Series:
    """True where strain repeats exactly for >= ``run`` consecutive samples.

    This catches the saturation ceilings (e.g. 71.56 in COW_PATCH_02) and the
    zero padding written while the strain channel is not connected.
    """
    values = strain.round(4)
    change = values.ne(values.shift()) | values.isna()
    run_id = change.cumsum()
    run_length = values.groupby(run_id).transform("size")
    return (run_length >= run) & values.notna()


def preprocess_patch(data: pd.DataFrame) -> pd.DataFrame:
    data = add_segments(data)
    data["strain_stuck"] = flag_stuck_strain(data["strain"])
    usable = data["strain"].where(~data["strain_stuck"])

    baseline_window = _samples(DETREND_WINDOW_S)
    data["strain_baseline"] = usable.groupby(data["segment_id"]).transform(
        lambda x: x.rolling(baseline_window, center=True, min_periods=max(5, baseline_window // 10)).median()
    )
    data["strain_detrended"] = usable - data["strain_baseline"]
    data["strain_smoothed"] = data["strain_detrended"].groupby(data["segment_id"]).transform(
        lambda x: x.rolling(3, center=True, min_periods=1).median()
    )

    motion_window = _samples(MOTION_WINDOW_S)
    accel_sd = data.groupby("segment_id")["accel_magnitude"].transform(
        lambda x: x.rolling(motion_window, center=True, min_periods=3).std()
    )
    median = accel_sd.groupby(data["segment_id"]).transform("median")
    mad = (accel_sd - median).abs().groupby(data["segment_id"]).transform("median")
    supplementary = accel_sd > (median + 6 * mad.clip(lower=0.01))
    data["movement"] = data["motion_flag"].eq(5) | supplementary.fillna(False)

    strain_sd = data.groupby("segment_id")["strain"].transform(
        lambda x: x.rolling(motion_window, center=True, min_periods=3).std()
    )
    data["flat_signal"] = strain_sd < FLAT_STD
    return data


def qc_summary(data: pd.DataFrame, info: dict) -> dict:
    span_h = (data["timestamp_utc"].max() - data["timestamp_utc"].min()).total_seconds() / 3600
    steps = data["gap_before_s"].dropna()
    gaps = data.loc[data["gap_before_s"] > 600, ["timestamp_utc", "gap_before_s"]]
    return {
        **info,
        "rows_after_deduplication": int(len(data)),
        "start_utc": str(data["timestamp_utc"].min()),
        "end_utc": str(data["timestamp_utc"].max()),
        "span_hours": round(span_h, 2),
        "recorded_hours": round(len(data) * NOMINAL_PERIOD_S / 3600, 2),
        "coverage_fraction": round(len(data) * NOMINAL_PERIOD_S / 3600 / span_h, 3) if span_h else None,
        "median_step_s": float(steps.median()) if len(steps) else None,
        "fraction_steps_exactly_6s": round(float(steps.eq(6).mean()), 4) if len(steps) else None,
        "segments": int(data["segment_id"].nunique()),
        "gaps_over_10min": [
            {"gap_ends_utc": str(t), "hours": round(s / 3600, 2)}
            for t, s in gaps.itertuples(index=False)
        ],
        "strain_missing_fraction": round(float(data["strain"].isna().mean()), 4),
        "strain_stuck_fraction": round(float(data["strain_stuck"].mean()), 4),
        "strain_exact_zero_fraction": round(float(data["strain"].eq(0).mean()), 4),
        "movement_fraction": round(float(data["movement"].mean()), 4),
        "firmware_motion_flag_fraction": round(float(data["motion_flag"].eq(5).mean()), 4)
        if data["motion_flag"].notna().any()
        else None,
        "flat_signal_fraction": round(float(data["flat_signal"].mean()), 4),
    }


# --------------------------------------------------------------------------- #
# Candidate events
# --------------------------------------------------------------------------- #

SLOW_SMOOTH_S = 60
SLOW_MIN_WIDTH_S = 60
SLOW_MIN_DISTANCE_S = 5 * 60
SLOW_MIN_DEPTH = 10.0
SLOW_AGREEMENT_TOLERANCE_S = 120


def detect_slow_excursions(data: pd.DataFrame) -> pd.DataFrame:
    """Slow negative strain shifts lasting >= 1 min.

    Visual review of cow 6338 showed large (20-60 unit) negative shifts that
    last several minutes and occur in both patches at once, often followed by a
    rise in patch skin temperature. The short-peak detector cannot see them, so
    they are detected separately on 60-s median-smoothed strain. Exact zeros
    (channel not connected) are excluded; plateaus at the sensor limit are kept
    because a deep shift can drive the sensor to its limit.
    """
    strain = data["strain"].where(data["strain"].ne(0))
    window = _samples(DETREND_WINDOW_S)
    baseline = strain.groupby(data["segment_id"]).transform(
        lambda x: x.rolling(window, center=True, min_periods=max(5, window // 10)).median()
    )
    deviation = strain - baseline
    smooth = deviation.groupby(data["segment_id"]).transform(
        lambda x: x.rolling(_samples(SLOW_SMOOTH_S), center=True, min_periods=3).median()
    )
    rows = []
    for segment_id, idx in data.groupby("segment_id").groups.items():
        seg = smooth.loc[idx]
        if seg.notna().sum() < _samples(30 * 60):
            continue
        values = -seg.fillna(seg.median()).to_numpy()
        mad = float((seg - seg.median()).abs().median())
        peaks, props = find_peaks(
            values,
            prominence=max(3 * mad, SLOW_MIN_DEPTH),
            width=_samples(SLOW_MIN_WIDTH_S),
            distance=_samples(SLOW_MIN_DISTANCE_S),
        )
        positions = np.asarray(idx)
        for k, peak in enumerate(peaks):
            i = positions[peak]
            t = data.at[i, "timestamp_utc"]
            seg_frame = data.loc[idx]
            before = seg_frame[(seg_frame["timestamp_utc"] >= t - pd.Timedelta(minutes=10)) & (seg_frame["timestamp_utc"] < t - pd.Timedelta(minutes=2))]
            after = seg_frame[(seg_frame["timestamp_utc"] > t + pd.Timedelta(minutes=2)) & (seg_frame["timestamp_utc"] <= t + pd.Timedelta(minutes=12))]
            lo = positions[max(0, int(props["left_bases"][k]))]
            hi = positions[min(len(positions) - 1, int(props["right_bases"][k]))]
            rows.append(
                {
                    "patch": data.at[i, "patch"],
                    "trough_time_utc": t,
                    "trough_time_local": data.at[i, "timestamp_local"],
                    "segment_id": int(segment_id),
                    "depth": float(props["prominences"][k]),
                    "width_s": float(props["widths"][k] * NOMINAL_PERIOD_S),
                    "movement_fraction": float(data.loc[lo:hi, "movement"].mean()),
                    "skin_temp_change_c": float(after["skin_temperature_c"].mean() - before["skin_temperature_c"].mean())
                    if len(before) and len(after) else np.nan,
                }
            )
    return pd.DataFrame(rows)


def detect_events(data: pd.DataFrame) -> pd.DataFrame:
    rows = []
    context = _samples(EVENT_CONTEXT_S)
    for segment_id, segment in data.groupby("segment_id", sort=True):
        signal = segment["strain_smoothed"]
        valid = signal.notna()
        if valid.sum() < 20:
            continue
        values = signal.fillna(signal.median()).to_numpy()
        detrended = segment.loc[valid, "strain_detrended"]
        mad = float((detrended - detrended.median()).abs().median())
        prominence = max(3 * mad, 1.0)
        peaks, properties = find_peaks(
            values,
            prominence=prominence,
            distance=_samples(PEAK_MIN_DISTANCE_S),
            width=_samples(PEAK_MIN_WIDTH_S),
        )
        index = segment.index.to_numpy()
        for k, peak in enumerate(peaks):
            lo, hi = max(0, peak - context), min(len(segment), peak + context + 1)
            window = segment.iloc[lo:hi]
            if window["strain_stuck"].any() or window["flat_signal"].any() or not valid.iloc[peak]:
                label = "bad_signal_region"
            elif window["movement"].any():
                label = "movement_associated_peak"
            else:
                label = "candidate_contraction"
            row = segment.loc[index[peak]]
            rows.append(
                {
                    "patch": row["patch"],
                    "peak_time_utc": row["timestamp_utc"],
                    "peak_time_local": row["timestamp_local"],
                    "segment_id": int(segment_id),
                    "source_file": row["source_file"],
                    "strain_detrended": float(row["strain_detrended"]) if pd.notna(row["strain_detrended"]) else np.nan,
                    "prominence": float(properties["prominences"][k]),
                    "width_s": float(properties["widths"][k] * NOMINAL_PERIOD_S),
                    "prominence_threshold": prominence,
                    "movement_in_window": bool(window["movement"].any()),
                    "stuck_or_flat_in_window": bool(window["strain_stuck"].any() or window["flat_signal"].any()),
                    "event_label": label,
                }
            )
    return pd.DataFrame(rows)


def ten_minute_summary(data: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    frame = data.set_index("timestamp_utc")
    grouped = frame.resample("10min")
    summary = pd.DataFrame(
        {
            "samples": grouped["strain"].size(),
            "valid_strain_samples": grouped["strain_detrended"].count(),
            "movement_fraction": grouped["movement"].mean(),
            "skin_temperature_c": grouped["skin_temperature_c"].mean(),
            "accel_magnitude_sd": grouped["accel_magnitude"].std(),
            "strain_detrended_p95_minus_p5": grouped["strain_detrended"].quantile(0.95)
            - grouped["strain_detrended"].quantile(0.05),
        }
    )
    summary["coverage_fraction"] = summary["samples"] / (600 / NOMINAL_PERIOD_S)
    summary["recorded"] = summary["samples"] > 0
    if len(events):
        ev = events.set_index("peak_time_utc")
        summary["detected_peaks"] = ev["event_label"].resample("10min").size().reindex(summary.index).fillna(0)
        clean = ev[ev["event_label"] == "candidate_contraction"]
        summary["clean_candidates"] = (
            clean["event_label"].resample("10min").size().reindex(summary.index).fillna(0)
            if len(clean)
            else 0
        )
    else:
        summary["detected_peaks"] = 0
        summary["clean_candidates"] = 0
    # Unrecorded bins are missing, not zero.
    for column in ["detected_peaks", "clean_candidates"]:
        summary.loc[~summary["recorded"], column] = np.nan
    summary = summary.reset_index().rename(columns={"timestamp_utc": "bin_start_utc"})
    summary["bin_start_local"] = summary["bin_start_utc"].dt.tz_convert(LOCAL_TZ)
    return summary


# --------------------------------------------------------------------------- #
# Two-patch synchronisation and agreement
# --------------------------------------------------------------------------- #
def estimate_lag(a: pd.DataFrame, b: pd.DataFrame, max_lag_samples: int = 20) -> dict:
    """Lag of patch B relative to patch A from acceleration-magnitude changes.

    Both patches sit on the same cow, so body movements appear in both
    accelerometers. The first difference of the magnitude emphasises these
    shared transients. A positive lag means B's clock is late.
    """
    grid_a = a.set_index("timestamp_utc")["accel_magnitude"]
    grid_b = b.set_index("timestamp_utc")["accel_magnitude"]
    results = []
    for lag in range(-max_lag_samples, max_lag_samples + 1):
        shifted = grid_b.copy()
        shifted.index = shifted.index - pd.Timedelta(seconds=lag * NOMINAL_PERIOD_S)
        joined = pd.concat([grid_a, shifted], axis=1, join="inner").dropna()
        joined.columns = ["a", "b"]
        da = joined["a"].diff().abs()
        db = joined["b"].diff().abs()
        results.append((lag, float(da.corr(db)), int(len(joined))))
    table = pd.DataFrame(results, columns=["lag_samples", "correlation", "overlap_samples"])
    best = table.loc[table["correlation"].idxmax()]
    return {
        "best_lag_seconds": float(best["lag_samples"] * NOMINAL_PERIOD_S),
        "correlation_at_best_lag": round(float(best["correlation"]), 4),
        "correlation_at_zero_lag": round(float(table.loc[table["lag_samples"] == 0, "correlation"].iloc[0]), 4),
        "overlap_samples": int(table.loc[table["lag_samples"] == 0, "overlap_samples"].iloc[0]),
        "lag_table": table,
    }


def merge_patches(a: pd.DataFrame, b: pd.DataFrame, lag_seconds: float = 0.0) -> pd.DataFrame:
    keep = [
        "timestamp_utc",
        "strain",
        "strain_detrended",
        "strain_stuck",
        "accel_magnitude",
        "motion_flag",
        "movement",
        "skin_temperature_c",
    ]
    left = a[keep].copy()
    right = b[keep].copy()
    right["timestamp_utc"] = right["timestamp_utc"] - pd.Timedelta(seconds=lag_seconds)
    merged = left.merge(right, on="timestamp_utc", how="outer", suffixes=("_p1", "_p2"))
    merged = merged.sort_values("timestamp_utc").reset_index(drop=True)
    merged["both_recording"] = merged["strain_p1"].notna() & merged["strain_p2"].notna()
    merged["timestamp_local"] = merged["timestamp_utc"].dt.tz_convert(LOCAL_TZ)
    return merged


def _epoch_seconds(times: pd.Series) -> np.ndarray:
    """Seconds since 1970 regardless of the datetime unit pandas chose."""
    epoch = pd.Timestamp("1970-01-01", tz="UTC")
    return (pd.to_datetime(times, utc=True) - epoch).dt.total_seconds().to_numpy()


def event_agreement(
    events_a: pd.DataFrame,
    events_b: pd.DataFrame,
    merged: pd.DataFrame,
    label: str | None = None,
    tolerance_s: float = AGREEMENT_TOLERANCE_S,
    permutations: int = 500,
    time_column: str = "peak_time_utc",
) -> dict:
    """Fraction of events in A matched by an event in B within ``tolerance_s``.

    Only events during time both patches were recording count. Chance agreement
    is estimated by circularly shifting B's events by random offsets of 1-12 h
    inside the overlapping time.
    """
    both = merged.loc[merged["both_recording"], "timestamp_utc"]
    if both.empty or events_a.empty or events_b.empty:
        return {"label": label or "all", "events_a": 0, "events_b": 0}
    both_set = pd.DatetimeIndex(both)

    def _filter(ev: pd.DataFrame) -> pd.Series:
        if label:
            ev = ev[ev["event_label"] == label]
        times = pd.DatetimeIndex(ev[time_column])
        return pd.Series(times[times.isin(both_set)])

    ta = _filter(events_a)
    tb = _filter(events_b)
    if ta.empty or tb.empty:
        return {"label": label or "all", "events_a": int(len(ta)), "events_b": int(len(tb))}

    def _matched(times_a: np.ndarray, times_b: np.ndarray) -> float:
        times_b = np.sort(times_b)
        pos = np.searchsorted(times_b, times_a)
        left = np.abs(times_a - times_b[np.clip(pos - 1, 0, len(times_b) - 1)])
        right = np.abs(times_a - times_b[np.clip(pos, 0, len(times_b) - 1)])
        return float(np.mean(np.minimum(left, right) <= tolerance_s))

    sec_a = _epoch_seconds(ta)
    sec_b = _epoch_seconds(tb)
    observed = _matched(sec_a, sec_b)
    # Circular shift on the overlap time axis (concatenated "both recording" seconds).
    axis = _epoch_seconds(pd.Series(both_set))
    rank_b = np.searchsorted(axis, sec_b)
    rank_a = np.searchsorted(axis, sec_a)
    n = len(axis)
    rng = np.random.default_rng(20261218)
    null = []
    for _ in range(permutations):
        shift = rng.integers(_samples(3600), _samples(12 * 3600))
        shifted = axis[(rank_b + shift) % n]
        null.append(_matched(axis[rank_a], shifted))
    null = np.asarray(null)
    return {
        "label": label or "all",
        "events_a": int(len(ta)),
        "events_b": int(len(tb)),
        "tolerance_seconds": tolerance_s,
        "fraction_a_matched_in_b": round(observed, 4),
        "chance_fraction_median": round(float(np.median(null)), 4),
        "chance_fraction_95th": round(float(np.quantile(null, 0.95)), 4),
        "permutation_p_value": round(float((np.sum(null >= observed) + 1) / (len(null) + 1)), 4),
    }


def hourly_strain_correlation(merged: pd.DataFrame) -> pd.DataFrame:
    both = merged[merged["both_recording"]].copy()
    both["hour_utc"] = both["timestamp_utc"].dt.floor("h")
    rows = []
    for hour, group in both.groupby("hour_utc"):
        g = group.dropna(subset=["strain_detrended_p1", "strain_detrended_p2"])
        if len(g) < 120:
            continue
        rows.append(
            {
                "hour_utc": hour,
                "hour_local": hour.tz_convert(LOCAL_TZ),
                "samples": len(g),
                "detrended_strain_pearson_r": g["strain_detrended_p1"].corr(g["strain_detrended_p2"]),
                "detrended_strain_spearman_r": g["strain_detrended_p1"].corr(g["strain_detrended_p2"], method="spearman"),
                "movement_fraction_p1": g["movement_p1"].mean(),
            }
        )
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# Figures
# --------------------------------------------------------------------------- #
PATCH_COLORS = ["#255C3B", "#B5651D"]


def _local_naive(series: pd.Series) -> pd.Series:
    return series.dt.tz_convert(LOCAL_TZ).dt.tz_localize(None)


def plot_coverage(patches: dict[str, pd.DataFrame], cow_id: str, path: Path, calving_local=None) -> None:
    fig, ax = plt.subplots(figsize=(14, 2.2 + 0.4 * len(patches)))
    for i, (name, data) in enumerate(patches.items()):
        for _, seg in data.groupby("segment_id"):
            start, end = _local_naive(seg["timestamp_utc"].iloc[[0, -1]])
            ax.plot([start, end], [i, i], lw=10, color=PATCH_COLORS[i % 2], solid_capstyle="butt")
    ax.set_yticks(range(len(patches)))
    ax.set_yticklabels(list(patches))
    ax.set_ylim(-0.7, len(patches) - 0.3)
    if calving_local is not None:
        ax.axvline(calving_local, color="red", ls="--", lw=1.5, label="Recorded calving")
        ax.legend(loc="upper right", frameon=False)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d\n%H:%M"))
    ax.set_title(f"Cow {cow_id}: recording coverage by patch (local time; gaps = no data)")
    for side in ["top", "right"]:
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    fig.savefig(path, dpi=180)
    plt.close(fig)


def plot_daily_rows(patches: dict[str, pd.DataFrame], cow_id: str, path: Path, calving_local=None) -> None:
    frames = []
    for name, data in patches.items():
        local = _local_naive(data["timestamp_utc"])
        frames.append(pd.DataFrame({"patch": name, "local": local, "strain": data["strain_detrended"]}))
    allp = pd.concat(frames)
    days = sorted(allp["local"].dt.normalize().unique())
    fig, axes = plt.subplots(len(days), 1, figsize=(16, 1.6 * len(days)), sharey=True, squeeze=False)
    lim = np.nanpercentile(np.abs(allp["strain"]), 99.5)
    for ax, day in zip(axes[:, 0], days):
        for i, name in enumerate(patches):
            sel = allp[(allp["patch"] == name) & (allp["local"].dt.normalize() == day)]
            if sel.empty:
                continue
            hours = (sel["local"] - day).dt.total_seconds() / 3600
            # break the line at gaps so missing data is not drawn as signal
            gap = hours.diff() > (SEGMENT_GAP_S / 3600)
            y = sel["strain"].where(~gap)
            ax.plot(hours, y, lw=0.4, color=PATCH_COLORS[i % 2], label=name)
        if calving_local is not None and pd.Timestamp(calving_local).normalize() == day:
            ax.axvline((pd.Timestamp(calving_local) - day).total_seconds() / 3600, color="red", ls="--")
        ax.set_xlim(0, 24)
        ax.set_ylim(-lim, lim)
        ax.set_ylabel(pd.Timestamp(day).strftime("%b %d"), rotation=0, ha="right", va="center")
        ax.set_xticks(range(0, 25, 3))
        for side in ["top", "right"]:
            ax.spines[side].set_visible(False)
    axes[0, 0].legend(loc="upper right", ncol=2, frameon=False, fontsize=8)
    axes[-1, 0].set_xlabel("Local time of day (h)")
    fig.suptitle(f"Cow {cow_id}: detrended strain by day, both patches (same y-scale; blank = not recording)")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def plot_overlap_window(merged: pd.DataFrame, cow_id: str, path: Path, hours: float = 3.0) -> None:
    both = merged[merged["both_recording"]]
    if both.empty:
        return
    # choose the overlap window with the least movement and most valid strain
    hourly = both.set_index("timestamp_utc")[["movement_p1", "strain_detrended_p1", "strain_detrended_p2"]].resample("h").agg(
        {"movement_p1": "mean", "strain_detrended_p1": "count", "strain_detrended_p2": "count"}
    )
    hourly = hourly[(hourly["strain_detrended_p1"] > 500) & (hourly["strain_detrended_p2"] > 500)]
    start = hourly["movement_p1"].idxmin() if len(hourly) else both["timestamp_utc"].iloc[0]
    window = merged[(merged["timestamp_utc"] >= start) & (merged["timestamp_utc"] < start + pd.Timedelta(hours=hours))]
    local = _local_naive(window["timestamp_utc"])
    has_temp = window[["skin_temperature_c_p1", "skin_temperature_c_p2"]].notna().any().any()
    fig, axes = plt.subplots(3 if has_temp else 2, 1, figsize=(15, 8 if has_temp else 5.5), sharex=True)
    axes[0].plot(local, window["strain_detrended_p1"], color=PATCH_COLORS[0], lw=0.7, label="Patch 1")
    axes[0].plot(local, window["strain_detrended_p2"], color=PATCH_COLORS[1], lw=0.7, label="Patch 2")
    axes[0].set_ylabel("Detrended strain")
    axes[0].legend(frameon=False)
    axes[1].plot(local, window["accel_magnitude_p1"], color=PATCH_COLORS[0], lw=0.6)
    axes[1].plot(local, window["accel_magnitude_p2"], color=PATCH_COLORS[1], lw=0.6)
    axes[1].set_ylabel("Accel magnitude")
    if has_temp:
        axes[2].plot(local, window["skin_temperature_c_p1"], color=PATCH_COLORS[0])
        axes[2].plot(local, window["skin_temperature_c_p2"], color=PATCH_COLORS[1])
        axes[2].set_ylabel("Patch temp (°C)")
    axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%b %d %H:%M"))
    for ax in axes:
        for side in ["top", "right"]:
            ax.spines[side].set_visible(False)
    fig.suptitle(f"Cow {cow_id}: both patches on one timeline (lowest-movement {hours:.0f} h of overlap, local time)")
    fig.tight_layout()
    fig.savefig(path, dpi=160)
    plt.close(fig)


def plot_event_raster(events: dict[str, pd.DataFrame], merged: pd.DataFrame, cow_id: str, path: Path, calving_local=None, slow: dict[str, pd.DataFrame] | None = None) -> None:
    fig, ax = plt.subplots(figsize=(15, 3.2))
    styles = {
        "candidate_contraction": ("o", 1.0),
        "movement_associated_peak": ("|", 0.35),
        "bad_signal_region": ("x", 0.35),
    }
    for i, (name, ev) in enumerate(events.items()):
        for label, (marker, alpha) in styles.items():
            sel = ev[ev["event_label"] == label] if len(ev) else ev
            if len(sel) == 0:
                continue
            ax.scatter(_local_naive(sel["peak_time_utc"]), np.full(len(sel), i), marker=marker, s=18, alpha=alpha,
                       color=PATCH_COLORS[i % 2], label=f"{name}: {label.replace('_', ' ')}")
    for i, (name, sl) in enumerate((slow or {}).items()):
        if len(sl):
            ax.scatter(_local_naive(sl["trough_time_utc"]), np.full(len(sl), i + 0.3), marker="v", s=22,
                       color="black", label="slow negative excursion (▼ above each patch's row)" if i == 0 else None)
    both = merged.loc[merged["both_recording"], "timestamp_utc"]
    if len(both):
        local = _local_naive(both)
        gap = local.diff().dt.total_seconds() > SEGMENT_GAP_S
        for _, block in local.groupby(gap.cumsum()):
            ax.axvspan(block.iloc[0], block.iloc[-1], color="#E8E2D0", zorder=0)
    if calving_local is not None:
        ax.axvline(calving_local, color="red", ls="--")
    ax.set_yticks(range(len(events)))
    ax.set_yticklabels(list(events))
    ax.set_ylim(-0.6, len(events) - 0.4)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d\n%H:%M"))
    ax.set_title(f"Cow {cow_id}: strain peaks by patch (shaded = both patches recording)")
    ax.legend(fontsize=7, ncol=3, frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.35))
    for side in ["top", "right"]:
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    fig.savefig(path, dpi=160, bbox_inches="tight")
    plt.close(fig)


def plot_lag(lag_table: pd.DataFrame, cow_id: str, path: Path) -> None:
    fig, ax = plt.subplots(figsize=(6, 3.5))
    ax.plot(lag_table["lag_samples"] * NOMINAL_PERIOD_S, lag_table["correlation"], marker="o", color=PATCH_COLORS[0])
    ax.axvline(0, color="gray", lw=1)
    ax.set_xlabel("Patch 2 shift (s)")
    ax.set_ylabel("Correlation of |Δ accel|")
    ax.set_title(f"Cow {cow_id}: clock alignment check")
    for side in ["top", "right"]:
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    fig.savefig(path, dpi=160)
    plt.close(fig)


def calving_aligned_rates(
    processed: dict[str, pd.DataFrame],
    events: dict[str, pd.DataFrame],
    slow_events: dict[str, pd.DataFrame],
    calving_utc: pd.Timestamp,
    min_recorded_minutes: float = 15.0,
) -> pd.DataFrame:
    """Hourly event rates per patch, in hours relative to recorded calving.

    Rates are per hour of valid strain recording; hours with less than
    ``min_recorded_minutes`` of valid strain are left missing, not zero.
    """
    rows = []
    for name, data in processed.items():
        d = data.assign(rel_hour=np.floor((data["timestamp_utc"] - calving_utc).dt.total_seconds() / 3600).astype(int))
        valid = d.groupby("rel_hour").agg(
            valid_strain_minutes=("strain_detrended", lambda x: x.notna().sum() * NOMINAL_PERIOD_S / 60),
            movement_fraction=("movement", "mean"),
            skin_temperature_c=("skin_temperature_c", "mean"),
            accel_magnitude_sd=("accel_magnitude", "std"),
        )

        def _count(frame, column, label=None):
            if frame is None or len(frame) == 0:
                return pd.Series(dtype=float)
            if label:
                frame = frame[frame["event_label"] == label]
            rel = np.floor((pd.to_datetime(frame[column], utc=True) - calving_utc).dt.total_seconds() / 3600).astype(int)
            return rel.value_counts()

        valid["all_peaks"] = _count(events[name], "peak_time_utc")
        valid["clean_candidates"] = _count(events[name], "peak_time_utc", "candidate_contraction")
        valid["slow_excursions"] = _count(slow_events.get(name), "trough_time_utc")
        valid = valid.fillna({"all_peaks": 0, "clean_candidates": 0, "slow_excursions": 0})
        enough = valid["valid_strain_minutes"] >= min_recorded_minutes
        for column in ["all_peaks", "clean_candidates", "slow_excursions"]:
            valid[f"{column}_per_hour"] = (valid[column] / (valid["valid_strain_minutes"] / 60)).where(enough)
        valid["patch"] = name
        rows.append(valid.reset_index().rename(columns={"rel_hour": "hours_relative_to_calving"}))
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def summarize_calving_windows(rates: pd.DataFrame, windows=((-6, 0), (-24, -6), (-72, -24))) -> dict:
    out = {}
    for patch, g in rates.groupby("patch"):
        out[patch] = {}
        for a, b in windows:
            sel = g[g["hours_relative_to_calving"].between(a, b - 1)]
            minutes = sel["valid_strain_minutes"].sum()
            hours = minutes / 60
            out[patch][f"{a}_to_{b}h"] = {
                "valid_strain_hours": round(float(hours), 2),
                "clean_candidates_per_hour": round(float(sel["clean_candidates"].sum() / hours), 3) if hours >= 1 else None,
                "all_peaks_per_hour": round(float(sel["all_peaks"].sum() / hours), 3) if hours >= 1 else None,
                "slow_excursions_per_hour": round(float(sel["slow_excursions"].sum() / hours), 3) if hours >= 1 else None,
                "movement_fraction": round(float(np.average(sel["movement_fraction"], weights=sel["valid_strain_minutes"].clip(lower=1e-9))), 3) if len(sel) else None,
            }
    return out


def plot_calving_window(processed: dict[str, pd.DataFrame], events: dict[str, pd.DataFrame], calving_utc: pd.Timestamp,
                        cow_id: str, path: Path, hours_before: float = 4.0, hours_after: float = 2.0) -> None:
    """Strain, acceleration and candidate events around recorded calving."""
    start, end = calving_utc - pd.Timedelta(hours=hours_before), calving_utc + pd.Timedelta(hours=hours_after)
    fig, axes = plt.subplots(2, 1, figsize=(15, 6.5), sharex=True)
    for i, (name, data) in enumerate(processed.items()):
        w = data[(data["timestamp_utc"] >= start) & (data["timestamp_utc"] <= end)]
        if w.empty:
            continue
        local = _local_naive(w["timestamp_utc"])
        gap = w["timestamp_utc"].diff().dt.total_seconds() > SEGMENT_GAP_S
        axes[0].plot(local, w["strain_detrended"].where(~gap), lw=0.7, color=PATCH_COLORS[i % 2], label=name)
        axes[1].plot(local, w["accel_magnitude"].where(~gap), lw=0.7, color=PATCH_COLORS[i % 2])
        ev = events.get(name)
        if ev is not None and len(ev):
            ev = ev[(pd.to_datetime(ev["peak_time_utc"], utc=True) >= start) & (pd.to_datetime(ev["peak_time_utc"], utc=True) <= end)]
            clean = ev[ev["event_label"] == "candidate_contraction"]
            axes[0].scatter(_local_naive(pd.to_datetime(clean["peak_time_utc"], utc=True)), clean["strain_detrended"],
                            marker="o", s=22, facecolors="none", edgecolors=PATCH_COLORS[i % 2])
    calving_local = calving_utc.tz_convert(LOCAL_TZ).tz_localize(None)
    for ax in axes:
        ax.axvline(calving_local, color="#B22222", ls="--", lw=1.2)
        for side in ["top", "right"]:
            ax.spines[side].set_visible(False)
    axes[0].set_ylabel("Detrended strain (circles = clean candidates)")
    axes[0].legend(frameon=False, fontsize=8)
    axes[1].set_ylabel("Accel magnitude")
    axes[1].xaxis.set_major_formatter(mdates.DateFormatter("%b %d %H:%M"))
    fig.suptitle(f"Cow {cow_id}: signals around recorded calving (red dashed; local time)")
    fig.tight_layout()
    fig.savefig(path, dpi=170)
    plt.close(fig)


MIN_VALID_FRACTION_FOR_BIN = 0.25


def plot_clean_candidate_actogram(summary: pd.DataFrame, cow_id: str, patch: str, path: Path, calving_local=None) -> None:
    """24-hour actogram of clean contraction candidates per 10 min, in the same
    layout as the cow 6263/6269 figures (days as rows, local clock time across).
    Bins with less than 25% valid strain are white (missing), not zero."""
    data = summary.copy()
    local = pd.to_datetime(data["bin_start_local"], utc=True).dt.tz_convert(LOCAL_TZ).dt.tz_localize(None)
    enough = data["valid_strain_samples"] >= MIN_VALID_FRACTION_FOR_BIN * (600 / NOMINAL_PERIOD_S)
    data["value"] = data["clean_candidates"].where(enough)
    data["date"] = local.dt.date
    data["minute_of_day"] = local.dt.hour * 60 + local.dt.minute
    bins = np.arange(0, 24 * 60, 10)
    matrix = data.pivot_table(index="date", columns="minute_of_day", values="value", aggfunc="mean").reindex(columns=bins).sort_index()
    dates = [str(d) for d in matrix.index]
    fig, ax = plt.subplots(figsize=(16, max(4.5, 0.7 * len(dates))))
    cmap = plt.get_cmap("viridis").copy()
    cmap.set_bad("white")
    image = ax.imshow(np.ma.masked_invalid(matrix.to_numpy(float)), aspect="auto", interpolation="nearest", origin="upper", cmap=cmap)
    ax.set_title(f"Cow {cow_id} ({patch.replace('_', ' ')}): 24-hour Actogram — Clean contraction-candidate peak count per 10 min")
    ax.set_ylabel("Date")
    ax.set_xlabel("Time of day (local)")
    ax.set_yticks(np.arange(len(dates)))
    ax.set_yticklabels(dates)
    ax.set_xticks(np.arange(0, 145, 6))
    ax.set_xticklabels([f"{h:02d}:00" for h in range(25)], rotation=45, ha="right")
    if calving_local is not None:
        c = pd.Timestamp(calving_local)
        if str(c.date()) in dates:
            row = dates.index(str(c.date()))
            x = (c.hour * 60 + c.minute) / 10
            ax.plot([x, x], [row - 0.45, row + 0.45], ls="--", lw=2, color="red")
            ax.text(x + 1, row, "Calving", color="red", fontsize=8, va="center")
    fig.colorbar(image, ax=ax).set_label("Clean contraction-candidate peak count per 10 min")
    ax.text(0, -0.24, "White areas: no recording or <25% valid (unsaturated) strain in that 10-min window. "
            "6-s device; counts are not on the same scale as cows 6263/6269.", fontsize=8, ha="left", va="top",
            transform=ax.transAxes)
    fig.tight_layout()
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)


def plot_calving_rates(rates: pd.DataFrame, cow_id: str, path: Path) -> None:
    panels = [
        ("clean_candidates_per_hour", "Clean candidates / h"),
        ("slow_excursions_per_hour", "Slow excursions / h"),
        ("movement_fraction", "Movement fraction"),
        ("valid_strain_minutes", "Valid strain (min/h)"),
    ]
    fig, axes = plt.subplots(len(panels), 1, figsize=(12, 9), sharex=True)
    for i, (patch, g) in enumerate(rates.groupby("patch")):
        g = g.sort_values("hours_relative_to_calving")
        x = g["hours_relative_to_calving"] + 0.5
        for ax, (col, label) in zip(axes, panels):
            ax.plot(x, g[col], "o-", ms=3, lw=1, color=PATCH_COLORS[i % 2], label=patch)
            ax.set_ylabel(label)
    for ax in axes:
        ax.axvline(0, color="#B22222", ls="--", lw=1.2)
        for side in ["top", "right"]:
            ax.spines[side].set_visible(False)
    axes[0].legend(frameon=False, fontsize=8)
    axes[-1].set_xlabel("Hours relative to recorded calving (missing points = <15 min valid strain)")
    fig.suptitle(f"Cow {cow_id}: patch event rates aligned to recorded calving")
    fig.tight_layout()
    fig.savefig(path, dpi=180)
    plt.close(fig)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def _patch_name(text: str) -> str:
    match = re.search(r"(\d+)", text)
    return f"patch_{int(match.group(1)):02d}" if match else text


def load_patches(raw_folder: Path, fmt: str) -> dict[str, tuple[pd.DataFrame, dict]]:
    patches: dict[str, tuple[pd.DataFrame, dict]] = {}
    if fmt == "v2_csv":
        for folder in sorted(p for p in raw_folder.iterdir() if p.is_dir()):
            patches[_patch_name(folder.name)] = read_v2_patch_folder(folder)
    elif fmt == "widget_xlsx":
        for strain_path in sorted(raw_folder.glob("Patch*Strain*.xlsx")):
            number = re.search(r"Patch(\d+)", strain_path.name).group(1)
            accel = next(iter(raw_folder.glob(f"Patch{number}*Acceleration*.xlsx")), None)
            name = _patch_name(number)
            patches[name] = read_widget_exports(strain_path, accel, name)
    else:
        raise ValueError(f"Unknown format {fmt}")
    if not patches:
        raise FileNotFoundError(f"No patch data found in {raw_folder}")
    return patches


def run_patch_recording_analysis(
    cow_id: str,
    raw_folder: Path,
    output_folder: Path,
    fmt: str = "v2_csv",
    calving_utc: str | None = None,
) -> dict:
    output_folder.mkdir(parents=True, exist_ok=True)
    figures = output_folder / "figures"
    figures.mkdir(exist_ok=True)
    calving_local = (
        pd.Timestamp(calving_utc, tz="UTC").tz_convert(LOCAL_TZ).tz_localize(None) if calving_utc else None
    )

    loaded = load_patches(raw_folder, fmt)
    processed: dict[str, pd.DataFrame] = {}
    events: dict[str, pd.DataFrame] = {}
    slow_events: dict[str, pd.DataFrame] = {}
    qc: dict[str, dict] = {}
    for name, (data, info) in loaded.items():
        data = preprocess_patch(data)
        ev = detect_events(data)
        slow = detect_slow_excursions(data)
        slow_events[name] = slow
        slow.to_csv(output_folder / f"cow_{cow_id}_{name}_slow_excursions.csv", index=False)
        processed[name] = data
        events[name] = ev
        qc[name] = qc_summary(data, info)
        qc[name]["event_counts"] = ev["event_label"].value_counts().to_dict() if len(ev) else {}
        qc[name]["slow_excursions"] = {
            "count": int(len(slow)),
            "per_recorded_hour": round(len(slow) / max(qc[name]["recorded_hours"], 1e-9), 3),
            "median_depth": round(float(slow["depth"].median()), 2) if len(slow) else None,
            "median_width_s": round(float(slow["width_s"].median()), 1) if len(slow) else None,
            "median_skin_temp_change_c": round(float(slow["skin_temp_change_c"].median()), 3) if len(slow) and slow["skin_temp_change_c"].notna().any() else None,
            "fraction_with_skin_temp_rise_over_0_3c": round(float((slow["skin_temp_change_c"] > 0.3).mean()), 3) if len(slow) and slow["skin_temp_change_c"].notna().any() else None,
        }
        data.to_csv(output_folder / f"cow_{cow_id}_{name}_samples.csv", index=False)
        ev.to_csv(output_folder / f"cow_{cow_id}_{name}_events.csv", index=False)
        summary10 = ten_minute_summary(data, ev)
        summary10.to_csv(output_folder / f"cow_{cow_id}_{name}_10min_summary.csv", index=False)
        plot_clean_candidate_actogram(
            summary10, cow_id, name,
            figures / f"cow_{cow_id}_{name}_actogram_clean_candidate_peak_count.png", calving_local,
        )

    summary: dict = {
        "cow_id": cow_id,
        "input_format": fmt,
        "raw_folder": str(raw_folder),
        "timezone": "Input UTC; figures in America/Detroit local time",
        "calving_utc": calving_utc,
        "patches": qc,
        "settings": {
            "nominal_period_s": NOMINAL_PERIOD_S,
            "segment_gap_s": SEGMENT_GAP_S,
            "detrend_window_s": DETREND_WINDOW_S,
            "stuck_run_samples": STUCK_RUN,
            "peak_min_distance_s": PEAK_MIN_DISTANCE_S,
            "peak_min_width_s": PEAK_MIN_WIDTH_S,
            "event_context_s": EVENT_CONTEXT_S,
            "agreement_tolerance_s": AGREEMENT_TOLERANCE_S,
        },
    }

    plot_coverage(processed, cow_id, figures / f"cow_{cow_id}_patch_coverage.png", calving_local)
    plot_daily_rows(processed, cow_id, figures / f"cow_{cow_id}_daily_strain_rows_both_patches.png", calving_local)

    names = list(processed)
    if len(names) >= 2:
        a, b = processed[names[0]], processed[names[1]]
        lag = estimate_lag(a, b)
        lag_table = lag.pop("lag_table")
        lag_table.to_csv(output_folder / f"cow_{cow_id}_patch_clock_lag_scan.csv", index=False)
        plot_lag(lag_table, cow_id, figures / f"cow_{cow_id}_patch_clock_alignment.png")
        # apply a shift only if it is clearly better than zero lag
        applied = lag["best_lag_seconds"] if lag["correlation_at_best_lag"] - lag["correlation_at_zero_lag"] > 0.05 else 0.0
        lag["applied_shift_seconds"] = applied
        merged = merge_patches(a, b, applied)
        merged.to_csv(output_folder / f"cow_{cow_id}_patches_synchronized.csv", index=False)
        hourly = hourly_strain_correlation(merged)
        hourly.to_csv(output_folder / f"cow_{cow_id}_patch_hourly_strain_correlation.csv", index=False)
        both = merged[merged["both_recording"]].dropna(subset=["strain_detrended_p1", "strain_detrended_p2"])
        summary["synchronization"] = lag
        summary["agreement"] = {
            "both_recording_hours": round(merged["both_recording"].sum() * NOMINAL_PERIOD_S / 3600, 2),
            "detrended_strain_pearson_r_overall": round(float(both["strain_detrended_p1"].corr(both["strain_detrended_p2"])), 4) if len(both) else None,
            "hourly_pearson_r_median": round(float(hourly["detrended_strain_pearson_r"].median()), 4) if len(hourly) else None,
            "firmware_motion_flag_agreement": round(float((merged.loc[merged["both_recording"], "motion_flag_p1"] == merged.loc[merged["both_recording"], "motion_flag_p2"]).mean()), 4)
            if merged["motion_flag_p1"].notna().any() else None,
            "all_peaks": event_agreement(events[names[0]], events[names[1]], merged),
            "clean_candidates": event_agreement(events[names[0]], events[names[1]], merged, "candidate_contraction"),
            "slow_excursions": event_agreement(
                slow_events[names[0]], slow_events[names[1]], merged,
                tolerance_s=SLOW_AGREEMENT_TOLERANCE_S, time_column="trough_time_utc",
            ),
        }
        plot_overlap_window(merged, cow_id, figures / f"cow_{cow_id}_two_patches_one_timeline.png")
    else:
        merged = pd.DataFrame(columns=["timestamp_utc", "both_recording"])

    plot_event_raster(events, merged, cow_id, figures / f"cow_{cow_id}_event_raster_by_patch.png", calving_local, slow_events)
    if calving_utc:
        calving_ts = pd.Timestamp(calving_utc, tz="UTC")
        rates = calving_aligned_rates(processed, events, slow_events, calving_ts)
        rates.to_csv(output_folder / f"cow_{cow_id}_calving_aligned_hourly_rates.csv", index=False)
        plot_calving_rates(rates, cow_id, figures / f"cow_{cow_id}_calving_aligned_event_rates.png")
        plot_calving_window(processed, events, calving_ts, cow_id, figures / f"cow_{cow_id}_signals_around_calving.png")
        summary["calving_local"] = str(calving_ts.tz_convert(LOCAL_TZ))
        summary["recording_end_relative_to_calving_h"] = {
            name: round((data["timestamp_utc"].max() - calving_ts).total_seconds() / 3600, 2)
            for name, data in processed.items()
        }
        summary["calving_window_rates"] = summarize_calving_windows(rates)
    (output_folder / f"cow_{cow_id}_patch_analysis_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    return summary
