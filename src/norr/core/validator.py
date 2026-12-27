"""Validador de contratos, quarentena, scoring ponderado e pseudonimização LGPD vetorizada com Polars."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from copy import deepcopy
from typing import Any

import duckdb
import polars as pl

from norr.core.contract import is_primary_key_name, map_polars_dtype
from norr.core.engine import FORBIDDEN_SQL_RE, _strip_sql_literals

_SESSION_SALT = secrets.token_bytes(32)
_BR_DEC_PATTERN = r"^-?\d{1,3}(\.\d{3})*,\d+$|^-?\d+,\d+$"


def _types_compatible(expected: str, actual: str) -> bool:
    if expected == "any" or actual == "any":
        return True
    if expected == actual:
        return True
    return bool(expected == "float" and actual == "integer")


def _pseudonymize_value(val: Any, kind: str) -> str | None:
    """Gera pseudônimo determinístico por sessão (preserva GROUP BY e COUNT DISTINCT sem vazar PII)."""
    if val is None:
        return None
    text = str(val).strip()
    if not text:
        return None
    digest = hmac.new(_SESSION_SALT, text.encode("utf-8"), hashlib.sha256).hexdigest()[:8]
    if kind == "email":
        return f"em_{digest}@masked.lgpd"
    return f"{kind}_{digest}"


def mask_pii_dataframe(
    df: pl.DataFrame,
    contract: dict[str, Any] | None,
    extra_contract: dict[str, Any] | None = None,
) -> pl.DataFrame:
    """Pseudonimiza PII + lgpd_sensitive de forma vetorizada (calcula HMAC apenas sobre valores únicos)."""
    pii_cols: dict[str, str] = {}
    for src in (extra_contract, contract):
        if not src:
            continue
        for col in src.get("schema", []):
            if col.get("pii"):
                pii_cols[col["name"]] = str(col["pii"])
            elif col.get("lgpd_sensitive"):
                pii_cols.setdefault(col["name"], "lgpd")
    if not pii_cols:
        return df

    exprs: list[pl.Expr] = []
    for col_name in df.columns:
        if col_name not in pii_cols:
            exprs.append(pl.col(col_name))
            continue

        kind = pii_cols[col_name]
        str_col = df[col_name].cast(pl.String)
        uniques = str_col.drop_nulls().unique().to_list()
        if not uniques:
            exprs.append(pl.col(col_name).cast(pl.String))
            continue
        mapping = {u: _pseudonymize_value(u, kind) for u in uniques}
        exprs.append(pl.col(col_name).cast(pl.String).replace_strict(mapping, default=None).alias(col_name))

    return df.select(exprs)


def _cast_numeric_string_expr(col_name: str, expected_type: str) -> pl.Expr:
    """Converte string numérica preservando decimais EN ('12.50') e BR ('1.250,90') sem corromper nenhum dos dois."""
    stripped = pl.col(col_name).cast(pl.String).str.strip_chars()
    if expected_type == "integer":
        return stripped.cast(pl.Int64, strict=False)
    # Só remove '.' e troca ',' por '.' quando o valor casa explicitamente com decimal BR!
    normalized = (
        pl.when(stripped.str.contains(_BR_DEC_PATTERN))
        .then(stripped.str.replace_all(r"\.", "").str.replace(",", "."))
        .otherwise(stripped)
    )
    return normalized.cast(pl.Float64, strict=False)


def _eval_cross_column_mask(df: pl.DataFrame, expr: str) -> pl.Series:
    """Avalia uma expressão booleana cross-column (ex: 'total >= 0' ou '\"End\" >= \"Start\"') em DuckDB sandbox.
    Retorna máscara booleana onde True = linha VIOLOU a regra."""
    cleaned = expr.strip().rstrip(";").strip()
    if FORBIDDEN_SQL_RE.search(_strip_sql_literals(cleaned)):
        raise ValueError(f"Expressão não permitida em regra cross-column: {expr}")

    con = duckdb.connect(database=":memory:")
    try:
        con.register("data", df.to_arrow())
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        res = con.sql(f"SELECT COALESCE(NOT ({cleaned}), false) AS __violated FROM data").pl()
        return res["__violated"]
    finally:
        con.close()


def _date_invalid_expr(col_name: str, date_format: str) -> pl.Expr:
    """Valida calendário real (rejeita 31/02/2024 e 32/13/2026) usando parser nativo do Polars."""
    stripped = pl.col(col_name).cast(pl.String).str.strip_chars()
    if date_format == "dd/mm/yyyy":
        parsed = stripped.str.to_date("%d/%m/%Y", strict=False)
    elif date_format == "yyyy-mm-dd":
        parsed = stripped.str.to_date("%Y-%m-%d", strict=False)
    else:
        parsed = stripped.str.to_datetime(strict=False)
    return pl.col(col_name).is_not_null() & parsed.is_null()


def validate_dataframe(
    df: pl.DataFrame,
    contract: dict[str, Any],
    mask_pii_samples: bool = True,
    quarantine_rows: int | None = None,
    cross_column_cache: dict[str, pl.Series] | None = None,
    dataset_label: str | None = None,
) -> dict[str, Any]:
    """Valida um Polars DataFrame contra um contrato com score ponderado e amostras PII mascaradas por padrão."""
    started = time.perf_counter()

    schema_specs: list[dict[str, Any]] = contract.get("schema", [])
    metadata: dict[str, Any] = contract.get("metadata", {})
    allow_extra = bool(metadata.get("allow_extra_columns", False))

    expected_cols = {col["name"]: col for col in schema_specs}
    actual_cols = set(df.columns)

    missing_columns = [c for c in expected_cols if c not in actual_cols]
    extra_columns = [c for c in df.columns if c not in expected_cols]

    violations: list[dict[str, Any]] = []
    checks_total = 0
    checks_passed = 0

    def _safe_samples(samples: list[Any], spec: dict[str, Any]) -> list[Any]:
        if mask_pii_samples and (spec.get("pii") or spec.get("lgpd_sensitive")):
            kind = str(spec.get("pii") or "lgpd")
            return [_pseudonymize_value(s, kind) for s in samples]
        return samples

    checks_total += 1
    if missing_columns:
        violations.append(
            {
                "column": ", ".join(missing_columns),
                "rule": "missing_columns",
                "severity": "error",
                "message": f"Colunas obrigatórias ausentes no lote: {', '.join(missing_columns)}",
                "failed_rows": df.height,
                "samples": [],
            }
        )
    else:
        checks_passed += 1

    checks_total += 1
    if extra_columns and not allow_extra:
        violations.append(
            {
                "column": ", ".join(extra_columns),
                "rule": "unexpected_columns",
                "severity": "warning",
                "message": f"Schema drift: colunas novas não previstas no contrato: {', '.join(extra_columns)}",
                "failed_rows": 0,
                "samples": extra_columns,
            }
        )
    else:
        checks_passed += 1

    row_count = df.height

    for col_name, spec in expected_cols.items():
        if col_name not in actual_cols:
            continue

        series = df[col_name]
        actual_type = map_polars_dtype(series.dtype)
        expected_type = spec.get("type", "string")

        # Tipo misto (coluna numérica contaminada por sentinelas textuais como 'ERROR'/'UNKNOWN')
        if spec.get("mixed_numeric_sentinels") and actual_type == "string":
            checks_total += 1
            casted = df.select(_cast_numeric_string_expr(col_name, "float")).to_series()
            bad_mask = series.is_not_null() & casted.is_null()
            failed_rows = int(bad_mask.sum())
            if failed_rows > 0:
                bad_samples = series.filter(bad_mask).unique().head(5).to_list()
                violations.append(
                    {
                        "column": col_name,
                        "rule": "mixed_type",
                        "severity": "error",
                        "message": f"Coluna numérica contaminada por {failed_rows} valores textuais/sentinelas inválidos",
                        "failed_rows": failed_rows,
                        "samples": _safe_samples(bad_samples, spec),
                    }
                )
            else:
                checks_passed += 1

        checks_total += 1
        type_ok = _types_compatible(expected_type, actual_type)
        if not type_ok:
            bad_samples: list[Any] = []
            failed_rows = row_count
            if actual_type == "string" and expected_type in {"integer", "float"}:
                casted = df.select(_cast_numeric_string_expr(col_name, expected_type)).to_series()
                bad_mask = series.is_not_null() & casted.is_null()
                failed_rows = int(bad_mask.sum())
                bad_samples = series.filter(bad_mask).head(5).to_list()
            violations.append(
                {
                    "column": col_name,
                    "rule": "type",
                    "severity": "error",
                    "message": f"Tipo incompatível: esperado '{expected_type}', recebido '{actual_type}'",
                    "failed_rows": failed_rows,
                    "samples": _safe_samples(bad_samples, spec),
                }
            )
        else:
            checks_passed += 1

        checks_total += 1
        nan_count = int(series.is_nan().sum()) if series.dtype.is_float() else 0
        null_count = series.null_count() + nan_count
        null_ratio = (null_count / row_count) if row_count > 0 else 0.0
        nullable = bool(spec.get("nullable", True))
        max_null_ratio = float(spec.get("max_null_ratio", 1.0 if nullable else 0.0))

        # Tolerância 1e-5 evita falso positivo de ponto flutuante (0.2% > 0.2%)
        if (not nullable and null_count > 0) or (null_ratio > max_null_ratio + 1e-5):
            violations.append(
                {
                    "column": col_name,
                    "rule": "nullability",
                    "severity": "error",
                    "message": (
                        f"Nulos/NaN acima do permitido: {null_count} linhas ({null_ratio:.1%}), "
                        f"máximo permitido {max_null_ratio:.1%}"
                    ),
                    "failed_rows": null_count,
                    "samples": [],
                }
            )
        else:
            checks_passed += 1

        if spec.get("unique"):
            checks_total += 1
            dup_mask = series.is_not_null() & series.is_duplicated()
            dup_rows = int(dup_mask.sum())
            if dup_rows > 0:
                n_distinct = series.drop_nulls().n_unique()
                dup_samples = series.filter(dup_mask).unique().head(5).to_list()
                violations.append(
                    {
                        "column": col_name,
                        "rule": "unique",
                        "severity": "error",
                        "message": f"Valores duplicados: {dup_rows} linhas em colisão ({n_distinct} distintos em {row_count} linhas)",
                        "failed_rows": dup_rows,
                        "samples": _safe_samples(dup_samples, spec),
                    }
                )
            else:
                checks_passed += 1

        if expected_type in {"integer", "float"} and ("min" in spec or "max" in spec):
            if series.dtype.is_numeric():
                clean_num = series.filter(~series.is_nan()) if series.dtype.is_float() else series
            elif actual_type == "string":
                clean_num = df.select(_cast_numeric_string_expr(col_name, expected_type)).to_series().drop_nulls()
            else:
                clean_num = None

            if clean_num is not None:
                if "min" in spec:
                    checks_total += 1
                    min_limit = spec["min"]
                    bad_min = clean_num.filter(clean_num < min_limit)
                    if bad_min.len() > 0:
                        violations.append(
                            {
                                "column": col_name,
                                "rule": "min",
                                "severity": "error",
                                "message": f"{bad_min.len()} linhas abaixo do mínimo permitido ({min_limit})",
                                "failed_rows": bad_min.len(),
                                "samples": _safe_samples(bad_min.head(5).to_list(), spec),
                            }
                        )
                    else:
                        checks_passed += 1

                if "max" in spec:
                    checks_total += 1
                    max_limit = spec["max"]
                    bad_max = clean_num.filter(clean_num > max_limit)
                    if bad_max.len() > 0:
                        violations.append(
                            {
                                "column": col_name,
                                "rule": "max",
                                "severity": "warning",
                                "message": f"{bad_max.len()} linhas acima do teto esperado ({max_limit})",
                                "failed_rows": bad_max.len(),
                                "samples": _safe_samples(bad_max.head(5).to_list(), spec),
                            }
                        )
                    else:
                        checks_passed += 1

        # Datas reais (calendário) ou regex customizada
        if spec.get("date_format") and actual_type == "string":
            checks_total += 1
            bad_mask = df.select(_date_invalid_expr(col_name, str(spec["date_format"]))).to_series()
            bad_count = int(bad_mask.sum())
            if bad_count > 0:
                bad_samples = series.filter(bad_mask).unique().head(5).to_list()
                violations.append(
                    {
                        "column": col_name,
                        "rule": "date_format",
                        "severity": "error",
                        "message": f"{bad_count} datas inválidas no calendário ({spec['date_format']})",
                        "failed_rows": bad_count,
                        "samples": _safe_samples(bad_samples, spec),
                    }
                )
            else:
                checks_passed += 1
        elif "regex" in spec:
            checks_total += 1
            pattern = str(spec["regex"])
            str_series = series.drop_nulls().cast(pl.String).str.strip_chars()
            bad_regex = str_series.filter(~str_series.str.contains(pattern))
            if bad_regex.len() > 0:
                violations.append(
                    {
                        "column": col_name,
                        "rule": "regex",
                        "severity": "error",
                        "message": f"{bad_regex.len()} linhas não correspondem ao padrão esperado",
                        "failed_rows": bad_regex.len(),
                        "samples": _safe_samples(bad_regex.unique().head(5).to_list(), spec),
                    }
                )
            else:
                checks_passed += 1

        if "allowed_values" in spec:
            checks_total += 1
            allowed = {str(v) for v in spec["allowed_values"]}
            str_series = series.drop_nulls().cast(pl.String)
            bad_vals = str_series.filter(~str_series.is_in(list(allowed)))
            if bad_vals.len() > 0:
                violations.append(
                    {
                        "column": col_name,
                        "rule": "allowed_values",
                        "severity": "error",
                        "message": (
                            f"{bad_vals.len()} linhas com valores fora do domínio permitido "
                            f"({', '.join(sorted(allowed))})"
                        ),
                        "failed_rows": bad_vals.len(),
                        "samples": _safe_samples(bad_vals.unique().head(5).to_list(), spec),
                    }
                )
            else:
                checks_passed += 1

    # Regras declarativas cross-column (ex: "Discharge Date" >= "Date of Admission")
    for idx, rule_spec in enumerate(contract.get("rules", [])):
        if not isinstance(rule_spec, dict) or not rule_spec.get("expr"):
            continue
        checks_total += 1
        rule_name = str(rule_spec.get("name") or f"rule_{idx + 1}")
        rule_expr = str(rule_spec["expr"])
        rule_sev = str(rule_spec.get("severity") or "error")
        try:
            if cross_column_cache is not None and rule_expr in cross_column_cache:
                violated_mask = cross_column_cache[rule_expr]
            else:
                violated_mask = _eval_cross_column_mask(df, rule_expr)
                if cross_column_cache is not None:
                    cross_column_cache[rule_expr] = violated_mask
            failed_count = int(violated_mask.sum())
            if failed_count > 0:
                bad_rows_idx = violated_mask.arg_true().head(5).to_list()
                row_samples = [f"row #{r + 1}" for r in bad_rows_idx]
                violations.append(
                    {
                        "column": rule_name,
                        "rule": "cross_column",
                        "severity": rule_sev,
                        "message": f"Regra '{rule_expr}' violada em {failed_count} linhas",
                        "failed_rows": failed_count,
                        "samples": row_samples,
                    }
                )
            else:
                checks_passed += 1
        except Exception as exc:
            violations.append(
                {
                    "column": rule_name,
                    "rule": "cross_column",
                    "severity": "error",
                    "message": f"Erro ao avaliar regra '{rule_expr}': {exc}",
                    "failed_rows": row_count,
                    "samples": [],
                }
            )

    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    has_errors = any(v["severity"] == "error" for v in violations)

    # Data Lighthouse Score (0-100) ponderado por regras + volume real afetado
    schema_pts = 25
    if missing_columns:
        schema_pts = 0
    else:
        type_errors = sum(1 for v in violations if v["rule"] in {"type", "mixed_type"})
        schema_pts = max(0, 25 - (type_errors * 10) - (5 if extra_columns and not allow_extra else 0))

    null_errors = sum(1 for v in violations if v["rule"] == "nullability")
    completeness_pts = max(0, 25 - null_errors * 8)

    rule_errors = sum(1 for v in violations if v["severity"] == "error" and v["rule"] in {"unique", "min", "allowed_values", "regex", "date_format", "cross_column"})
    rule_warns = sum(1 for v in violations if v["severity"] == "warning" and v["rule"] in {"max", "min", "cross_column"})
    rules_pts = max(0, 25 - rule_errors * 6 - rule_warns * 2)

    pii_cols = [c["name"] for c in schema_specs if c.get("pii") or c.get("lgpd_sensitive")]
    pii_violated = sum(
        1
        for v in violations
        if v["severity"] == "error"
        and (
            v["column"] in pii_cols
            or (v["rule"] == "missing_columns" and any(mc in pii_cols for mc in missing_columns))
        )
    )
    lgpd_pts = max(0, 25 - pii_violated * 8)

    raw_score = schema_pts + completeness_pts + rules_pts + lgpd_pts

    # Ponderação volumétrica: evita Grade A/B quando grande parte das linhas falhou
    reject_ratio = 0.0
    if row_count > 0:
        max_failed = max((int(v.get("failed_rows", 0)) for v in violations if v["severity"] == "error"), default=0)
        eff_rejected = max(quarantine_rows or 0, max_failed)
        reject_ratio = min(1.0, eff_rejected / row_count)
        # Se >50% das linhas foram rejeitadas, teto proporcional (ex: 100% rejeitadas -> máx 35/100)
        volume_cap = round(100 - (reject_ratio * 65))
        total_score = min(raw_score, volume_cap)
    else:
        total_score = raw_score

    volume_penalty = max(0, raw_score - total_score)

    if total_score >= 90:
        grade = "A"
    elif total_score >= 75:
        grade = "B"
    elif total_score >= 60:
        grade = "C"
    elif total_score >= 40:
        grade = "D"
    else:
        grade = "F"

    return {
        "status": "failed" if has_errors else "passed",
        "score": {
            "total": total_score,
            "raw_total": raw_score,
            "volume_penalty": volume_penalty,
            "reject_ratio": round(reject_ratio, 4),
            "grade": grade,
            "pillars": {
                "schema": schema_pts,
                "completeness": completeness_pts,
                "rules": rules_pts,
                "lgpd": lgpd_pts,
            },
            "pii_columns_detected": len(pii_cols),
        },
        "summary": {
            "dataset": dataset_label or metadata.get("name", "dataset"),
            "rows": row_count,
            "columns": df.width,
            "checks_total": checks_total,
            "checks_passed": checks_passed,
            "checks_failed": checks_total - checks_passed,
            "errors": sum(1 for v in violations if v["severity"] == "error"),
            "warnings": sum(1 for v in violations if v["severity"] == "warning"),
            "duration_ms": elapsed_ms,
        },
        "schema_drift": {
            "missing_columns": missing_columns,
            "extra_columns": extra_columns,
        },
        "violations": violations,
    }


def quarantine_dataframe(
    df: pl.DataFrame,
    contract: dict[str, Any],
    cross_column_cache: dict[str, pl.Series] | None = None,
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Separa um DataFrame em (linhas_validas, linhas_quarentena_com_motivo) de forma consistente."""
    reason_col_name = "_motivo_erro" if "_motivo_erro" not in df.columns else "_norr_motivo_erro"
    tmp_col = "__norr_quarantine_reason__"

    if df.height == 0:
        return df, df.with_columns(pl.lit("").alias(reason_col_name))

    actual_cols = set(df.columns)
    expected_cols = [spec["name"] for spec in contract.get("schema", [])]
    missing_cols = [c for c in expected_cols if c not in actual_cols]

    if missing_cols:
        msg = f"colunas obrigatórias ausentes: {', '.join(missing_cols)}"
        return df.head(0), df.with_columns(pl.lit(msg).alias(reason_col_name))

    reason_exprs: list[pl.Expr] = []
    row_count = df.height

    for spec in contract.get("schema", []):
        col_name = spec["name"]
        series = df[col_name]
        actual_type = map_polars_dtype(series.dtype)
        expected_type = spec.get("type", "string")
        type_ok = _types_compatible(expected_type, actual_type)

        if spec.get("mixed_numeric_sentinels") and actual_type == "string":
            bad_cast = pl.col(col_name).is_not_null() & _cast_numeric_string_expr(col_name, "float").is_null()
            reason_exprs.append(
                pl.when(bad_cast)
                .then(pl.lit(f"{col_name}: valor textual/sentinela em coluna numérica"))
                .otherwise(pl.lit(None))
            )

        is_missing_expr = pl.col(col_name).is_null() | pl.col(col_name).is_nan() if series.dtype.is_float() else pl.col(col_name).is_null()
        nan_count = int(series.is_nan().sum()) if series.dtype.is_float() else 0
        null_ratio = (series.null_count() + nan_count) / row_count
        nullable = bool(spec.get("nullable", True))
        max_null_ratio = float(spec.get("max_null_ratio", 1.0 if nullable else 0.0))

        if not nullable or (null_ratio > max_null_ratio + 1e-5):
            reason_exprs.append(
                pl.when(is_missing_expr)
                .then(pl.lit(f"{col_name}: nulo/NaN não permitido"))
                .otherwise(pl.lit(None))
            )

        if spec.get("unique"):
            dup_mask = pl.col(col_name).is_not_null() & pl.col(col_name).is_duplicated()
            reason_exprs.append(
                pl.when(dup_mask)
                .then(pl.lit(f"{col_name}: valor duplicado"))
                .otherwise(pl.lit(None))
            )

        if not type_ok:
            if actual_type == "string" and expected_type in {"integer", "float"}:
                bad_cast = pl.col(col_name).is_not_null() & _cast_numeric_string_expr(col_name, expected_type).is_null()
                reason_exprs.append(
                    pl.when(bad_cast)
                    .then(pl.lit(f"{col_name}: tipo inválido (esperado {expected_type})"))
                    .otherwise(pl.lit(None))
                )
            else:
                reason_exprs.append(pl.lit(f"{col_name}: tipo incompatível ({actual_type} != {expected_type})"))

        if expected_type in {"integer", "float"} and "min" in spec:
            min_limit = spec["min"]
            if series.dtype.is_numeric():
                min_cond = (pl.col(col_name) < min_limit) & ~pl.col(col_name).is_nan() if series.dtype.is_float() else (pl.col(col_name) < min_limit)
                reason_exprs.append(
                    pl.when(min_cond)
                    .then(pl.lit(f"{col_name}: abaixo do mínimo ({min_limit})"))
                    .otherwise(pl.lit(None))
                )
            elif actual_type == "string":
                cast_expr = _cast_numeric_string_expr(col_name, expected_type)
                min_cond = cast_expr.is_not_null() & (cast_expr < min_limit)
                reason_exprs.append(
                    pl.when(min_cond)
                    .then(pl.lit(f"{col_name}: abaixo do mínimo ({min_limit})"))
                    .otherwise(pl.lit(None))
                )

        if spec.get("date_format") and actual_type == "string":
            reason_exprs.append(
                pl.when(_date_invalid_expr(col_name, str(spec["date_format"])))
                .then(pl.lit(f"{col_name}: data inválida ({spec['date_format']})"))
                .otherwise(pl.lit(None))
            )
        elif "regex" in spec:
            pattern = str(spec["regex"])
            bad_rx = pl.col(col_name).is_not_null() & ~pl.col(col_name).cast(pl.String).str.strip_chars().str.contains(pattern)
            reason_exprs.append(
                pl.when(bad_rx)
                .then(pl.lit(f"{col_name}: formato inválido"))
                .otherwise(pl.lit(None))
            )

        if "allowed_values" in spec:
            allowed = [str(v) for v in spec["allowed_values"]]
            bad_domain = pl.col(col_name).is_not_null() & ~pl.col(col_name).cast(pl.String).is_in(allowed)
            reason_exprs.append(
                pl.when(bad_domain)
                .then(pl.lit(f"{col_name}: fora do domínio permitido"))
                .otherwise(pl.lit(None))
            )

    # Regras cross-column com severidade error também enviam linhas violadas para quarentena
    for idx, rule_spec in enumerate(contract.get("rules", [])):
        if not isinstance(rule_spec, dict) or not rule_spec.get("expr"):
            continue
        if str(rule_spec.get("severity", "error")) != "error":
            continue
        rule_name = str(rule_spec.get("name") or f"rule_{idx + 1}")
        rule_expr = str(rule_spec["expr"])
        try:
            if cross_column_cache is not None and rule_expr in cross_column_cache:
                violated_mask = cross_column_cache[rule_expr]
            else:
                violated_mask = _eval_cross_column_mask(df, rule_expr)
                if cross_column_cache is not None:
                    cross_column_cache[rule_expr] = violated_mask
            reason_exprs.append(
                pl.when(pl.Series(values=violated_mask))
                .then(pl.lit(f"{rule_name}: regra cross-column violada"))
                .otherwise(pl.lit(None))
            )
        except Exception:
            reason_exprs.append(pl.lit(f"{rule_name}: erro na regra cross-column"))

    if not reason_exprs:
        return df, df.head(0).with_columns(pl.lit("").alias(reason_col_name))

    motivo_expr = pl.concat_list(reason_exprs).list.drop_nulls().list.join("; ").alias(tmp_col)
    annotated = df.with_columns(motivo_expr)

    valid_df = annotated.filter(pl.col(tmp_col) == "").drop(tmp_col)
    quarantine_df = annotated.filter(pl.col(tmp_col) != "").rename({tmp_col: reason_col_name})
    return valid_df, quarantine_df


def audit_single_file(
    df: pl.DataFrame,
    inferred_contract: dict[str, Any],
) -> tuple[dict[str, Any], pl.DataFrame, pl.DataFrame]:
    """Auditoria intrínseca de 1 único arquivo sem falsos positivos em FKs ou colunas categóricas."""
    strict_contract = deepcopy(inferred_contract)
    # Métricas financeiras podem conter estornos negativos legítimos (viram aviso no profiling)
    financial_tokens = ("valor", "preco", "preço", "total", "amount", "price", "billing")
    # Durações/quantidades/idades nunca podem ser negativas (quarentena direta)
    strict_non_neg_tokens = ("dias", "days", "qtd", "quantidade", "qty", "idade", "age")
    row_count = df.height

    for spec in strict_contract.get("schema", []):
        col_name = spec["name"]
        lname = col_name.lower()
        is_pk = is_primary_key_name(col_name)

        # Só exige unicidade automaticamente quando o nome for PK real E a cardinalidade observada já for >= 95%
        # (evita falso positivo em FKs de tabelas fato como order_id/product_id no Olist ou ZipCode!)
        if (
            is_pk
            and spec.get("type") in {"string", "integer"}
            and row_count >= 5
            and col_name in df.columns
        ):
            s = df[col_name].drop_nulls()
            if s.len() > 0 and (s.n_unique() / s.len()) >= 0.95:
                spec["unique"] = True
                spec["nullable"] = False
                spec["max_null_ratio"] = 0.0

        # Colunas PII críticas (CPF/CNPJ/email/SSN) não deveriam vir nulas
        if spec.get("pii") in {"cpf", "cnpj", "email", "ssn"}:
            spec["nullable"] = False
            spec["max_null_ratio"] = 0.0

        if spec.get("type") in {"integer", "float"}:
            if any(t in lname for t in strict_non_neg_tokens):
                spec["min"] = 0
            elif any(t in lname for t in financial_tokens):
                if col_name in df.columns and (df[col_name].min() or 0) < 0:
                    strict_contract.setdefault("rules", []).append(
                        {
                            "name": f"{col_name}_negativo",
                            "expr": f'"{col_name}" >= 0',
                            "severity": "warning",
                        }
                    )
                else:
                    spec["min"] = 0

    cc_cache: dict[str, pl.Series] = {}
    valid_df, q_df = quarantine_dataframe(df, strict_contract, cross_column_cache=cc_cache)
    report = validate_dataframe(
        df,
        strict_contract,
        mask_pii_samples=True,
        quarantine_rows=q_df.height,
        cross_column_cache=cc_cache,
    )
    report["mode"] = "profiling"
    return report, valid_df, q_df
