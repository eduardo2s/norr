"""Conversor bidirecional ODCS (Open Data Contract Standard v3.0.2) <-> Norr."""

from __future__ import annotations

from typing import Any


_NORR_TO_ODCS_TYPE = {
    "integer": "integer",
    "float": "number",
    "string": "string",
    "boolean": "boolean",
    "date": "date",
    "datetime": "timestamp",
    "any": "string",
}

_ODCS_TO_NORR_TYPE = {
    "integer": "integer",
    "int": "integer",
    "bigint": "integer",
    "number": "float",
    "float": "float",
    "double": "float",
    "decimal": "float",
    "boolean": "boolean",
    "bool": "boolean",
    "date": "date",
    "timestamp": "datetime",
    "datetime": "datetime",
    "string": "string",
    "varchar": "string",
    "text": "string",
}


def is_odcs_contract(data: dict[str, Any]) -> bool:
    """Detecta se um dicionário YAML segue o padrão ODCS v3.x (schema com lista de objetos contendo 'properties')."""
    if not isinstance(data, dict):
        return False
    api_ver = str(data.get("apiVersion", "")).lower()
    schema = data.get("schema")
    if isinstance(schema, list) and schema and isinstance(schema[0], dict) and "properties" in schema[0]:
        return True
    if api_ver.startswith("v3.") and data.get("kind") == "DataContract":
        return True
    return False


def to_odcs(contract: dict[str, Any]) -> dict[str, Any]:
    """Exporta um contrato Norr para o padrão aberto ODCS v3.0.2."""
    meta = contract.get("metadata", {})
    dataset_name = str(meta.get("name", "dataset"))
    owner = str(meta.get("owner", "data-team"))

    properties: list[dict[str, Any]] = []
    for col in contract.get("schema", []):
        prop: dict[str, Any] = {
            "name": col["name"],
            "logicalType": _NORR_TO_ODCS_TYPE.get(str(col.get("type", "string")), "string"),
            "required": not bool(col.get("nullable", True)),
        }
        if col.get("unique"):
            prop["unique"] = True
        if col.get("pii") or col.get("lgpd_sensitive"):
            prop["classification"] = "restricted" if col.get("pii") else "confidential"
            prop["customProperties"] = [
                {"property": "norr_pii", "value": str(col["pii"])} if col.get("pii") else {"property": "norr_lgpd_sensitive", "value": "true"}
            ]

        quality: list[dict[str, Any]] = []
        if "min" in col:
            quality.append({"metric": "min", "mustBeGreaterThanOrEqualTo": col["min"], "severity": "error"})
        if "max" in col:
            quality.append({"metric": "max", "mustBeLessThanOrEqualTo": col["max"], "severity": "warning"})
        if "allowed_values" in col:
            quality.append({"metric": "invalidValues", "arguments": {"validValues": col["allowed_values"]}, "severity": "error"})
        if "regex" in col:
            quality.append({"metric": "regex", "arguments": {"pattern": col["regex"]}, "severity": "error"})
        if col.get("date_format"):
            quality.append({"metric": "dateFormat", "arguments": {"format": col["date_format"]}, "severity": "error"})
        if col.get("nullable") and col.get("max_null_ratio") is not None:
            quality.append({"metric": "nullValues", "mustBeLessThanOrEqualTo": col["max_null_ratio"], "severity": "error"})

        if quality:
            prop["quality"] = quality

        properties.append(prop)

    table_obj: dict[str, Any] = {
        "name": dataset_name,
        "physicalType": "table",
        "properties": properties,
    }

    if contract.get("rules"):
        table_obj["quality"] = [
            {
                "type": "sql",
                "name": r.get("name", f"rule_{idx + 1}"),
                "query": r["expr"],
                "severity": r.get("severity", "error"),
            }
            for idx, r in enumerate(contract["rules"])
            if isinstance(r, dict) and r.get("expr")
        ]

    return {
        "apiVersion": "v3.0.2",
        "kind": "DataContract",
        "id": f"norr-{dataset_name}",
        "name": dataset_name,
        "version": "1.0.0",
        "status": "active",
        "team": [{"username": owner, "role": "owner"}],
        "schema": [table_obj],
    }


def from_odcs(odcs: dict[str, Any]) -> dict[str, Any]:
    """Importa um contrato ODCS v3.x para o modelo interno do Norr."""
    schema_objs = odcs.get("schema") or []
    first_obj = schema_objs[0] if schema_objs and isinstance(schema_objs[0], dict) else {}
    dataset_name = str(first_obj.get("name") or odcs.get("name") or "dataset")

    owner = "data-team"
    team = odcs.get("team")
    if isinstance(team, list) and team and isinstance(team[0], dict):
        owner = str(team[0].get("username") or team[0].get("name") or owner)

    norr_schema: list[dict[str, Any]] = []
    for prop in first_obj.get("properties", []):
        if not isinstance(prop, dict) or not prop.get("name"):
            continue
        logical = str(prop.get("logicalType") or prop.get("physicalType") or "string").lower()
        required = bool(prop.get("required", False))
        col_spec: dict[str, Any] = {
            "name": str(prop["name"]),
            "type": _ODCS_TO_NORR_TYPE.get(logical, "string"),
            "nullable": not required,
            "max_null_ratio": 0.0 if required else 1.0,
        }
        if prop.get("unique"):
            col_spec["unique"] = True

        classification = str(prop.get("classification", "")).lower()
        if classification in {"restricted", "confidential", "pii", "sensitive"}:
            col_spec["lgpd_sensitive"] = True

        for cp in prop.get("customProperties", []):
            if isinstance(cp, dict) and cp.get("property") == "norr_pii" and cp.get("value"):
                col_spec["pii"] = str(cp["value"])
                col_spec["lgpd_sensitive"] = True

        for q in prop.get("quality", []):
            if not isinstance(q, dict):
                continue
            metric = str(q.get("metric", "")).lower()
            args = q.get("arguments") or {}
            if metric == "min" and "mustBeGreaterThanOrEqualTo" in q:
                col_spec["min"] = q["mustBeGreaterThanOrEqualTo"]
            elif metric == "max" and "mustBeLessThanOrEqualTo" in q:
                col_spec["max"] = q["mustBeLessThanOrEqualTo"]
            elif metric == "invalidvalues" and isinstance(args.get("validValues"), list):
                col_spec["allowed_values"] = args["validValues"]
            elif metric == "regex" and args.get("pattern"):
                col_spec["regex"] = str(args["pattern"])
            elif metric == "dateformat" and args.get("format"):
                col_spec["date_format"] = str(args["format"])
            elif metric == "nullvalues" and "mustBeLessThanOrEqualTo" in q:
                col_spec["max_null_ratio"] = float(q["mustBeLessThanOrEqualTo"])

        norr_schema.append(col_spec)

    rules: list[dict[str, Any]] = []
    for q in first_obj.get("quality", []):
        if isinstance(q, dict) and q.get("query"):
            rules.append(
                {
                    "name": str(q.get("name") or "cross_column_rule"),
                    "expr": str(q["query"]),
                    "severity": str(q.get("severity") or "error"),
                }
            )

    result: dict[str, Any] = {
        "apiVersion": "v0.4",
        "kind": "DataContract",
        "metadata": {
            "name": dataset_name,
            "owner": owner,
            "source_standard": "ODCS",
            "allow_extra_columns": False,
        },
        "schema": norr_schema,
    }
    if rules:
        result["rules"] = rules
    return result
