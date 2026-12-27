"""Testes de segurança e integridade de dados (baseados na auditoria tripla)."""

from __future__ import annotations

import duckdb
import polars as pl
import pytest
from fastapi.testclient import TestClient

from norr.core import (
    ask_dataset,
    infer_contract,
    load_dataframe_from_url,
    mask_pii_dataframe,
    parse_contract_yaml,
    quarantine_dataframe,
    run_sql,
)
from norr.mcp_server import NorrMCPServer
from norr.web.app import app


def test_duckdb_sandbox_blocks_lfi_copy_pragma_and_multistatement() -> None:
    df = pl.DataFrame({"a": [1, 2, 3]})

    # Multi-statement + COPY
    with pytest.raises(ValueError):
        run_sql(df, "SELECT 1; COPY (SELECT 1) TO '/tmp/should_not_exist.csv'")

    # PRAGMA bloqueado
    with pytest.raises(ValueError):
        run_sql(df, "PRAGMA database_list")

    # External file access (read_text / read_csv_auto) bloqueado pelo DuckDB sandbox
    with pytest.raises(duckdb.Error):
        run_sql(df, "SELECT content FROM read_text('/etc/hostname')")


def test_ssrf_and_local_file_read_blocked_on_api() -> None:
    client = TestClient(app)

    # Tentativa de ler arquivo local via /api/init-url
    r1 = client.post("/api/init-url", json={"url": "/etc/passwd"})
    assert r1.status_code == 400

    # Tentativa de SSRF para localhost e metadata cloud
    for blocked in ("http://127.0.0.1:8000/api/health", "http://169.254.169.254/latest/meta-data/", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            load_dataframe_from_url(blocked)
        resp = client.post("/api/init-url", json={"url": blocked})
        assert resp.status_code == 400

    # Tentativa de ler arquivo local via /api/contract
    r_contract = client.post("/api/contract", json={"yaml_text": "/etc/passwd"})
    assert r_contract.status_code == 400


def test_parse_contract_rejects_malformed_schema() -> None:
    with pytest.raises(ValueError):
        parse_contract_yaml("schema: null")
    with pytest.raises(ValueError):
        parse_contract_yaml("schema:\n  - type: string\n")


def test_lgpd_pseudonymization_preserves_cardinality_and_short_strings() -> None:
    df = pl.DataFrame(
        {
            "email": [f"cliente{i}@exemplo.com.br" for i in range(1, 21)],
            "cpf_curto": ["12", "123", "1234", "123.456.789-01"] * 5,
        }
    )
    contract = {
        "schema": [
            {"name": "email", "type": "string", "pii": "email"},
            {"name": "cpf_curto", "type": "string", "pii": "cpf"},
        ]
    }
    masked = mask_pii_dataframe(df, contract)
    # Preserva cardinalidade de 20 e-mails distintos em vez de colapsar para 1
    assert masked["email"].n_unique() == 20
    assert all(v.endswith("@masked.lgpd") for v in masked["email"].to_list())
    # Strings curtas não ficam em texto plano
    assert "12" not in masked["cpf_curto"].to_list()
    assert "123" not in masked["cpf_curto"].to_list()


def test_quarantine_handles_missing_columns_nan_and_existing_reason_col() -> None:
    contract = {
        "schema": [
            {"name": "id", "type": "integer", "nullable": False, "unique": True},
            {"name": "valor", "type": "float", "nullable": False, "min": 0},
        ]
    }

    # Coluna obrigatória faltando -> 100% vai para quarentena
    df_missing = pl.DataFrame({"id": [1, 2, 3]})
    v1, q1 = quarantine_dataframe(df_missing, contract)
    assert v1.height == 0 and q1.height == 3

    # NaN em float não-nulo + coluna _motivo_erro pré-existente preservada
    df_nan = pl.DataFrame(
        {
            "id": [1, 2],
            "valor": [10.0, float("nan")],
            "_motivo_erro": ["orig1", "orig2"],
        }
    )
    v2, q2 = quarantine_dataframe(df_nan, contract)
    assert v2.height == 1 and q2.height == 1
    assert "_motivo_erro" in v2.columns and v2["_motivo_erro"][0] == "orig1"
    assert "_norr_motivo_erro" in q2.columns


def test_heuristic_sql_quotes_special_column_names() -> None:
    df = pl.DataFrame(
        {
            "Observação / Nota": ["A", "B", "A"],
            "Valor Total (R$)": [10.0, 20.0, 30.0],
            'col"quote': [1, None, 3],
        }
    )
    r1 = ask_dataset(df, "nulos")
    assert r1["total_rows"] == 1

    r2 = ask_dataset(df, "agrupar por observação / nota e valor total (r$)")
    assert r2["total_rows"] == 2


def test_mcp_blocks_path_traversal_and_masks_validate_samples(tmp_path) -> None:
    base_csv = tmp_path / "base.csv"
    bad_csv = tmp_path / "bad.csv"

    pl.DataFrame(
        {
            "num_aih": [f"AIH-{i}" for i in range(1, 11)],
            "cpf_paciente": [f"111.222.333-{10 + i:02d}" for i in range(1, 11)],
        }
    ).write_csv(base_csv)

    pl.DataFrame(
        {
            "num_aih": ["AIH-1", "AIH-1"],
            "cpf_paciente": ["999.888.777-66", "999.888.777-66"],
        }
    ).write_csv(bad_csv)

    server = NorrMCPServer(dataset_path=str(base_csv), mask_pii=True)

    # Path traversal fora de tmp_path bloqueado
    resp_blocked = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "validate_file", "arguments": {"path": "/etc/passwd"}},
        }
    )
    assert resp_blocked is not None and resp_blocked["result"]["isError"] is True

    # Notificação sem id não retorna resposta
    assert server.handle_request({"jsonrpc": "2.0", "method": "notifications/cancelled"}) is None

    # validate_file dentro do diretório permitido mascara PII em samples
    resp_ok = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "validate_file", "arguments": {"path": str(bad_csv)}},
        }
    )
    assert resp_ok is not None and resp_ok["result"]["isError"] is False
    assert "999.888.777-66" not in resp_ok["result"]["content"][0]["text"]


def test_mcp_masks_inferred_pii_even_when_declared_contract_omits_pii(tmp_path) -> None:
    csv_path = tmp_path / "base.csv"
    contract_path = tmp_path / "declared.yaml"

    pl.DataFrame(
        {
            "id": [1, 2],
            "cpf_cliente": ["111.222.333-44", "555.666.777-88"],
        }
    ).write_csv(csv_path)

    # Contrato declarado pelo usuário esqueceu de marcar pii em cpf_cliente
    contract_path.write_text(
        "schema:\n  - name: id\n    type: integer\n  - name: cpf_cliente\n    type: string\n",
        encoding="utf-8",
    )

    server = NorrMCPServer(dataset_path=str(csv_path), contract_path=contract_path, mask_pii=True)
    resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "query_duckdb", "arguments": {"sql": "SELECT cpf_cliente FROM data"}},
        }
    )
    assert resp is not None and resp["result"]["isError"] is False
    body = resp["result"]["content"][0]["text"]
    assert "111.222.333-44" not in body
    assert "cpf_" in body
