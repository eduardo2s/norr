"""Baixa dados reais da BrasilAPI e gera recorte realista no padrão DATASUS/SUS (latin-1, ';', decimais BR)."""

from __future__ import annotations

import json
import random
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import polars as pl

OUT_DIR = Path(__file__).parent / "data"


def build_brasilapi_demo() -> None:
    """Baixa a lista oficial de bancos da BrasilAPI e cria base limpa + lote com anomalias."""
    url = "https://brasilapi.com.br/api/banks/v1"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Norr/0.2"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        source_note = "BrasilAPI ao vivo"
    except Exception:
        # Fallback offline caso rode sem internet
        raw = [
            {"ispb": "00000000", "name": "BCO DO BRASIL S.A.", "code": 1, "fullName": "Banco do Brasil S.A."},
            {"ispb": "00360305", "name": "CAIXA ECONOMICA FEDERAL", "code": 104, "fullName": "CAIXA ECONOMICA FEDERAL"},
            {"ispb": "60701190", "name": "ITAÚ UNIBANCO S.A.", "code": 341, "fullName": "ITAÚ UNIBANCO S.A."},
            {"ispb": "60746948", "name": "BCO BRADESCO S.A.", "code": 237, "fullName": "Banco Bradesco S.A."},
            {"ispb": "18236120", "name": "NU PAGAMENTOS - IP", "code": 260, "fullName": "NU PAGAMENTOS S.A. - INSTITUIÇÃO DE PAGAMENTO"},
            {"ispb": "90400888", "name": "BCO SANTANDER (BRASIL) S.A.", "code": 33, "fullName": "BANCO SANTANDER (BRASIL) S.A."},
        ]
        source_note = "fallback offline"

    cleaned = [
        {
            "ispb": str(row.get("ispb") or "").zfill(8),
            "codigo_banco": int(row["code"]),
            "nome_curto": str(row.get("name") or "").strip(),
            "nome_completo": str(row.get("fullName") or "").strip(),
        }
        for row in raw
        if row.get("code") is not None and row.get("ispb")
    ]

    df_base = pl.DataFrame(cleaned).unique(subset=["ispb"]).sort("codigo_banco")
    df_base.write_csv(OUT_DIR / "brasilapi_bancos_base.csv")
    df_base.write_parquet(OUT_DIR / "brasilapi_bancos_base.parquet")

    # Simula lote atualizado com problemas reais de integração
    sample_rows = df_base.head(40).to_dicts()
    bad_rows: list[dict[str, object]] = []
    for idx, r in enumerate(sample_rows):
        item = dict(r)
        if idx == 2:
            item["ispb"] = sample_rows[0]["ispb"]  # ISPB duplicado
        if idx == 5:
            item["codigo_banco"] = -10  # código negativo inválido
        if idx == 9:
            item["nome_curto"] = None  # nulo indevido
        if idx == 12:
            item["nome_completo"] = None
        item["pix_ativo"] = "S" if idx % 2 == 0 else "N"  # schema drift
        bad_rows.append(item)

    df_bad = pl.DataFrame(bad_rows)
    df_bad.write_csv(OUT_DIR / "brasilapi_bancos_lote_ruim.csv")
    print(f"[BrasilAPI] Gerado ({source_note}): {df_base.height} bancos na base, {df_bad.height} no lote ruim.")


def build_datasus_demo() -> None:
    """Gera CSV realista no padrão DATASUS/SIH-SUS (encoding latin-1, separador ';', vírgula decimal e PII)."""
    rng = random.Random(2026)
    ufs = ["SP", "RJ", "MG", "BA", "RS", "PR", "CE", "PE"]
    cids = ["J18.9", "I10", "E11.9", "A90", "K35.9", "N39.0"]
    carater = ["Eletivo", "Urgência", "Acidente"]
    especialidades = ["Clínica Médica", "Cirurgia Geral", "Pediatria", "Obstetrícia"]

    start = date(2026, 8, 1)

    def _fmt_br(val: float) -> str:
        s = f"{val:,.2f}"
        return s.replace(",", "_").replace(".", ",").replace("_", ".")

    lines_base = [
        "num_aih;data_internacao;uf;cnes_unidade;cid_principal;especialidade;carater_atendimento;"
        "dias_permanencia;valor_aih;cpf_paciente;email_gestor"
    ]
    for i in range(1, 181):
        dias = rng.randint(1, 14)
        valor = round(rng.uniform(320.0, 4850.0), 2)
        dt = (start + timedelta(days=rng.randint(0, 45))).strftime("%d/%m/%Y")
        uf = rng.choice(ufs)
        cpf = f"{110 + (i % 880):03d}.{210 + (i % 780):03d}.{310 + (i % 680):03d}-{10 + (i % 89):02d}"
        lines_base.append(
            f"AIH2026{i:05d};{dt};{uf};{2000000 + (i % 45)};{rng.choice(cids)};"
            f"{rng.choice(especialidades)};{rng.choice(carater)};{dias};{_fmt_br(valor)};"
            f"{cpf};gestao.sus.{uf.lower()}@saude.gov.br"
        )

    (OUT_DIR / "datasus_sih_base.csv").write_bytes("\n".join(lines_base).encode("latin-1"))

    # Lote do mês seguinte com problemas clássicos de envio municipal ao SUS
    lines_bad = [
        "num_aih;data_internacao;uf;cnes_unidade;cid_principal;especialidade;carater_atendimento;"
        "dias_permanencia;valor_aih;cpf_paciente;email_gestor;observacao_extra"
    ]
    for i in range(1, 51):
        dias = -2 if i in (6, 22) else rng.randint(1, 12)
        valor = -450.50 if i in (8, 31) else round(rng.uniform(280.0, 4200.0), 2)
        dt = (start + timedelta(days=rng.randint(46, 70))).strftime("%d/%m/%Y")
        uf = "XX" if i in (4, 19) else rng.choice(ufs)
        aih = "AIH202690001" if i in (1, 2) else f"AIH20269{i:04d}"
        cpf = "" if i in (10, 15, 29) else f"{150 + i:03d}.444.555-20"
        esp = "Indefinida" if i == 17 else rng.choice(especialidades)
        lines_bad.append(
            f"{aih};{dt};{uf};{2000000 + (i % 45)};{rng.choice(cids)};"
            f"{esp};{rng.choice(carater)};{dias};{_fmt_br(valor)};"
            f"{cpf};gestao.sus.{uf.lower()}@saude.gov.br;lote_outubro"
        )

    (OUT_DIR / "datasus_sih_lote_ruim.csv").write_bytes("\n".join(lines_bad).encode("latin-1"))
    print("[DATASUS/SUS] Gerado (latin-1, ';', vírgula decimal): 180 linhas na base, 50 no lote ruim.")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    build_brasilapi_demo()
    build_datasus_demo()


if __name__ == "__main__":
    main()
