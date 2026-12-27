<p align="center">
  <img src="assets/norr-icon.png" alt="Norr — Give your data a true north" width="108" />
</p>

<h1 align="center">Norr</h1>

<p align="center">
  <strong>Give your data a true north.</strong><br />
  The local-first ESLint + Lighthouse for your data files — built with <strong>Polars</strong>, <strong>DuckDB</strong>, and <strong>MCP</strong>.
</p>

<p align="center">
  <strong>English</strong> · <a href="README.pt-BR.md">Português (BR)</a>
</p>

<p align="center">
  <a href="https://pypi.org/project/norr/"><img src="https://img.shields.io/pypi/v/norr?color=0369a1&label=PyPI" alt="PyPI version" /></a>
  <img src="https://img.shields.io/badge/ODCS-v3.0.2-0284c7" alt="ODCS v3.0.2" />
  <img src="https://img.shields.io/badge/python-3.11%2B-0f172a" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/engine-Polars%20%2B%20DuckDB-16a34a" alt="Polars + DuckDB" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-475569" alt="License MIT" /></a>
</p>

<p align="center">
  <img src="assets/norr-demo-en.gif" alt="Norr demo: ODCS v3 check, contract diff, and local Web Portal" width="860" />
</p>

---

## Why Norr?

Got a messy CSV (`;`, `latin-1`, comma decimals), a broken Excel sheet, or a multi-million-row Parquet file and need to know **right now** if you can trust it?

**Norr** runs **100% offline on your machine** (no cloud uploads, no telemetry, no leaking PII to third-party SaaS) and delivers in milliseconds:

| Feature | What it solves |
| :--- | :--- |
| **ODCS v3.0.2 Interop** | Bidirectional import/export with the Open Data Contract Standard (`--format odcs`, `norr export-odcs`) — zero vendor lock-in. |
| **Data Health Score (0–100)** | Volumetric score across 4 pillars (*Schema*, *Completeness*, *Business Rules*, and *PII / Privacy Guard*), separating single-file *Profiling* from *Formal Contracts*. |
| **Messy Real-World Reader** | Auto-detects `;` separators, `latin-1`/`cp1252`, comma decimals (`1.250,90`), `dd/mm/yyyy` & ISO timestamps, dirty sentinels (`ERROR`/`UNKNOWN`), NDJSON, Excel multi-sheet, Parquet globs, and public URLs. |
| **Instant Quarantine & Cross-Column** | Splits batches into `validos.csv` and `quarentena_erros.csv`, enforcing declarative cross-column SQL rules (e.g. `dropoff >= pickup`). |
| **Contract Diff & CI/CD JSON** | `norr diff` and `norr check --format json` with strict exit codes for GitHub Actions and pipelines. |
| **DuckDB Sandbox + Bilingual PII MCP** | Read-only DuckDB SQL + local MCP server with **deterministic session pseudonymization** for EN + PT-BR PII & sensitive health columns. |
| **Local Web Portal (`norr ui`)** | Drop 1 file (up to 100 MB) in the browser, see your Data Health Score, export ODCS v3, and download clean CSV, quarantine, and a self-contained HTML Dossier. |

> **Real-world benchmarks:** **5,972,150 rows** (NYC Yellow Taxi Parquet glob) audited with ODCS v3.0.2 + cross-column rules in **108.7 ms** (engine) · **112,650 rows** (Kaggle Olist E-Commerce) validated in **17.2 ms** with **0 false positives** on foreign keys.

---

## Quick install

Requires Python 3.11+. We recommend installing via [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
# Install uv (if you don't have it yet)
# Linux / macOS: curl -LsSf https://astral.sh/uv/install.sh | sh
# Windows (PowerShell): winget install --id=astral-sh.uv -e

# Recommended (via uv)
uv tool install norr

# Or via pip
pip install norr
```

---

## 15-second quickstart

### 1. Local Web Portal (drag & drop)
```bash
norr ui
```
Open `http://127.0.0.1:8000`, drop any CSV, Excel, or Parquet file, and get an instant **Data Health Score**, quarantine downloads, and executive HTML report.

### 2. CLI (terminal & CI/CD)
```bash
# Infer an ODCS v3.0.2 (or native Norr) contract + auto-detect bilingual PII and timestamps
norr init sales_base.csv --format odcs -o sales.odcs.yaml

# Validate Parquet globs or CSVs in CI/CD with JSON output + exit code
norr check "data/yellow_2024_*.parquet" -c sales.odcs.yaml --format json

# Validate batch + export quarantine + generate self-contained HTML report
norr check sales_batch.csv \
  -c sales.odcs.yaml \
  --quarantine-dir out/ \
  --html report.html

# Compare your declared YAML/ODCS contract against real data
norr diff sales_batch.csv -c your_contract.yaml --format json

# Query locally with DuckDB (table name is always 'data', PII masking ON by default)
norr ask sales_base.csv "SELECT region, COUNT(*) AS orders, ROUND(SUM(total_amount), 2) AS revenue FROM data GROUP BY 1 ORDER BY 3 DESC"
```

### 3. Local MCP Server for AI agents
```bash
norr mcp data.csv -c contract.yaml
```
Exposes 4 governed JSON-RPC tools over `stdio`: `get_contract`, `diff_contract`, `validate_file`, and `query_duckdb` — locked inside a read-only DuckDB sandbox (`enable_external_access = false`) with deterministic PII pseudonymization that preserves `GROUP BY` and `COUNT(DISTINCT)`.

---

## Local development

Requires [uv](https://docs.astral.sh/uv/getting-started/installation/) (`curl -LsSf https://astral.sh/uv/install.sh | sh` on Linux/macOS, or `winget install --id=astral-sh.uv -e` on Windows).

```bash
git clone https://github.com/eduardo2s/norr.git
cd norr
uv sync --python 3.12 --extra dev
uv run python examples/fetch_public_demos.py
uv run pytest -v

# Start the local Web Portal (open http://127.0.0.1:8000)
uv run norr ui

# Or run the CLI directly from the local environment
uv run norr --help
```

---

## License

Released under the **MIT License**. See [LICENSE](LICENSE).
