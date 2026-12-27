"""CLI do Norr v0.3: init, check (+quarentena/+HTML), ask, mcp e ui."""

from __future__ import annotations

import json
import webbrowser
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from norr.core import (
    ask_dataset,
    diff_contracts,
    dump_contract_yaml,
    infer_contract,
    load_contract_yaml,
    load_dataframe,
    mask_pii_dataframe,
    quarantine_dataframe,
    render_html_report,
    to_odcs,
    validate_dataframe,
)

app = typer.Typer(
    name="norr",
    help="Guardião local-first de contratos de dados + copiloto Polars/DuckDB + MCP.",
    no_args_is_help=True,
)
console = Console()


@app.command()
def init(
    source: str = typer.Argument(..., help="Arquivo local (CSV, Parquet, JSON, Excel), glob ou URL (ex: BrasilAPI)."),
    output: Optional[Path] = typer.Option(None, "-o", "--output", help="Caminho do YAML de contrato."),
    owner: str = typer.Option("data-team", "--owner", help="Time responsável pelo dataset."),
    sheet: Optional[str] = typer.Option(None, "--sheet", help="Nome da aba (para arquivos Excel)."),
    fmt: str = typer.Option("norr", "--format", help="Formato de saída do contrato: 'norr' ou 'odcs' (ODCS v3.0.2)."),
) -> None:
    """Infere um contrato de dados (Norr nativo ou ODCS v3.0.2) usando Polars."""
    df = load_dataframe(source, sheet_name=sheet)
    stem = source.rstrip("/").split("/")[-1].split(".")[0] if source.startswith(("http://", "https://")) else Path(source).stem
    contract = infer_contract(df, dataset_name=stem, owner=owner)
    out_obj = to_odcs(contract) if fmt.lower() == "odcs" else contract
    yaml_text = dump_contract_yaml(out_obj)

    default_name = f"{stem}.odcs.yaml" if fmt.lower() == "odcs" else f"{stem}.contract.yaml"
    out_path = output or Path(default_name)
    out_path.write_text(yaml_text, encoding="utf-8")

    table = Table(title=f"Contrato inferido: {stem} ({df.height} linhas x {df.width} colunas)")
    table.add_column("Coluna", style="cyan", no_wrap=True)
    table.add_column("Tipo", style="magenta")
    table.add_column("Nulos?", justify="center")
    table.add_column("Regras inferidas", style="green")
    table.add_column("LGPD / PII", style="yellow")

    for col in contract["schema"]:
        rules: list[str] = []
        if col.get("unique"):
            rules.append("unique")
        if "min" in col:
            rules.append(f"min={col['min']}")
        if "max" in col:
            rules.append(f"max={col['max']}")
        if "allowed_values" in col:
            rules.append(f"enum({len(col['allowed_values'])})")

        pii = f"PII: {col['pii']}" if col.get("pii") else "-"
        table.add_row(col["name"], col["type"], "sim" if col["nullable"] else "não", ", ".join(rules) or "-", pii)

    console.print(table)
    console.print(f"[bold green]Contrato salvo em:[/bold green] {out_path}")


@app.command()
def check(
    source: str = typer.Argument(..., help="Arquivo local ou URL do novo lote a validar."),
    contract: Path = typer.Option(..., "-c", "--contract", help="Arquivo YAML do contrato."),
    quarantine_dir: Optional[Path] = typer.Option(
        None, "--quarantine-dir", help="Diretório para exportar validos.csv e quarentena_erros.csv."
    ),
    html_out: Optional[Path] = typer.Option(None, "--html", help="Salva Dossiê CRISP-DM em HTML autocontido."),
    goal: str = typer.Option("", "--goal", help="Objetivo de negócio (opcional) para o dossiê HTML."),
    sheet: Optional[str] = typer.Option(None, "--sheet", help="Nome da aba (para arquivos Excel)."),
    show_pii: bool = typer.Option(False, "--show-pii", help="Exibir amostras reais de colunas PII (padrão: mascarado)."),
    fmt: str = typer.Option("table", "--format", help="Formato de saída no terminal: 'table' ou 'json' (CI/CD)."),
) -> None:
    """Valida um lote contra o contrato (Norr ou ODCS v3), separa quarentena e gera dossiê HTML."""
    df = load_dataframe(source, sheet_name=sheet)
    contract_data = load_contract_yaml(contract)
    valid_df, q_df = quarantine_dataframe(df, contract_data)
    report = validate_dataframe(
        df,
        contract_data,
        mask_pii_samples=not show_pii,
        quarantine_rows=q_df.height,
    )
    report["quarantine"] = {"valid_rows": valid_df.height, "quarantine_rows": q_df.height}
    summary = report["summary"]

    if fmt.lower() == "json":
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        if quarantine_dir:
            quarantine_dir.mkdir(parents=True, exist_ok=True)
            valid_df.write_csv(quarantine_dir / "validos.csv")
            q_df.write_csv(quarantine_dir / "quarentena_erros.csv")
        if html_out:
            html_out.write_text(
                render_html_report(
                    contract=contract_data,
                    report=report,
                    batch_name=Path(source).name,
                    business_goal=goal,
                    quarantine_count=q_df.height,
                    valid_count=valid_df.height,
                ),
                encoding="utf-8",
            )
        if report["status"] == "failed":
            raise typer.Exit(code=1)
        return

    status_color = "green" if report["status"] == "passed" else "red"
    status_label = "APROVADO" if report["status"] == "passed" else "REPROVADO"
    sc = report["score"]
    p = sc["pillars"]

    console.print(
        Panel(
            f"[bold {status_color}]{status_label}[/bold {status_color}]  |  "
            f"[bold cyan]Nota: {sc['total']}/100 ({sc['grade']})[/bold cyan]  |  "
            f"Linhas: {summary['rows']} (Limpas: {valid_df.height}, Quarentena: {q_df.height})  |  "
            f"Tempo: {summary['duration_ms']} ms\n"
            f"[dim]Pilares: Schema {p['schema']}/25 · Completude {p['completeness']}/25 · "
            f"Regras {p['rules']}/25 · LGPD {p['lgpd']}/25 ({sc['pii_columns_detected']} cols PII)[/dim]",
            title=f"Norr Check · {Path(source).name}",
            border_style=status_color,
        )
    )

    if report["violations"]:
        table = Table(title="Violações encontradas")
        table.add_column("Severidade", no_wrap=True)
        table.add_column("Coluna", style="cyan")
        table.add_column("Regra", style="magenta")
        table.add_column("Detalhes")
        table.add_column("Amostras", style="dim")

        for v in report["violations"]:
            sev = "[bold red]ERRO[/bold red]" if v["severity"] == "error" else "[bold yellow]AVISO[/bold yellow]"
            samples = ", ".join(str(s) for s in v.get("samples", [])[:4]) or "-"
            table.add_row(sev, v["column"], v["rule"], v["message"], samples)

        console.print(table)

    if quarantine_dir:
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        valid_path = quarantine_dir / "validos.csv"
        q_path = quarantine_dir / "quarentena_erros.csv"
        valid_df.write_csv(valid_path)
        q_df.write_csv(q_path)
        console.print(f"[bold green]Quarentena exportada:[/bold green] {valid_path} e {q_path}")

    if html_out:
        html_doc = render_html_report(
            contract=contract_data,
            report=report,
            batch_name=Path(source).name,
            business_goal=goal,
            quarantine_count=q_df.height,
            valid_count=valid_df.height,
        )
        html_out.write_text(html_doc, encoding="utf-8")
        console.print(f"[bold green]Dossiê HTML salvo em:[/bold green] {html_out}")

    if report["status"] == "failed":
        raise typer.Exit(code=1)


@app.command()
def diff(
    source: str = typer.Argument(..., help="Arquivo local, glob ou URL dos dados reais."),
    contract: Path = typer.Option(..., "-c", "--contract", help="Contrato YAML (Norr ou ODCS v3) trazido pelo usuário."),
    sheet: Optional[str] = typer.Option(None, "--sheet", help="Nome da aba (para arquivos Excel)."),
    fmt: str = typer.Option("table", "--format", help="Formato de saída: 'table' ou 'json' (CI/CD)."),
) -> None:
    """Compara o contrato declarado pelo usuário contra o que o Norr infere dos dados reais."""
    df = load_dataframe(source, sheet_name=sheet)
    declared = load_contract_yaml(contract)
    inferred = infer_contract(df, dataset_name=Path(source).stem)
    result = diff_contracts(declared, inferred, df=df)
    s = result["summary"]

    if fmt.lower() == "json":
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        if s["breaking"] > 0 or s["lgpd_gaps"] > 0:
            raise typer.Exit(code=1)
        return

    color = "green" if result["in_sync"] else ("red" if s["breaking"] or s["lgpd_gaps"] else "yellow")
    status = "EM SINCRONIA" if result["in_sync"] else "DIVERGÊNCIAS ENCONTRADAS"

    console.print(
        Panel(
            f"[bold {color}]{status}[/bold {color}]  |  "
            f"Total: {s['total_differences']}  |  "
            f"Quebras: {s['breaking']}  |  Riscos LGPD: {s['lgpd_gaps']}  |  "
            f"Shadow cols: {s['drift']}  |  Sugestões: {s['suggestions']}",
            title=f"Diff de Contrato · {contract.name} vs {Path(source).name}",
            border_style=color,
        )
    )

    if result["differences"]:
        table = Table(title="Contrato Declarado vs. Realidade Inferida pelo Norr")
        table.add_column("Tipo", no_wrap=True)
        table.add_column("Coluna", style="cyan")
        table.add_column("Campo", style="magenta")
        table.add_column("Declarado")
        table.add_column("Inferido (Norr)")
        table.add_column("Observação")

        badge_map = {
            "breaking": "[bold red]QUEBRA[/bold red]",
            "lgpd_gap": "[bold red]LGPD[/bold red]",
            "drift": "[bold yellow]DRIFT[/bold yellow]",
            "suggestion": "[bold cyan]SUGESTÃO[/bold cyan]",
        }
        for d in result["differences"]:
            table.add_row(
                badge_map.get(d["severity"], d["severity"]),
                str(d["column"]),
                str(d["field"]),
                str(d["declared"]),
                str(d["inferred"]),
                str(d["note"]),
            )
        console.print(table)

    if s["breaking"] > 0 or s["lgpd_gaps"] > 0:
        raise typer.Exit(code=1)


@app.command()
def ask(
    source: str = typer.Argument(..., help="Arquivo local ou URL para consultar."),
    question: str = typer.Argument(
        ...,
        help="Pergunta em linguagem natural ou SQL DuckDB (a tabela se chama 'data', ex: 'SELECT * FROM data LIMIT 10').",
    ),
    contract: Optional[Path] = typer.Option(None, "-c", "--contract", help="Contrato opcional para contexto/LGPD."),
    mask_pii: bool = typer.Option(True, "--mask-pii/--no-mask-pii", help="Mascarar colunas PII/LGPD automaticamente."),
) -> None:
    """Consulta um dataset via DuckDB (use a tabela 'data' em queries SQL, ex: SELECT COUNT(*) FROM data)."""
    df = load_dataframe(source)
    inferred = infer_contract(df, dataset_name="dataset")
    contract_data = load_contract_yaml(contract) if contract else inferred
    query_df = mask_pii_dataframe(df, contract_data, extra_contract=inferred) if mask_pii else df
    result = ask_dataset(query_df, question, contract=contract_data)

    console.print(
        Panel(
            f"[cyan]{result['sql']}[/cyan]\n[dim]{result['note']} (LGPD mask={'ON' if mask_pii else 'OFF'})[/dim]",
            title=f"DuckDB ({result['mode']})",
        )
    )

    table = Table(title=f"Resultado ({result['total_rows']} linhas)")
    for col in result["columns"]:
        table.add_column(str(col))

    for row in result["rows"][:25]:
        table.add_row(*[str(row.get(col, "")) for col in result["columns"]])

    console.print(table)


@app.command()
def mcp(
    source: str = typer.Argument(..., help="Arquivo local ou URL para expor via MCP."),
    contract: Optional[Path] = typer.Option(None, "-c", "--contract", help="Contrato YAML opcional."),
    mask_pii: bool = typer.Option(True, "--mask-pii/--no-mask-pii", help="Mascarar colunas PII/LGPD por padrão."),
) -> None:
    """Inicia servidor MCP local (stdio) com contrato e proteção LGPD para agentes de IA."""
    from norr.mcp_server import NorrMCPServer

    server = NorrMCPServer(dataset_path=source, contract_path=contract, mask_pii=mask_pii)
    server.serve_stdio()


@app.command(name="export-odcs")
def export_odcs_cmd(
    contract: Path = typer.Argument(..., help="Arquivo YAML de contrato Norr a exportar."),
    output: Optional[Path] = typer.Option(None, "-o", "--output", help="Arquivo de saída ODCS v3.0.2."),
) -> None:
    """Converte e exporta um contrato Norr para o padrão aberto ODCS v3.0.2."""
    parsed = load_contract_yaml(contract)
    odcs_yaml = dump_contract_yaml(to_odcs(parsed))
    out_path = output or contract.with_suffix(".odcs.yaml")
    out_path.write_text(odcs_yaml, encoding="utf-8")
    console.print(f"[bold green]Contrato ODCS v3.0.2 salvo em:[/bold green] {out_path}")


@app.command()
def ui(
    host: str = typer.Option("127.0.0.1", "--host", help="Host do servidor web local."),
    port: int = typer.Option(8000, "--port", help="Porta do portal web local."),
    open_browser: bool = typer.Option(False, "--open/--no-open", help="Abrir o navegador automaticamente."),
) -> None:
    """Inicia o portal web local do Norr."""
    import uvicorn

    url = f"http://{host}:{port}"
    console.print(f"[bold green]Portal web Norr rodando em:[/bold green] {url}")
    if open_browser:
        webbrowser.open(url)
    uvicorn.run("norr.web.app:app", host=host, port=port, reload=False)
