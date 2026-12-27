"""Servidor MCP local (JSON-RPC 2.0 via stdio) com sandbox, contrato e pseudonimização LGPD."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from norr import __version__
from norr.core import (
    diff_contracts,
    infer_contract,
    load_contract_yaml,
    load_dataframe,
    mask_pii_dataframe,
    quarantine_dataframe,
    run_sql,
    validate_dataframe,
)


class NorrMCPServer:
    """Servidor MCP seguro para expor datasets governados por contrato a agentes de IA."""

    def __init__(
        self,
        dataset_path: str,
        contract_path: Path | None = None,
        mask_pii: bool = True,
        allowed_dir: Path | None = None,
    ) -> None:
        self.dataset_path = dataset_path
        self.df = load_dataframe(dataset_path)
        stem = (
            dataset_path.rstrip("/").split("/")[-1].split(".")[0]
            if dataset_path.startswith(("http://", "https://"))
            else Path(dataset_path).stem
        )
        self.allowed_dir = (
            allowed_dir.resolve()
            if allowed_dir
            else (Path.cwd().resolve() if dataset_path.startswith(("http://", "https://")) else Path(dataset_path).resolve().parent)
        )
        self.inferred_contract = infer_contract(self.df, dataset_name=stem)
        self.contract = (
            load_contract_yaml(contract_path)
            if contract_path
            else self.inferred_contract
        )
        self.has_declared_contract = contract_path is not None
        self.mask_pii = mask_pii
        self.safe_df = (
            mask_pii_dataframe(self.df, self.contract, extra_contract=self.inferred_contract)
            if mask_pii
            else self.df
        )

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "get_contract",
                "description": "Retorna o contrato de dados (schema, regras e colunas LGPD/PII) do dataset carregado.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "query_duckdb",
                "description": (
                    "Executa consulta SQL read-only em DuckDB sandbox sobre a tabela `data` "
                    "(com colunas PII pseudonimizadas preservando GROUP BY / COUNT DISTINCT)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "sql": {"type": "string", "description": "Consulta SQL SELECT/WITH/SUMMARIZE sobre `data`."},
                        "limit": {"type": "integer", "default": 50},
                    },
                    "required": ["sql"],
                },
            },
            {
                "name": "diff_contract",
                "description": (
                    "Compara o contrato declarado pelo usuário contra o contrato inferido dos dados reais "
                    "(detecta shadow columns, quebras de schema e riscos LGPD não documentados)."
                ),
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "validate_file",
                "description": "Valida um arquivo dentro do diretório permitido contra o contrato ativo (com amostras PII mascaradas).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Caminho do arquivo dentro do diretório permitido."},
                    },
                    "required": ["path"],
                },
            },
        ]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "get_contract":
            return {
                "contract": self.contract,
                "has_declared_contract": self.has_declared_contract,
                "pii_masked": self.mask_pii,
                "rows": self.df.height,
            }

        if name == "diff_contract":
            return diff_contracts(self.contract, self.inferred_contract, df=self.df)

        if name == "query_duckdb":
            sql = str(arguments.get("sql", ""))
            limit = max(1, min(int(arguments.get("limit", 50)), 500))
            res = run_sql(self.safe_df, sql, limit=limit)
            res["pii_masked"] = self.mask_pii
            return res

        if name == "validate_file":
            raw_target = str(arguments.get("path", "")).strip()
            if raw_target.startswith(("http://", "https://")):
                raise ValueError("validate_file aceita apenas arquivos locais dentro do diretório permitido.")
            target = Path(raw_target).resolve()
            if not target.is_relative_to(self.allowed_dir):
                raise ValueError(f"Acesso negado fora do diretório permitido: {self.allowed_dir}")
            batch_df = load_dataframe(target)
            report = validate_dataframe(batch_df, self.contract, mask_pii_samples=self.mask_pii)
            valid_df, q_df = quarantine_dataframe(batch_df, self.contract)
            report["quarantine"] = {"valid_rows": valid_df.height, "quarantine_rows": q_df.height}
            return report

        raise ValueError(f"Tool desconhecida: {name}")

    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params") or {}

        # Notificações JSON-RPC 2.0 (sem 'id') nunca devem gerar resposta
        if not has_id:
            return None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "norr-mcp", "version": __version__},
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_tools()}}

        if method == "tools/call":
            tool_name = str(params.get("name", ""))
            args = params.get("arguments") or {}
            try:
                payload = self.call_tool(tool_name, args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Erro: {exc}"}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Método não suportado: {method}"},
        }

    def serve_stdio(self) -> None:
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                sys.stdout.write(json.dumps(err) + "\n")
                sys.stdout.flush()
                continue

            if not isinstance(msg, dict):
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
                sys.stdout.write(json.dumps(err) + "\n")
                sys.stdout.flush()
                continue

            response = self.handle_request(msg)
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                sys.stdout.flush()
