"""Fetch functions — direct API queries without downloading full datasets.

Mirrors R's fetch.R. Three primary data types:
- Dense matrix (samples × probes/genes)
- Sparse (sample, position, variant)
- Segmented (sample, position, value)
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import httpx
import numpy as np
import pandas as pd

from ucscxenatoolspy.api.client import _is_retryable_error
from ucscxenatoolspy.api.datalog import (
    _p_dataset_fetch,
    _p_dataset_samples,
    _p_dataset_field,
    _p_sparse_data,
    _p_dataset_gene_probe_avg,
)
from ucscxenatoolspy.core.xena_data import load_xena_data
from ucscxenatoolspy.core.defaults import HOST_NAME_TO_URL
from ucscxenatoolspy.utils.cache import (
    clear_json_cache,
    make_key,
    read_json_cache,
    write_json_cache,
)

_METADATA_CACHE_TTL_SECONDS = 3600.0
_METADATA_DISK_CACHE_NAMESPACE = "meta"
_METADATA_DISK_CACHE_TTL_SECONDS = 86400.0
_METADATA_LOCK = threading.Lock()
_SAMPLES_CACHE: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}
_IDENTIFIERS_CACHE: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}


def _metadata_disk_ttl_seconds() -> float:
    raw = os.environ.get("UCSCXENA_METADATA_DISK_TTL_SECONDS")
    if raw is None or not raw.strip():
        return _METADATA_DISK_CACHE_TTL_SECONDS
    try:
        ttl = float(raw.strip())
    except ValueError:
        return _METADATA_DISK_CACHE_TTL_SECONDS
    return ttl if ttl > 0 else 0.0


def _disk_metadata_key(kind: str, host: str, dataset: str) -> str:
    return make_key(kind, host.rstrip("/"), dataset)


def _as_nonempty_str_list(value: Any) -> list[str] | None:
    if isinstance(value, list) and len(value) > 0 and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def clear_metadata_cache(include_disk: bool = True) -> None:
    """Clear the in-memory (and optionally disk) TTL caches for dataset samples and identifiers."""
    with _METADATA_LOCK:
        _SAMPLES_CACHE.clear()
        _IDENTIFIERS_CACHE.clear()
    if include_disk:
        clear_json_cache(_METADATA_DISK_CACHE_NAMESPACE)


def _cache_get(
    cache: dict[tuple[str, str], tuple[float, tuple[str, ...]]],
    key: tuple[str, str],
) -> list[str] | None:
    now = time.monotonic()
    with _METADATA_LOCK:
        entry = cache.get(key)
        if entry is None:
            return None
        expires_at, values = entry
        if now >= expires_at:
            cache.pop(key, None)
            return None
        return list(values)


def _cache_set(
    cache: dict[tuple[str, str], tuple[float, tuple[str, ...]]],
    key: tuple[str, str],
    values: list[str],
    ttl_seconds: float = _METADATA_CACHE_TTL_SECONDS,
) -> None:
    if not values or ttl_seconds <= 0:
        return
    with _METADATA_LOCK:
        cache[key] = (time.monotonic() + ttl_seconds, tuple(values))


def _is_non_retryable_query_error(exc: Exception) -> bool:
    """Return True when retrying ``query_fn`` would only amplify a terminal error."""
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return not _is_retryable_error(exc)
    if isinstance(exc, RuntimeError) and str(exc).startswith("Failed to query "):
        # XenaClient.post already applied retry/backoff (or stopped on a 4xx).
        return True
    cause = exc.__cause__
    if isinstance(cause, httpx.HTTPStatusError) and not _is_retryable_error(cause):
        return True
    return False


def fetch_dataset_samples(
    host: str,
    dataset: str,
    limit: int | None = None,
    use_cache: bool = True,
) -> list[str]:
    """Fetch sample IDs from a dataset.

    Args:
        host: Xena host URL.
        dataset: Dataset name.
        limit: Maximum number of samples to return. None = all.
        use_cache: Reuse an in-memory TTL cache for full (``limit=None``) lookups.

    Returns:
        List of sample IDs.
    """
    normalized_host = host.rstrip("/")
    cache_key = (normalized_host, dataset)
    disk_ttl = _metadata_disk_ttl_seconds() if (limit is None and use_cache) else 0.0
    disk_key = _disk_metadata_key("dataset_samples", normalized_host, dataset)
    if limit is None and use_cache:
        cached = _cache_get(_SAMPLES_CACHE, cache_key)
        if cached is not None:
            return cached
        if disk_ttl > 0:
            disk_hit = _as_nonempty_str_list(
                read_json_cache(_METADATA_DISK_CACHE_NAMESPACE, disk_key, max_age_seconds=disk_ttl)
            )
            if disk_hit is not None:
                _cache_set(_SAMPLES_CACHE, cache_key, disk_hit)
                return list(disk_hit)

    limit_val = -1 if limit is None else limit
    result = _p_dataset_samples(host, dataset, limit=limit_val)
    if isinstance(result, list):
        if limit is None and use_cache and result:
            _cache_set(_SAMPLES_CACHE, cache_key, result)
            if disk_ttl > 0:
                write_json_cache(_METADATA_DISK_CACHE_NAMESPACE, disk_key, list(result))
        return list(result)
    return []


def fetch_dataset_identifiers(
    host: str,
    dataset: str,
    use_cache: bool = True,
) -> list[str]:
    """Fetch identifiers (probes/genes) from a dataset.

    Args:
        host: Xena host URL.
        dataset: Dataset name.
        use_cache: Reuse an in-memory TTL cache for identifier lookups.

    Returns:
        List of identifiers.
    """
    normalized_host = host.rstrip("/")
    cache_key = (normalized_host, dataset)
    disk_ttl = _metadata_disk_ttl_seconds() if use_cache else 0.0
    disk_key = _disk_metadata_key("dataset_identifiers", normalized_host, dataset)
    if use_cache:
        cached = _cache_get(_IDENTIFIERS_CACHE, cache_key)
        if cached is not None:
            return cached
        if disk_ttl > 0:
            disk_hit = _as_nonempty_str_list(
                read_json_cache(_METADATA_DISK_CACHE_NAMESPACE, disk_key, max_age_seconds=disk_ttl)
            )
            if disk_hit is not None:
                _cache_set(_IDENTIFIERS_CACHE, cache_key, disk_hit)
                return list(disk_hit)

    result = _p_dataset_field(host, dataset)
    if isinstance(result, list):
        if use_cache and result:
            _cache_set(_IDENTIFIERS_CACHE, cache_key, result)
            if disk_ttl > 0:
                write_json_cache(_METADATA_DISK_CACHE_NAMESPACE, disk_key, list(result))
        return list(result)
    return []


def has_probeMap(host: str | None = None, dataset: str | None = None, return_url: bool = False) -> bool | str:
    """Check if a dataset has a ProbeMap for gene-to-probe mapping.

    Args:
        host: Xena host URL or short name. None = search all hosts by dataset name.
        dataset: Dataset name. None = not supported, returns False.
        return_url: If True and probeMap exists, return the download URL.

    Returns:
        True if probeMap exists, False otherwise. If return_url=True
        and probeMap exists, returns the full download URL.
    """
    xena_data = load_xena_data()

    if host is not None:
        # Resolve short name to URL
        if host in HOST_NAME_TO_URL:
            host = HOST_NAME_TO_URL[host]
        match = xena_data.loc[
            (xena_data["XenaHosts"] == host) & (xena_data["XenaDatasets"] == dataset)
        ]
    elif dataset is not None:
        # Search all hosts by dataset name
        match = xena_data.loc[xena_data["XenaDatasets"] == dataset]
    else:
        return False

    if match.empty:
        return False

    probe_map = match.iloc[0].get("ProbeMap")
    if probe_map is None or (isinstance(probe_map, float) and str(probe_map) == "nan"):
        return False

    if return_url:
        host_url = match.iloc[0].get("XenaHosts")
        return f"{host_url}/download/{probe_map}"
    return True


def fetch_dense_values(
    host: str,
    dataset: str,
    identifiers: list[str] | None = None,
    samples: list[str] | None = None,
    check: bool = True,
    use_probeMap: bool = False,
    time_limit: float = 30.0,
) -> pd.DataFrame:
    """Fetch values from a dense matrix dataset.

    Args:
        host: Xena host URL.
        dataset: Dataset name.
        identifiers: Probes or gene symbols. None = all.
        samples: Sample IDs. None = all.
        check: If True, validate identifiers/samples exist in dataset.
        use_probeMap: If True, map gene symbols via probeMap.
        time_limit: Timeout for query response in seconds.

    Returns:
        DataFrame indexed by identifier (gene/probe) with samples as columns.
        When use_probeMap=True, row names are gene symbols; otherwise probe IDs.

    Examples:
        >>> # Query with Ensembl IDs (probes)
        >>> fetch_dense_values(host, dataset, identifiers=['ENSG00000000005.5'],
        ...                    samples=['TCGA-02-0047-01'], check=False)
                       TCGA-02-0047-01
        ENSG00000000005.5       -9.966

        >>> # Query with gene symbols (requires probeMap)
        >>> fetch_dense_values(host, dataset, identifiers=['TP53'],
        ...                    samples=['TCGA-02-0047-01'], check=False, use_probeMap=True)
              TCGA-02-0047-01
        TP53           5.799
    """
    # Fetch all samples/identifiers if not specified
    samples_fetched = False
    if samples is None:
        samples = fetch_dataset_samples(host, dataset)
        samples_fetched = True

    identifiers_fetched = False
    if identifiers is None:
        if use_probeMap:
            # Get all identifiers from probeMap
            url = has_probeMap(host, dataset, return_url=True)
            if url:
                identifiers = list(pd.read_csv(url, sep="\t", usecols=[1]).iloc[:, 0])
            else:
                identifiers = fetch_dataset_identifiers(host, dataset)
                identifiers_fetched = True
        else:
            identifiers = fetch_dataset_identifiers(host, dataset)
            identifiers_fetched = True

    if check:
        # Avoid refetching sample/identifier metadata already retrieved above.
        if samples_fetched:
            if not samples:
                raise ValueError(f"No valid samples found for {host}/{dataset}")
        else:
            all_samples_set = set(fetch_dataset_samples(host, dataset))
            valid_samples = [s for s in samples if s in all_samples_set]
            if not valid_samples:
                raise ValueError(f"No valid samples found for {host}/{dataset}")
            samples = valid_samples

        # Validate identifiers — skip when using probeMap since identifiers
        # are gene symbols that won't match probe-level IDs (e.g. ENSG...)
        if not use_probeMap:
            if identifiers_fetched:
                if not identifiers:
                    raise ValueError(f"No valid identifiers found for {host}/{dataset}")
            else:
                all_identifiers = fetch_dataset_identifiers(host, dataset)
                valid_ids = [i for i in identifiers if i in set(all_identifiers)]
                if not valid_ids:
                    raise ValueError(f"No valid identifiers found for {host}/{dataset}")
                identifiers = valid_ids

    # Try probeMap path if requested
    if use_probeMap and has_probeMap(host, dataset):
        result = _retry_query(
            lambda: _p_dataset_gene_probe_avg(host, dataset, samples, identifiers),
            time_limit,
        )
        # Result is a list of dicts: [{'gene': 'TP53', 'position': [...], 'scores': [[...]]}, ...]
        if isinstance(result, list) and len(result) > 0 and "scores" in result[0]:
            data = {}
            for item in result:
                scores = item["scores"][0] if item["scores"] else None
                if scores and len(scores) > 0:
                    data[item["gene"]] = scores
            if data:
                return pd.DataFrame(data, index=samples).T
        # probeMap returned no matching genes or empty scores — fall through to default fetch

    # Default fetch path
    result = _retry_query(
        lambda: _p_dataset_fetch(host, dataset, samples, identifiers),
        time_limit,
    )
    # result is a 2D list: rows=identifiers, cols=samples
    if len(result) == 0:
        # No matching identifiers — return all NaN
        return pd.DataFrame({s: [np.nan] for s in samples}, index=identifiers)
    return pd.DataFrame(result, index=identifiers, columns=samples)


def fetch_sparse_values(
    host: str,
    dataset: str,
    genes: list[str],
    samples: list[str] | None = None,
    time_limit: float = 30.0,
) -> dict:
    """Fetch sparse (mutation) data.

    Args:
        host: Xena host URL.
        dataset: Dataset name.
        genes: Gene names to query.
        samples: Sample IDs. None = all.
        time_limit: Timeout for query response in seconds.

    Returns:
        Sparse data dict with samples, rows, etc.
    """
    if samples is None:
        samples = fetch_dataset_samples(host, dataset)

    return _retry_query(
        lambda: _p_sparse_data(host, dataset, samples, genes),
        time_limit,
    )


def _retry_query(query_fn, time_limit: float):
    """Execute a query with timeout and bounded retry logic."""
    t_start = time.monotonic()
    last_error: Exception | None = None

    while True:
        try:
            return query_fn()
        except Exception as e:
            if _is_non_retryable_query_error(e):
                raise
            last_error = e
            remaining = time_limit - (time.monotonic() - t_start)
            if remaining <= 0:
                break
            time.sleep(min(1.0, remaining))

    raise RuntimeError(
        f"Query timed out after {time_limit}s: {last_error}"
    ) from last_error
