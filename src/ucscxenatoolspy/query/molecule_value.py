"""Query molecule values from UCSC Xena datasets.

Mirrors R's query_molecule_value() and get_data() from UCSCXenaShiny.
Supports single identifier lookup and genomic signature formula evaluation.
"""

from __future__ import annotations

import re
from typing import Any

import numpy as np
import pandas as pd

from ucscxenatoolspy.core.defaults import HOST_NAME_TO_URL
from ucscxenatoolspy.core.xena_data import load_xena_data
from ucscxenatoolspy.fetch.dense import fetch_dense_values, has_probeMap
from ucscxenatoolspy.utils.cache import get_cache_dir, make_cache_key, read_cache, write_cache


def _auto_detect_host(dataset: str) -> str:
    """Auto-detect host URL from dataset name using metadata.

    Searches XenaDatasets column for exact match first, then partial match.
    Resolves short host names (e.g. "tcgaHub") to full URLs.
    """
    xena_data = load_xena_data()

    # Exact match
    match = xena_data[xena_data["XenaDatasets"] == dataset]
    if match.empty:
        # Partial match
        match = xena_data[xena_data["XenaDatasets"].str.contains(dataset, na=False)]
    if match.empty:
        raise ValueError(f"Dataset '{dataset}' not found in XenaData metadata.")

    host_name = match["XenaHostNames"].iloc[0]
    if host_name in HOST_NAME_TO_URL:
        return HOST_NAME_TO_URL[host_name]
    # If it's already a URL
    return host_name


def _extract_formula_variables(formula: str) -> list[str]:
    """Extract variable names (gene IDs) from a genomic signature formula.

    Strips numeric literals, operators, parentheses, and known math function
    names, leaving only identifier tokens.
    """
    # Remove known math function names
    expr = re.sub(r'\b(?:sqrt|log|log2|log10|exp|abs|round|sin|cos|tan)\b', '', formula)
    # Remove numeric literals
    expr = re.sub(r'\b\d+\.?\d*\b', '', expr)
    # Remove operators, parentheses, and whitespace
    expr = re.sub(r'[\s+\-*/()^]+', ' ', expr).strip()
    return [t for t in expr.split() if t]


def _safe_eval_formula(formula: str, df: pd.DataFrame) -> pd.Series:
    """Safely evaluate a genomic signature formula against a DataFrame.

    Uses restricted eval with empty __builtins__ and numpy math functions.
    """
    safe_ns: dict[str, Any] = {
        "abs": abs,
        "max": max,
        "min": min,
        "sum": sum,
        "sqrt": np.sqrt,
        "log": np.log,
        "log2": np.log2,
        "log10": np.log10,
        "exp": np.exp,
        "round": round,
        "np": np,
    }
    for col in df.columns:
        safe_ns[col] = df[col].values

    result = eval(formula, {"__builtins__": {}}, safe_ns)
    return pd.Series(result, index=df.index, name=formula)


def _resolve_host(dataset: str, host: str | None) -> str:
    if host is None:
        return _auto_detect_host(dataset).rstrip("/")
    if host in HOST_NAME_TO_URL:
        return HOST_NAME_TO_URL[host].rstrip("/")
    return host.rstrip("/")


def get_data(
    dataset: str,
    identifier: str,
    host: str | None = None,
    cache: bool = True,
) -> pd.Series:
    """Fetch molecular data for a single identifier from a dataset.

    Wraps fetch_dense_values with host auto-detection and file-based caching.
    Mirrors R's get_data() function.

    Args:
        dataset: Dataset name (e.g. "ccle_expression").
        identifier: Gene symbol or probe ID (e.g. "TP53").
        host: Xena host URL or short name. None = auto-detect from metadata.
        cache: Whether to use file-based caching.

    Returns:
        pd.Series indexed by sample name with molecular values.
    """
    host = _resolve_host(dataset, host)

    # Check cache
    if cache:
        key = make_cache_key(identifier, dataset, host)
        cached = read_cache(key)
        if cached is not None:
            return pd.Series(cached["values"], index=cached["index"], name=identifier)

    # Auto-use probeMap if available — allows gene symbol lookup on probe-based datasets
    use_probe = has_probeMap(host, dataset)

    # Fetch from API — returns a DataFrame
    df = fetch_dense_values(
        host, dataset, identifiers=[identifier], samples=None, check=False,
        use_probeMap=use_probe,
    )

    # Convert to pd.Series
    if isinstance(df, pd.DataFrame) and len(df) > 0:
        series = df.iloc[0]
        series.name = identifier
    else:
        series = pd.Series([], dtype=float, name=identifier)

    # Save to cache
    if cache:
        write_cache(key, {"values": series.tolist(), "index": series.index.tolist()})

    return series


def get_data_batch(
    dataset: str,
    identifiers: list[str] | tuple[str, ...],
    host: str | None = None,
    cache: bool = True,
) -> pd.DataFrame:
    """Fetch molecular data for multiple identifiers in a single batch query.

    Checks the per-identifier file cache first and issues one
    ``fetch_dense_values`` call for all missing identifiers, falling back to
    per-identifier ``get_data`` only for partial/non-network batch failures.

    Args:
        dataset: Dataset name (e.g. "ccle_expression").
        identifiers: Gene symbols or probe IDs.
        host: Xena host URL or short name. None = auto-detect from metadata.
        cache: Whether to use file-based caching.

    Returns:
        pd.DataFrame indexed by sample name with columns matching ``identifiers``.
    """
    unique_ids = list(dict.fromkeys(identifiers))
    if not unique_ids:
        return pd.DataFrame()

    resolved_host = _resolve_host(dataset, host)
    series_by_id: dict[str, pd.Series] = {}
    missing: list[str] = []

    for ident in unique_ids:
        if cache:
            key = make_cache_key(ident, dataset, resolved_host)
            cached = read_cache(key)
            if cached is not None:
                series_by_id[ident] = pd.Series(
                    cached["values"], index=cached["index"], name=ident
                )
                continue
        missing.append(ident)

    if missing:
        use_probe = has_probeMap(resolved_host, dataset)
        try:
            df = fetch_dense_values(
                resolved_host,
                dataset,
                identifiers=missing,
                samples=None,
                check=False,
                use_probeMap=use_probe,
            )
        except Exception as exc:
            if isinstance(exc, RuntimeError) and str(exc).startswith("Failed to query "):
                raise
            df = pd.DataFrame()

        if isinstance(df, pd.DataFrame) and len(df) > 0:
            for ident in missing:
                if ident not in df.index:
                    continue
                row = df.loc[ident]
                if isinstance(row, pd.DataFrame):
                    row = row.iloc[0]
                series = row.copy()
                series.name = ident
                series_by_id[ident] = series
                if cache:
                    key = make_cache_key(ident, dataset, resolved_host)
                    write_cache(
                        key,
                        {"values": series.tolist(), "index": series.index.tolist()},
                    )

        for ident in missing:
            if ident not in series_by_id:
                try:
                    series_by_id[ident] = get_data(
                        dataset, ident, host=resolved_host, cache=cache
                    )
                except ValueError:
                    series_by_id[ident] = pd.Series(dtype=float, name=ident)

    return pd.DataFrame({ident: series_by_id[ident] for ident in unique_ids})


def query_molecule_value(
    dataset: str,
    molecule: str,
    host: str | None = None,
    cache: bool = True,
) -> pd.Series | Any:
    """Query molecular data from a UCSC Xena dataset.

    Supports two modes:

    1. Single identifier: returns a pd.Series of values indexed by sample.
       Example: ``query_molecule_value("ccle_expression", "TP53")``
    2. Genomic signature formula: evaluates the formula against queried genes.
       Example: ``query_molecule_value("ccle_expression", "TP53 + 2 * KRAS - PTEN")``

    Mirrors R's query_molecule_value() from UCSCXenaShiny.

    Args:
        dataset: Dataset name.
        molecule: Gene symbol/probe ID, or arithmetic formula with spaces.
        host: Xena host URL or short name. None = auto-detect.
        cache: Whether to use file-based caching.

    Returns:
        pd.Series of molecular values indexed by sample name,
        or NA if formula evaluation fails.
    """
    has_signature = " " in molecule

    if has_signature:
        # Genomic signature mode
        variables = _extract_formula_variables(molecule)
        print(f"Querying multiple identifiers: {', '.join(variables)}")

        try:
            df = get_data_batch(dataset, variables, host=host, cache=cache)
            result = _safe_eval_formula(molecule, df)
            return result

        except Exception:
            print("Warning: Query and evaluate failed, bad IDs or formula or data values.")
            return pd.Series([np.nan])
    else:
        # Single identifier mode
        return get_data(dataset, molecule, host=host, cache=cache)
