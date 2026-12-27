"""Inferência, validação estrutural, detecção bilíngue de PII/LGPD e Diff de contratos."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl
import yaml

PII_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
    "cpf": re.compile(r"^\d{3}\.\d{3}\.\d{3}-\d{2}$"),
    "cnpj": re.compile(r"^\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}$"),
    "ssn": re.compile(r"^\d{3}-\d{2}-\d{4}$"),
    "telefone": re.compile(r"^(\+\d{1,3}[\s.-]?)?\(?\d{2,3}\)?[\s.-]?9?[\s.-]?\d{3,4}[\s.-]?\d{4}$"),
}

BR_DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
BR_DATE_VALID_REGEX = r"^(0[1-9]|[12]\d|3[01])/(0[1-9]|1[0-2])/\d{4}$"
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_DATE_VALID_REGEX = r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$"
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")
TIMESTAMP_VALID_REGEX = r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])[ T]([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$"

NUMERIC_STRING_RE = re.compile(r"^-?\d+(\.\d+)?$|^-?\d{1,3}(\.\d{3})*,\d+$|^-?\d+,\d+$")
DIRTY_SENTINELS = {"error", "unknown", "n/a", "na", "null", "none", "nan", "-", "--", "?", "#n/a", "#value!", "missing"}

# Regex com fronteira de palavra para evitar falsos positivos como "Insurance ProvIDer" ou "ZipCode"
_PK_EXCLUDED_RE = re.compile(r"(zip|postal|area_?code|country_?code|currency_?code|provider|rate_?code|cid|icd)", re.IGNORECASE)
_PK_NAME_RE = re.compile(
    r"(^|_|\s)(id|uuid|chave|ispb|aih|protocolo|matricula|sku|codigo|code|pedido)($|_|\s)|(_id$|_code$|_codigo$|^id_|^num_|^nro_)",
    re.IGNORECASE,
)

# Tokens bilíngues (PT-BR + EN) para PII e dados sensíveis de saúde (LGPD Art. 5º II)
_NAME_PII_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(^|[\s_-])(email|e_mail)($|[\s_-])", re.IGNORECASE), "email"),
    (re.compile(r"(^|[\s_-])(cpf)($|[\s_-])", re.IGNORECASE), "cpf"),
    (re.compile(r"(^|[\s_-])(cnpj)($|[\s_-])", re.IGNORECASE), "cnpj"),
    (re.compile(r"(^|[\s_-])(ssn|social_security)($|[\s_-])", re.IGNORECASE), "ssn"),
    (re.compile(r"(^|[\s_-])(phone|mobile|tel|telefone|celular|whatsapp|fone)($|[\s_-])", re.IGNORECASE), "telefone"),
    (re.compile(r"(^|[\s_-])(address|endereco|endereço|street|logradouro)($|[\s_-])", re.IGNORECASE), "endereco"),
    (re.compile(r"(^|[\s_-])(dob|birth_?date|date_of_birth|data_nascimento|nascimento)($|[\s_-])", re.IGNORECASE), "data_nascimento"),
    (
        re.compile(
            r"^(name|nome|full_?name|nome_completo|first_?name|last_?name|surname|sobrenome|patient|paciente|patient_?name|nome_paciente)$",
            re.IGNORECASE,
        ),
        "nome",
    ),
]

HEALTH_SENSITIVE_RE = re.compile(
    r"(^|[\s_-])(cid|icd|diagnostico|diagnóstico|diagnosis|doenca|doença|medical_?condition|medication|blood_?type|test_?results|prontuario|prontuário|cns)($|[\s_-])",
    re.IGNORECASE,
)


def is_primary_key_name(col_name: str) -> bool:
    """Retorna True se o nome da coluna segue padrão real de chave (com fronteira de palavra e camelCase Id$)."""
    raw = col_name.strip()
    normalized = raw.lower().replace("-", "_")
    if _PK_EXCLUDED_RE.search(normalized):
        return False
    # Suporta camelCase como PassengerId, CustomerId, OrderId (sem dar match em "ProvIDer")
    if re.search(r"[a-z]Id$", raw):
        return True
    return bool(_PK_NAME_RE.search(normalized))


def map_polars_dtype(dtype: pl.DataType) -> str:
    """Normaliza tipos do Polars para tipos lógicos portáveis de contrato."""
    if dtype == pl.Null:
        return "any"
    if dtype.is_integer():
        return "integer"
    if dtype.is_float() or dtype == pl.Decimal:
        return "float"
    if dtype == pl.Boolean:
        return "boolean"
    if dtype == pl.Date:
        return "date"
    if dtype == pl.Datetime:
        return "datetime"
    return "string"


def _detect_pii(col_name: str, series: pl.Series) -> tuple[str | None, bool]:
    """Detecta PII e dados sensíveis LGPD/HIPAA (PT-BR + EN) combinando nome e amostra de valores."""
    norm_name = re.sub(r"[\s-]+", "_", col_name.strip().lower())

    # 1. Dados sensíveis de saúde (LGPD Art. 5º II / HIPAA)
    if HEALTH_SENSITIVE_RE.search(norm_name):
        return None, True

    # 2. Colunas numéricas com nome explícito de documento/telefone
    if series.dtype.is_integer():
        if "cpf" in norm_name:
            return "cpf", True
        if "cnpj" in norm_name:
            return "cnpj", True
        if "ssn" in norm_name:
            return "ssn", True
        return None, False

    if series.dtype not in (pl.String, pl.Utf8):
        return None, False

    non_null = series.drop_nulls()
    if non_null.len() == 0:
        return None, False

    # 3. Detecção explícita por nome semântico (PT-BR + EN)
    for rx, kind in _NAME_PII_RULES:
        if rx.search(norm_name):
            # Evita marcar "nome_curto"/"nome_completo" de empresas/bancos se contiver "banco"/"empresa"/"produto"
            if kind == "nome" and any(tok in norm_name for tok in ("banco", "empresa", "company", "produto", "product", "item", "hospital", "loja")):
                continue
            return kind, True

    # 4. Detecção por padrão de conteúdo em amostra distribuída
    sample_series = pl.concat([non_null.head(100), non_null.tail(100)]) if non_null.len() > 200 else non_null
    sample = [str(v).strip() for v in sample_series.to_list() if str(v).strip()]
    if not sample:
        return None, False

    for pii_kind, pattern in PII_PATTERNS.items():
        if pii_kind == "telefone" and _PK_EXCLUDED_RE.search(norm_name):
            continue
        matches = sum(1 for val in sample if pattern.match(val))
        if matches / len(sample) >= 0.7:
            return pii_kind, True

    return None, False


def _has_mixed_numeric_sentinels(series: pl.Series) -> bool:
    """Detecta colunas String que são majoritariamente numéricas (>=70%) mas contaminadas por sentinelas ('ERROR', 'UNKNOWN', 'N/A')."""
    if series.dtype not in (pl.String, pl.Utf8):
        return False
    non_null = series.drop_nulls()
    if non_null.len() < 5:
        return False

    sample_series = pl.concat([non_null.head(150), non_null.tail(150)]) if non_null.len() > 300 else non_null
    vals = [str(v).strip() for v in sample_series.to_list() if str(v).strip()]
    if not vals:
        return False

    num_count = sum(1 for v in vals if NUMERIC_STRING_RE.match(v))
    bad_vals = [v for v in vals if not NUMERIC_STRING_RE.match(v)]
    if not bad_vals:
        return False

    numeric_ratio = num_count / len(vals)
    has_known_sentinel = any(v.lower() in DIRTY_SENTINELS for v in bad_vals)
    return numeric_ratio >= 0.70 and (has_known_sentinel or numeric_ratio >= 0.85)


def infer_contract(
    df: pl.DataFrame,
    dataset_name: str = "dataset",
    owner: str = "data-team",
) -> dict[str, Any]:
    """Infere um contrato de dados estruturado a partir de um Polars DataFrame."""
    row_count = df.height
    columns_spec: list[dict[str, Any]] = []

    has_explicit_pk = any(
        is_primary_key_name(c)
        and df[c].null_count() == 0
        and df[c].n_unique() == row_count
        for c in df.columns
    )

    for col_name in df.columns:
        series = df[col_name]
        logical_type = map_polars_dtype(series.dtype)
        nan_count = int(series.is_nan().sum()) if series.dtype.is_float() else 0
        null_count = series.null_count() + nan_count
        # math.ceil evita que o próprio arquivo falhe na validação por erro de arredondamento (0.2% > 0.2%)
        null_ratio = math.ceil((null_count / row_count) * 10_000) / 10_000 if row_count > 0 and null_count > 0 else 0.0
        n_unique = series.n_unique()
        lower_name = col_name.lower()

        col_spec: dict[str, Any] = {
            "name": col_name,
            "type": logical_type,
            "nullable": null_count > 0,
            "max_null_ratio": null_ratio,
        }

        pii_kind, lgpd_sensitive = _detect_pii(col_name, series)

        # Unicidade apenas para colunas string/integer chave/ID com 100% de unicidade observada
        if (
            logical_type in {"string", "integer"}
            and row_count >= 5
            and null_count == 0
            and n_unique == row_count
            and (is_primary_key_name(col_name) or (not has_explicit_pk and pii_kind in {"cpf", "email"}))
        ):
            col_spec["unique"] = True

        # Faixas numéricas (evita teto artificial em códigos/IDs numéricos)
        if logical_type in {"integer", "float"} and row_count > null_count:
            clean_num = series.filter(~series.is_nan()) if series.dtype.is_float() else series
            min_val = clean_num.min()
            max_val = clean_num.max()
            if isinstance(min_val, (int, float)) and isinstance(max_val, (int, float)):
                col_spec["min"] = 0 if min_val >= 0 else round(float(min_val), 4)
                is_code_col = is_primary_key_name(col_name) or any(tok in lower_name for tok in ("cnes", "cep", "zip", "lat", "lng", "lon"))
                if not is_code_col and row_count >= 5:
                    col_spec["max"] = round(float(max_val) * 1.5, 4) if max_val > 0 else round(float(max_val), 4)

        # Detecção de colunas numéricas contaminadas por sentinelas textuais ('ERROR', 'UNKNOWN', 'N/A')
        if logical_type == "string" and _has_mixed_numeric_sentinels(series):
            col_spec["mixed_numeric_sentinels"] = True

        # Detecção de datas BR (dd/mm/yyyy), ISO (yyyy-mm-dd) ou Timestamps (YYYY-MM-DD HH:MM:SS)
        if logical_type == "string" and not col_spec.get("mixed_numeric_sentinels") and row_count > null_count:
            str_sample = [str(v).strip() for v in series.drop_nulls().head(100).to_list() if str(v).strip()]
            if str_sample:
                if sum(1 for v in str_sample if TIMESTAMP_RE.match(v)) / len(str_sample) >= 0.7:
                    col_spec["date_format"] = "yyyy-mm-dd HH:MM:SS"
                    col_spec["regex"] = TIMESTAMP_VALID_REGEX
                elif sum(1 for v in str_sample if BR_DATE_RE.match(v)) / len(str_sample) >= 0.7:
                    col_spec["date_format"] = "dd/mm/yyyy"
                    col_spec["regex"] = BR_DATE_VALID_REGEX
                elif sum(1 for v in str_sample if ISO_DATE_RE.match(v)) / len(str_sample) >= 0.7:
                    col_spec["date_format"] = "yyyy-mm-dd"
                    col_spec["regex"] = ISO_DATE_VALID_REGEX

        # Domínio categórico para strings de baixa cardinalidade
        if (
            logical_type == "string"
            and "date_format" not in col_spec
            and not col_spec.get("mixed_numeric_sentinels")
            and row_count >= 20
            and 2 <= n_unique <= 12
            and (n_unique / row_count) <= 0.15
            and pii_kind is None
            and "data" not in lower_name
            and "date" not in lower_name
        ):
            allowed = sorted(str(v) for v in series.drop_nulls().unique().to_list())
            col_spec["allowed_values"] = allowed

        if pii_kind:
            col_spec["pii"] = pii_kind
        if lgpd_sensitive:
            col_spec["lgpd_sensitive"] = True

        columns_spec.append(col_spec)

    return {
        "apiVersion": "v0.4",
        "kind": "DataContract",
        "metadata": {
            "name": dataset_name,
            "owner": owner,
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "baseline_rows": row_count,
            "allow_extra_columns": False,
        },
        "schema": columns_spec,
    }


def dump_contract_yaml(contract: dict[str, Any]) -> str:
    """Serializa o contrato em YAML legível."""
    return yaml.safe_dump(contract, sort_keys=False, allow_unicode=True)


from norr.core.odcs import from_odcs, is_odcs_contract


def parse_contract_yaml(yaml_text: str) -> dict[str, Any]:
    """Faz parse e validação estrutural de contratos YAML (Norr nativo ou ODCS v3.x)."""
    data = yaml.safe_load(yaml_text)
    if not isinstance(data, dict):
        raise ValueError("Contrato inválido: documento YAML deve ser um objeto.")

    if is_odcs_contract(data):
        data = from_odcs(data)

    if not isinstance(data.get("schema"), list):
        raise ValueError("Contrato inválido: campo 'schema' deve ser uma lista de colunas.")

    for idx, item in enumerate(data["schema"]):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            raise ValueError(f"Contrato inválido: item #{idx + 1} de 'schema' precisa de 'name' não vazio.")
    return data


def load_contract_yaml(source: str | Path) -> dict[str, Any]:
    """Carrega um contrato de arquivo YAML (Path) ou string YAML."""
    if isinstance(source, Path):
        return parse_contract_yaml(source.read_text(encoding="utf-8"))
    if "\n" not in source and len(source) < 512 and Path(source).is_file():
        return parse_contract_yaml(Path(source).read_text(encoding="utf-8"))
    return parse_contract_yaml(source)


def diff_contracts(
    declared: dict[str, Any],
    inferred: dict[str, Any],
    df: pl.DataFrame | None = None,
) -> dict[str, Any]:
    """Compara o contrato trazido pelo usuário (declared) contra a realidade inferida pelo Norr (inferred)."""
    decl_cols = {c["name"]: c for c in declared.get("schema", [])}
    inf_cols = {c["name"]: c for c in inferred.get("schema", [])}

    only_in_declared = [c for c in decl_cols if c not in inf_cols]
    only_in_inferred = [c for c in inf_cols if c not in decl_cols]
    common = [c for c in decl_cols if c in inf_cols]

    differences: list[dict[str, Any]] = []

    for col in only_in_declared:
        differences.append(
            {
                "column": col,
                "field": "column",
                "severity": "breaking",
                "declared": "presente",
                "inferred": "ausente nos dados",
                "note": "Coluna documentada no contrato do usuário não existe nos dados reais.",
            }
        )

    for col in only_in_inferred:
        has_pii = bool(inf_cols[col].get("pii") or inf_cols[col].get("lgpd_sensitive"))
        pii_note = f" (PII: {inf_cols[col]['pii']})" if inf_cols[col].get("pii") else ""
        differences.append(
            {
                "column": col,
                "field": "column",
                "severity": "drift",
                "declared": "não documentada",
                "inferred": f"presente ({inf_cols[col].get('type', 'string')}){pii_note}",
                "note": "Shadow column: existe nos dados reais mas falta no contrato declarado.",
            }
        )
        if has_pii:
            differences.append(
                {
                    "column": col,
                    "field": "lgpd/pii",
                    "severity": "lgpd_gap",
                    "declared": "não documentada",
                    "inferred": f"PII: {inf_cols[col].get('pii')}" if inf_cols[col].get("pii") else "lgpd_sensitive",
                    "note": "Risco LGPD: shadow column contém dado pessoal/sensível fora do contrato.",
                }
            )

    for col in common:
        d = decl_cols[col]
        i = inf_cols[col]

        if d.get("type") != i.get("type"):
            differences.append(
                {
                    "column": col,
                    "field": "type",
                    "severity": "breaking",
                    "declared": d.get("type"),
                    "inferred": i.get("type"),
                    "note": "Tipo real divergente do contrato declarado.",
                }
            )

        if bool(d.get("nullable", True)) != bool(i.get("nullable", True)):
            sev = "breaking" if (not d.get("nullable", True) and i.get("nullable", True)) else "suggestion"
            note = (
                "Contrato proíbe nulos, mas os dados reais contêm nulos."
                if sev == "breaking"
                else "Dados reais nunca vêm nulos — você pode endurecer o contrato para not_null."
            )
            differences.append(
                {
                    "column": col,
                    "field": "nullable",
                    "severity": sev,
                    "declared": bool(d.get("nullable", True)),
                    "inferred": bool(i.get("nullable", True)),
                    "note": note,
                }
            )

        if bool(d.get("unique", False)) != bool(i.get("unique", False)):
            if d.get("unique") and not i.get("unique"):
                if df is not None and col in df.columns:
                    s_col = df[col].drop_nulls()
                    if s_col.n_unique() == s_col.len():
                        continue
                differences.append(
                    {
                        "column": col,
                        "field": "unique",
                        "severity": "breaking",
                        "declared": True,
                        "inferred": False,
                        "note": "Contrato exige unicidade, mas a amostra real possui duplicados.",
                    }
                )
            else:
                differences.append(
                    {
                        "column": col,
                        "field": "unique",
                        "severity": "suggestion",
                        "declared": False,
                        "inferred": True,
                        "note": "Norr detectou chave única candidata não declarada.",
                    }
                )

        if (i.get("pii") or i.get("lgpd_sensitive")) and not (d.get("pii") or d.get("lgpd_sensitive")):
            differences.append(
                {
                    "column": col,
                    "field": "lgpd/pii",
                    "severity": "lgpd_gap",
                    "declared": "não marcado",
                    "inferred": f"PII: {i.get('pii')}" if i.get("pii") else "lgpd_sensitive",
                    "note": "Risco LGPD: Norr detectou dado pessoal/sensível ausente na documentação do usuário.",
                }
            )

        d_enum = {str(x) for x in d.get("allowed_values", [])}
        i_enum = {str(x) for x in i.get("allowed_values", [])}
        if d_enum and i_enum and d_enum != i_enum:
            added = sorted(i_enum - d_enum)
            removed = sorted(d_enum - i_enum)
            differences.append(
                {
                    "column": col,
                    "field": "allowed_values",
                    "severity": "breaking" if added else "suggestion",
                    "declared": sorted(d_enum),
                    "inferred": sorted(i_enum),
                    "note": (
                        f"Novos valores não previstos: {', '.join(added)}"
                        if added
                        else f"Valores declarados não observados na base: {', '.join(removed)}"
                    ),
                }
            )

    return {
        "in_sync": len(differences) == 0,
        "summary": {
            "total_differences": len(differences),
            "breaking": sum(1 for x in differences if x["severity"] == "breaking"),
            "lgpd_gaps": sum(1 for x in differences if x["severity"] == "lgpd_gap"),
            "drift": sum(1 for x in differences if x["severity"] == "drift"),
            "suggestions": sum(1 for x in differences if x["severity"] == "suggestion"),
            "only_in_declared": only_in_declared,
            "only_in_inferred": only_in_inferred,
        },
        "differences": differences,
    }
