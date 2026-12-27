"""Testes automatizados da v0.4.0: ODCS v3 (import/export), cross-column, --format json, globs Parquet, profiling vs contrato."""

from __future__ import annotations

import json

import polars as pl
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from norr.cli import app as cli_app
from norr.core import (
    audit_single_file,
    dump_contract_yaml,
    infer_contract,
    is_odcs_contract,
    load_dataframe,
    parse_contract_yaml,
    quarantine_dataframe,
    to_odcs,
    validate_dataframe,
)
from norr.web.app import app as web_app


def test_odcs_v3_roundtrip_and_auto_import() -> None:
    """Exporta contrato Norr para ODCS v3.0.2 e reimporta transparentemente via parse_contract_yaml."""
    df = pl.DataFrame(
        {
            "pedido_id": [f"P-{i}" for i in range(1, 26)],
            "email": [f"u{i}@empresa.com" for i in range(1, 26)],
            "status": ["pago", "pendente", "enviado", "pago", "enviado"] * 5,
            "valor": [100.0 + i for i in range(1, 26)],
        }
    )
    contract = infer_contract(df, dataset_name="pedidos", owner="analytics")
    contract["rules"] = [{"name": "valor_positivo", "expr": "valor > 0", "severity": "error"}]

    odcs = to_odcs(contract)
    assert odcs["apiVersion"] == "v3.0.2"
    assert odcs["kind"] == "DataContract"
    assert is_odcs_contract(odcs) is True

    odcs_yaml = dump_contract_yaml(odcs)
    reimported = parse_contract_yaml(odcs_yaml)
    assert reimported["metadata"]["source_standard"] == "ODCS"
    cols = {c["name"]: c for c in reimported["schema"]}
    assert cols["pedido_id"]["unique"] is True
    assert cols["email"]["pii"] == "email"
    assert set(cols["status"]["allowed_values"]) == {"pago", "pendente", "enviado"}
    assert reimported["rules"][0]["expr"] == "valor > 0"


def test_cross_column_assertions_and_quarantine() -> None:
    """Regras cross-column (ex: data_fim >= data_inicio) validam e separam quarentena."""
    df = pl.DataFrame(
        {
            "id": [1, 2, 3],
            "admissao": ["2026-01-10", "2026-01-20", "2026-01-05"],
            "alta": ["2026-01-15", "2026-01-18", "2026-01-09"],  # linha 2: alta < admissao!
        }
    )
    contract = {
        "schema": [
            {"name": "id", "type": "integer", "nullable": False},
            {"name": "admissao", "type": "string", "nullable": False},
            {"name": "alta", "type": "string", "nullable": False},
        ],
        "rules": [
            {"name": "alta_apos_admissao", "expr": "alta >= admissao", "severity": "error"},
        ],
    }
    valid_df, q_df = quarantine_dataframe(df, contract)
    report = validate_dataframe(df, contract, quarantine_rows=q_df.height)
    assert report["status"] == "failed"
    assert any(v["rule"] == "cross_column" and v["failed_rows"] == 1 for v in report["violations"])
    assert valid_df.height == 2 and q_df.height == 1


def test_profiling_single_file_treats_negative_billing_as_warning_not_quarantine() -> None:
    """No profiling de 1 arquivo (sem contrato formal), valores negativos viram AVISO (podem ser estorno)."""
    df = pl.DataFrame(
        {
            "id": [1, 2, 3, 4, 5],
            "Billing Amount": [150.0, -25.0, 300.0, 200.0, 100.0],
        }
    )
    contract = infer_contract(df, dataset_name="hospital")
    report, valid_df, q_df = audit_single_file(df, contract)
    assert report["mode"] == "profiling"
    assert report["status"] == "passed"  # apenas warning, não bloqueia
    assert valid_df.height == 5 and q_df.height == 0
    assert any(v["severity"] == "warning" and v["rule"] == "cross_column" for v in report["violations"])


def test_glob_parquet_loading(tmp_path) -> None:
    """Leitura de globs Parquet particionados (dados/*.parquet) funciona via pl.scan_parquet."""
    pl.DataFrame({"a": [1, 2]}).write_parquet(tmp_path / "part1.parquet")
    pl.DataFrame({"a": [3, 4]}).write_parquet(tmp_path / "part2.parquet")

    df = load_dataframe(str(tmp_path / "*.parquet"))
    assert df.height == 4
    assert sorted(df["a"].to_list()) == [1, 2, 3, 4]


def test_cli_json_format_and_web_odcs_export(tmp_path) -> None:
    """CLI --format json emite JSON limpo para CI/CD e Portal exporta ODCS v3.0.2."""
    runner = CliRunner()
    csv_path = tmp_path / "base.csv"
    odcs_path = tmp_path / "base.odcs.yaml"

    pl.DataFrame({"id": [1, 2, 3, 4, 5], "valor": [10.0, 20.0, 30.0, 40.0, 50.0]}).write_csv(csv_path)

    r_init = runner.invoke(cli_app, ["init", str(csv_path), "--format", "odcs", "-o", str(odcs_path)])
    assert r_init.exit_code == 0
    assert "v3.0.2" in odcs_path.read_text(encoding="utf-8")

    r_check = runner.invoke(cli_app, ["check", str(csv_path), "-c", str(odcs_path), "--format", "json"])
    assert r_check.exit_code == 0
    parsed_json = json.loads(r_check.stdout)
    assert parsed_json["status"] == "passed"
    assert parsed_json["score"]["total"] == 100

    client = TestClient(web_app)
    client.post("/api/load-demo/datasus")
    odcs_resp = client.get("/api/contract/odcs.yaml")
    assert odcs_resp.status_code == 200
    assert "apiVersion: v3.0.2" in odcs_resp.text


def test_mixed_type_still_enforces_min_and_quarantines_negatives() -> None:
    """Bug da Persona 4 (Titanic): sentinelas 'ERROR' não podem deixar negativos vazarem para validos.csv."""
    df = pl.DataFrame(
        {
            "id": [1, 2, 3, 4, 5],
            "fare": ["10.5", "ERROR", "-25.0", "UNKNOWN", "42.0"],
        }
    )
    contract = {
        "schema": [
            {"name": "id", "type": "integer", "nullable": False},
            {"name": "fare", "type": "float", "nullable": False, "min": 0},
        ]
    }
    valid_df, q_df = quarantine_dataframe(df, contract)
    report = validate_dataframe(df, contract, quarantine_rows=q_df.height)

    # 2 sentinelas + 1 negativo = 3 linhas em quarentena; apenas 10.5 e 42.0 em valid_df
    assert valid_df.height == 2
    assert q_df.height == 3
    assert set(valid_df["fare"].to_list()) == {"10.5", "42.0"}
    assert any(v["rule"] == "min" and v["failed_rows"] == 1 for v in report["violations"])
    assert report["score"]["volume_penalty"] >= 0
    assert "raw_total" in report["score"]


def test_cli_diff_table_mode_exits_nonzero_on_breaking_changes(tmp_path) -> None:
    """Bug das Personas 3 e 5: norr diff deve retornar exit=1 também em --format table quando houver quebras."""
    runner = CliRunner()
    csv_path = tmp_path / "dados.csv"
    contract_path = tmp_path / "declared.yaml"

    pl.DataFrame({"id": [1, 2, 3], "valor": [10.5, 20.5, 30.5]}).write_csv(csv_path)
    contract_path.write_text(
        "apiVersion: v0.4\nkind: DataContract\nschema:\n"
        "  - name: id\n    type: integer\n    nullable: false\n"
        "  - name: valor\n    type: integer\n    nullable: false\n",
        encoding="utf-8",
    )

    r_table = runner.invoke(cli_app, ["diff", str(csv_path), "-c", str(contract_path)])
    r_json = runner.invoke(cli_app, ["diff", str(csv_path), "-c", str(contract_path), "--format", "json"])
    assert r_table.exit_code == 1
    assert r_json.exit_code == 1


def test_ndjson_sniff_and_semicolon_csv_glob(tmp_path) -> None:
    """NDJSON salvo com extensão .json e glob CSV com separador ';' carregam corretamente."""
    ndjson_file = tmp_path / "events.json"
    ndjson_file.write_text('{"id": 1, "v": "a"}\n{"id": 2, "v": "b"}\n', encoding="utf-8")
    df_nd = load_dataframe(ndjson_file)
    assert df_nd.height == 2
    assert infer_contract(df_nd)["apiVersion"] == "v0.4"

    (tmp_path / "p1.csv").write_text("id;valor\n1;10,50\n", encoding="utf-8")
    (tmp_path / "p2.csv").write_text("id;valor\n2;20,50\n", encoding="utf-8")
    df_glob = load_dataframe(str(tmp_path / "p*.csv"))
    assert df_glob.height == 2
    assert df_glob["valor"].dtype.is_float()


def test_v041_camelcase_pk_strict_duration_and_cross_column_samples() -> None:
    """v0.4.1: PassengerId camelCase vira PK, dias_permanencia negativo vai para quarentena, cross_column traz samples."""
    from norr.core.contract import is_primary_key_name

    assert is_primary_key_name("PassengerId") is True
    assert is_primary_key_name("OrderId") is True
    assert is_primary_key_name("Insurance Provider") is False

    df = pl.DataFrame(
        {
            "PassengerId": [1, 2, 3, 4, 5],
            "dias_permanencia": [3, -2, 5, 1, 4],
            "valor_aih": [500.0, -50.0, 200.0, 100.0, 300.0],
        }
    )
    contract = infer_contract(df, dataset_name="clinica")
    report, valid_df, q_df = audit_single_file(df, contract)
    # dias_permanencia=-2 é erro bloqueante (quarentena=1), enquanto valor_aih=-50 é apenas warning
    assert q_df.height == 1
    assert valid_df.height == 4
    cc_violations = [v for v in report["violations"] if v["rule"] == "cross_column"]
    assert cc_violations and cc_violations[0]["samples"] == ["row #2"]


def test_v041_cli_resend_style_i18n_en_and_pt(tmp_path) -> None:
    """v0.4.1: CLI suporta --lang en / --lang pt e exibe dataset real no JSON."""
    runner = CliRunner()
    csv_path = tmp_path / "orders_2026.csv"
    contract_path = tmp_path / "orders.contract.yaml"
    pl.DataFrame({"OrderId": [1, 2, 3, 4, 5], "amount": [10.0, 20.0, 30.0, 40.0, 50.0]}).write_csv(csv_path)

    r_init_en = runner.invoke(cli_app, ["init", str(csv_path), "-o", str(contract_path), "--lang", "en"])
    assert r_init_en.exit_code == 0
    assert "Contract saved to" in r_init_en.stdout

    r_check_en = runner.invoke(cli_app, ["check", str(csv_path), "-c", str(contract_path), "--lang", "en"])
    assert r_check_en.exit_code == 0
    assert "PASSED" in r_check_en.stdout

    r_check_json = runner.invoke(cli_app, ["check", str(csv_path), "-c", str(contract_path), "--format", "json"])
    assert r_check_json.exit_code == 0
    parsed = json.loads(r_check_json.stdout)
    assert parsed["summary"]["dataset"] == "orders_2026.csv"
