"""Motor analítico DuckDB (sandbox read-only + zero-copy via Arrow) + tradutor de perguntas."""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import urllib.request
from decimal import Decimal
from typing import Any

import duckdb
import polars as pl

SQL_PREFIXES = ("select", "with", "describe", "summarize", "show")
FORBIDDEN_SQL_RE = re.compile(
    r"\b(copy|attach|detach|install|load|pragma|set|call|export|import|create|drop|alter|insert|update|delete)\b",
    re.IGNORECASE,
)
_SQL_QUOTED_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")


def _strip_sql_literals(sql: str) -> str:
    """Remove literais de string e identificadores entre aspas antes de checar comandos proibidos."""
    return _SQL_QUOTED_RE.sub(" ", sql)


def _quote_ident(name: str) -> str:
    """Escapa identificadores SQL com aspas duplas de forma segura."""
    return '"' + name.replace('"', '""') + '"'


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def run_sql(df: pl.DataFrame, sql: str, limit: int = 200) -> dict[str, Any]:
    """Executa SQL read-only isolado em DuckDB (sem acesso externo nem multi-statement)."""
    cleaned = sql.strip().rstrip(";").strip()
    lowered = cleaned.lower()
    if not lowered.startswith(SQL_PREFIXES):
        raise ValueError("Apenas consultas SQL de leitura (SELECT/WITH/SUMMARIZE/DESCRIBE/SHOW) são permitidas.")

    safe_limit = max(1, min(int(limit), 1000))

    con = duckdb.connect(database=":memory:")
    try:
        # Exige statement único antes de executar
        stmts = con.extract_statements(cleaned)
        if len(stmts) != 1:
            raise ValueError("Apenas uma única instrução SQL por consulta é permitida.")

        # Bloqueia comandos administrativos ou de escrita fora de literais/identificadores
        if FORBIDDEN_SQL_RE.search(_strip_sql_literals(cleaned)):
            raise ValueError("Comando SQL não permitido em modo somente leitura.")

        con.register("data", df.to_arrow())
        # Trava acesso externo a disco/HTTP/extensões após registrar a tabela Arrow em memória
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")

        rel = con.sql(cleaned)
        limited_df = rel.limit(safe_limit + 1).pl()
        truncated = limited_df.height > safe_limit
        preview = limited_df.head(safe_limit)
        safe_rows = [
            {k: _json_safe(v) for k, v in row.items()}
            for row in preview.to_dicts()
        ]
        return {
            "sql": cleaned,
            "columns": preview.columns,
            "rows": safe_rows,
            "total_rows": preview.height,
            "truncated": truncated,
        }
    finally:
        con.close()


def _schema_context(df: pl.DataFrame, contract: dict[str, Any] | None = None) -> str:
    cols = [f"- {name} ({dtype})" for name, dtype in zip(df.columns, df.dtypes)]
    ctx = "Tabela DuckDB: `data`\nColunas:\n" + "\n".join(cols)
    if contract:
        ctx += "\nContrato de dados (YAML resumo): " + json.dumps(contract.get("schema", []), ensure_ascii=False)
    return ctx


def _generate_sql_with_llm(question: str, df: pl.DataFrame, contract: dict[str, Any] | None = None) -> str | None:
    """Usa GEMINI_API_KEY (via header seguro) ou OPENAI_API_KEY se configurados no ambiente."""
    prompt = (
        "Você é um especialista em DuckDB SQL. Converta a pergunta do usuário em uma ÚNICA consulta SQL "
        "read-only usando a tabela chamada `data`. Retorne APENAS o SQL puro, sem markdown ou explicações.\n\n"
        f"{_schema_context(df, contract)}\n\nPergunta: {question}"
    )

    gemini_key = os.getenv("GEMINI_API_KEY")
    if gemini_key:
        url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["candidates"][0]["content"]["parts"][0]["text"]
        return re.sub(r"^```(?:sql)?|```$", "", text.strip(), flags=re.IGNORECASE | re.MULTILINE).strip()

    openai_key = os.getenv("OPENAI_API_KEY")
    if openai_key:
        url = "https://api.openai.com/v1/chat/completions"
        payload = json.dumps(
            {
                "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {openai_key}",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["choices"][0]["message"]["content"]
        return re.sub(r"^```(?:sql)?|```$", "", text.strip(), flags=re.IGNORECASE | re.MULTILINE).strip()

    return None


def _heuristic_sql(question: str, df: pl.DataFrame) -> tuple[str, str]:
    """Fallback local sem API key: converte perguntas comuns em SQL DuckDB seguro."""
    q = question.lower().strip()
    num_cols = [c for c, dt in zip(df.columns, df.dtypes) if dt.is_numeric()]
    str_cols = [c for c, dt in zip(df.columns, df.dtypes) if dt in (pl.String, pl.Utf8)]

    limit_match = re.search(r"\b(?:top|maiores|primeiros?)\s+(\d{1,3})\b", q)
    top_n = max(1, min(int(limit_match.group(1)), 100)) if limit_match else 10

    if any(k in q for k in ("resumo", "estatistica", "estatística", "summarize", "perfil")):
        return "SUMMARIZE data", "Resumo estatístico gerado localmente via DuckDB."

    if any(k in q for k in ("nulo", "nulos", "vazio", "faltando")):
        exprs = [
            f"SUM(CASE WHEN {_quote_ident(c)} IS NULL THEN 1 ELSE 0 END) AS {_quote_ident(f'{c}_nulos')}"
            for c in df.columns
        ]
        return f"SELECT {', '.join(exprs)} FROM data", "Contagem de nulos por coluna via DuckDB."

    for col in str_cols:
        if col.lower() in q:
            q_col = _quote_ident(col)
            if num_cols:
                metric = num_cols[-1]
                for nc in num_cols:
                    if nc.lower() in q:
                        metric = nc
                        break
                q_metric = _quote_ident(metric)
                sql = (
                    f"SELECT {q_col}, COUNT(*) AS registros, "
                    f"ROUND(SUM({q_metric}), 2) AS {_quote_ident(f'total_{metric}')}, "
                    f"ROUND(AVG({q_metric}), 2) AS {_quote_ident(f'media_{metric}')} "
                    f"FROM data GROUP BY 1 ORDER BY 3 DESC LIMIT 20"
                )
                return sql, f"Agrupamento por '{col}' somando '{metric}' (modo local sem LLM)."
            return (
                f"SELECT {q_col}, COUNT(*) AS registros FROM data GROUP BY 1 ORDER BY 2 DESC LIMIT 20",
                f"Contagem por '{col}' (modo local sem LLM).",
            )

    if any(k in q for k in ("maior", "maiores", "top")) and num_cols:
        metric = num_cols[-1]
        for nc in num_cols:
            if nc.lower() in q:
                metric = nc
                break
        return (
            f"SELECT * FROM data ORDER BY {_quote_ident(metric)} DESC LIMIT {top_n}",
            f"Top {top_n} registros ordenados por '{metric}' (modo local sem LLM).",
        )

    return (
        "SELECT * FROM data LIMIT 15",
        "Pergunta livre não reconhecida no modo offline — exibindo amostra. Use SQL direto ou configure GEMINI_API_KEY / OPENAI_API_KEY.",
    )


def ask_dataset(
    df: pl.DataFrame,
    question: str,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Responde a uma pergunta (SQL direto, LLM ou fallback heurístico) usando DuckDB."""
    stripped = question.strip()
    if stripped.lower().startswith(SQL_PREFIXES):
        result = run_sql(df, stripped)
        result["mode"] = "sql"
        result["note"] = "Consulta SQL executada diretamente no DuckDB (sandbox somente leitura)."
        return result

    llm_sql = _generate_sql_with_llm(stripped, df, contract)
    if llm_sql:
        result = run_sql(df, llm_sql)
        result["mode"] = "llm"
        result["note"] = "SQL gerado por LLM com contexto do contrato e executado no DuckDB."
        return result

    sql, note = _heuristic_sql(stripped, df)
    result = run_sql(df, sql)
    result["mode"] = "local_heuristic"
    result["note"] = note
    return result
