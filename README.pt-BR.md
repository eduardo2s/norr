<p align="center">
  <img src="assets/norr-icon.png" alt="Norr — Dê norte aos seus dados" width="108" />
</p>

<h1 align="center">Norr</h1>

<p align="center">
  <strong>Dê norte aos seus dados.</strong><br />
  O ESLint + Lighthouse local-first para seus arquivos de dados — construído com <strong>Polars</strong>, <strong>DuckDB</strong> e <strong>MCP</strong>.
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>Português (BR)</strong>
</p>

<p align="center">
  <a href="https://pypi.org/project/norr/"><img src="https://img.shields.io/pypi/v/norr?color=0369a1&label=PyPI" alt="PyPI version" /></a>
  <img src="https://img.shields.io/badge/ODCS-v3.0.2-0284c7" alt="ODCS v3.0.2" />
  <img src="https://img.shields.io/badge/python-3.11%2B-0f172a" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/engine-Polars%20%2B%20DuckDB-16a34a" alt="Polars + DuckDB" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-475569" alt="License MIT" /></a>
</p>

<p align="center">
  <img src="assets/norr-demo.gif" alt="Demonstração do Norr: check, diff e Portal Web local" width="860" />
</p>

---

## Por que o Norr existe?

Recebeu um CSV em `latin-1` com `;`, um Excel bagunçado ou um Parquet de milhões de linhas e precisa saber **agora** se dá para confiar nos dados?

O **Norr** roda **100% offline na sua máquina** (sem nuvem, sem telemetria, sem enviar CPFs ou planilhas financeiras para terceiros) e entrega em milissegundos:

| Recurso | O que resolve na prática |
| :--- | :--- |
| **Padrão Aberto ODCS v3.0.2** | Importação e exportação bidirecional no Open Data Contract Standard (`--format odcs`, `norr export-odcs`) — zero lock-in. |
| **Nota de Saúde (0–100)** | Score volumétrico em 4 pilares (*Schema*, *Completude*, *Regras de Negócio* e *LGPD / PII*), separando *Modo Profiling* de *Contrato Formal*. |
| **Leitor "Caos BR" + Multi-formato** | Detecta `;`, `latin-1`/`cp1252`, decimais BR (`1.250,90`), datas `dd/mm/yyyy` e timestamps ISO, sentinelas (`ERROR`/`UNKNOWN`), NDJSON, Excel multi-aba, globs Parquet e URLs. |
| **Quarentena + Regras Cross-Column** | Separa `validos.csv` e `quarentena_erros.csv`, aplicando regras declarativas entre colunas (ex.: `data_alta >= data_internacao`). |
| **Diff de Contrato & CI/CD JSON** | `norr diff` e `norr check --format json` com exit codes padronizados para GitHub Actions e pipelines. |
| **DuckDB Sandbox + MCP Bilíngue** | SQL DuckDB somente leitura + servidor MCP local com **pseudonimização determinística** de PII/LGPD (PT-BR + EN). |
| **Portal Web Local (`norr ui`)** | Arraste 1 arquivo (até 100 MB) no navegador, veja a Nota de Saúde, exporte ODCS v3 e baixe CSV Limpo, Quarentena e Dossiê HTML. |

> **Benchmarks reais (Kaggle/TLC):** **5.972.150 linhas** (NYC Yellow Taxi via glob Parquet) auditadas com ODCS v3.0.2 + regra cross-column em **108,7 ms** (engine) · **112.650 linhas** (Olist E-Commerce) validadas em **17,2 ms** com **0 falsos positivos** em FKs.

---

## Instalação rápida

Requer Python 3.11+. Recomendamos instalar via [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
# Instalar o uv (caso ainda não tenha)
# Linux / macOS: curl -LsSf https://astral.sh/uv/install.sh | sh
# Windows (PowerShell): winget install --id=astral-sh.uv -e

# Recomendado (via uv)
uv tool install norr

# Ou via pip
pip install norr
```

---

## Uso em 15 segundos

### 1. Portal Web local (arrastar e soltar)
```bash
norr ui
```
Abra `http://127.0.0.1:8000`, arraste qualquer CSV, Excel ou Parquet e receba a **Nota de Saúde**, downloads de quarentena e o Dossiê HTML na hora.

### 2. CLI (para terminal e CI/CD)
```bash
# Inferir contrato ODCS v3.0.2 (ou Norr nativo) + detectar PII/LGPD e timestamps automaticamente
norr init vendas_base.csv --format odcs -o vendas.odcs.yaml

# Validar globs Parquet ou CSV em CI/CD com saída JSON + exit code
norr check "dados/yellow_2024_*.parquet" -c vendas.odcs.yaml --format json

# Validar novo lote + separar quarentena + gerar dossiê HTML executivo
norr check vendas_lote.csv \
  -c vendas.odcs.yaml \
  --quarantine-dir out/ \
  --html dossie.html

# Comparar seu contrato declarado (Norr ou ODCS) contra a realidade dos dados
norr diff vendas_lote.csv -c seu_contrato.yaml --format json

# Consultar com DuckDB (a tabela SQL se chama 'data'; máscara LGPD ativa por padrão)
norr ask vendas_base.csv "SELECT regiao, COUNT(*) AS pedidos, ROUND(SUM(valor_total), 2) AS total FROM data GROUP BY 1 ORDER BY 3 DESC"
```

### 3. Servidor MCP local para agentes de IA
```bash
norr mcp dados.csv -c contrato.yaml
```
Expõe 4 tools governadas via JSON-RPC (`stdio`): `get_contract`, `diff_contract`, `validate_file` e `query_duckdb` — sempre em sandbox DuckDB sem acesso externo a disco/rede e com pseudonimização LGPD preservando `GROUP BY` e `COUNT(DISTINCT)`.

---

## Desenvolvimento local

Requer [uv](https://docs.astral.sh/uv/getting-started/installation/) (`curl -LsSf https://astral.sh/uv/install.sh | sh` no Linux/macOS, ou `winget install --id=astral-sh.uv -e` no Windows).

```bash
git clone https://github.com/eduardo2s/norr.git
cd norr
uv sync --python 3.12 --extra dev
uv run python examples/fetch_public_demos.py
uv run pytest -v

# Subir o Portal Web local (abra http://127.0.0.1:8000 no navegador)
uv run norr ui

# Ou rodar a CLI direto pelo ambiente local
uv run norr --help
```

---

## Licença

Distribuído sob a licença **MIT**. Veja [LICENSE](LICENSE).
