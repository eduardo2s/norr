"""Norr CLI — Resend/uv-inspired local-first Data Linter, ODCS v3, Quarantine & MCP."""

from __future__ import annotations

import json
import os
import webbrowser
from pathlib import Path

import polars as pl
import typer
from rich import box
from rich.console import Console
from rich.table import Table

from norr import __version__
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
    help="Norr — Local-first ODCS v3 data contract linter, quarantine & PII-safe DuckDB/MCP.",
    no_args_is_help=True,
)
console = Console()


def _resolve_lang(lang: str | None = None) -> str:
    """Resolve CLI language: explicit flag > NORR_LANG > system locale (defaults to 'en')."""
    raw = (lang or os.getenv("NORR_LANG") or os.getenv("LC_ALL") or os.getenv("LANG") or "en").lower()
    return "pt" if raw.startswith("pt") else "en"


def _tr(lang: str, en: str, pt: str) -> str:
    return pt if lang == "pt" else en


@app.command()
def init(
    source: str = typer.Argument(..., help="Local file (CSV, Parquet, JSON, Excel), glob, or public URL."),
    output: Path | None = typer.Option(None, "-o", "--output", help="Output YAML contract path."),
    owner: str = typer.Option("data-team", "--owner", help="Dataset owner / team name."),
    sheet: str | None = typer.Option(None, "--sheet", help="Excel sheet name (for .xlsx files)."),
    fmt: str = typer.Option("norr", "--format", help="Contract output format: 'norr' or 'odcs' (ODCS v3.0.2)."),
    lang: str | None = typer.Option(None, "--lang", help="Output language: 'en' or 'pt' (auto-detected)."),
) -> None:
    """Infer a data contract (native Norr or ODCS v3.0.2) using Polars."""
    lc = _resolve_lang(lang)
    df = load_dataframe(source, sheet_name=sheet)
    stem = source.rstrip("/").split("/")[-1].split(".")[0] if source.startswith(("http://", "https://")) else Path(source).stem
    contract = infer_contract(df, dataset_name=stem, owner=owner)
    is_odcs = fmt.lower() == "odcs"
    out_obj = to_odcs(contract) if is_odcs else contract
    yaml_text = dump_contract_yaml(out_obj)

    default_name = f"{stem}.odcs.yaml" if is_odcs else f"{stem}.contract.yaml"
    out_path = output or Path(default_name)
    out_path.write_text(yaml_text, encoding="utf-8")

    std_label = "ODCS v3.0.2" if is_odcs else f"Norr v{__version__}"
    console.print(
        f"[bold green]✓[/bold green] [bold]{stem}[/bold] "
        f"[dim]({df.height:,} {_tr(lc, 'rows', 'linhas')} × {df.width} {_tr(lc, 'cols', 'cols')} · {std_label})[/dim]"
    )

    table = Table(box=box.SIMPLE_HEAVY, header_style="bold dim", show_edge=False, pad_edge=False)
    table.add_column(_tr(lc, "Column", "Coluna"), style="cyan", no_wrap=True)
    table.add_column(_tr(lc, "Type", "Tipo"), style="magenta")
    table.add_column(_tr(lc, "Nullable", "Nulos?"), justify="center")
    table.add_column(_tr(lc, "Inferred Rules", "Regras inferidas"), style="green")
    table.add_column(_tr(lc, "PII / Privacy", "LGPD / PII"), style="yellow")

    for col in contract["schema"]:
        rules: list[str] = []
        if col.get("unique"):
            rules.append("unique")
        if "min" in col:
            rules.append(f"min={col['min']}")
        if "max" in col:
            rules.append(f"max={col['max']}")
        if col.get("date_format"):
            rules.append(f"date({col['date_format']})")
        if "allowed_values" in col:
            rules.append(f"enum({len(col['allowed_values'])})")
        if col.get("mixed_numeric_sentinels"):
            rules.append("mixed_type")

        pii = f"PII: {col['pii']}" if col.get("pii") else ("LGPD" if col.get("lgpd_sensitive") else "—")
        null_lbl = _tr(lc, "yes", "sim") if col["nullable"] else _tr(lc, "no", "não")
        table.add_row(col["name"], col["type"], null_lbl, ", ".join(rules) or "—", pii)

    console.print(table)
    console.print(f"[dim]→[/dim] {_tr(lc, 'Contract saved to', 'Contrato salvo em')}: [bold]{out_path}[/bold]")


@app.command()
def check(
    source: str = typer.Argument(..., help="Local file, glob (e.g. 'data/*.parquet'), or URL to validate."),
    contract: Path = typer.Option(..., "-c", "--contract", help="Contract YAML path (Norr or ODCS v3)."),
    quarantine_dir: Path | None = typer.Option(
        None, "--quarantine-dir", help="Directory to export validos.csv and quarentena_erros.csv."
    ),
    html_out: Path | None = typer.Option(None, "--html", help="Save self-contained executive HTML Dossier."),
    goal: str = typer.Option("", "--goal", help="Optional business goal for the HTML Dossier."),
    sheet: str | None = typer.Option(None, "--sheet", help="Excel sheet name (for .xlsx files)."),
    show_pii: bool = typer.Option(False, "--show-pii", help="Show raw PII samples (default: masked)."),
    fmt: str = typer.Option("table", "--format", help="Terminal output format: 'table' or 'json' (CI/CD)."),
    lang: str | None = typer.Option(None, "--lang", help="Output language: 'en' or 'pt' (auto-detected)."),
) -> None:
    """Validate a dataset against a contract (Norr or ODCS v3), split quarantine, and generate HTML dossier."""
    lc = _resolve_lang(lang)
    df = load_dataframe(source, sheet_name=sheet)
    contract_data = load_contract_yaml(contract)
    source_label = Path(source).name if not source.startswith(("http://", "https://")) else source

    cc_cache: dict[str, pl.Series] = {}
    valid_df, q_df = quarantine_dataframe(df, contract_data, cross_column_cache=cc_cache)
    report = validate_dataframe(
        df,
        contract_data,
        mask_pii_samples=not show_pii,
        quarantine_rows=q_df.height,
        cross_column_cache=cc_cache,
        dataset_label=source_label,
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
                    batch_name=source_label,
                    business_goal=goal,
                    quarantine_count=q_df.height,
                    valid_count=valid_df.height,
                ),
                encoding="utf-8",
            )
        if report["status"] == "failed":
            raise typer.Exit(code=1)
        return

    passed = report["status"] == "passed"
    icon = "[bold green]✓[/bold green]" if passed else "[bold red]✗[/bold red]"
    status_label = (
        f"[bold green]{_tr(lc, 'PASSED', 'APROVADO')}[/bold green]"
        if passed
        else f"[bold red]{_tr(lc, 'FAILED', 'REPROVADO')}[/bold red]"
    )
    sc = report["score"]
    p = sc["pillars"]

    console.print(
        f"\n{icon} {status_label}  [bold]{source_label}[/bold]  "
        f"[bold cyan]{sc['total']}/100 ({sc['grade']})[/bold cyan]  "
        f"[dim]· {summary['rows']:,} {_tr(lc, 'rows', 'linhas')} · {summary['duration_ms']} ms[/dim]"
    )
    penalty_note = (
        f" · [red]-{sc['volume_penalty']} pts {_tr(lc, 'quarantine cap', 'penalidade quarentena')}[/red]"
        if sc.get("volume_penalty", 0) > 0
        else ""
    )
    console.print(
        f"  [dim]{_tr(lc, 'Clean', 'Limpas')}: {valid_df.height:,} · "
        f"{_tr(lc, 'Quarantined', 'Quarentena')}: {q_df.height:,} · "
        f"Schema {p['schema']}/25 · {_tr(lc, 'Completeness', 'Completude')} {p['completeness']}/25 · "
        f"{_tr(lc, 'Rules', 'Regras')} {p['rules']}/25 · PII {p['lgpd']}/25 ({sc['pii_columns_detected']} cols)[/dim]{penalty_note}"
    )

    if report["violations"]:
        table = Table(box=box.SIMPLE_HEAVY, header_style="bold dim", show_edge=False, pad_edge=False)
        table.add_column(_tr(lc, "Level", "Nível"), no_wrap=True)
        table.add_column(_tr(lc, "Column", "Coluna"), style="cyan")
        table.add_column(_tr(lc, "Rule", "Regra"), style="magenta")
        table.add_column(_tr(lc, "Details", "Detalhes"))
        table.add_column(_tr(lc, "Samples", "Amostras"), style="dim")

        for v in report["violations"]:
            sev = (
                f"[bold red]{_tr(lc, 'ERROR', 'ERRO')}[/bold red]"
                if v["severity"] == "error"
                else f"[bold yellow]{_tr(lc, 'WARN', 'AVISO')}[/bold yellow]"
            )
            samples = ", ".join(str(s) for s in v.get("samples", [])[:4]) or "—"
            table.add_row(sev, v["column"], v["rule"], v["message"], samples)

        console.print(table)

    if quarantine_dir:
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        valid_path = quarantine_dir / "validos.csv"
        q_path = quarantine_dir / "quarentena_erros.csv"
        valid_df.write_csv(valid_path)
        q_df.write_csv(q_path)
        console.print(f"[dim]→[/dim] {_tr(lc, 'Quarantine exported', 'Quarentena exportada')}: [bold]{valid_path}[/bold], [bold]{q_path}[/bold]")

    if html_out:
        html_doc = render_html_report(
            contract=contract_data,
            report=report,
            batch_name=source_label,
            business_goal=goal,
            quarantine_count=q_df.height,
            valid_count=valid_df.height,
        )
        html_out.write_text(html_doc, encoding="utf-8")
        console.print(f"[dim]→[/dim] {_tr(lc, 'HTML Dossier saved', 'Dossiê HTML salvo')}: [bold]{html_out}[/bold]")

    if not passed:
        raise typer.Exit(code=1)


@app.command()
def diff(
    source: str = typer.Argument(..., help="Local file, glob, or URL of real data."),
    contract: Path = typer.Option(..., "-c", "--contract", help="Declared YAML contract (Norr or ODCS v3)."),
    sheet: str | None = typer.Option(None, "--sheet", help="Excel sheet name (for .xlsx files)."),
    fmt: str = typer.Option("table", "--format", help="Output format: 'table' or 'json' (CI/CD)."),
    lang: str | None = typer.Option(None, "--lang", help="Output language: 'en' or 'pt' (auto-detected)."),
) -> None:
    """Compare a declared contract against real inferred data (catches breaking drift & PII gaps)."""
    lc = _resolve_lang(lang)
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

    in_sync = result["in_sync"]
    has_breaking = s["breaking"] > 0 or s["lgpd_gaps"] > 0
    icon = "[bold green]✓[/bold green]" if in_sync else ("[bold red]✗[/bold red]" if has_breaking else "[bold yellow]![/bold yellow]")
    color = "green" if in_sync else ("red" if has_breaking else "yellow")
    status = _tr(lc, "IN SYNC", "EM SINCRONIA") if in_sync else _tr(lc, "DIVERGENCES FOUND", "DIVERGÊNCIAS ENCONTRADAS")

    console.print(
        f"\n{icon} [bold {color}]{status}[/bold {color}]  [bold]{contract.name}[/bold] [dim]vs[/dim] [bold]{Path(source).name}[/bold]"
    )
    console.print(
        f"  [dim]Total: {s['total_differences']} · "
        f"{_tr(lc, 'Breaking', 'Quebras')}: {s['breaking']} · "
        f"{_tr(lc, 'PII/LGPD', 'LGPD')}: {s['lgpd_gaps']} · "
        f"Shadow cols: {s['drift']} · "
        f"{_tr(lc, 'Suggestions', 'Sugestões')}: {s['suggestions']}[/dim]"
    )

    if result["differences"]:
        table = Table(box=box.SIMPLE_HEAVY, header_style="bold dim", show_edge=False, pad_edge=False)
        table.add_column(_tr(lc, "Type", "Tipo"), no_wrap=True)
        table.add_column(_tr(lc, "Column", "Coluna"), style="cyan")
        table.add_column(_tr(lc, "Field", "Campo"), style="magenta")
        table.add_column(_tr(lc, "Declared", "Declarado"))
        table.add_column(_tr(lc, "Inferred", "Inferido"))
        table.add_column(_tr(lc, "Note", "Observação"))

        badge_map = {
            "breaking": f"[bold red]{_tr(lc, 'BREAKING', 'QUEBRA')}[/bold red]",
            "lgpd_gap": "[bold red]PII/LGPD[/bold red]",
            "drift": "[bold yellow]DRIFT[/bold yellow]",
            "suggestion": f"[bold cyan]{_tr(lc, 'HINT', 'SUGESTÃO')}[/bold cyan]",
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

    if has_breaking:
        raise typer.Exit(code=1)


@app.command()
def ask(
    source: str = typer.Argument(..., help="Local file or URL to query."),
    question: str = typer.Argument(
        ...,
        help="Natural-language question or DuckDB SQL (table name is always 'data', e.g. 'SELECT * FROM data LIMIT 10').",
    ),
    contract: Path | None = typer.Option(None, "-c", "--contract", help="Optional YAML contract for PII/LGPD context."),
    mask_pii: bool = typer.Option(True, "--mask-pii/--no-mask-pii", help="Pseudonymize PII/LGPD columns automatically."),
    lang: str | None = typer.Option(None, "--lang", help="Output language: 'en' or 'pt' (auto-detected)."),
) -> None:
    """Query a dataset via read-only DuckDB sandbox (use table 'data' in SQL queries)."""
    lc = _resolve_lang(lang)
    df = load_dataframe(source)
    inferred = infer_contract(df, dataset_name="dataset")
    contract_data = load_contract_yaml(contract) if contract else inferred
    query_df = mask_pii_dataframe(df, contract_data, extra_contract=inferred) if mask_pii else df
    result = ask_dataset(query_df, question, contract=contract_data)

    console.print(f"\n[bold cyan]→[/bold cyan] [cyan]{result['sql']}[/cyan]")
    console.print(
        f"  [dim]DuckDB ({result['mode']}) · {result['total_rows']:,} {_tr(lc, 'rows', 'linhas')} · "
        f"PII mask={'ON' if mask_pii else 'OFF'}[/dim]"
    )

    table = Table(box=box.SIMPLE_HEAVY, header_style="bold dim", show_edge=False, pad_edge=False)
    for col in result["columns"]:
        table.add_column(str(col))

    for row in result["rows"][:25]:
        table.add_row(*[str(row.get(col, "")) for col in result["columns"]])

    console.print(table)


@app.command()
def mcp(
    source: str = typer.Argument(..., help="Local file or URL to expose via MCP."),
    contract: Path | None = typer.Option(None, "-c", "--contract", help="Optional YAML contract."),
    mask_pii: bool = typer.Option(True, "--mask-pii/--no-mask-pii", help="Mask PII/LGPD columns by default."),
) -> None:
    """Start local MCP server (stdio) with contract guard and PII pseudonymization for AI agents."""
    from norr.mcp_server import NorrMCPServer

    server = NorrMCPServer(dataset_path=source, contract_path=contract, mask_pii=mask_pii)
    server.serve_stdio()


@app.command(name="export-odcs")
def export_odcs_cmd(
    contract: Path = typer.Argument(..., help="Norr YAML contract file to export."),
    output: Path | None = typer.Option(None, "-o", "--output", help="Output ODCS v3.0.2 YAML file."),
    lang: str | None = typer.Option(None, "--lang", help="Output language: 'en' or 'pt' (auto-detected)."),
) -> None:
    """Convert and export a Norr contract to Open Data Contract Standard (ODCS v3.0.2)."""
    lc = _resolve_lang(lang)
    parsed = load_contract_yaml(contract)
    odcs_yaml = dump_contract_yaml(to_odcs(parsed))
    out_path = output or contract.with_suffix(".odcs.yaml")
    out_path.write_text(odcs_yaml, encoding="utf-8")
    console.print(f"[bold green]✓[/bold green] {_tr(lc, 'ODCS v3.0.2 contract saved to', 'Contrato ODCS v3.0.2 salvo em')}: [bold]{out_path}[/bold]")


@app.command()
def ui(
    host: str = typer.Option("127.0.0.1", "--host", help="Local web server host."),
    port: int = typer.Option(8000, "--port", help="Local web portal port."),
    open_browser: bool = typer.Option(False, "--open/--no-open", help="Open browser automatically."),
    lang: str | None = typer.Option(None, "--lang", help="Output language: 'en' or 'pt' (auto-detected)."),
) -> None:
    """Start the Norr local Web Portal."""
    import uvicorn

    lc = _resolve_lang(lang)
    url = f"http://{host}:{port}"
    console.print(f"[bold green]✓[/bold green] {_tr(lc, 'Norr Web Portal running at', 'Portal web Norr rodando em')}: [bold cyan]{url}[/bold cyan]")
    if open_browser:
        webbrowser.open(url)
    uvicorn.run("norr.web.app:app", host=host, port=port, reload=False)
