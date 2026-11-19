# Hoffmann Lab Cow Contraction Analysis

Local research application for ingesting cow contraction sensor and bolus data, reviewing suspected strain polarity reversals, and producing quality-controlled exploratory analyses.

## Documentation

- [Repository user guide](docs/Cow_Contraction_Repository_User_Guide.pdf)
- [Detailed analysis report](docs/Cow_Uterine_Contraction_Analysis_Report.pdf)
- Editable Word versions are available in the `docs` folder.

The public repository does not contain raw cow data, processed CSV files, the local database, or generated research results. Collaborators need the matching data package from the laboratory shared folder to reproduce the figures.

## Analysis workflow

1. Upload contraction TXT files and optional bolus Excel data.
2. Review ingestion and timestamp QC.
3. Open **Polarity Review** and screen the cow.
4. Review every flagged continuous section as **Keep**, **Flip**, or **Uncertain**.
5. Use the hourly browser to inspect every recording hour manually.
6. Run **Reviewed Analysis** only after all flagged sections have decisions.
7. View or download regenerated figures and statistical results.

Candidate strain peaks are exploratory and are not confirmed physiological contractions.

## Data organization

```text
data/
  raw/cow_<id>/
    contractions/       immutable uploaded TXT files
    bolus/              immutable uploaded bolus files
  processed/cow_<id>/
    quality_control/    polarity screening, manifest, and saved decisions
    statistics/         day/night and 24-hour rhythm summaries
    figures/            regenerated PNG visualizations
    clocklab_exports/   ClockLab CSV/AWD exports
    *.csv               current compatible analysis datasets
  database/             local SQLite database
```

## Run locally

Terminal 1:

```bash
cd /Users/yashwitha/Documents/GitHub/Cow-Uterine-Contractions-Analysis/backend
source .venv/bin/activate
uvicorn app.main:app --reload
```

Terminal 2:

```bash
cd /Users/yashwitha/Documents/GitHub/Cow-Uterine-Contractions-Analysis/frontend
npm install
npm run dev
```

Open the local address printed by Vite, normally `http://localhost:5173`.

## Verification

```bash
cd /Users/yashwitha/Documents/GitHub/Cow-Uterine-Contractions-Analysis/backend
.venv/bin/python -m pytest tests -q

cd /Users/yashwitha/Documents/GitHub/Cow-Uterine-Contractions-Analysis/frontend
npm run lint
npm run build
```

## Bolus cohort analysis

The multi-cow bolus workflow is separate from the contraction review workflow. It reads the vendor export workbooks and calving-information workbook without changing them, applies the same drink-cycle-corrected temperature definition used for Cows 6263 and 6269, estimates daily rhythmicity, and evaluates calving-aligned temperature changes after controlling for each cow's time-of-day pattern.

```bash
cd backend
source .venv/bin/activate
python scripts/analyze_bolus_cohort.py \
  "/path/to/Bolus data_2026" \
  --output-folder ../data/processed/bolus_cohort_2026
```

Results are written to `data/processed/bolus_cohort_2026/`, including per-cow actograms, cohort figures, cleaned tables, drop metrics, rhythm estimates, and an analysis manifest. Research data and generated results remain excluded from Git.
