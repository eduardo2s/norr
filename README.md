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
  <img src="https://img.shields.io/badge/python-3.11%2B-0f172a" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/engine-Polars%20%2B%20DuckDB-16a34a" alt="Polars + DuckDB" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-475569" alt="License MIT" /></a>
</p>

<p align="center">
  <img src="assets/norr-demo.gif" alt="Norr demo: check, diff, and local Web Portal" width="860" />
</p>

---

## Why Norr?

Got a messy CSV (`;`, `latin-1`, comma decimals), a broken Excel sheet, or a multi-million-row Parquet file and need to know **right now** if you can trust it?

**Norr** runs **100% offline on your machine** (no cloud uploads, no telemetry, no leaking PII to third-party SaaS) and delivers in milliseconds:

| Feature | What it solves |
| :--- | :--- |
| **Data Health Score (0–100)** | Transparent score across 4 pillars (*Schema*, *Completeness*, *Business Rules*, and *PII / Privacy Guard*). |
| **Messy Real-World Reader** | Auto-detects `;` separators, `latin-1`/`cp1252` encodings, comma decimals (`1.250,90`), `dd/mm/yyyy` dates, Excel, Parquet, JSON, and public URLs. |
| **Instant Quarantine** | Splits batches into `validos.csv` (clean & ready) and `quarentena_erros.csv` (with exact row-level failure reasons). |
| **Contract Diff (`norr diff`)** | Compares your declared YAML contract against real data — catches shadow columns, type breaks, and undocumented PII/sensitive fields. |
| **DuckDB Sandbox + Safe MCP** | Query via read-only DuckDB SQL or connect AI agents (Claude, Cursor, Antigravity) with **deterministic session pseudonymization** of PII & sensitive columns. |
| **Local Web Portal (`norr ui`)** | Drop 1 file in the browser, see your Data Health Score instantly, and download clean CSV, quarantine, and a self-contained HTML Dossier. |

> **Local benchmark:** `3,007,526 rows` (NYC Yellow Taxi Parquet, 49 MB) validated + split into quarantine in **31.9 ms** locally with Polars + DuckDB.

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
# Infer YAML contract + detect PII/sensitive fields and date formats
norr init sales_base.csv -o sales.contract.yaml

# Validate new batch + export quarantine + generate self-contained HTML report
norr check sales_batch.csv \
  -c sales.contract.yaml \
  --quarantine-dir out/ \
  --html report.html

# Compare your declared YAML contract against real data
norr diff sales_batch.csv -c your_contract.yaml

# Query locally with DuckDB (read-only sandbox + PII masking ON by default)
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
