"""Slide 7 figure: the two measurements recorded on cow 6263, on one timeline.

Sources (Cow-Uterine-Contractions-Analysis/data/processed/cow_6263/)
  cow_6263_merged_10min_overlap_only.csv  10-min bolus temperature + strain
  cow_6263_contraction_events.csv         peak-level events and their labels

Calving time is derived from the clean-candidate cluster: the nine accepted
events run from 1 h 51 min to 2 h 09 min before recorded calving, which places
calving at 2026-06-26 03:54.
"""
from pathlib import Path
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / 'data' / 'processed' / 'cow_6263'
import sys
WIDE = '--wide' in sys.argv
OUT = ROOT / 'MTRAC' / 'Figures' / ('cow_6263_two_sensors_one_timeline_wide.png' if WIDE
              else 'cow_6263_two_sensors_one_timeline.png')
FS = (8.0, 6.3) if WIDE else (5.6, 6.1)
SZ = 1.25 if WIDE else 1.0

CALVING = pd.Timestamp('2026-06-26 03:54')
T0, T1 = pd.Timestamp('2026-06-25 00:00'), pd.Timestamp('2026-06-26 08:10')
GREEN, RED, BLUE = '#1F5B3A', '#C0392B', '#2C6E9B'

m = pd.read_csv(SRC / 'cow_6263_merged_10min_overlap_only.csv',
                parse_dates=['timestamp'])
m = m[(m.timestamp >= T0) & (m.timestamp <= T1)]

ev = pd.read_csv(SRC / 'cow_6263_contraction_events.csv', parse_dates=['peak_time'])
cand = ev[(ev.event_label == 'candidate_contraction')
          & (ev.peak_time >= T0) & (ev.peak_time <= T1)]

fig, (a0, a1) = plt.subplots(2, 1, figsize=FS, sharex=True,
                             gridspec_kw=dict(height_ratios=[1, 1.15], hspace=0.14))

a0.plot(m.timestamp, m.temperature_for_analysis, color=GREEN, lw=1.4)
a0.set_ylabel('Bolus temperature (°C)', fontsize=10 * SZ)
a0.set_title('Sensor 1 — SmaXtec bolus', fontsize=11 * SZ, color=GREEN, loc='left')

a1.plot(m.timestamp, m.strain_range, color=BLUE, lw=1.0)
a1.set_ylabel('Contraction strain (10-min range)', fontsize=10 * SZ)
a1.set_title('Sensor 2 — contraction strain belt', fontsize=11 * SZ, color=BLUE,
             loc='left')

CL0, CL1 = CALVING - pd.Timedelta('2h15m'), CALVING - pd.Timedelta('1h45m')
cluster = cand[(cand.peak_time >= CL0) & (cand.peak_time <= CL1)]
other = cand[~cand.index.isin(cluster.index)]

for t in other.peak_time:
    a1.axvline(t, color='#BBBBBB', lw=0.9, zorder=0)
a1.axvspan(CL0, CL1, color=RED, alpha=0.18, zorder=0)
for t in cluster.peak_time:
    a1.axvline(t, color=RED, lw=1.0, alpha=0.9, zorder=1)

lo, hi = a1.get_ylim()
a1.annotate('%d clean candidates,\n1 h 51 min – 2 h 09 min\nbefore calving'
            % len(cluster),
            xy=(CL0, hi * 0.88),
            xytext=(pd.Timestamp('2026-06-25 01:30'), hi * 1.05),
            fontsize=9 * SZ, color=RED, ha='left', va='top', fontweight='bold',
            arrowprops=dict(arrowstyle='->', color=RED, lw=1.3))

for ax in (a0, a1):
    ax.axvline(CALVING, color=RED, ls='--', lw=1.8, zorder=5)
    ax.spines[['top', 'right']].set_visible(False)
    ax.tick_params(labelsize=9 * SZ)
    ax.set_xlim(T0, T1)
a0.annotate('calving', xy=(CALVING, a0.get_ylim()[1]), xytext=(-4, -2),
            textcoords='offset points', ha='right', va='top',
            fontsize=9.5 * SZ, color=RED, fontweight='bold')

a1.xaxis.set_major_locator(mdates.HourLocator(interval=6 if WIDE else 8))
a1.xaxis.set_major_formatter(mdates.DateFormatter('%b %d\n%H:%M'))
a1.set_xlabel('')

fig.suptitle('Cow 6263 — two sensors on the same animal',
             fontsize=12 * SZ, y=0.978)
fig.text(0.5, 0.012,
         'Single animal. Red = clean candidates in the cluster, grey = other clean\n'
         'candidates. Candidate events cannot confirm the Ferguson reflex.',
         ha='center', va='bottom', fontsize=8 * SZ, color='#555555')
fig.subplots_adjust(left=0.115 if WIDE else 0.155, right=0.98,
                    top=0.905, bottom=0.145 if WIDE else 0.15)
OUT.parent.mkdir(parents=True, exist_ok=True)
fig.savefig(OUT, dpi=220)
print('wrote', OUT, 'candidates in window:', len(cand))
