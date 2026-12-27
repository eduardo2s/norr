"""Behavioral Checklist executável (MEMO.md — Passo 3: Harden It)."""

from __future__ import annotations

import time

import polars as pl

from norr.core import (
    infer_contract,
    load_dataframe_bytes,
    quarantine_dataframe,
    validate_dataframe,
)


def test_behavior_1_caos_br_does_not_silently_hide_na() -> None:
    """Caos BR: decimais BR limpos viram float; com 'N/A' no meio, erro de tipo é acusado (não escondido como null)."""
    clean_csv = "id;valor\n1;1.250,90\n2;89,50\n3;300,00\n4;15,25\n5;99,99\n".encode("cp1252")
    base_df = load_dataframe_bytes(clean_csv, "base.csv")
    contract = infer_contract(base_df, dataset_name="financeiro")
    assert base_df["valor"].dtype == pl.Float64

    dirty_csv = "id;valor\n1;1.250,90\n2;N/A\n3;300,00\n".encode("cp1252")
    dirty_df = load_dataframe_bytes(dirty_csv, "lote.csv")
    report = validate_dataframe(dirty_df, contract)
    assert report["status"] == "failed"
    assert any(v["rule"] == "type" and "N/A" in v["samples"] for v in report["violations"])

    valid_df, q_df = quarantine_dataframe(dirty_df, contract)
    assert valid_df.height == 2
    assert q_df.height == 1
    assert valid_df.height + q_df.height == dirty_df.height


def test_behavior_2_scale_50k_rows_under_one_second() -> None:
    """Escala local: 50.000 linhas validadas + separadas em quarentena em menos de 1 segundo."""
    n = 50_000
    base_df = pl.DataFrame(
        {
            "pedido_id": [f"PED-{i}" for i in range(n)],
            "uf": ["SP", "RJ", "MG", "RS", "BA"] * (n // 5),
            "valor": [float(100 + (i % 500)) for i in range(n)],
        }
    )
    contract = infer_contract(base_df, dataset_name="escala_50k")

    # Injeta 500 erros reais (valores negativos e UFs inválidas)
    batch_df = pl.DataFrame(
        {
            "pedido_id": [f"PED-{i}" for i in range(n)],
            "uf": ["XX" if i < 250 else ("SP" if i % 2 == 0 else "RJ") for i in range(n)],
            "valor": [-50.0 if 250 <= i < 500 else float(100 + (i % 500)) for i in range(n)],
        }
    )

    t0 = time.perf_counter()
    report = validate_dataframe(batch_df, contract)
    valid_df, q_df = quarantine_dataframe(batch_df, contract)
    elapsed = time.perf_counter() - t0

    assert elapsed < 1.0, f"Demorou {elapsed:.3f}s (limite: 1.0s)"
    assert valid_df.height + q_df.height == n
    assert q_df.height == 500
    assert valid_df.height == n - 500
    assert 0 <= report["score"]["total"] < 100


def test_behavior_3_score_is_100_on_clean_and_penalized_on_dirty() -> None:
    """Data Lighthouse Score: 100/100 (A) em lote limpo e penalizado com transparência em lote ruim."""
    base = pl.DataFrame(
        {
            "pedido_id": [f"P-{i}" for i in range(1, 26)],
            "status": ["pago", "pendente", "enviado", "pago", "enviado"] * 5,
            "valor": [100.0 + i for i in range(1, 26)],
        }
    )
    contract = infer_contract(base, dataset_name="pedidos")
    ok = validate_dataframe(base, contract)
    assert ok["score"]["total"] == 100
    assert ok["score"]["grade"] == "A"

    bad = pl.DataFrame(
        {
            "pedido_id": ["P-1", "P-1", "P-3"],
            "status": ["pago", "invalido", "enviado"],
            "valor": [10.0, -5.0, 20.0],
        }
    )
    fail = validate_dataframe(bad, contract)
    assert fail["score"]["total"] < 100
    assert fail["score"]["pillars"]["rules"] < 25


def test_behavior_4_br_dates_regex_and_lgpd_sensitive_masking() -> None:
    """Datas BR (dd/mm/yyyy) + regex pegam datas impossíveis e lgpd_sensitive (CID) é mascarado."""
    from norr.core import mask_pii_dataframe

    base = pl.DataFrame(
        {
            "num_aih": [f"AIH-{i}" for i in range(1, 11)],
            "data_internacao": [f"{10 + i:02d}/10/2026" for i in range(1, 11)],
            "cid_principal": ["J18.9", "I10", "E11.9", "A90", "K35.9"] * 2,
        }
    )
    contract = infer_contract(base, dataset_name="sus")
    cols = {c["name"]: c for c in contract["schema"]}
    assert cols["data_internacao"]["date_format"] == "dd/mm/yyyy"
    assert cols["cid_principal"]["lgpd_sensitive"] is True

    # Mascaramento cobre lgpd_sensitive (CID) mesmo sem tag pii
    masked = mask_pii_dataframe(base, contract)
    assert "J18.9" not in masked["cid_principal"].to_list()
    assert masked["cid_principal"][0].startswith("lgpd_")

    # Data impossível (32/13/2026) vai para quarentena via regex
    bad = pl.DataFrame(
        {
            "num_aih": ["AIH-99", "AIH-100"],
            "data_internacao": ["15/10/2026", "32/13/2026"],
            "cid_principal": ["J18.9", "I10"],
        }
    )
    rep = validate_dataframe(bad, contract)
    assert rep["status"] == "failed"
    assert any(v["rule"] == "date_format" and "32/13/2026" in v["samples"] for v in rep["violations"])

    v_df, q_df = quarantine_dataframe(bad, contract)
    assert v_df.height == 1 and q_df.height == 1


def test_behavior_5_single_file_upload_returns_immediate_score_and_quarantine() -> None:
    """Portal Web: subir 1 único arquivo já retorna Data Health Score + Quarentena sem exigir 2º arquivo."""
    from fastapi.testclient import TestClient

    from norr.web.app import app

    client = TestClient(app)
    messy_csv = (
        "pedido_id;data_pedido;valor_total\n"
        "P-1;10/10/2026;150,00\n"
        "P-1;11/10/2026;-50,00\n"
        "P-3;32/13/2026;200,00\n"
    ).encode("latin-1")

    resp = client.post("/api/init", files={"file": ("remessa.csv", messy_csv, "text/csv")})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["report"]["score"]["total"] < 100
    assert payload["quarantine"]["quarantine_rows"] >= 1
    assert any(v["severity"] == "warning" for v in payload["report"]["violations"])
    assert client.get("/api/quarantine/errors.csv").status_code == 200
    assert client.get("/api/report.html?inline=1").status_code == 200
