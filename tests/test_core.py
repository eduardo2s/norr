"""Testes automatizados do Norr v0.3 (Caos BR, Quarentena, LGPD, HTML, MCP e Portal Web)."""

from __future__ import annotations

import polars as pl
from fastapi.testclient import TestClient

from norr.core import (
    ask_dataset,
    diff_contracts,
    dump_contract_yaml,
    infer_contract,
    load_contract_yaml,
    load_dataframe_bytes,
    mask_pii_dataframe,
    quarantine_dataframe,
    render_html_report,
    validate_dataframe,
)
from norr.mcp_server import NorrMCPServer
from norr.web.app import app


def _sample_df() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "pedido_id": [f"PED-{i}" for i in range(1, 26)],
            "email": [f"user{i}@empresa.com" for i in range(1, 26)],
            "regiao": ["Sul", "Sudeste", "Nordeste", "Sul", "Sudeste"] * 5,
            "valor": [100.0 + i * 10 for i in range(1, 26)],
        }
    )


def test_caos_br_csv_latin1_semicolon_and_comma_decimal() -> None:
    raw = (
        "codigo;regiao;valor_total\n"
        "1;São Paulo;1.250,90\n"
        "2;Paraná;89,50\n"
        "3;Ceará;10.000,00\n"
    ).encode("latin-1")

    df = load_dataframe_bytes(raw, "relatorio_br.csv")
    assert df.height == 3
    assert df["regiao"].to_list() == ["São Paulo", "Paraná", "Ceará"]
    assert df["valor_total"].dtype == pl.Float64
    assert df["valor_total"].to_list() == [1250.9, 89.5, 10000.0]


def test_infer_contract_and_pii_masking() -> None:
    df = _sample_df()
    contract = infer_contract(df, dataset_name="pedidos")
    cols = {c["name"]: c for c in contract["schema"]}

    assert cols["pedido_id"]["unique"] is True
    assert cols["email"]["pii"] == "email"
    assert set(cols["regiao"]["allowed_values"]) == {"Sul", "Sudeste", "Nordeste"}

    yaml_text = dump_contract_yaml(contract)
    reloaded = load_contract_yaml(yaml_text)
    assert reloaded["metadata"]["name"] == "pedidos"

    masked = mask_pii_dataframe(df, contract)
    assert masked["email"].n_unique() == 25
    assert masked["email"][0].endswith("@masked.lgpd")


def test_validate_quarantine_and_html_report() -> None:
    base = _sample_df()
    contract = infer_contract(base, dataset_name="pedidos")

    bad = pl.DataFrame(
        {
            "pedido_id": ["PED-1", "PED-1", "PED-3", "PED-4"],
            "email": ["a@b.com", None, "c@d.com", "d@e.com"],
            "regiao": ["Sul", "Exterior", "Sudeste", "Nordeste"],
            "valor": [150.0, -50.0, 200.0, 300.0],
            "coluna_extra": ["x", "y", "z", "w"],
        }
    )
    bad_report = validate_dataframe(bad, contract)
    assert bad_report["status"] == "failed"

    valid_df, q_df = quarantine_dataframe(bad, contract)
    assert valid_df.height == 2
    assert q_df.height == 2
    assert "_motivo_erro" in q_df.columns

    html_doc = render_html_report(
        contract=contract,
        report=bad_report,
        batch_name="lote_ruim.csv",
        business_goal="Auditoria mensal",
        quarantine_count=q_df.height,
        valid_count=valid_df.height,
    )
    assert "REPROVADO" in html_doc
    assert "Auditoria mensal" in html_doc


def test_mcp_server_jsonrpc_with_lgpd_mask(tmp_path) -> None:
    csv_path = tmp_path / "base.csv"
    _sample_df().write_csv(csv_path)

    server = NorrMCPServer(dataset_path=str(csv_path), mask_pii=True)
    init_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None and init_resp["result"]["serverInfo"]["name"] == "norr-mcp"

    tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert {"get_contract", "diff_contract", "query_duckdb", "validate_file"} == tool_names

    q_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "query_duckdb", "arguments": {"sql": "SELECT email FROM data LIMIT 1"}},
        }
    )
    assert "@masked.lgpd" in q_resp["result"]["content"][0]["text"]
    assert "user1@empresa.com" not in q_resp["result"]["content"][0]["text"]


def test_web_portal_datasus_and_brasilapi_flows() -> None:
    client = TestClient(app)
    assert client.get("/api/health").status_code == 200
    assert "Norr" in client.get("/").text

    for preset in ("datasus", "brasilapi"):
        demo = client.post(f"/api/load-demo/{preset}")
        assert demo.status_code == 200
        payload = demo.json()
        assert payload["report"]["status"] == "failed"
        assert payload["quarantine"]["quarantine_rows"] > 0

        valid_dl = client.get("/api/quarantine/valid.csv")
        err_dl = client.get("/api/quarantine/errors.csv")
        html_dl = client.get("/api/report.html")
        assert valid_dl.status_code == 200 and len(valid_dl.text) > 10
        assert err_dl.status_code == 200 and "_motivo_erro" in err_dl.text
        assert html_dl.status_code == 200 and "Dossiê de Dados" in html_dl.text

    for q in ("nulos", "resumo", "top maiores"):
        ask_resp = client.post("/api/ask", json={"question": q, "target": "baseline", "mask_pii": True})
        assert ask_resp.status_code == 200
        assert ask_resp.json()["pii_masked"] is True


def test_diff_contracts_catches_lgpd_gap_drift_and_breaking() -> None:
    df = _sample_df()
    inferred = infer_contract(df, dataset_name="pedidos")
    # Contrato declarado pelo usuário esqueceu PII no email, errou tipo de valor, tem coluna antiga e falta regiao
    declared = {
        "schema": [
            {"name": "pedido_id", "type": "string", "nullable": True},
            {"name": "email", "type": "string", "nullable": False},
            {"name": "valor", "type": "integer", "nullable": False},
            {"name": "coluna_antiga", "type": "string", "nullable": True},
        ]
    }
    diff = diff_contracts(declared, inferred)
    assert diff["in_sync"] is False
    assert diff["summary"]["lgpd_gaps"] == 1
    assert diff["summary"]["drift"] == 1
    assert diff["summary"]["breaking"] >= 2

    client = TestClient(app)
    client.post("/api/load-demo/datasus")
    user_yaml = dump_contract_yaml(declared).encode("utf-8")
    up = client.post("/api/contract/upload", files={"file": ("meu_contrato.yaml", user_yaml, "text/yaml")})
    assert up.status_code == 200
    assert up.json()["diff"]["in_sync"] is False
    assert "Auditoria de Contrato" in client.get("/api/report.html?inline=1").text
