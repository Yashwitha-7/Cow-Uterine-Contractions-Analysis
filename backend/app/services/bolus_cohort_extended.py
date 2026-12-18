"""Extended analyses of the 74-cow SmaXtec bolus cohort (December 2026).

Builds on ``bolus_cohort_analysis`` (whose saved November outputs are left
untouched) and adds:

1. A longer window, -72 h to +72 h around recorded calving, so the
   post-calving course can be described instead of assumed.
2. The same time-of-day-adjusted treatment for the bolus ``activity`` index and
   ``rumination_min_24h``.
3. Per-cow onset of the temperature decline (two-phase "hinge" fit).
4. Sensitivity of the final-6-h drop to calving-time error (+/- 1-2 h).
5. A forward-only alarm rule (baseline built from the preceding days, no
   knowledge of calving) evaluated over a threshold grid, reporting
   sensitivity, lead time and false alarms per cow-day. Thresholds are scanned
   on the same cohort, so these are descriptive, not validated, numbers.
6. Mouse-paper-style daily activity metrics by day relative to calving:
   total activity as % of each cow's own baseline, intradaily variability
   (fragmentation) and relative amplitude.
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.stats import binomtest, wilcoxon

from app.services.bolus_cohort_analysis import (
    add_calving_alignment,
    read_bolus_exports,
    read_calving_information,
)

WINDOW = (-72, 72)
GREEN = "#255C3B"
LIGHT_GREEN = "#9CC5A1"
BROWN = "#8B5A2B"
LIGHT_BROWN = "#D9B98C"
GREY = "#6E6E6E"

VARIABLES = {
    "temperature": ("temperature_for_analysis", "Temperature (°C)", "°C"),
    "activity": ("activity", "Activity index", "index units"),
    "rumination": ("rumination_min_24h", "Rumination (min/24 h)", "min/24 h"),
}


def _style(ax):
    for side in ["top", "right"]:
        ax.spines[side].set_visible(False)
    ax.tick_params(direction="out")


# --------------------------------------------------------------------------- #
# Anomalies
# --------------------------------------------------------------------------- #
def add_variable_anomalies(aligned: pd.DataFrame) -> pd.DataFrame:
    """Subtract each cow's own time-of-day median from >48 h before calving."""
    out = aligned.copy()
    baseline_rows = out["relative_hour"] < -48
    for name, (column, _, _) in VARIABLES.items():
        if name == "temperature":
            continue  # already computed as temperature_anomaly_c
        ref = (
            out[baseline_rows]
            .groupby(["cow_id", "minute_of_day"])[column]
            .median()
            .rename(f"{name}_clock_baseline")
            .reset_index()
        )
        out = out.merge(ref, on=["cow_id", "minute_of_day"], how="left", validate="many_to_one")
        fallback = out[baseline_rows].groupby("cow_id")[column].median()
        out[f"{name}_clock_baseline"] = out[f"{name}_clock_baseline"].fillna(out["cow_id"].map(fallback))
        out[f"{name}_anomaly"] = out[column] - out[f"{name}_clock_baseline"]
    out["temperature_anomaly"] = out["temperature_anomaly_c"]
    return out


def hourly_trajectories(aligned: pd.DataFrame, window=WINDOW) -> tuple[pd.DataFrame, pd.DataFrame]:
    sel = aligned[aligned["relative_hour"].between(window[0], window[1], inclusive="left")].copy()
    sel["relative_hour_bin"] = np.floor(sel["relative_hour"]).astype(int)
    agg = {f"{n}_anomaly": "mean" for n in VARIABLES}
    agg.update({VARIABLES[n][0]: "mean" for n in VARIABLES})
    cow_hour = sel.groupby(["cow_id", "relative_hour_bin"]).agg(agg).reset_index()
    rows = []
    for hour, g in cow_hour.groupby("relative_hour_bin"):
        row = {"relative_hour_bin": hour}
        for n in VARIABLES:
            v = g[f"{n}_anomaly"].dropna()
            row[f"{n}_cows"] = int(len(v))
            row[f"{n}_median"] = float(v.median()) if len(v) else np.nan
            row[f"{n}_q1"] = float(v.quantile(0.25)) if len(v) else np.nan
            row[f"{n}_q3"] = float(v.quantile(0.75)) if len(v) else np.nan
        rows.append(row)
    return cow_hour, pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# Window comparisons, including post-calving
# --------------------------------------------------------------------------- #
WINDOWS = {
    "reference_-48_-24": (-48, -24),
    "pre_-24_-12": (-24, -12),
    "pre_-12_-6": (-12, -6),
    "pre_-6_0": (-6, 0),
    "post_0_6": (0, 6),
    "post_6_24": (6, 24),
    "post_24_48": (24, 48),
    "post_48_72": (48, 72),
}


def window_table(aligned: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for cow_id, g in aligned.groupby("cow_id"):
        row = {"cow_id": cow_id}
        for n in VARIABLES:
            for w, (a, b) in WINDOWS.items():
                sel = g[g["relative_hour"].ge(a) & g["relative_hour"].lt(b)][f"{n}_anomaly"].dropna()
                row[f"{n}_{w}"] = float(sel.mean()) if len(sel) >= 6 else np.nan
            ref = row[f"{n}_reference_-48_-24"]
            for w in WINDOWS:
                if w != "reference_-48_-24":
                    row[f"{n}_{w}_minus_reference"] = row[f"{n}_{w}"] - ref
        rows.append(row)
    return pd.DataFrame(rows)


def window_statistics(table: pd.DataFrame) -> dict:
    out = {}
    for n in VARIABLES:
        out[n] = {}
        for w in WINDOWS:
            if w == "reference_-48_-24":
                continue
            v = table[f"{n}_{w}_minus_reference"].dropna()
            if len(v) < 5:
                continue
            neg = int((v < 0).sum())
            out[n][w] = {
                "cows": int(len(v)),
                "median_change": round(float(v.median()), 4),
                "iqr": [round(float(v.quantile(0.25)), 4), round(float(v.quantile(0.75)), 4)],
                "cows_lower_than_reference": neg,
                "wilcoxon_two_sided_p": float(wilcoxon(v).pvalue) if (v != 0).any() else None,
                "sign_test_two_sided_p": float(binomtest(neg, len(v), 0.5).pvalue),
            }
    return out


# --------------------------------------------------------------------------- #
# Onset of the temperature decline
# --------------------------------------------------------------------------- #
def hinge_onset(cow_hour: pd.DataFrame, fit_window=(-72, -1), search=(-60, -4)) -> pd.DataFrame:
    """Three-phase fit per cow: flat, linear decline, flat.

    anomaly(t) = a                              t < tau1
               = a + b (t - tau1)               tau1 <= t < tau2
               = a + b (tau2 - tau1)            t >= tau2
    tau1 (onset) and tau2 (end of decline) are chosen by least squares on a
    1-h grid with tau2 - tau1 >= 3 h. A two-phase hinge forced to keep falling
    until calving put the onset too early for cows that plateau ~15 h before
    calving, so the plateau phase is allowed. Cows with a non-negative slope or
    an onset at the search edge are flagged and excluded from the summary.
    """
    rows = []
    grid = np.arange(search[0], search[1] + 0.001, 1.0)
    for cow_id, g in cow_hour.groupby("cow_id"):
        g = g[g["relative_hour_bin"].between(*fit_window)].dropna(subset=["temperature_anomaly"])
        if len(g) < 30:
            continue
        t = g["relative_hour_bin"].to_numpy(float) + 0.5
        y = g["temperature_anomaly"].to_numpy(float)
        best = None
        for tau1 in grid:
            for tau2 in grid[grid >= tau1 + 3]:
                X = np.column_stack([np.ones_like(t), np.clip(t, tau1, tau2) - tau1])
                coef, *_ = np.linalg.lstsq(X, y, rcond=None)
                sse = float(np.sum((y - X @ coef) ** 2))
                if best is None or sse < best[0]:
                    best = (sse, tau1, tau2, coef)
        sse, tau1, tau2, coef = best
        null_sse = float(np.sum((y - y.mean()) ** 2))
        rows.append(
            {
                "cow_id": cow_id,
                "onset_hour": float(tau1),
                "decline_end_hour": float(tau2),
                "plateau_anomaly_c": float(coef[0]),
                "slope_c_per_hour": float(coef[1]),
                "total_decline_c": float(coef[1] * (tau2 - tau1)),
                "r2_vs_flat": 1 - sse / null_sse if null_sse > 0 else np.nan,
                "declining_fit": bool(coef[1] < 0),
                "at_search_edge": bool(tau1 <= search[0]),
            }
        )
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# Calving-time sensitivity
# --------------------------------------------------------------------------- #
def calving_time_sensitivity(aligned: pd.DataFrame, shifts=(-2, -1, 0, 1, 2)) -> pd.DataFrame:
    rows = []
    for shift in shifts:
        rel = aligned["relative_hour"] - shift  # calving assumed `shift` h later
        drops = []
        for cow_id, g in aligned.assign(rel=rel).groupby("cow_id"):
            ref = g.loc[g["rel"].between(-48, -24, inclusive="left"), "temperature_anomaly"].mean()
            fin = g.loc[g["rel"].between(-6, 0, inclusive="left"), "temperature_anomaly"].mean()
            drops.append(fin - ref)
        d = pd.Series(drops).dropna()
        rows.append(
            {
                "calving_time_shift_h": shift,
                "cows": int(len(d)),
                "median_final6h_drop_c": float(d.median()),
                "cows_any_decrease": int((d < 0).sum()),
                "cows_drop_ge_0_2": int((d <= -0.2).sum()),
                "cows_drop_ge_0_5": int((d <= -0.5).sum()),
            }
        )
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# Forward-only alarm rule
# --------------------------------------------------------------------------- #
def forward_alarm_evaluation(
    aligned: pd.DataFrame,
    thresholds=(0.2, 0.3, 0.4, 0.5, 0.6),
    baseline_days=5,
    smooth_hours=6,
    target_window=(-48, 0),
    eval_start=-10 * 24,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Alarm when the 6-h mean temperature falls >= threshold below a baseline
    built only from the preceding ``baseline_days`` days at the same time of day.

    Per cow, over [eval_start, 0):
      * hit = at least one alarm hour in ``target_window``
      * lead time = hours from the first alarm in the target window to calving
      * false-alarm episodes = separate alarm runs that start before the
        target window, counted per cow-day of evaluated time.
    """
    hourly = (
        aligned.assign(hour=aligned["timestamp"].dt.floor("h"))
        .groupby(["cow_id", "hour"])
        .agg(temp=("temperature_for_analysis", "mean"), rel=("relative_hour", "mean"))
        .reset_index()
    )
    per_cow_rows = []
    for cow_id, g in hourly.groupby("cow_id"):
        g = g.set_index("hour").asfreq("h")
        g["rel"] = g["rel"].interpolate(limit_area="inside")
        g["hod"] = g.index.hour
        # baseline: median of the same clock hour over the preceding N days (excluding today)
        lagged = pd.concat([g["temp"].shift(24 * k) for k in range(1, baseline_days + 1)], axis=1)
        g["baseline"] = lagged.median(axis=1, skipna=True)
        g.loc[lagged.notna().sum(axis=1) < 3, "baseline"] = np.nan
        g["dev"] = (g["temp"] - g["baseline"]).rolling(smooth_hours, min_periods=smooth_hours // 2).mean()
        ev = g[(g["rel"] >= eval_start) & (g["rel"] < 0)]
        if ev["dev"].notna().sum() < 48:
            continue
        for th in thresholds:
            alarm = ev["dev"] <= -th
            in_target = ev["rel"].between(*target_window, inclusive="left")
            first_target = ev.loc[alarm & in_target, "rel"]
            starts = alarm & ~alarm.shift(fill_value=False)
            false_starts = int((starts & (ev["rel"] < target_window[0])).sum())
            pre_hours = int(((ev["rel"] < target_window[0]) & ev["dev"].notna()).sum())
            per_cow_rows.append(
                {
                    "cow_id": cow_id,
                    "threshold_c": th,
                    "hit": bool(len(first_target) > 0),
                    "lead_time_h": float(-first_target.iloc[0]) if len(first_target) else np.nan,
                    "false_alarm_episodes": false_starts,
                    "evaluated_pre_target_days": pre_hours / 24,
                }
            )
    per_cow = pd.DataFrame(per_cow_rows)
    summary = (
        per_cow.groupby("threshold_c")
        .apply(
            lambda d: pd.Series(
                {
                    "cows": d["cow_id"].nunique(),
                    "sensitivity": d["hit"].mean(),
                    "median_lead_time_h": d["lead_time_h"].median(),
                    "lead_time_q1_h": d["lead_time_h"].quantile(0.25),
                    "lead_time_q3_h": d["lead_time_h"].quantile(0.75),
                    "false_alarms_per_cow_day": d["false_alarm_episodes"].sum() / max(d["evaluated_pre_target_days"].sum(), 1e-9),
                    "cows_with_any_false_alarm": int((d["false_alarm_episodes"] > 0).sum()),
                }
            ),
            include_groups=False,
        )
        .reset_index()
    )
    return per_cow, summary


# --------------------------------------------------------------------------- #
# Mouse-style daily activity metrics
# --------------------------------------------------------------------------- #
def _intradaily_variability(x: np.ndarray) -> float:
    x = x[~np.isnan(x)]
    if len(x) < 18 or np.var(x) == 0:
        return np.nan
    return float((np.sum(np.diff(x) ** 2) / (len(x) - 1)) / (np.sum((x - x.mean()) ** 2) / len(x)))


def _relative_amplitude(hourly_by_clock: pd.Series) -> float:
    vals = hourly_by_clock.reindex(range(24))
    if vals.isna().sum() > 4:
        return np.nan
    circ = pd.concat([vals, vals])
    m10 = circ.rolling(10).mean().iloc[9:33].max()
    l5 = circ.rolling(5).mean().iloc[4:28].min()
    return float((m10 - l5) / (m10 + l5)) if (m10 + l5) else np.nan


def daily_activity_metrics(aligned: pd.DataFrame, days=(-10, 7), baseline_days=(-10, -5)) -> pd.DataFrame:
    """Per cow and 24-h day relative to calving (day -1 = [-24, 0) h)."""
    data = aligned.copy()
    data["rel_day"] = np.floor(data["relative_hour"] / 24).astype(int)
    data = data[data["rel_day"].between(days[0], days[1] - 1)]
    data["hour_in_day"] = np.floor(data["relative_hour"] - 24 * data["rel_day"]).astype(int)
    data["clock_hour"] = data["timestamp"].dt.hour
    rows = []
    for (cow_id, day), g in data.groupby(["cow_id", "rel_day"]):
        if g["activity"].notna().sum() < 0.75 * 144:
            continue
        hourly = g.groupby("hour_in_day")["activity"].mean().reindex(range(24))
        by_clock = g.groupby("clock_hour")["activity"].mean()
        rows.append(
            {
                "cow_id": cow_id,
                "rel_day": int(day),
                "mean_activity": float(g["activity"].mean()),
                "activity_iv": _intradaily_variability(hourly.to_numpy(float)),
                "activity_ra": _relative_amplitude(by_clock),
                "mean_temperature": float(g["temperature_for_analysis"].mean()),
                "mean_rumination": float(g["rumination_min_24h"].mean()),
            }
        )
    daily = pd.DataFrame(rows)
    base = daily[daily["rel_day"].between(*baseline_days)].groupby("cow_id")
    for col in ["mean_activity", "mean_rumination"]:
        daily[f"{col}_pct_baseline"] = 100 * daily[col] / daily["cow_id"].map(base[col].median())
    for col in ["activity_iv", "activity_ra"]:
        daily[f"{col}_change"] = daily[col] - daily["cow_id"].map(base[col].median())
    return daily


def daily_metric_statistics(daily: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for day, g in daily.groupby("rel_day"):
        row = {"rel_day": int(day), "cows": int(g["cow_id"].nunique())}
        for col in ["mean_activity_pct_baseline", "mean_rumination_pct_baseline", "activity_iv_change", "activity_ra_change"]:
            v = g[col].dropna()
            row[f"{col}_median"] = float(v.median()) if len(v) else np.nan
            row[f"{col}_q1"] = float(v.quantile(0.25)) if len(v) else np.nan
            row[f"{col}_q3"] = float(v.quantile(0.75)) if len(v) else np.nan
            null = 100.0 if col.endswith("pct_baseline") else 0.0
            row[f"{col}_wilcoxon_p"] = float(wilcoxon(v - null).pvalue) if len(v) >= 10 and (v != null).any() else np.nan
        rows.append(row)
    stats = pd.DataFrame(rows)
    # Benjamini-Hochberg across all day x metric tests
    pcols = [c for c in stats.columns if c.endswith("_wilcoxon_p")]
    flat = stats[pcols].to_numpy().ravel()
    mask = ~np.isnan(flat)
    q = np.full_like(flat, np.nan)
    if mask.any():
        p = flat[mask]
        order = np.argsort(p)
        ranked = p[order] * len(p) / (np.arange(len(p)) + 1)
        ranked = np.minimum.accumulate(ranked[::-1])[::-1]
        qq = np.empty_like(p)
        qq[order] = np.minimum(ranked, 1)
        q[mask] = qq
    q = q.reshape(stats[pcols].shape)
    for i, c in enumerate(pcols):
        stats[c.replace("_wilcoxon_p", "_bh_q")] = q[:, i]
    return stats


# --------------------------------------------------------------------------- #
# Figures
# --------------------------------------------------------------------------- #
def fig_trajectory(traj: pd.DataFrame, var: str, path: Path, ylabel: str, color=GREEN, light=LIGHT_GREEN, note=None):
    t = traj.dropna(subset=[f"{var}_median"])
    fig, (ax, axn) = plt.subplots(2, 1, figsize=(10, 5.6), sharex=True, gridspec_kw={"height_ratios": [4, 1]})
    x = t["relative_hour_bin"] + 0.5
    ax.fill_between(x, t[f"{var}_q1"], t[f"{var}_q3"], color=light, alpha=0.55, lw=0, label="Interquartile range")
    ax.plot(x, t[f"{var}_median"], color=color, lw=2.2, label="Median across cows")
    ax.axhline(0, color=GREY, lw=0.8)
    ax.axvline(0, color="#B22222", ls="--", lw=1.4, label="Recorded calving")
    ax.set_ylabel(ylabel)
    ax.legend(frameon=False, loc="lower left", fontsize=9)
    if note:
        ax.text(0.99, 0.02, note, transform=ax.transAxes, ha="right", va="bottom", fontsize=8, color=GREY)
    _style(ax)
    axn.plot(x, t[f"{var}_cows"], color=GREY, lw=1.2)
    axn.set_ylabel("Cows")
    axn.set_ylim(0, t[f"{var}_cows"].max() * 1.15)
    axn.set_xlabel("Hours relative to recorded calving")
    axn.set_xticks(range(WINDOW[0], WINDOW[1] + 1, 12))
    _style(axn)
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    fig.savefig(path.with_suffix(".pdf"))
    plt.close(fig)


def fig_drop_distribution(summary_csv: pd.DataFrame, path: Path):
    d = summary_csv["drop_final_6h_vs_reference_c"].dropna().sort_values().to_numpy()
    fig, ax = plt.subplots(figsize=(8, 4.2))
    colors = np.where(d <= -0.5, GREEN, np.where(d <= -0.2, LIGHT_GREEN, LIGHT_BROWN))
    ax.bar(np.arange(len(d)), d, color=colors, width=0.85)
    for y, lab in [(-0.2, "−0.2 °C"), (-0.5, "−0.5 °C")]:
        ax.axhline(y, color=GREY, ls=":", lw=1)
        ax.text(len(d) - 0.5, y, lab, va="bottom", ha="right", fontsize=8, color=GREY)
    ax.axhline(0, color="black", lw=0.8)
    ax.set_xticks([])
    ax.set_xlabel(f"Individual cows, ranked (n = {len(d)})")
    ax.set_ylabel("Final 6 h minus 24–48 h reference (°C)")
    n0, n2, n5 = int((d < 0).sum()), int((d <= -0.2).sum()), int((d <= -0.5).sum())
    ax.set_title(f"{n0}/{len(d)} lower · {n2} fell ≥0.2 °C · {n5} fell ≥0.5 °C · median {np.median(d):.2f} °C", fontsize=10)
    _style(ax)
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    fig.savefig(path.with_suffix(".pdf"))
    plt.close(fig)


def fig_heatmap(cow_hour: pd.DataFrame, path: Path, var="temperature", vlim=1.0, label="Temperature anomaly (°C)"):
    order = (
        cow_hour[cow_hour["relative_hour_bin"].between(-6, -1)]
        .groupby("cow_id")[f"{var}_anomaly"].mean().sort_values().index
    )
    cols = np.arange(-48, WINDOW[1])
    m = cow_hour.pivot_table(index="cow_id", columns="relative_hour_bin", values=f"{var}_anomaly").reindex(index=order, columns=cols)
    fig, ax = plt.subplots(figsize=(10, 8))
    cmap = plt.get_cmap("RdBu_r").copy()
    cmap.set_bad("white")
    im = ax.imshow(np.ma.masked_invalid(m.to_numpy(float)), aspect="auto", interpolation="nearest", cmap=cmap, vmin=-vlim, vmax=vlim)
    ticks = np.arange(-48, WINDOW[1] + 1, 12)
    ax.set_xticks(ticks - cols[0] - 0.5)
    ax.set_xticklabels(ticks)
    ax.axvline(-cols[0] - 0.5, color="black", ls="--", lw=1.2)
    ax.set_yticks([])
    ax.set_ylabel(f"Cows (n = {len(m)}), sorted by final-6-h anomaly")
    ax.set_xlabel("Hours relative to recorded calving")
    cb = fig.colorbar(im, ax=ax, fraction=0.035)
    cb.set_label(label)
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    plt.close(fig)


def fig_onset(onset: pd.DataFrame, path: Path):
    ok = onset[onset["declining_fit"] & ~onset["at_search_edge"]]
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.hist(ok["onset_hour"], bins=np.arange(-60, -5, 3), color=GREEN, edgecolor="white")
    med = ok["onset_hour"].median()
    ax.axvline(med, color=BROWN, lw=2, label=f"Median {med:.1f} h (IQR {ok['onset_hour'].quantile(.25):.1f} to {ok['onset_hour'].quantile(.75):.1f})")
    ax.set_xlabel("Estimated onset of temperature decline (h before recorded calving)")
    ax.set_ylabel("Cows")
    ax.set_title(f"Per-cow onset, three-phase fit (n = {len(ok)} of {len(onset)} with an interior declining fit)", fontsize=10)
    ax.legend(frameon=False, fontsize=9)
    _style(ax)
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    plt.close(fig)


def fig_alarm(summary: pd.DataFrame, path: Path):
    fig, ax1 = plt.subplots(figsize=(7, 4))
    ax1.plot(summary["threshold_c"], 100 * summary["sensitivity"], "o-", color=GREEN, label="Cows alarmed within 48 h before calving (%)")
    ax1.set_xlabel("Alarm threshold: 6-h mean below prior-5-day same-hour baseline (°C)")
    ax1.set_ylabel("Sensitivity (%)", color=GREEN)
    ax1.set_ylim(0, 105)
    ax2 = ax1.twinx()
    ax2.plot(summary["threshold_c"], summary["false_alarms_per_cow_day"], "s--", color=BROWN, label="False-alarm episodes per cow-day")
    ax2.set_ylabel("False alarms per cow-day (days −10 to −2)", color=BROWN)
    for i, r in summary.iterrows():
        ax1.annotate(f"{r['median_lead_time_h']:.0f} h", (r["threshold_c"], 100 * r["sensitivity"]), textcoords="offset points", xytext=(0, 7), ha="center", fontsize=8)
    ax1.set_title("Forward-only alarm rule (labels: median lead time); thresholds scanned, not validated", fontsize=9)
    for ax in (ax1,):
        ax.spines["top"].set_visible(False)
    ax2.spines["top"].set_visible(False)
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    plt.close(fig)


def fig_daily_activity(stats: pd.DataFrame, path: Path):
    s = stats.sort_values("rel_day")
    x = s["rel_day"]
    fig, axes = plt.subplots(1, 3, figsize=(14, 4))
    panels = [
        ("mean_activity_pct_baseline", "Daily activity (% of own baseline)", 100),
        ("activity_iv_change", "Intradaily variability (change)", 0),
        ("mean_rumination_pct_baseline", "Rumination (% of own baseline)", 100),
    ]
    for ax, (col, title, ref) in zip(axes, panels):
        ax.fill_between(x, s[f"{col}_q1"], s[f"{col}_q3"], color=LIGHT_GREEN, alpha=0.55, lw=0)
        ax.plot(x, s[f"{col}_median"], "o-", color=GREEN, ms=4)
        ax.axhline(ref, color=GREY, lw=0.8)
        ax.axvline(-0.5, color="#B22222", ls="--", lw=1.2)
        sig = s[s[f"{col}_bh_q"] < 0.05] if f"{col}_bh_q" in s else s.iloc[0:0]
        ax.scatter(sig["rel_day"], sig[f"{col}_median"], s=60, facecolors="none", edgecolors=BROWN, zorder=3)
        ax.set_title(title, fontsize=10)
        ax.set_xlabel("Day relative to calving (day −1 = final 24 h)")
        _style(ax)
    axes[0].text(0.02, 0.02, "Shaded: IQR. Open circles: BH q < 0.05 vs baseline (days −10 to −5).", transform=axes[0].transAxes, fontsize=7, color=GREY)
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    fig.savefig(path.with_suffix(".pdf"))
    plt.close(fig)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run_extended_cohort_analysis(input_folder: Path, output_folder: Path) -> dict:
    tables = output_folder / "tables"
    figures = output_folder / "figures"
    tables.mkdir(parents=True, exist_ok=True)
    figures.mkdir(parents=True, exist_ok=True)

    calving = read_calving_information(input_folder / "Calving Information 2026.xlsx")
    bolus = read_bolus_exports(sorted(input_folder.glob("export-*.xlsx")))
    aligned = add_variable_anomalies(add_calving_alignment(bolus, calving))

    cow_hour, traj = hourly_trajectories(aligned)
    wtab = window_table(aligned)
    wstats = window_statistics(wtab)
    onset = hinge_onset(cow_hour)
    sens = calving_time_sensitivity(aligned)
    alarm_cow, alarm_summary = forward_alarm_evaluation(aligned)
    daily = daily_activity_metrics(aligned)
    daily_stats = daily_metric_statistics(daily)

    cow_hour.to_csv(tables / "cow_hourly_anomalies_-72_to_72h.csv", index=False)
    traj.to_csv(tables / "cohort_hourly_trajectories_-72_to_72h.csv", index=False)
    wtab.to_csv(tables / "cow_window_means_pre_and_post_calving.csv", index=False)
    onset.to_csv(tables / "cow_temperature_decline_onset.csv", index=False)
    sens.to_csv(tables / "calving_time_sensitivity.csv", index=False)
    alarm_cow.to_csv(tables / "forward_alarm_per_cow.csv", index=False)
    alarm_summary.to_csv(tables / "forward_alarm_summary.csv", index=False)
    daily.to_csv(tables / "cow_daily_activity_metrics.csv", index=False)
    daily_stats.to_csv(tables / "cohort_daily_activity_metrics.csv", index=False)

    ok = onset[onset["declining_fit"] & ~onset["at_search_edge"]]
    def at(h, var="temperature"):
        r = traj.loc[traj["relative_hour_bin"] == h]
        return round(float(r[f"{var}_median"].iloc[0]), 3) if len(r) else None

    summary = {
        "cow_count": int(aligned["cow_id"].nunique()),
        "window_hours": list(WINDOW),
        "temperature_median_anomaly_c_at": {str(h): at(h) for h in [-48, -30, -24, -15, -6, -1, 0, 1, 3, 6, 12, 24, 36, 48, 60, 71]},
        "activity_median_anomaly_at": {str(h): at(h, "activity") for h in [-48, -24, -12, -6, -3, -1, 0, 1, 3, 6, 12, 24, 48, 71]},
        "rumination_median_anomaly_at": {str(h): at(h, "rumination") for h in [-48, -24, -12, -6, -1, 0, 6, 12, 24, 48, 71]},
        "cows_contributing_at_+48h": int(traj.loc[traj["relative_hour_bin"] == 48, "temperature_cows"].iloc[0]),
        "cows_contributing_at_+71h": int(traj.loc[traj["relative_hour_bin"] == 71, "temperature_cows"].iloc[0]),
        "window_changes_vs_reference": wstats,
        "onset": {
            "cows_fitted": int(len(onset)),
            "cows_interior_declining_fit": int(len(ok)),
            "median_onset_h": round(float(ok["onset_hour"].median()), 2),
            "iqr_onset_h": [round(float(ok["onset_hour"].quantile(0.25)), 2), round(float(ok["onset_hour"].quantile(0.75)), 2)],
            "cows_onset_before_-24h": int((ok["onset_hour"] < -24).sum()),
            "median_decline_end_h": round(float(ok["decline_end_hour"].median()), 2),
            "median_total_decline_c": round(float(ok["total_decline_c"].median()), 3),
            "model": "three-phase (flat, linear decline, flat), 1-h grid",
        },
        "calving_time_sensitivity": sens.to_dict(orient="records"),
        "forward_alarm": alarm_summary.round(4).to_dict(orient="records"),
        "notes": [
            "Calving times are farm-entered; four SmaXtec alerts precede them by a negative lead.",
            "Post-calving anomalies use the same pre-calving clock-time baseline; diet, milking and housing change after calving.",
            "Alarm thresholds were scanned on the same cohort; treat as descriptive until tested on new cows.",
        ],
    }
    (output_folder / "extended_summary.json").write_text(json.dumps(summary, indent=2, default=float))

    fig_trajectory(traj, "temperature", figures / "fig1_temperature_trajectory_-72_to_72h.png", "Temperature vs own time-of-day baseline (°C)")
    summary_csv = pd.read_csv(output_folder.parent / "bolus_cohort_2026" / "tables" / "cow_temperature_drop_and_rhythm_summary.csv") \
        if (output_folder.parent / "bolus_cohort_2026").exists() else None
    if summary_csv is not None:
        fig_drop_distribution(summary_csv, figures / "fig2_final6h_drop_by_cow.png")
    fig_heatmap(cow_hour, figures / "fig3_temperature_heatmap_by_cow.png")
    fig_trajectory(traj, "activity", figures / "fig4_activity_trajectory_-72_to_72h.png", "Activity vs own time-of-day baseline (index)", BROWN, LIGHT_BROWN)
    fig_trajectory(traj, "rumination", figures / "fig5_rumination_trajectory_-72_to_72h.png", "Rumination vs own baseline (min/24 h)", BROWN, LIGHT_BROWN,
                   note="Rumination is a vendor 24-h rolling total, so changes appear smoothed and delayed.")
    fig_onset(onset, figures / "fig6_temperature_decline_onset_by_cow.png")
    fig_alarm(alarm_summary, figures / "fig7_forward_alarm_threshold_scan.png")
    fig_daily_activity(daily_stats, figures / "fig8_daily_activity_fragmentation_rumination.png")
    fig_heatmap(cow_hour, figures / "fig9_activity_heatmap_by_cow.png", var="activity", vlim=8, label="Activity anomaly (index)")
    return summary
