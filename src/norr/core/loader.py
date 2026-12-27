"""Carregamento multi-formato resiliente ("Caos BR" + URLs públicas seguras) com Polars."""

from __future__ import annotations

import csv
import glob
import io
import ipaddress
import json
import re
import socket
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import polars as pl

SUPPORTED_EXTENSIONS = {".csv", ".parquet", ".pq", ".json", ".ndjson", ".jsonl", ".xlsx"}
BR_DECIMAL_RE = re.compile(r"^-?\d{1,3}(\.\d{3})*,\d+$|^-?\d+,\d+$")
MAX_REMOTE_BYTES = 50 * 1024 * 1024  # 50 MB


def _validate_public_url(url: str) -> str:
    """Valida URL HTTP/HTTPS e bloqueia SSRF contra hosts privados/loopback/metadata."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Apenas URLs http:// ou https:// são permitidas.")
    if not parsed.hostname:
        raise ValueError("URL inválida: hostname ausente.")

    hostname = parsed.hostname.lower()
    if hostname in {"localhost", "metadata.google.internal"} or hostname.endswith(".local"):
        raise ValueError("Acesso a hosts internos ou locais bloqueado por segurança.")

    try:
        addr_infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError(f"Não foi possível resolver o host '{hostname}'.") from exc

    for info in addr_infos:
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"Acesso bloqueado ao endereço interno/restrito: {ip_str}")

    return url.strip()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_public_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _decode_csv_bytes(raw: bytes) -> tuple[str, str]:
    """Decodifica bytes de CSV tentando UTF-8 (com BOM) e fallbacks brasileiros (cp1252 / latin-1)."""
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace"), "latin-1"


def _detect_separator(sample_text: str) -> str:
    """Detecta o separador mais provável (;, ,, tab ou |) no cabeçalho/amostra."""
    lines = [ln for ln in sample_text.splitlines()[:10] if ln.strip()]
    if not lines:
        return ","

    header = lines[0]
    candidates = [";", ",", "\t", "|"]
    counts = {sep: header.count(sep) for sep in candidates}
    best = max(counts, key=lambda k: counts[k])
    if counts[best] > 0:
        return best

    try:
        dialect = csv.Sniffer().sniff("\n".join(lines), delimiters=";,\t|")
        return dialect.delimiter
    except csv.Error:
        return ","


def _normalize_br_decimals(df: pl.DataFrame) -> pl.DataFrame:
    """Converte colunas string no formato decimal brasileiro ('1.250,90') para Float64 sem mascarar sujeira."""
    exprs: list[pl.Expr] = []
    changed = False

    for col_name, dtype in zip(df.columns, df.dtypes):
        if dtype not in (pl.String, pl.Utf8):
            exprs.append(pl.col(col_name))
            continue

        sample = [str(v).strip() for v in df[col_name].drop_nulls().head(100).to_list() if str(v).strip()]
        # Só converte automaticamente quando 100% da amostra não-nula é decimal BR válido
        # (se houver sujeira como 'N/A', mantém como String para o validador acusar erro de tipo!)
        if sample and all(BR_DECIMAL_RE.match(v) for v in sample):
            changed = True
            exprs.append(
                pl.col(col_name)
                .str.strip_chars()
                .str.replace_all(r"\.", "")
                .str.replace(",", ".")
                .cast(pl.Float64, strict=False)
                .alias(col_name)
            )
        else:
            exprs.append(pl.col(col_name))

    return df.select(exprs) if changed else df


def _read_csv_path_resilient(file_path: Path, normalize_br: bool = True) -> pl.DataFrame:
    """Lê CSV direto do disco detectando encoding/separador apenas nos primeiros 256 KB (sem triplicar RAM)."""
    with file_path.open("rb") as fh:
        head_bytes = fh.read(256 * 1024)

    text_head, enc = _decode_csv_bytes(head_bytes)
    sep = _detect_separator(text_head)

    if enc in ("utf-8", "utf-8-sig"):
        df = pl.read_csv(
            file_path,
            separator=sep,
            encoding="utf8",
            infer_schema_length=10_000,
            ignore_errors=False,
            truncate_ragged_lines=True,
        )
    elif enc == "latin-1":
        df = pl.read_csv(
            file_path,
            separator=sep,
            encoding="utf8-lossy" if False else "latin1",
            infer_schema_length=10_000,
            ignore_errors=False,
            truncate_ragged_lines=True,
        )
    else:
        # cp1252: tenta latin1 nativo do Polars (zero cópia extra); fallback só se falhar
        try:
            df = pl.read_csv(
                file_path,
                separator=sep,
                encoding="latin1",
                infer_schema_length=10_000,
                ignore_errors=False,
                truncate_ragged_lines=True,
            )
        except Exception:
            text_full, _ = _decode_csv_bytes(file_path.read_bytes())
            df = pl.read_csv(
                io.BytesIO(text_full.encode("utf-8")),
                separator=sep,
                infer_schema_length=10_000,
                ignore_errors=False,
                truncate_ragged_lines=True,
            )

    if normalize_br:
        df = _normalize_br_decimals(df)
    return df


def _read_csv_resilient(raw: bytes, normalize_br: bool = True) -> pl.DataFrame:
    """Lê CSV em memória (uploads/URLs) lidando com encoding latin-1/cp1252, separador ';', BOM e decimais BR."""
    text_head, enc = _decode_csv_bytes(raw[: 256 * 1024])
    sep = _detect_separator(text_head)
    if enc in ("utf-8", "utf-8-sig"):
        df = pl.read_csv(
            io.BytesIO(raw),
            separator=sep,
            encoding="utf8",
            infer_schema_length=10_000,
            ignore_errors=False,
            truncate_ragged_lines=True,
        )
    else:
        text, _ = _decode_csv_bytes(raw)
        df = pl.read_csv(
            io.BytesIO(text.encode("utf-8")),
            separator=sep,
            infer_schema_length=10_000,
            ignore_errors=False,
            truncate_ragged_lines=True,
        )
    if normalize_br:
        df = _normalize_br_decimals(df)
    return df


def _read_json_resilient(raw: bytes) -> pl.DataFrame:
    """Lê JSON (lista, objeto, envelope) com fallback automático para NDJSON / JSON Lines."""
    try:
        text, _ = _decode_csv_bytes(raw)
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return pl.read_ndjson(io.BytesIO(raw))

    if isinstance(parsed, list):
        return pl.from_dicts(parsed, infer_schema_length=10_000)
    if isinstance(parsed, dict):
        for val in parsed.values():
            if isinstance(val, list) and val and isinstance(val[0], dict):
                return pl.from_dicts(val, infer_schema_length=10_000)
        return pl.from_dicts([parsed])
    raise ValueError("JSON não possui estrutura tabular suportada.")


def load_dataframe_from_url(url: str, normalize_br: bool = True, max_bytes: int = MAX_REMOTE_BYTES) -> pl.DataFrame:
    """Carrega dados exclusivamente de uma URL HTTP/HTTPS pública com proteção SSRF e limite de tamanho."""
    safe_url = _validate_public_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(safe_url, headers={"User-Agent": "Norr/0.3"})

    with opener.open(req, timeout=20) as resp:
        content_length = resp.headers.get("Content-Length")
        if content_length and int(content_length) > max_bytes:
            raise ValueError(f"Arquivo remoto excede o limite de {max_bytes // (1024 * 1024)} MB.")

        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Arquivo remoto excede o limite de {max_bytes // (1024 * 1024)} MB.")
            chunks.append(chunk)

        raw = b"".join(chunks)
        content_type = (resp.headers.get("Content-Type") or "").lower()

    lower_url = safe_url.lower().split("?")[0]
    if lower_url.endswith((".parquet", ".pq")):
        return pl.read_parquet(io.BytesIO(raw))
    if lower_url.endswith(".csv") or "text/csv" in content_type:
        return _read_csv_resilient(raw, normalize_br=normalize_br)
    if lower_url.endswith((".json", ".jsonl", ".ndjson")) or "json" in content_type:
        return _read_json_resilient(raw)

    try:
        return _read_json_resilient(raw)
    except Exception:
        return _read_csv_resilient(raw, normalize_br=normalize_br)


def list_excel_sheets(source: str | Path | bytes) -> list[str]:
    """Lista os nomes das abas de um arquivo Excel (.xlsx)."""
    import fastexcel

    reader = fastexcel.read_excel(source)
    return list(reader.sheet_names)


def load_dataframe(
    path: str | Path,
    sheet_name: str | None = None,
    normalize_br: bool = True,
) -> pl.DataFrame:
    """Carrega um arquivo local, glob Parquet/CSV (ex: 'dados/*.parquet') ou URL pública em Polars."""
    path_str = str(path).strip()
    if path_str.startswith(("http://", "https://")):
        return load_dataframe_from_url(path_str, normalize_br=normalize_br)

    # Suporte a globs particionados (ex: dados/vendas/*.parquet ou dados/*.csv)
    if any(ch in path_str for ch in ("*", "?", "[")):
        lower_glob = path_str.lower()
        if lower_glob.endswith((".parquet", ".pq")):
            return pl.scan_parquet(path_str).collect()
        if lower_glob.endswith(".csv"):
            matched = sorted(glob.glob(path_str))
            sep = ","
            if matched:
                with open(matched[0], "rb") as fh:
                    sample_text = fh.read(16_384).decode("utf-8", errors="ignore")
                sep = _detect_separator(sample_text)
            df = pl.scan_csv(path_str, separator=sep, infer_schema_length=10_000, truncate_ragged_lines=True).collect()
            return _normalize_br_decimals(df) if normalize_br else df
        raise ValueError("Globs suportados apenas para arquivos .parquet e .csv.")

    file_path = Path(path_str)
    if not file_path.exists():
        raise FileNotFoundError(f"Arquivo não encontrado: {file_path}")

    ext = file_path.suffix.lower()
    if ext == ".csv":
        return _read_csv_path_resilient(file_path, normalize_br=normalize_br)
    if ext in {".parquet", ".pq"}:
        return pl.read_parquet(file_path)
    if ext == ".json":
        # Sniff rápido dos primeiros 4 KB para detectar NDJSON sem carregar gigabytes em RAM
        with open(file_path, "rb") as fh:
            head_lines = [ln.strip() for ln in fh.read(4096).splitlines() if ln.strip()]
        if len(head_lines) >= 2 and head_lines[0].startswith(b"{") and head_lines[0].endswith(b"}") and head_lines[1].startswith(b"{"):
            return pl.read_ndjson(file_path)
        try:
            return _read_json_resilient(file_path.read_bytes())
        except Exception:
            return pl.read_ndjson(file_path)
    if ext in {".ndjson", ".jsonl"}:
        return pl.read_ndjson(file_path)
    if ext == ".xlsx":
        kwargs: dict[str, Any] = {}
        if sheet_name:
            kwargs["sheet_name"] = sheet_name
        df = pl.read_excel(file_path, **kwargs)
        return _normalize_br_decimals(df) if normalize_br else df

    raise ValueError(
        f"Formato não suportado: '{ext}'. Use um de: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
    )


def load_dataframe_bytes(
    content: bytes,
    filename: str,
    sheet_name: str | None = None,
    normalize_br: bool = True,
) -> pl.DataFrame:
    """Carrega um dataset a partir de bytes em memória (usado no portal web)."""
    ext = Path(filename).suffix.lower()

    if ext == ".csv":
        return _read_csv_resilient(content, normalize_br=normalize_br)
    if ext in {".parquet", ".pq"}:
        return pl.read_parquet(io.BytesIO(content))
    if ext == ".json":
        return _read_json_resilient(content)
    if ext in {".ndjson", ".jsonl"}:
        return pl.read_ndjson(io.BytesIO(content))
    if ext == ".xlsx":
        kwargs: dict[str, Any] = {}
        if sheet_name:
            kwargs["sheet_name"] = sheet_name
        df = pl.read_excel(io.BytesIO(content), **kwargs)
        return _normalize_br_decimals(df) if normalize_br else df

    raise ValueError(
        f"Formato não suportado: '{ext}'. Use um de: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
    )
