"""Activity-rise onset and a two-stage (temperature, then activity) calving alarm.

Uses the 74-cow SmaXtec cohort. Two questions:

1. When does each cow's activity start to rise before calving, and how does
   that compare with the onset of her temperature decline?
2. Does a forward-only, two-stage alarm (stage 1: temperature fall; stage 2:
   activity rise while stage 1 is active) flag imminent calving with fewer
   false alarms than either signal alone?

All alarm baselines use only the preceding days (no knowledge of calving).
Thresholds are chosen by leave-one-cow-out: for each cow, thresholds are
picked on the other 73 cows and then applied to the held-out cow, so the
reported performance is not tuned on the cow being scored. Calving times are
farm-entered, so a few hours of timing error remain possible.
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from app.services.bolus_cohort_analysis import (
    add_calving_alignment,
    read_bolus_exports,
    read_calving_information,
)
from app.services.bolus_cohort_extended import (
    BROWN,
    GREEN,
    GREY,
    LIGHT_BROWN,
    LIGHT_GREEN,
    _style,
    add_variable_anomalies,
    hinge_onset,
    hourly_trajectories,
)

BASELINE_DAYS = 5
TEMP_SMOOTH_H = 6
ACT_SMOOTH_H = 2
EVAL_START_H = -10 * 24
TEMP_TARGET = (-48, 0)
IMMINENT_TARGET = (-12, 0)
PRIMING_H = 36
FALSE_ALARM_BEFORE_H = -48
TEMP_GRID = (0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.6)
ACT_GRID = (1.2, 1.3, 1.4, 1.5, 1.6, 1.75, 2.0, 2.25, 2.5)
MAX_FALSE_ALARMS_PER_DAY = 0.05


# --------------------------------------------------------------------------- #
# Activity onset
# --------------------------------------------------------------------------- #
def activity_rise_onset(cow_hour: pd.DataFrame, fit_window=(-72, 0), search=(-48, -1)) -> pd.DataFrame:
    """Two-phase fit per cow on hourly activity anomaly: flat, then a linear
    rise until calving. Onset = the breakpoint (1-h grid). Cows whose best fit
    is not rising, or whose onset sits at the search edge, are flagged."""
    rows = []
    taus = np.arange(search[0], search[1] + 0.001, 1.0)
    for cow_id, g in cow_hour.groupby("cow_id"):
        g = g[g["relative_hour_bin"].between(fit_window[0], fit_window[1] - 1)].dropna(subset=["activity_anomaly"])
        if len(g) < 30:
            continue
        t = g["relative_hour_bin"].to_numpy(float) + 0.5
        y = g["activity_anomaly"].to_numpy(float)
        best = None
        for tau in taus:
            X = np.column_stack([np.ones_like(t), np.maximum(0, t - tau)])
            coef, *_ = np.linalg.lstsq(X, y, rcond=None)
            sse = float(np.sum((y - X @ coef) ** 2))
            if best is None or sse < best[0]:
                best = (sse, tau, coef)
        sse, tau, coef = best
        null = float(np.sum((y - y.mean()) ** 2))
        rows.append(
            {
                "cow_id": cow_id,
                "activity_onset_hour": float(tau),
                "activity_plateau": float(coef[0]),
                "activity_slope_per_hour": float(coef[1]),
                "activity_rise_at_calving": float(coef[1] * (0 - tau)),
                "activity_r2_vs_flat": 1 - sse / null if null > 0 else np.nan,
                "rising_fit": bool(coef[1] > 0),
                "at_search_edge": bool(tau in (search[0], search[1])),
            }
        )
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# Forward-only hourly signals
# --------------------------------------------------------------------------- #
def hourly_alarm_signals(aligned: pd.DataFrame) -> pd.DataFrame:
    """Per cow and clock hour: temperature deviation and activity ratio, each
    against the median of the same clock hour over the preceding 5 days."""
    hourly = (
        aligned.assign(hour=aligned["timestamp"].dt.floor("h"))
        .groupby(["cow_id", "hour"])
        .agg(
            temp=("temperature_for_analysis", "mean"),
            act=("activity", "mean"),
            calving=("calving_datetime", "first"),
        )
        .reset_index()
    )
    frames = []
    for cow_id, g in hourly.groupby("cow_id"):
        calving = pd.Timestamp(g["calving"].dropna().iloc[0])
        g = g.set_index("hour").drop(columns="calving").asfreq("h")
        g["cow_id"] = cow_id
        # alarm decided at the end of each clock hour
        g["rel"] = ((g.index + pd.Timedelta(hours=1)) - calving).total_seconds() / 3600
        for col in ["temp", "act"]:
            lagged = pd.concat([g[col].shift(24 * k) for k in range(1, BASELINE_DAYS + 1)], axis=1)
            base = lagged.median(axis=1, skipna=True)
            base[lagged.notna().sum(axis=1) < 3] = np.nan
            g[f"{col}_baseline"] = base
        g["temp_dev"] = (g["temp"] - g["temp_baseline"]).rolling(TEMP_SMOOTH_H, min_periods=TEMP_SMOOTH_H // 2).mean()
        num = g["act"].rolling(ACT_SMOOTH_H, min_periods=1).mean()
        den = g["act_baseline"].rolling(ACT_SMOOTH_H, min_periods=1).mean().clip(lower=1.0)
        g["act_ratio"] = num / den
        frames.append(g.reset_index())
    return pd.concat(frames, ignore_index=True)


def _score(rel: np.ndarray, alarm: np.ndarray, valid: np.ndarray, target) -> dict:
    """Hit, lead time and false-alarm episodes for one cow and one alarm series."""
    in_eval = (rel >= EVAL_START_H) & (rel < 0)
    rel, alarm, valid = rel[in_eval], alarm[in_eval], valid[in_eval]
    in_target = (rel >= target[0]) & (rel < target[1])
    hits = rel[alarm & in_target]
    starts = alarm & ~np.concatenate([[False], alarm[:-1]])
    # Episodes starting more than 48 h before calving are false alarms; those
    # starting between -48 h and the target window are "early" (the cow did
    # calve within two days) and are reported separately.
    false_zone = rel < FALSE_ALARM_BEFORE_H
    early_zone = (rel >= FALSE_ALARM_BEFORE_H) & (rel < target[0])
    last48 = rel[alarm & (rel >= FALSE_ALARM_BEFORE_H)]
    return {
        "first_alarm_in_final_48h_h": float(-last48.min()) if len(last48) else np.nan,
        "hit": bool(len(hits)),
        "lead_time_h": float(-hits.min()) if len(hits) else np.nan,
        "false_episodes": int((starts & false_zone).sum()),
        "early_episodes": int((starts & early_zone).sum()),
        "pre_target_days": float((false_zone & valid).sum() / 24),
    }


def score_rule(signals: pd.DataFrame, rule: str, temp_th: float | None, act_th: float | None) -> pd.DataFrame:
    rows = []
    for cow_id, g in signals.groupby("cow_id"):
        rel = g["rel"].to_numpy(float)
        temp_alarm = (g["temp_dev"] <= -temp_th).to_numpy() if temp_th is not None else None
        act_alarm = (g["act_ratio"] >= act_th).to_numpy() if act_th is not None else None
        if rule == "temperature":
            alarm, valid, target = temp_alarm, g["temp_dev"].notna().to_numpy(), TEMP_TARGET
        elif rule == "activity":
            alarm, valid, target = act_alarm, g["act_ratio"].notna().to_numpy(), IMMINENT_TARGET
        elif rule == "two_stage":
            primed = pd.Series(temp_alarm.astype(float)).rolling(PRIMING_H, min_periods=1).max().to_numpy() > 0
            alarm = act_alarm & primed
            valid = (g["act_ratio"].notna() & g["temp_dev"].notna()).to_numpy()
            target = IMMINENT_TARGET
        else:
            raise ValueError(rule)
        if valid[(rel >= EVAL_START_H) & (rel < 0)].sum() < 48:
            continue
        rows.append({"cow_id": cow_id, "rule": rule, "temp_th": temp_th, "act_th": act_th,
                     **_score(rel, alarm, valid, target)})
    return pd.DataFrame(rows)


def _aggregate(per_cow: pd.DataFrame) -> dict:
    days = per_cow["pre_target_days"].sum()
    return {
        "cows": int(per_cow["cow_id"].nunique()),
        "sensitivity": float(per_cow["hit"].mean()),
        "median_lead_time_h": float(per_cow["lead_time_h"].median()),
        "lead_time_q1_h": float(per_cow["lead_time_h"].quantile(0.25)),
        "lead_time_q3_h": float(per_cow["lead_time_h"].quantile(0.75)),
        "false_alarms_per_cow_day": float(per_cow["false_episodes"].sum() / days) if days else np.nan,
        "cows_with_any_false_alarm": int((per_cow["false_episodes"] > 0).sum()),
        "cows_with_early_alarm_48_to_target": int((per_cow["early_episodes"] > 0).sum()),
        "median_first_alarm_in_final_48h_h": float(per_cow["first_alarm_in_final_48h_h"].median()),
        "first_alarm_iqr_h": [float(per_cow["first_alarm_in_final_48h_h"].quantile(0.25)), float(per_cow["first_alarm_in_final_48h_h"].quantile(0.75))],
        "cows_first_alarm_within_final_24h": int((per_cow["first_alarm_in_final_48h_h"] <= 24).sum()),
        "cows_first_alarm_within_final_12h": int((per_cow["first_alarm_in_final_48h_h"] <= 12).sum()),
        "cows_no_alarm_in_final_48h": int(per_cow["first_alarm_in_final_48h_h"].isna().sum()),
    }


def threshold_scan(signals: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Score every rule at every threshold (in-sample, descriptive)."""
    cache: dict = {}
    rows = []
    for th in TEMP_GRID:
        pc = score_rule(signals, "temperature", th, None)
        cache[("temperature", th, None)] = pc
        rows.append({"rule": "temperature", "temp_th": th, "act_th": None, **_aggregate(pc)})
    for a in ACT_GRID:
        pc = score_rule(signals, "activity", None, a)
        cache[("activity", None, a)] = pc
        rows.append({"rule": "activity", "temp_th": None, "act_th": a, **_aggregate(pc)})
        for th in TEMP_GRID:
            pc = score_rule(signals, "two_stage", th, a)
            cache[("two_stage", th, a)] = pc
            rows.append({"rule": "two_stage", "temp_th": th, "act_th": a, **_aggregate(pc)})
    return pd.DataFrame(rows), cache


def _choose(cache: dict, rule: str, exclude: str) -> tuple:
    """Pick thresholds on all cows except ``exclude``: highest sensitivity with
    false alarms <= MAX_FALSE_ALARMS_PER_DAY, ties broken by longer lead time;
    if none qualifies, the lowest false-alarm rate."""
    best, fallback = None, None
    for key, pc in cache.items():
        if key[0] != rule:
            continue
        train = pc[pc["cow_id"] != exclude]
        days = train["pre_target_days"].sum()
        fa = train["false_episodes"].sum() / days if days else np.inf
        score = (train["hit"].mean(), train["lead_time_h"].median())
        if fa <= MAX_FALSE_ALARMS_PER_DAY and (best is None or score > best[0]):
            best = (score, key)
        if fallback is None or fa < fallback[0]:
            fallback = (fa, key)
    return (best or (None, fallback[1]))[1]


def leave_one_cow_out(cache: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    cows = sorted(set().union(*[set(pc["cow_id"]) for pc in cache.values()]))
    rows = []
    for rule in ["temperature", "activity", "two_stage"]:
        for cow in cows:
            key = _choose(cache, rule, cow)
            pc = cache[key]
            held = pc[pc["cow_id"] == cow]
            if held.empty:
                continue
            rows.append(held.iloc[0].to_dict() | {"rule": rule})
    per_cow = pd.DataFrame(rows)
    summary = pd.DataFrame(
        [{"rule": r, **_aggregate(g),
          "temp_th_chosen_mode": g["temp_th"].mode().iloc[0] if g["temp_th"].notna().any() else None,
          "act_th_chosen_mode": g["act_th"].mode().iloc[0] if g["act_th"].notna().any() else None}
         for r, g in per_cow.groupby("rule", sort=False)]
    )
    return per_cow, summary


# --------------------------------------------------------------------------- #
# Figures
# --------------------------------------------------------------------------- #
def fig_onset_sequence(onsets: pd.DataFrame, path: Path) -> None:
    ok = onsets[onsets["temp_ok"] & onsets["act_ok"]].sort_values("onset_hour")
    fig, (ax, axh) = plt.subplots(1, 2, figsize=(13, 7), gridspec_kw={"width_ratios": [2.2, 1]})
    y = np.arange(len(ok))
    ax.hlines(y, ok["onset_hour"], ok["activity_onset_hour"], color="#CCCCCC", lw=1)
    ax.scatter(ok["onset_hour"], y, color=GREEN, s=16, label="Temperature decline begins", zorder=3)
    ax.scatter(ok["activity_onset_hour"], y, color=BROWN, s=16, label="Activity rise begins", zorder=3)
    ax.axvline(0, color="#B22222", ls="--", lw=1.2)
    ax.set_yticks([])
    ax.set_ylabel(f"Cows (n = {len(ok)}), sorted by temperature onset")
    ax.set_xlabel("Hours relative to recorded calving")
    ax.legend(frameon=False, loc="lower left", fontsize=9)
    _style(ax)
    bins = np.arange(-60, 1, 3)
    axh.hist(ok["onset_hour"], bins=bins, color=LIGHT_GREEN, edgecolor="white", label="Temperature")
    axh.hist(ok["activity_onset_hour"], bins=bins, color=LIGHT_BROWN, edgecolor="white", alpha=0.85, label="Activity")
    axh.axvline(ok["onset_hour"].median(), color=GREEN, lw=2)
    axh.axvline(ok["activity_onset_hour"].median(), color=BROWN, lw=2)
    axh.set_xlabel("Onset (h before calving)")
    axh.set_ylabel("Cows")
    axh.legend(frameon=False, fontsize=9)
    _style(axh)
    gap = (ok["activity_onset_hour"] - ok["onset_hour"])
    fig.suptitle(
        f"Temperature falls first, activity rises later: median onsets {ok['onset_hour'].median():.0f} h and "
        f"{ok['activity_onset_hour'].median():.0f} h; activity later in {(gap > 0).sum()} of {len(ok)} cows",
        fontsize=11,
    )
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    fig.savefig(path.with_suffix(".pdf"))
    plt.close(fig)


def fig_alarm_comparison(loco: pd.DataFrame, path: Path) -> None:
    labels = {
        "temperature": "Temperature alone\n(alarm in final 48 h)",
        "activity": "Activity alone\n(alarm in final 12 h)",
        "two_stage": "Temperature, then activity\n(alarm in final 12 h)",
    }
    colors = {"temperature": GREEN, "activity": BROWN, "two_stage": "#4A4A4A"}
    s = loco.set_index("rule").loc[[r for r in labels if r in set(loco["rule"])]]
    fig, axes = plt.subplots(1, 3, figsize=(13, 4))
    x = np.arange(len(s))
    metrics = [
        ("sensitivity", "Cows alarmed in time (%)", 100),
        ("median_lead_time_h", "Median lead time (h)", 1),
        ("false_alarms_per_cow_day", "False alarms per cow-day\n(days -10 to -2)", 1),
    ]
    for ax, (col, title, scale) in zip(axes, metrics):
        vals = s[col] * scale
        ax.bar(x, vals, color=[colors[r] for r in s.index], width=0.6)
        if col == "median_lead_time_h":
            ax.errorbar(x, vals, yerr=[vals - s["lead_time_q1_h"], s["lead_time_q3_h"] - vals], fmt="none", color="black", capsize=4, lw=1)
        for xi, v in zip(x, vals):
            ax.text(xi, v, f"{v:.0f}" if scale == 100 or col == "median_lead_time_h" else f"{v:.3f}", ha="center", va="bottom", fontsize=9)
        ax.set_xticks(x)
        ax.set_xticklabels([labels[r] for r in s.index], fontsize=8)
        ax.set_title(title, fontsize=10)
        _style(ax)
    fig.suptitle("Forward-only alarms, thresholds chosen leave-one-cow-out (n = 74)", fontsize=11)
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    fig.savefig(path.with_suffix(".pdf"))
    plt.close(fig)


def fig_example_cows(signals: pd.DataFrame, loco_cow: pd.DataFrame, path: Path, n: int = 6) -> None:
    two = loco_cow[loco_cow["rule"] == "two_stage"].set_index("cow_id")
    cows = list(two.sort_values("lead_time_h").index[:: max(1, len(two) // n)][:n])
    fig, axes = plt.subplots(len(cows), 1, figsize=(12, 2.1 * len(cows)), sharex=True)
    for ax, cow in zip(np.atleast_1d(axes), cows):
        g = signals[(signals["cow_id"] == cow) & signals["rel"].between(-96, 12)]
        th_t, th_a = two.loc[cow, "temp_th"], two.loc[cow, "act_th"]
        ax.plot(g["rel"], g["temp_dev"], color=GREEN, lw=1.3)
        ax.axhline(-th_t, color=GREEN, ls=":", lw=1)
        ax.set_ylabel("Temp dev (°C)", color=GREEN, fontsize=8)
        ax2 = ax.twinx()
        ax2.plot(g["rel"], g["act_ratio"], color=BROWN, lw=1)
        ax2.axhline(th_a, color=BROWN, ls=":", lw=1)
        ax2.set_ylabel("Activity ratio", color=BROWN, fontsize=8)
        primed = g["temp_dev"].le(-th_t).astype(float).rolling(PRIMING_H, min_periods=1).max() > 0
        alarm = g["act_ratio"].ge(th_a) & primed
        ax.fill_between(g["rel"], 0, 1, where=alarm, transform=ax.get_xaxis_transform(), color="#F2C14E", alpha=0.5, lw=0)
        ax.axvline(0, color="#B22222", ls="--", lw=1.2)
        lead = two.loc[cow, "lead_time_h"]
        ax.set_title(f"Cow {cow}: two-stage alarm {'%.1f h before calving' % lead if pd.notna(lead) else 'missed'}", fontsize=9, loc="left")
        ax.spines["top"].set_visible(False)
        ax2.spines["top"].set_visible(False)
    np.atleast_1d(axes)[-1].set_xlabel("Hours relative to recorded calving (yellow = two-stage alarm on)")
    fig.tight_layout()
    fig.savefig(path, dpi=200)
    plt.close(fig)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run_two_stage_analysis(input_folder: Path, output_folder: Path) -> dict:
    tables = output_folder / "tables"
    figures = output_folder / "figures"
    tables.mkdir(parents=True, exist_ok=True)
    figures.mkdir(parents=True, exist_ok=True)

    calving = read_calving_information(input_folder / "Calving Information 2026.xlsx")
    bolus = read_bolus_exports(sorted(input_folder.glob("export-*.xlsx")))
    aligned = add_variable_anomalies(add_calving_alignment(bolus, calving))
    cow_hour, _ = hourly_trajectories(aligned)

    temp_onset = hinge_onset(cow_hour)
    act_onset = activity_rise_onset(cow_hour)
    onsets = temp_onset.merge(act_onset, on="cow_id", how="outer", suffixes=("_temp", "_act"))
    onsets["temp_ok"] = onsets["declining_fit"].fillna(False) & ~onsets["at_search_edge_temp"].fillna(True)
    onsets["act_ok"] = onsets["rising_fit"].fillna(False) & ~onsets["at_search_edge_act"].fillna(True)
    onsets["activity_minus_temperature_onset_h"] = onsets["activity_onset_hour"] - onsets["onset_hour"]
    onsets.to_csv(tables / "cow_temperature_and_activity_onsets.csv", index=False)

    signals = hourly_alarm_signals(aligned)
    scan, cache = threshold_scan(signals)
    loco_cow, loco = leave_one_cow_out(cache)
    scan.to_csv(tables / "alarm_threshold_scan_in_sample.csv", index=False)
    loco_cow.to_csv(tables / "alarm_leave_one_cow_out_per_cow.csv", index=False)
    loco.to_csv(tables / "alarm_leave_one_cow_out_summary.csv", index=False)

    both = onsets[onsets["temp_ok"] & onsets["act_ok"]]
    act_ok = onsets[onsets["act_ok"]]
    summary = {
        "cows": int(onsets["cow_id"].nunique()),
        "activity_onset": {
            "cows_rising_interior_fit": int(len(act_ok)),
            "median_onset_h": float(act_ok["activity_onset_hour"].median()),
            "iqr_onset_h": [float(act_ok["activity_onset_hour"].quantile(0.25)), float(act_ok["activity_onset_hour"].quantile(0.75))],
            "median_rise_at_calving_index": float(act_ok["activity_rise_at_calving"].median()),
        },
        "temperature_vs_activity_onset": {
            "cows_with_both": int(len(both)),
            "median_temperature_onset_h": float(both["onset_hour"].median()),
            "median_activity_onset_h": float(both["activity_onset_hour"].median()),
            "median_gap_h": float(both["activity_minus_temperature_onset_h"].median()),
            "iqr_gap_h": [float(both["activity_minus_temperature_onset_h"].quantile(0.25)), float(both["activity_minus_temperature_onset_h"].quantile(0.75))],
            "cows_activity_after_temperature": int((both["activity_minus_temperature_onset_h"] > 0).sum()),
        },
        "alarm_settings": {
            "baseline": f"median of the same clock hour over the preceding {BASELINE_DAYS} days (>= 3 days required)",
            "temperature_signal": f"{TEMP_SMOOTH_H}-h mean deviation (°C)",
            "activity_signal": f"{ACT_SMOOTH_H}-h mean activity / baseline",
            "two_stage": f"activity alarm counts only if the temperature alarm fired within the preceding {PRIMING_H} h",
            "targets": {"temperature": TEMP_TARGET, "activity_and_two_stage": IMMINENT_TARGET},
            "evaluation_window_h": [EVAL_START_H, 0],
            "threshold_selection": f"leave-one-cow-out; highest sensitivity with <= {MAX_FALSE_ALARMS_PER_DAY} false alarms per cow-day on the other cows",
        },
        "leave_one_cow_out": loco.round(4).to_dict(orient="records"),
        "notes": [
            "False alarms are alarm episodes starting between day -10 and 48 h before calving (rate per cow-day of that period). Episodes starting 48 h to 12 h before calving are counted separately as early alarms for the 12-h rules.",
            "The temperature rule targets the final 48 h; the activity and two-stage rules target the final 12 h, so their lead times are not directly comparable.",
            "Calving times are farm-entered and can be off by a few hours.",
        ],
    }
    (output_folder / "two_stage_alarm_summary.json").write_text(json.dumps(summary, indent=2, default=float))

    fig_onset_sequence(onsets, figures / "fig10_temperature_then_activity_onsets.png")
    fig_alarm_comparison(loco, figures / "fig11_alarm_comparison_leave_one_cow_out.png")
    fig_example_cows(signals, loco_cow, figures / "fig12_two_stage_alarm_example_cows.png")
    return summary
