"""Testes de regressão dos 8 achados reais da Auditoria Kaggle (Rounds 1 e 2)."""

from __future__ import annotations

import polars as pl

from norr.core import (
    audit_single_file,
    infer_contract,
    load_dataframe,
    load_dataframe_bytes,
    quarantine_dataframe,
    run_sql,
    validate_dataframe,
)


def test_kaggle_1_no_false_positive_pk_on_provider_zipcode_or_fks() -> None:
    """'Insurance Provider', 'ZipCode' e FKs legítimas (order_id) não podem jogar 100% em quarentena."""
    df = pl.DataFrame(
        {
            "Insurance Provider": ["Aetna", "Cigna", "Aetna", "BlueCross", "Cigna", "Aetna"],
            "ZipCode": ["01001", "01001", "20040", "20040", "01001", "30110"],
            "order_id": ["ORD-1", "ORD-1", "ORD-2", "ORD-2", "ORD-3", "ORD-3"],
            "Billing Amount": [100.0, 200.0, 150.0, 300.0, 250.0, 180.0],
        }
    )
    contract = infer_contract(df, dataset_name="healthcare_like")
    report, valid_df, q_df = audit_single_file(df, contract)
    assert q_df.height == 0
    assert valid_df.height == 6
    assert report["score"]["total"] == 100


def test_kaggle_2_volumetric_score_never_gives_grade_a_when_batch_is_mostly_rejected() -> None:
    """Lote com 100% em quarentena nunca pode receber Grade A ou B."""
    base = pl.DataFrame({"pedido_id": [f"P-{i}" for i in range(1, 11)], "valor": [10.0 * i for i in range(1, 11)]})
    contract = infer_contract(base, dataset_name="pedidos")

    bad = pl.DataFrame({"pedido_id": ["P-1"] * 10, "valor": [-5.0] * 10})
    valid_df, q_df = quarantine_dataframe(bad, contract)
    report = validate_dataframe(bad, contract, quarantine_rows=q_df.height)
    assert valid_df.height == 0 and q_df.height == 10
    assert report["score"]["total"] <= 40
    assert report["score"]["grade"] in {"D", "F"}


def test_kaggle_3_dirty_cafe_sales_sentinels_caught_and_en_decimals_preserved() -> None:
    """Colunas numéricas contaminadas por 'ERROR'/'UNKNOWN' são acusadas; '12.50' não vira '1250'."""
    df = pl.DataFrame(
        {
            "Transaction ID": [f"TXN-{i}" for i in range(1, 11)],
            "Price Per Unit": ["12.50", "4.00", "3.50", "ERROR", "2.00", "5.50", "UNKNOWN", "1.50", "6.00", "3.00"],
            "Total Spent": ["25.00", "8.00", "7.00", "10.00", "4.00", "11.00", "12.00", "3.00", "12.00", "N/A"],
        }
    )
    contract = infer_contract(df, dataset_name="cafe_sales")
    cols = {c["name"]: c for c in contract["schema"]}
    assert cols["Price Per Unit"].get("mixed_numeric_sentinels") is True

    report, valid_df, q_df = audit_single_file(df, contract)
    assert report["status"] == "failed"
    assert any(v["rule"] == "mixed_type" for v in report["violations"])
    assert q_df.height == 3  # ERROR, UNKNOWN, N/A
    assert valid_df.height == 7  # Todos os floats EN ('12.50', etc.) preservados!


def test_kaggle_4_bilingual_pii_lgpd_hospital_and_customers() -> None:
    """Detecta PII/LGPD em inglês (Name, Medical Condition, Blood Type, Phone, Address) e mascara samples."""
    df = pl.DataFrame(
        {
            "Name": ["Alice Smith", "Bob Jones", "Carol Lee", "Dan Wu", "Eve Kim"],
            "Medical Condition": ["Diabetes", "Asthma", "Cancer", "Diabetes", "Asthma"],
            "Blood Type": ["O+", "A-", "B+", "AB+", "O-"],
            "Phone": ["+1 (555) 234-5678", "+1 (555) 876-5432", "+1 (555) 111-2222", "+1 (555) 333-4444", "+1 (555) 999-0000"],
            "Address": ["123 Main St", "456 Oak Ave", "789 Pine Rd", "101 Elm St", "202 Maple Dr"],
        }
    )
    contract = infer_contract(df, dataset_name="hospital_en")
    cols = {c["name"]: c for c in contract["schema"]}
    assert cols["Name"]["pii"] == "nome"
    assert cols["Phone"]["pii"] == "telefone"
    assert cols["Address"]["pii"] == "endereco"
    assert cols["Medical Condition"]["lgpd_sensitive"] is True
    assert cols["Blood Type"]["lgpd_sensitive"] is True


def test_kaggle_5_ndjson_saved_with_json_extension(tmp_path) -> None:
    """Arquivo NDJSON salvo com extensão .json carrega sem JSONDecodeError."""
    p = tmp_path / "News_Category_Dataset_v3.json"
    p.write_text('{"category": "TECH", "headline": "A"}\n{"category": "POLITICS", "headline": "B"}\n', encoding="utf-8")
    df = load_dataframe(p)
    assert df.height == 2
    assert df["category"].to_list() == ["TECH", "POLITICS"]

    df_mem = load_dataframe_bytes(p.read_bytes(), "news.json")
    assert df_mem.height == 2


def test_kaggle_7_float_null_ratio_and_timestamps_and_calendar_validation() -> None:
    """Não falha por arredondamento de null_ratio (0.2% > 0.2%), detecta timestamps e rejeita 31/02/2024."""
    # 160 nulos em 99441 ~ 0.0016089 -> simulando 1 nulo em 300 (0.003333...)
    ts_col = [None if i == 0 else f"2024-01-{(i % 28) + 1:02d} 14:30:00" for i in range(300)]
    br_col = ["15/02/2024"] * 299 + ["31/02/2024"]  # 31 de fevereiro não existe!

    df = pl.DataFrame({"order_approved_at": ts_col, "data_br": br_col})
    contract = infer_contract(df, dataset_name="olist_like")
    cols = {c["name"]: c for c in contract["schema"]}
    assert cols["order_approved_at"]["date_format"] == "yyyy-mm-dd HH:MM:SS"
    assert cols["data_br"]["date_format"] == "dd/mm/yyyy"

    report = validate_dataframe(df, contract)
    # Nullability NÃO deve falhar por float rounding
    assert not any(v["rule"] == "nullability" for v in report["violations"])
    # 31/02/2024 DEVE falhar no calendário real
    assert any(v["rule"] == "date_format" and "31/02/2024" in v["samples"] for v in report["violations"])


def test_kaggle_8_duckdb_allows_forbidden_words_inside_string_literals() -> None:
    """WHERE 'call' = 'call' não pode ser bloqueado por falso positivo no regex SQL."""
    df = pl.DataFrame({"status": ["call", "set", "update"]})
    res = run_sql(df, "SELECT COUNT(*) AS total FROM data WHERE status = 'call'")
    assert res["rows"][0]["total"] == 1
