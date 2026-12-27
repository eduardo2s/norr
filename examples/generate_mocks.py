"""Gera datasets mockados de vendas (base limpa + lote com erros reais) para testar o Norr."""

from __future__ import annotations

import random
from datetime import date, timedelta
from pathlib import Path

import polars as pl

OUT_DIR = Path(__file__).parent / "data"


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rng = random.Random(42)

    regioes = ["Sudeste", "Sul", "Nordeste", "Centro-Oeste", "Norte"]
    categorias = ["Eletrônicos", "Casa", "Moda", "Esportes"]
    status_list = ["pago", "pendente", "enviado"]

    start = date(2026, 10, 1)
    rows_base: list[dict[str, object]] = []

    for i in range(1, 201):
        qtd = rng.randint(1, 6)
        preco = round(rng.uniform(49.9, 1290.0), 2)
        rows_base.append(
            {
                "pedido_id": f"PED-{1000 + i}",
                "data_pedido": (start + timedelta(days=rng.randint(0, 59))).isoformat(),
                "email_cliente": f"cliente{i}@exemplo.com.br",
                "cpf_cliente": f"{100 + (i % 899):03d}.{200 + (i % 799):03d}.{300 + (i % 699):03d}-{10 + (i % 89):02d}",
                "regiao": rng.choice(regioes),
                "categoria": rng.choice(categorias),
                "status": rng.choice(status_list),
                "quantidade": qtd,
                "valor_total": round(qtd * preco, 2),
            }
        )

    df_base = pl.DataFrame(rows_base)
    df_base.write_csv(OUT_DIR / "vendas_base.csv")
    df_base.write_parquet(OUT_DIR / "vendas_base.parquet")

    # Lote problemático simulando quebras reais de produção:
    # - pedido_id duplicado
    # - email_cliente com nulos
    # - regiao fora do domínio ("Exterior")
    # - valor_total negativo
    # - coluna extra inesperada (schema drift: "cupom_promocional")
    rows_bad: list[dict[str, object]] = []
    for i in range(1, 61):
        qtd = rng.randint(1, 5)
        preco = round(rng.uniform(60.0, 950.0), 2)
        row: dict[str, object] = {
            "pedido_id": "PED-2001" if i in (1, 2, 3) else f"PED-{2000 + i}",
            "data_pedido": (start + timedelta(days=rng.randint(60, 75))).isoformat(),
            "email_cliente": None if i in (4, 11, 19) else f"novo{i}@exemplo.com.br",
            "cpf_cliente": f"{120 + i:03d}.456.789-01",
            "regiao": "Exterior" if i in (7, 15) else rng.choice(regioes),
            "categoria": rng.choice(categorias),
            "status": "cancelado_manual" if i == 25 else rng.choice(status_list),
            "quantidade": qtd,
            "valor_total": -199.90 if i in (5, 12) else round(qtd * preco, 2),
            "cupom_promocional": "BLACK26" if i % 4 == 0 else None,
        }
        rows_bad.append(row)

    df_bad = pl.DataFrame(rows_bad)
    df_bad.write_csv(OUT_DIR / "vendas_lote_ruim.csv")

    print(f"Mocks gerados em {OUT_DIR}:")
    print(f"  - vendas_base.csv ({df_base.height} linhas)")
    print(f"  - vendas_base.parquet ({df_base.height} linhas)")
    print(f"  - vendas_lote_ruim.csv ({df_bad.height} linhas com erros simulados)")


if __name__ == "__main__":
    main()
