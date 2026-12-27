"""Gerador de Dossiê / Relatório HTML autocontido (CRISP-DM, acessível, responsivo e imprimível)."""

from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any


def render_html_report(
    contract: dict[str, Any],
    report: dict[str, Any] | None = None,
    batch_name: str | None = None,
    business_goal: str = "",
    quarantine_count: int = 0,
    valid_count: int | None = None,
    contract_diff: dict[str, Any] | None = None,
) -> str:
    """Gera um relatório HTML limpo, claro, responsivo e autocontido."""
    meta = contract.get("metadata", {})
    dataset_name = html.escape(str(meta.get("name", "dataset")))
    owner = html.escape(str(meta.get("owner", "data-team")))
    generated_at = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
    goal_text = html.escape(business_goal.strip()) if business_goal.strip() else (
        "Garantir integridade de schema, qualidade de dados e conformidade LGPD antes do consumo analítico."
    )

    schema_rows = []
    pii_count = 0
    for col in contract.get("schema", []):
        rules: list[str] = []
        if not col.get("nullable", True):
            rules.append("not_null")
        if col.get("unique"):
            rules.append("unique")
        if "min" in col:
            rules.append(f"min={col['min']}")
        if "max" in col:
            rules.append(f"max={col['max']}")
        if "allowed_values" in col:
            rules.append(f"enum({len(col['allowed_values'])})")

        pii = col.get("pii")
        if pii:
            pii_count += 1
            pii_badge = f'<span class="badge warn">PII: {html.escape(str(pii))}</span>'
        elif col.get("lgpd_sensitive"):
            pii_count += 1
            pii_badge = '<span class="badge warn">LGPD Sensível</span>'
        else:
            pii_badge = '<span class="muted">-</span>'

        schema_rows.append(
            f"<tr><td><strong>{html.escape(str(col['name']))}</strong></td>"
            f"<td><code>{html.escape(str(col.get('type', 'string')))}</code></td>"
            f"<td>{html.escape(', '.join(rules) or '-')}</td>"
            f"<td>{pii_badge}</td></tr>"
        )

    validation_section = "<p class='muted'>Nenhum lote validado ainda — apenas contrato base gerado.</p>"
    status_badge = '<span class="badge info">CONTRATO BASE</span>'

    if report:
        s = report["summary"]
        passed = report["status"] == "passed"
        status_badge = (
            '<span class="badge ok">APROVADO</span>' if passed else '<span class="badge err">REPROVADO</span>'
        )
        v_rows = []
        for v in report.get("violations", []):
            sev_cls = "err" if v["severity"] == "error" else "warn"
            sev_lbl = "ERRO" if v["severity"] == "error" else "AVISO"
            samples = html.escape(", ".join(str(x) for x in v.get("samples", [])[:4]) or "-")
            v_rows.append(
                f"<tr><td><span class='badge {sev_cls}'>{sev_lbl}</span></td>"
                f"<td><strong>{html.escape(str(v['column']))}</strong></td>"
                f"<td><code>{html.escape(str(v['rule']))}</code></td>"
                f"<td class='wrap-cell'>{html.escape(str(v['message']))}</td>"
                f"<td><code>{samples}</code></td></tr>"
            )

        v_table = (
            "<p style='color:#166534;font-weight:600;'>Nenhuma violação encontrada. Lote 100% aderente ao contrato.</p>"
            if not v_rows
            else (
                "<div class='table-wrap'><table><thead><tr>"
                "<th scope='col'>Nível</th><th scope='col'>Coluna</th><th scope='col'>Regra</th>"
                "<th scope='col'>Detalhes</th><th scope='col'>Amostras</th>"
                f"</tr></thead><tbody>{''.join(v_rows)}</tbody></table></div>"
            )
        )
        q_info = ""
        if valid_count is not None:
            q_info = (
                f"<div class='kpi'><strong style='color:#166534'>{valid_count}</strong><span>Linhas Limpas</span></div>"
                f"<div class='kpi'><strong style='color:#991b1b'>{quarantine_count}</strong><span>Em Quarentena</span></div>"
            )

        sc = report.get("score")
        score_block = ""
        if sc:
            p = sc["pillars"]
            tot = int(sc["total"])
            bar_color = "#16a34a" if tot >= 80 else ("#d97706" if tot >= 60 else "#dc2626")
            tone = "#166534" if tot >= 80 else ("#92400e" if tot >= 60 else "#991b1b")

            def _pbar(label: str, pts: int) -> str:
                pct = int(round((pts / 25) * 100))
                col = "#16a34a" if pts >= 22 else ("#d97706" if pts >= 15 else "#dc2626")
                return (
                    f"<div style='min-width:140px;flex:1 1 140px;'>"
                    f"<div style='display:flex;justify-content:space-between;font-size:0.78rem;margin-bottom:4px;'>"
                    f"<span>{label}</span><strong>{pts}/25</strong></div>"
                    f"<div style='height:6px;background:#e2e8f0;border-radius:999px;overflow:hidden;'>"
                    f"<div style='width:{pct}%;height:100%;background:{col};border-radius:999px;'></div></div></div>"
                )

            score_block = f"""
            <div style="display:flex;align-items:center;gap:22px;flex-wrap:wrap;background:#f8fafc;border:1px solid #e2e8f0;border-radius:14px;padding:18px 20px;margin:12px 0;">
              <div style="display:flex;align-items:center;gap:14px;">
                <div style="width:62px;height:62px;border-radius:50%;background:conic-gradient({bar_color} 0 {tot}%, #e2e8f0 {tot}% 100%);display:grid;place-items:center;">
                  <div style="width:46px;height:46px;border-radius:50%;background:#ffffff;display:grid;place-items:center;font-weight:800;font-size:1.1rem;color:{tone};">{tot}</div>
                </div>
                <div>
                  <div style="font-size:1rem;font-weight:800;color:#0f172a;">Data Health Score · Nota {html.escape(str(sc['grade']))}</div>
                  <div style="font-size:0.78rem;color:#475569;">{sc['pii_columns_detected']} colunas sensíveis/PII detectadas · {s['duration_ms']} ms</div>
                </div>
              </div>
              <div style="display:flex;gap:14px;flex-wrap:wrap;flex:1 1 320px;">
                {_pbar("Schema Match", p["schema"])}
                {_pbar("Completude", p["completeness"])}
                {_pbar("Regras de Negócio", p["rules"])}
                {_pbar("LGPD / PII Guard", p["lgpd"])}
              </div>
            </div>
            """

        validation_section = f"""
        <p class="muted">Lote avaliado: <strong>{html.escape(batch_name or 'lote')}</strong></p>
        {score_block}
        <div class="kpis">
          <div class="kpi"><strong>{s['rows']}</strong><span>Linhas Avaliadas</span></div>
          <div class="kpi"><strong>{s['checks_passed']}/{s['checks_total']}</strong><span>Checks OK</span></div>
          <div class="kpi"><strong>{s['errors']}</strong><span>Erros</span></div>
          <div class="kpi"><strong>{s['warnings']}</strong><span>Avisos</span></div>
          <div class="kpi"><strong>{s['duration_ms']} ms</strong><span>Tempo Polars</span></div>
          {q_info}
        </div>
        {v_table}
        """

    diff_section = ""
    if contract_diff and contract_diff.get("differences"):
        d_rows = []
        for d in contract_diff["differences"]:
            sev = d["severity"]
            cls = "err" if sev in {"breaking", "lgpd_gap"} else ("warn" if sev == "drift" else "info")
            decl_val = ", ".join(str(x) for x in d["declared"]) if isinstance(d["declared"], list) else str(d["declared"])
            inf_val = ", ".join(str(x) for x in d["inferred"]) if isinstance(d["inferred"], list) else str(d["inferred"])
            d_rows.append(
                f"<tr><td><span class='badge {cls}'>{html.escape(sev.upper())}</span></td>"
                f"<td><strong>{html.escape(str(d['column']))}</strong></td>"
                f"<td><code>{html.escape(str(d['field']))}</code></td>"
                f"<td><code>{html.escape(decl_val)}</code></td>"
                f"<td><code>{html.escape(inf_val)}</code></td>"
                f"<td class='wrap-cell'>{html.escape(str(d['note']))}</td></tr>"
            )
        diff_section = f"""
      <section class="card">
        <h2>4. Auditoria de Contrato: Declarado vs. Realidade Inferida</h2>
        <div class="table-wrap">
          <table>
            <thead><tr><th scope="col">Nível</th><th scope="col">Coluna</th><th scope="col">Campo</th><th scope="col">Declarado</th><th scope="col">Norr Inferiu</th><th scope="col">Observação</th></tr></thead>
            <tbody>{''.join(d_rows)}</tbody>
          </table>
        </div>
      </section>"""

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Dossiê Norr — {dataset_name}</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 24px 14px; line-height: 1.55; }}
    .wrap {{ max-width: 960px; margin: 0 auto; display: grid; grid-template-columns: minmax(0, 1fr); gap: 18px; }}
    header.card, section.card {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 14px; padding: 20px; box-shadow: 0 1px 2px rgba(15,23,42,0.04); min-width: 0; }}
    .top {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }}
    h1 {{ margin: 0; font-size: 1.3rem; letter-spacing: -0.02em; }}
    h2 {{ margin: 0 0 10px; font-size: 1.02rem; }}
    .muted {{ color: #475569; font-size: 0.9rem; margin: 4px 0 0; }}
    .badge {{ display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 0.76rem; font-weight: 700; }}
    .ok {{ background: #dcfce7; color: #166534; }}
    .err {{ background: #fee2e2; color: #991b1b; }}
    .warn {{ background: #fef3c7; color: #92400e; }}
    .info {{ background: #e0f2fe; color: #0369a1; }}
    .kpis {{ display: flex; flex-wrap: wrap; gap: 10px; margin: 12px 0 16px; }}
    .kpi {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 10px 14px; min-width: 106px; }}
    .kpi strong {{ display: block; font-size: 1.1rem; }}
    .kpi span {{ color: #475569; font-size: 0.78rem; }}
    .table-wrap {{ width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; border: 1px solid #e2e8f0; border-radius: 10px; margin-top: 8px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
    th, td {{ text-align: left; padding: 9px 10px; border-bottom: 1px solid #e2e8f0; white-space: nowrap; }}
    td.wrap-cell {{ white-space: normal; min-width: 200px; overflow-wrap: anywhere; }}
    th {{ background: #f8fafc; color: #334155; font-size: 0.75rem; text-transform: uppercase; }}
    tr:last-child td {{ border-bottom: none; }}
    code {{ background: #f1f5f9; padding: 2px 6px; border-radius: 5px; font-size: 0.82rem; color: #0f172a; }}
    footer {{ text-align: center; color: #475569; font-size: 0.82rem; margin-top: 8px; }}
    @media print {{
      body {{ background: #ffffff; padding: 0; }}
      header.card, section.card {{ box-shadow: none; break-inside: avoid; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="card top">
      <div>
        <h1>Norr · Dossiê de Dados ({dataset_name})</h1>
        <p class="muted">Responsável: {owner} · Gerado em {generated_at} · Colunas PII/LGPD detectadas: {pii_count}</p>
      </div>
      {status_badge}
    </header>

    <main style="display:grid; gap:18px;">
      <section class="card">
        <h2>1. Entendimento do Negócio (CRISP-DM)</h2>
        <p style="margin:0;">{goal_text}</p>
      </section>

      <section class="card">
        <h2>2. Entendimento dos Dados &amp; Contrato ({len(contract.get('schema', []))} colunas)</h2>
        <div class="table-wrap">
          <table>
            <thead><tr><th scope="col">Coluna</th><th scope="col">Tipo</th><th scope="col">Regras</th><th scope="col">LGPD / PII</th></tr></thead>
            <tbody>{''.join(schema_rows)}</tbody>
          </table>
        </div>
      </section>

      <section class="card">
        <h2>3. Preparação, Validação &amp; Quarentena</h2>
        {validation_section}
      </section>{diff_section}
    </main>

    <footer>Gerado localmente pelo Norr (Polars + DuckDB) — 100% offline, sem envio de dados para nuvem.</footer>
  </div>
</body>
</html>
"""
