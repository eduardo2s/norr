"""Validador de contratos, quarentena completa e pseudonimização LGPD determinística com Polars."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

import polars as pl

from norr.core.contract import map_polars_dtype

_SESSION_SALT = secrets.token_bytes(32)


def _types_compatible(expected: str, actual: str) -> bool:
    if expected == "any" or actual == "any":
        return True
    if expected == actual:
        return True
    if expected == "float" and actual == "integer":
        return True
    return False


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
    """Pseudonimiza a união das colunas PII e lgpd_sensitive (saúde/CID) preservando cardinalidade."""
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
        exprs.append(
            pl.col(col_name)
            .cast(pl.String)
            .map_elements(lambda v, k=kind: _pseudonymize_value(v, k), return_dtype=pl.String)
            .alias(col_name)
        )

    return df.select(exprs)


def validate_dataframe(
    df: pl.DataFrame,
    contract: dict[str, Any],
    mask_pii_samples: bool = False,
) -> dict[str, Any]:
    """Valida um Polars DataFrame contra um contrato e retorna um relatório estruturado."""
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

        checks_total += 1
        type_ok = _types_compatible(expected_type, actual_type)
        if not type_ok:
            bad_samples: list[Any] = []
            failed_rows = row_count
            if actual_type == "string" and expected_type in {"integer", "float"}:
                normalized = (
                    series.str.strip_chars().str.replace_all(r"\.", "").str.replace(",", ".")
                    if expected_type == "float"
                    else series.str.strip_chars()
                )
                target_pl = pl.Int64 if expected_type == "integer" else pl.Float64
                casted = normalized.cast(target_pl, strict=False)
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

        if (not nullable and null_count > 0) or (null_ratio > max_null_ratio + 1e-9):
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
                dup_samples = series.filter(dup_mask).unique().head(5).to_list()
                violations.append(
                    {
                        "column": col_name,
                        "rule": "unique",
                        "severity": "error",
                        "message": f"Valores duplicados encontrados ({dup_rows} linhas envolvidas em colisão)",
                        "failed_rows": dup_rows,
                        "samples": _safe_samples(dup_samples, spec),
                    }
                )
            else:
                checks_passed += 1

        if type_ok and expected_type in {"integer", "float"} and series.dtype.is_numeric():
            clean_num = series.filter(~series.is_nan()) if series.dtype.is_float() else series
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

        if "regex" in spec:
            checks_total += 1
            pattern = str(spec["regex"])
            str_series = series.drop_nulls().cast(pl.String).str.strip_chars()
            bad_regex = str_series.filter(~str_series.str.contains(pattern))
            if bad_regex.len() > 0:
                fmt_hint = f" ({spec['date_format']})" if spec.get("date_format") else ""
                violations.append(
                    {
                        "column": col_name,
                        "rule": "regex",
                        "severity": "error",
                        "message": f"{bad_regex.len()} linhas não correspondem ao padrão esperado{fmt_hint}",
                        "failed_rows": bad_regex.len(),
                        "samples": _safe_samples(bad_regex.unique().head(5).to_list(), spec),
                    }
                )
            else:
                checks_passed += 1

        if "allowed_values" in spec:
            checks_total += 1
            allowed = set(str(v) for v in spec["allowed_values"])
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

    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    has_errors = any(v["severity"] == "error" for v in violations)

    # Data Lighthouse Score (0-100) dividido em 4 pilares de 25 pontos
    schema_pts = 25
    if missing_columns:
        schema_pts = 0
    else:
        type_errors = sum(1 for v in violations if v["rule"] == "type")
        schema_pts = max(0, 25 - (type_errors * 10) - (5 if extra_columns and not allow_extra else 0))

    null_errors = sum(1 for v in violations if v["rule"] == "nullability")
    completeness_pts = max(0, 25 - null_errors * 8)

    rule_errors = sum(1 for v in violations if v["rule"] in {"unique", "min", "allowed_values", "regex"})
    rule_warns = sum(1 for v in violations if v["rule"] == "max")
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

    total_score = schema_pts + completeness_pts + rules_pts + lgpd_pts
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
            "dataset": metadata.get("name", "dataset"),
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
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Separa um DataFrame em (linhas_validas, linhas_quarentena_com_motivo) de forma consistente."""
    reason_col_name = "_motivo_erro" if "_motivo_erro" not in df.columns else "_norr_motivo_erro"
    tmp_col = "__norr_quarantine_reason__"

    if df.height == 0:
        return df, df.with_columns(pl.lit("").alias(reason_col_name))

    actual_cols = set(df.columns)
    expected_cols = [spec["name"] for spec in contract.get("schema", [])]
    missing_cols = [c for c in expected_cols if c not in actual_cols]

    # Se faltam colunas obrigatórias, nenhuma linha pode ser considerada válida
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

        # Nulos/NaN proibidos ou acima do teto
        is_missing_expr = pl.col(col_name).is_null() | pl.col(col_name).is_nan() if series.dtype.is_float() else pl.col(col_name).is_null()
        nan_count = int(series.is_nan().sum()) if series.dtype.is_float() else 0
        null_ratio = (series.null_count() + nan_count) / row_count
        nullable = bool(spec.get("nullable", True))
        max_null_ratio = float(spec.get("max_null_ratio", 1.0 if nullable else 0.0))

        if not nullable or (null_ratio > max_null_ratio + 1e-9):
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
                norm_expr = (
                    pl.col(col_name).str.strip_chars().str.replace_all(r"\.", "").str.replace(",", ".")
                    if expected_type == "float"
                    else pl.col(col_name).str.strip_chars()
                )
                target_pl = pl.Int64 if expected_type == "integer" else pl.Float64
                bad_cast = pl.col(col_name).is_not_null() & norm_expr.cast(target_pl, strict=False).is_null()
                reason_exprs.append(
                    pl.when(bad_cast)
                    .then(pl.lit(f"{col_name}: tipo inválido (esperado {expected_type})"))
                    .otherwise(pl.lit(None))
                )
            else:
                reason_exprs.append(pl.lit(f"{col_name}: tipo incompatível ({actual_type} != {expected_type})"))

        if type_ok and expected_type in {"integer", "float"} and series.dtype.is_numeric() and "min" in spec:
            min_limit = spec["min"]
            min_cond = (pl.col(col_name) < min_limit) & ~pl.col(col_name).is_nan() if series.dtype.is_float() else (pl.col(col_name) < min_limit)
            reason_exprs.append(
                pl.when(min_cond)
                .then(pl.lit(f"{col_name}: abaixo do mínimo ({min_limit})"))
                .otherwise(pl.lit(None))
            )

        if "regex" in spec:
            pattern = str(spec["regex"])
            fmt_hint = f" ({spec['date_format']})" if spec.get("date_format") else ""
            bad_rx = pl.col(col_name).is_not_null() & ~pl.col(col_name).cast(pl.String).str.strip_chars().str.contains(pattern)
            reason_exprs.append(
                pl.when(bad_rx)
                .then(pl.lit(f"{col_name}: formato inválido{fmt_hint}"))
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
    """Executa auditoria intrínseca de 1 único arquivo (Data Health Score + Quarentena imediatos)."""
    from copy import deepcopy

    strict_contract = deepcopy(inferred_contract)
    pk_tokens = ("id", "num_", "nro_", "ispb", "aih", "codigo", "code", "pedido")
    non_neg_tokens = ("valor", "preco", "preço", "total", "dias", "qtd", "quantidade", "amount", "price")

    for spec in strict_contract.get("schema", []):
        lname = spec["name"].lower()
        # Chaves e colunas PII não deveriam vir nulas
        if spec.get("pii") or any(t in lname for t in pk_tokens):
            spec["nullable"] = False
            spec["max_null_ratio"] = 0.0
        # Chaves primárias explícitas (string/int) não deveriam duplicar
        if spec.get("type") in {"string", "integer"} and any(t in lname for t in pk_tokens):
            spec["unique"] = True
        # Métricas financeiras/duração não deveriam ser negativas
        if spec.get("type") in {"integer", "float"} and any(t in lname for t in non_neg_tokens):
            spec["min"] = 0

    report = validate_dataframe(df, strict_contract)
    valid_df, q_df = quarantine_dataframe(df, strict_contract)
    return report, valid_df, q_df
