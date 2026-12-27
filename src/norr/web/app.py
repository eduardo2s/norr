"""FastAPI backend seguro para o portal web local do Norr (thread-safe, SSRF-safe, upload limitado)."""

from __future__ import annotations

import io
import logging
import os
import threading
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import yaml
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from norr import __version__

from norr.core import (
    SUPPORTED_EXTENSIONS,
    ask_dataset,
    audit_single_file,
    diff_contracts,
    dump_contract_yaml,
    infer_contract,
    list_excel_sheets,
    load_dataframe,
    load_dataframe_bytes,
    load_dataframe_from_url,
    mask_pii_dataframe,
    parse_contract_yaml,
    quarantine_dataframe,
    render_html_report,
    to_odcs,
    validate_dataframe,
)

logger = logging.getLogger("norr.web")
TEMPLATE_PATH = Path(__file__).parent / "templates" / "index.html"
STATIC_DIR = Path(__file__).parent / "static"
PROJECT_ROOT = Path(__file__).resolve().parents[3]
MOCK_DIR = PROJECT_ROOT / "examples" / "data"
MAX_UPLOAD_BYTES = int(os.getenv("NORR_MAX_UPLOAD_MB", "100")) * 1024 * 1024

SITE_DIR = PROJECT_ROOT / "site"
app = FastAPI(title="Norr — Portal Local de Contratos de Dados", version=__version__)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
if (SITE_DIR / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(SITE_DIR / "assets")), name="site-assets")


@app.middleware("http")
async def add_security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


STATE_LOCK = threading.RLock()
STATE: dict[str, Any] = {
    "baseline_name": None,
    "baseline_df": None,
    "business_goal": "",
    "inferred_contract": None,
    "contract": None,
    "contract_yaml": "",
    "contract_diff": None,
    "last_batch_name": None,
    "last_batch_df": None,
    "last_report": None,
    "valid_df": None,
    "quarantine_df": None,
    "safe_baseline_df": None,
    "safe_batch_df": None,
}

DEMO_PRESETS: dict[str, dict[str, str]] = {
    "datasus": {
        "base": "datasus_sih_base.csv",
        "bad": "datasus_sih_lote_ruim.csv",
        "name": "datasus_sih_sus",
        "goal": "Validar remessas mensais de internações SIH/SUS (latin-1, ';', decimais BR), isolar AIHs inválidas em quarentena e proteger CPFs (LGPD).",
    },
    "brasilapi": {
        "base": "brasilapi_bancos_base.csv",
        "bad": "brasilapi_bancos_lote_ruim.csv",
        "name": "brasilapi_bancos",
        "goal": "Garantir integridade do cadastro oficial de bancos (BrasilAPI) prevenindo ISPBs duplicados, códigos negativos e schema drift.",
    },
    "vendas": {
        "base": "vendas_base.csv",
        "bad": "vendas_lote_ruim.csv",
        "name": "vendas_ecommerce",
        "goal": "Auditar lotes de pedidos antes do fechamento financeiro, bloqueando valores negativos, regiões inválidas e duplicidades.",
    },
}


async def _read_upload_limited(file: UploadFile, max_bytes: int = MAX_UPLOAD_BYTES) -> tuple[bytes, str]:
    filename = Path(file.filename or "dataset.csv").name
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Formato '{ext}' não suportado. Use: {', '.join(sorted(SUPPORTED_EXTENSIONS))}",
        )

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Arquivo excede o limite de {max_bytes // (1024 * 1024)} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks), filename


def _sanitize_csv_formulas(df: pl.DataFrame) -> pl.DataFrame:
    """Serializa tipos complexos (List/Struct) e previne CSV Formula Injection no Excel/LibreOffice."""
    exprs: list[pl.Expr] = []
    for col_name, dtype in zip(df.columns, df.dtypes):
        if isinstance(dtype, (pl.List, pl.Struct, pl.Array)):
            exprs.append(pl.col(col_name).cast(pl.String).alias(col_name))
        elif dtype in (pl.String, pl.Utf8):
            exprs.append(
                pl.when(pl.col(col_name).str.contains(r"^[=+\-@\t\r]"))
                .then(pl.lit("'") + pl.col(col_name))
                .otherwise(pl.col(col_name))
                .alias(col_name)
            )
        else:
            exprs.append(pl.col(col_name))
    return df.select(exprs)


class AskRequest(BaseModel):
    question: str
    target: str = "baseline"
    mask_pii: bool = True


class ContractUpdateRequest(BaseModel):
    yaml_text: str


class InitUrlRequest(BaseModel):
    url: str
    owner: str = "data-team"
    business_goal: str = ""


class GoalUpdateRequest(BaseModel):
    business_goal: str


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(TEMPLATE_PATH.read_text(encoding="utf-8"))


@app.get("/landing", response_class=HTMLResponse)
def landing_preview() -> HTMLResponse:
    landing_file = SITE_DIR / "index.html"
    if not landing_file.exists():
        raise HTTPException(status_code=404, detail="Landing page não encontrada.")
    return HTMLResponse(landing_file.read_text(encoding="utf-8"))


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.post("/api/goal")
def update_goal(payload: GoalUpdateRequest) -> dict[str, str]:
    with STATE_LOCK:
        STATE["business_goal"] = payload.business_goal.strip()
        return {"status": "ok", "business_goal": STATE["business_goal"]}


@app.post("/api/load-demo")
@app.post("/api/load-demo/{preset}")
def load_demo(preset: str = "datasus") -> JSONResponse:
    """Carrega um dos datasets de demonstração (datasus, brasilapi ou vendas)."""
    cfg = DEMO_PRESETS.get(preset, DEMO_PRESETS["datasus"])
    base_file = MOCK_DIR / cfg["base"]
    bad_file = MOCK_DIR / cfg["bad"]
    if not base_file.exists() or not bad_file.exists():
        raise HTTPException(
            status_code=404,
            detail="Demos não encontrados. Rode: uv run python examples/fetch_public_demos.py",
        )

    base_df = load_dataframe(base_file)
    contract = infer_contract(base_df, dataset_name=cfg["name"])
    contract_yaml = dump_contract_yaml(contract)

    bad_df = load_dataframe(bad_file)
    valid_df, quarantine_df = quarantine_dataframe(bad_df, contract)
    report = validate_dataframe(bad_df, contract, mask_pii_samples=True, quarantine_rows=quarantine_df.height)

    with STATE_LOCK:
        STATE.update(
            {
                "baseline_name": base_file.name,
                "baseline_df": base_df,
                "business_goal": cfg["goal"],
                "inferred_contract": contract,
                "contract": contract,
                "contract_yaml": contract_yaml,
                "contract_diff": None,
                "last_batch_name": bad_file.name,
                "last_batch_df": bad_df,
                "last_report": report,
                "valid_df": valid_df,
                "quarantine_df": quarantine_df,
            }
        )

    return JSONResponse(
        jsonable_encoder(
            {
                "preset": preset,
                "baseline_name": base_file.name,
                "business_goal": cfg["goal"],
                "rows": base_df.height,
                "columns": base_df.width,
                "contract": contract,
                "contract_yaml": contract_yaml,
                "batch_name": bad_file.name,
                "report": report,
                "quarantine": {
                    "valid_rows": valid_df.height,
                    "quarantine_rows": quarantine_df.height,
                },
            }
        )
    )


@app.post("/api/excel-sheets")
async def api_excel_sheets(file: UploadFile = File(...)) -> JSONResponse:
    """Lista os nomes das abas de um arquivo Excel (.xlsx) antes de carregar."""
    content, filename = await _read_upload_limited(file)
    if Path(filename).suffix.lower() != ".xlsx":
        raise HTTPException(status_code=400, detail="Envie um arquivo .xlsx para listar abas.")
    try:
        sheets = list_excel_sheets(content)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Não foi possível ler abas do Excel: {exc}") from exc
    return JSONResponse({"filename": filename, "sheets": sheets})


@app.get("/api/contract/odcs.yaml")
def download_odcs_contract() -> Response:
    """Exporta o contrato ativo no padrão aberto ODCS v3.0.2."""
    with STATE_LOCK:
        contract = STATE["contract"]
    if contract is None:
        raise HTTPException(status_code=404, detail="Carregue um dataset/contrato primeiro.")
    odcs_yaml = dump_contract_yaml(to_odcs(contract))
    return Response(
        content=odcs_yaml,
        media_type="text/yaml; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="norr_contract_odcs.yaml"'},
    )


@app.post("/api/init")
async def api_init(
    file: UploadFile = File(...),
    owner: str = Form("data-team"),
    business_goal: str = Form(""),
    sheet_name: str | None = Form(None),
) -> JSONResponse:
    """Recebe arquivo local (CSV Caos BR, Parquet, JSON/NDJSON ou Excel) e infere o contrato."""
    content, filename = await _read_upload_limited(file)
    try:
        df = load_dataframe_bytes(content, filename, sheet_name=sheet_name or None)
        contract = infer_contract(df, dataset_name=Path(filename).stem, owner=owner)
        contract_yaml = dump_contract_yaml(contract)
        single_report, valid_df, quarantine_df = audit_single_file(df, contract)
    except (ValueError, pl.exceptions.PolarsError) as exc:
        raise HTTPException(status_code=400, detail=f"Falha ao processar arquivo: {exc}") from exc

    with STATE_LOCK:
        STATE.update(
            {
                "baseline_name": filename,
                "baseline_df": df,
                "business_goal": business_goal.strip(),
                "inferred_contract": contract,
                "contract": contract,
                "contract_yaml": contract_yaml,
                "contract_diff": None,
                "last_batch_name": filename,
                "last_batch_df": df,
                "last_report": single_report,
                "valid_df": valid_df,
                "quarantine_df": quarantine_df,
                "safe_baseline_df": None,
                "safe_batch_df": None,
            }
        )

    return JSONResponse(
        jsonable_encoder(
            {
                "baseline_name": filename,
                "business_goal": business_goal.strip(),
                "rows": df.height,
                "columns": df.width,
                "contract": contract,
                "contract_yaml": contract_yaml,
                "batch_name": filename,
                "report": single_report,
                "quarantine": {
                    "valid_rows": valid_df.height,
                    "quarantine_rows": quarantine_df.height,
                },
            }
        )
    )


@app.post("/api/init-url")
def api_init_url(payload: InitUrlRequest) -> JSONResponse:
    """Carrega dataset exclusivamente de uma URL HTTP/HTTPS pública (com proteção SSRF)."""
    try:
        df = load_dataframe_from_url(payload.url)
        slug = payload.url.rstrip("/").split("/")[-1] or "remote_dataset"
        contract = infer_contract(df, dataset_name=slug, owner=payload.owner)
        contract_yaml = dump_contract_yaml(contract)
        single_report, valid_df, quarantine_df = audit_single_file(df, contract)
    except (ValueError, pl.exceptions.PolarsError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Erro inesperado ao carregar URL remota")
        raise HTTPException(status_code=502, detail="Não foi possível baixar ou interpretar a URL informada.") from exc

    with STATE_LOCK:
        STATE.update(
            {
                "baseline_name": payload.url,
                "baseline_df": df,
                "business_goal": payload.business_goal.strip(),
                "inferred_contract": contract,
                "contract": contract,
                "contract_yaml": contract_yaml,
                "contract_diff": None,
                "last_batch_name": payload.url,
                "last_batch_df": df,
                "last_report": single_report,
                "valid_df": valid_df,
                "quarantine_df": quarantine_df,
            }
        )

    return JSONResponse(
        jsonable_encoder(
            {
                "baseline_name": payload.url,
                "business_goal": payload.business_goal.strip(),
                "rows": df.height,
                "columns": df.width,
                "contract": contract,
                "contract_yaml": contract_yaml,
                "batch_name": payload.url,
                "report": single_report,
                "quarantine": {
                    "valid_rows": valid_df.height,
                    "quarantine_rows": quarantine_df.height,
                },
            }
        )
    )


def _revalidate_batch_locked(contract: dict[str, Any]) -> None:
    """Mantém last_report/valid_df/quarantine_df sincronizados ao trocar o contrato ativo."""
    batch_df = STATE["last_batch_df"]
    if batch_df is not None:
        valid_df, q_df = quarantine_dataframe(batch_df, contract)
        STATE["last_report"] = validate_dataframe(batch_df, contract, mask_pii_samples=True, quarantine_rows=q_df.height)
        STATE["valid_df"] = valid_df
        STATE["quarantine_df"] = q_df
    else:
        STATE["last_report"] = None
        STATE["valid_df"] = None
        STATE["quarantine_df"] = None


@app.post("/api/contract")
def api_update_contract(payload: ContractUpdateRequest) -> JSONResponse:
    """Atualiza o contrato YAML e calcula o Diff contra o contrato inferido pelo Norr."""
    try:
        parsed = parse_contract_yaml(payload.yaml_text)
    except (ValueError, yaml.YAMLError) as exc:
        raise HTTPException(status_code=400, detail=f"YAML inválido: {exc}") from exc

    with STATE_LOCK:
        STATE["contract"] = parsed
        STATE["contract_yaml"] = payload.yaml_text
        inferred = STATE["inferred_contract"]
        diff_res = diff_contracts(parsed, inferred, df=STATE["baseline_df"]) if inferred is not None else None
        STATE["contract_diff"] = diff_res
        _revalidate_batch_locked(parsed)
    return JSONResponse(jsonable_encoder({"status": "updated", "contract": parsed, "diff": diff_res}))


@app.post("/api/contract/upload")
async def api_upload_contract(file: UploadFile = File(...)) -> JSONResponse:
    """Importa um arquivo YAML de contrato trazido pelo usuário e compara com o que o Norr inferiu."""
    filename = Path(file.filename or "contract.yaml").name
    if Path(filename).suffix.lower() not in {".yaml", ".yml"}:
        raise HTTPException(status_code=400, detail="Envie um arquivo de contrato .yaml ou .yml.")

    raw = await file.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Contrato YAML excede o limite de 2 MB.")

    try:
        yaml_text = raw.decode("utf-8")
        parsed = parse_contract_yaml(yaml_text)
    except (UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
        raise HTTPException(status_code=400, detail=f"Contrato YAML inválido: {exc}") from exc

    with STATE_LOCK:
        STATE["contract"] = parsed
        STATE["contract_yaml"] = yaml_text
        inferred = STATE["inferred_contract"]
        diff_res = diff_contracts(parsed, inferred, df=STATE["baseline_df"]) if inferred is not None else None
        STATE["contract_diff"] = diff_res
        _revalidate_batch_locked(parsed)

    return JSONResponse(
        jsonable_encoder(
            {
                "status": "uploaded",
                "filename": filename,
                "contract": parsed,
                "contract_yaml": yaml_text,
                "diff": diff_res,
            }
        )
    )


@app.post("/api/check")
async def api_check(file: UploadFile = File(...)) -> JSONResponse:
    """Valida um novo lote contra o contrato ativo e gera partições de quarentena."""
    with STATE_LOCK:
        contract = STATE["contract"]
    if contract is None:
        raise HTTPException(status_code=400, detail="Gere ou carregue um contrato base primeiro.")

    content, filename = await _read_upload_limited(file)
    try:
        df = load_dataframe_bytes(content, filename)
        valid_df, quarantine_df = quarantine_dataframe(df, contract)
        report = validate_dataframe(df, contract, mask_pii_samples=True, quarantine_rows=quarantine_df.height)
    except (ValueError, pl.exceptions.PolarsError) as exc:
        raise HTTPException(status_code=400, detail=f"Erro ao validar lote: {exc}") from exc

    with STATE_LOCK:
        STATE["last_batch_name"] = filename
        STATE["last_batch_df"] = df
        STATE["last_report"] = report
        STATE["valid_df"] = valid_df
        STATE["quarantine_df"] = quarantine_df

    return JSONResponse(
        jsonable_encoder(
            {
                "batch_name": filename,
                "report": report,
                "quarantine": {
                    "valid_rows": valid_df.height,
                    "quarantine_rows": quarantine_df.height,
                },
            }
        )
    )


@app.get("/api/quarantine/valid.csv")
def download_valid_csv() -> StreamingResponse:
    with STATE_LOCK:
        valid_df = STATE["valid_df"]
    if valid_df is None:
        raise HTTPException(status_code=404, detail="Valide um lote primeiro para baixar linhas limpas.")
    buf = io.BytesIO()
    _sanitize_csv_formulas(valid_df).write_csv(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="norr_validos.csv"'},
    )


@app.get("/api/quarantine/errors.csv")
def download_errors_csv() -> StreamingResponse:
    with STATE_LOCK:
        quarantine_df = STATE["quarantine_df"]
    if quarantine_df is None:
        raise HTTPException(status_code=404, detail="Valide um lote primeiro para baixar a quarentena.")
    buf = io.BytesIO()
    _sanitize_csv_formulas(quarantine_df).write_csv(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="norr_quarentena_erros.csv"'},
    )


@app.get("/api/report.html", response_class=HTMLResponse)
def download_html_report(inline: bool = Query(False)) -> Response:
    with STATE_LOCK:
        contract = STATE["contract"]
        last_report = STATE["last_report"]
        batch_name = STATE["last_batch_name"]
        business_goal = STATE["business_goal"]
        q_df = STATE["quarantine_df"]
        v_df = STATE["valid_df"]
        c_diff = STATE["contract_diff"]

    if contract is None:
        raise HTTPException(status_code=404, detail="Carregue um dataset/contrato primeiro.")

    html_doc = render_html_report(
        contract=contract,
        report=last_report,
        batch_name=batch_name,
        business_goal=business_goal,
        quarantine_count=q_df.height if q_df is not None else 0,
        valid_count=v_df.height if v_df is not None else None,
        contract_diff=c_diff,
    )
    headers = {} if inline else {"Content-Disposition": 'attachment; filename="norr_dossie_crispdm.html"'}
    return Response(content=html_doc, media_type="text/html; charset=utf-8", headers=headers)


@app.post("/api/ask")
def api_ask(payload: AskRequest) -> JSONResponse:
    """Executa pergunta ou SQL DuckDB sandbox com cache de safe_df (pseudonimização LGPD)."""
    with STATE_LOCK:
        use_batch = payload.target == "batch" and STATE["last_batch_df"] is not None
        df = STATE["last_batch_df"] if use_batch else STATE["baseline_df"]
        contract = STATE["contract"]
        inferred = STATE["inferred_contract"]
        cache_key = "safe_batch_df" if use_batch else "safe_baseline_df"
        cached_safe = STATE.get(cache_key)

    if df is None:
        raise HTTPException(status_code=400, detail="Carregue um dataset primeiro.")

    if payload.mask_pii:
        if cached_safe is None:
            cached_safe = mask_pii_dataframe(df, contract, extra_contract=inferred)
            with STATE_LOCK:
                STATE[cache_key] = cached_safe
        query_df = cached_safe
    else:
        query_df = df

    try:
        result = ask_dataset(query_df, payload.question, contract=contract)
        result["pii_masked"] = payload.mask_pii
    except (ValueError, duckdb.Error) as exc:
        raise HTTPException(status_code=400, detail=f"Consulta inválida: {exc}") from exc
    except Exception as exc:
        logger.exception("Erro ao executar consulta no copiloto")
        raise HTTPException(status_code=500, detail="Erro interno ao processar a consulta.") from exc

    return JSONResponse(jsonable_encoder(result))
