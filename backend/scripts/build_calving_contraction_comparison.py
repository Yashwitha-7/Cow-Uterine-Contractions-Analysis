"""Calving-aligned comparison of clean contraction candidates for the cows
that calved with a contraction patch on (6263, 6269: legacy device; 3194: new
6-s device). Each row is scaled to that cow's own rate, because the devices,
sampling rates and detectors differ and absolute counts are not comparable.

Run from backend/:
    python scripts/build_calving_contraction_comparison.py
"""

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
PROC = ROOT / "data" / "processed"
OUT = PROC / "calving_contraction_comparison"
WINDOW = (-96, 6)
CALVING_LOCAL = {"6263": "2026-06-26 03:54", "6269": "2026-07-04 01:41", "3194": "2026-10-11 00:39"}


def legacy(cow: str) -> pd.DataFrame:
    d = pd.read_csv(PROC / f"cow_{cow}" / f"cow_{cow}_contractions_10min_summary.csv", parse_dates=["timestamp"])
    return pd.DataFrame({
        "bin_local": d["timestamp"],
        "valid": d["has_contraction_samples"].astype(bool),
        "clean": d["clean_candidate_peak_count"],
    })


def new_device(cow: str, patch: str) -> pd.DataFrame:
    d = pd.read_csv(PROC / f"cow_{cow}" / "patch_analysis" / f"cow_{cow}_{patch}_10min_summary.csv")
    local = pd.to_datetime(d["bin_start_local"], utc=True).dt.tz_convert("America/Detroit").dt.tz_localize(None)
    return pd.DataFrame({"bin_local": local, "valid": d["valid_strain_samples"] >= 25, "clean": d["clean_candidates"]})


def hourly(d: pd.DataFrame, calving: str) -> pd.DataFrame:
    d = d.copy()
    d["rel_h"] = np.floor((d["bin_local"] - pd.Timestamp(calving)).dt.total_seconds() / 3600).astype(int)
    d = d[d["rel_h"].between(WINDOW[0], WINDOW[1] - 1)]
    g = d.groupby("rel_h").agg(valid_bins=("valid", "sum"), clean=("clean", lambda x: x[d.loc[x.index, "valid"]].sum()))
    g = g.reindex(range(*WINDOW))
    g["clean_per_hour"] = (g["clean"] / (g["valid_bins"] / 6)).where(g["valid_bins"] >= 2)
    return g


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    rows = {
        "6263 (legacy device)": hourly(legacy("6263"), CALVING_LOCAL["6263"]),
        "6269 (legacy device)": hourly(legacy("6269"), CALVING_LOCAL["6269"]),
        "3194 patch 1 (6-s device)": hourly(new_device("3194", "patch_01"), CALVING_LOCAL["3194"]),
        "3194 patch 2 (6-s device; 76% saturated)": hourly(new_device("3194", "patch_02"), CALVING_LOCAL["3194"]),
    }
    table = pd.concat({k: v for k, v in rows.items()}, names=["cow", "hours_relative_to_calving"]).reset_index()
    table.to_csv(OUT / "calving_aligned_clean_candidates_by_cow.csv", index=False)

    summary = {}
    fig, axes = plt.subplots(len(rows), 1, figsize=(14, 2.2 * len(rows)), sharex=True)
    for ax, (label, g) in zip(axes, rows.items()):
        x = np.arange(*WINDOW) + 0.5
        rate = g["clean_per_hour"].to_numpy(float)
        ref = np.nanmean(rate[(x < -6)])
        ax.bar(x, rate, width=0.9, color="#255C3B")
        ax.bar(x[np.isnan(rate)], np.full(np.isnan(rate).sum(), 1), width=0.9, bottom=0,
               color="none", edgecolor="#DDDDDD", hatch="///", lw=0, transform=ax.get_xaxis_transform())
        ax.axhline(ref, color="#8B5A2B", ls=":", lw=1.2)
        ax.axvline(0, color="#B22222", ls="--", lw=1.4)
        ax.axvspan(-6, 0, color="#F2C14E", alpha=0.2, lw=0)
        final = np.nanmean(rate[(x >= -6) & (x < 0)])
        valid_final = int(np.isfinite(rate[(x >= -6) & (x < 0)]).sum())
        ax.set_title(f"Cow {label}: final 6 h {final:.2f}/h vs {ref:.2f}/h earlier (dotted); "
                     f"{valid_final}/6 final hours recorded", fontsize=9, loc="left")
        ax.set_ylabel("Clean / h")
        for side in ["top", "right"]:
            ax.spines[side].set_visible(False)
        summary[label] = {"earlier_rate_per_h": round(float(ref), 3), "final_6h_rate_per_h": round(float(final), 3) if np.isfinite(final) else None,
                          "final_6h_hours_recorded": valid_final, "ratio": round(float(final / ref), 2) if ref and np.isfinite(final) else None}
    axes[-1].set_xlabel("Hours relative to recorded calving (hatched = no usable recording; shaded = final 6 h)")
    axes[-1].set_xticks(range(WINDOW[0], WINDOW[1] + 1, 12))
    fig.suptitle("Clean contraction candidates aligned to calving. Rows use their own y-scale: devices and detectors differ, so compare the shape, not the counts.", fontsize=10)
    fig.tight_layout()
    fig.savefig(OUT / "calving_aligned_clean_candidates_three_cows.png", dpi=200)
    fig.savefig(OUT / "calving_aligned_clean_candidates_three_cows.pdf")
    plt.close(fig)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
