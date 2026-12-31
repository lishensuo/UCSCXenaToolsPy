"""Unit tests for metadata caching and single-fetch behavior in fetch.dense."""

from __future__ import annotations

from unittest.mock import patch

import pandas as pd
import pytest

from ucscxenatoolspy.fetch.dense import (
    _retry_query,
    clear_metadata_cache,
    fetch_dataset_identifiers,
    fetch_dataset_samples,
    fetch_dense_values,
)


@pytest.fixture(autouse=True)
def _clean_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("UCSCXENA_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("UCSCXENA_METADATA_DISK_TTL_SECONDS", raising=False)
    clear_metadata_cache()
    yield
    clear_metadata_cache()


class TestMetadataCache:
    def test_samples_cache_hit_and_copy_isolation(self):
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["S1", "S2"]) as mock_rpc:
            first = fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            first.append("MUTATED")
            second = fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            assert second == ["S1", "S2"]
            mock_rpc.assert_called_once()

    def test_samples_use_cache_false_and_clear(self):
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["S1"]) as mock_rpc:
            fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            fetch_dataset_samples("https://tcga.xenahubs.net", "ds", use_cache=False)
            assert mock_rpc.call_count == 2
            clear_metadata_cache()
            fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            assert mock_rpc.call_count == 3

    def test_samples_limit_does_not_pollute_full_cache(self):
        with patch(
            "ucscxenatoolspy.fetch.dense._p_dataset_samples",
            side_effect=[["S1"], ["S1", "S2", "S3"]],
        ) as mock_rpc:
            limited = fetch_dataset_samples("https://tcga.xenahubs.net", "ds", limit=1)
            full = fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            assert limited == ["S1"]
            assert full == ["S1", "S2", "S3"]
            assert mock_rpc.call_count == 2

    def test_identifiers_cache_hit_and_copy_isolation(self):
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_field", return_value=["TP53", "EGFR"]) as mock_rpc:
            first = fetch_dataset_identifiers("https://tcga.xenahubs.net", "ds")
            first.clear()
            second = fetch_dataset_identifiers("https://tcga.xenahubs.net", "ds")
            assert second == ["TP53", "EGFR"]
            mock_rpc.assert_called_once()

    def test_empty_metadata_not_cached(self):
        with patch(
            "ucscxenatoolspy.fetch.dense._p_dataset_samples",
            side_effect=[[], ["S1"]],
        ) as mock_rpc:
            assert fetch_dataset_samples("https://tcga.xenahubs.net", "ds") == []
            assert fetch_dataset_samples("https://tcga.xenahubs.net", "ds") == ["S1"]
            assert mock_rpc.call_count == 2

    def test_disk_cache_survives_memory_clear_for_samples_and_identifiers(self):
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["S1", "S2"]) as mock_samples, \
             patch("ucscxenatoolspy.fetch.dense._p_dataset_field", return_value=["TP53", "EGFR"]) as mock_fields:
            assert fetch_dataset_samples("https://tcga.xenahubs.net/", "ds") == ["S1", "S2"]
            assert fetch_dataset_identifiers("https://tcga.xenahubs.net/", "ds") == ["TP53", "EGFR"]
            # Simulate a fresh worker subprocess: drop only in-memory caches.
            clear_metadata_cache(include_disk=False)
            assert fetch_dataset_samples("https://tcga.xenahubs.net", "ds") == ["S1", "S2"]
            assert fetch_dataset_identifiers("https://tcga.xenahubs.net", "ds") == ["TP53", "EGFR"]
            mock_samples.assert_called_once()
            mock_fields.assert_called_once()

    def test_disk_ttl_zero_disables_disk_metadata_cache(self, monkeypatch):
        monkeypatch.setenv("UCSCXENA_METADATA_DISK_TTL_SECONDS", "0")
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["S1"]) as mock_rpc:
            fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            clear_metadata_cache(include_disk=False)
            fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            assert mock_rpc.call_count == 2

    def test_expired_or_corrupt_disk_cache_falls_back_to_rpc(self, tmp_path):
        import json
        import time
        from ucscxenatoolspy.fetch.dense import _disk_metadata_key

        meta_dir = tmp_path / "meta"
        meta_dir.mkdir(parents=True, exist_ok=True)
        key = _disk_metadata_key("dataset_samples", "https://tcga.xenahubs.net", "ds")
        cache_file = meta_dir / f"{key}.json"
        cache_file.write_text(json.dumps({"cached_at": time.time() - 90000.0, "data": ["STALE"]}), encoding="utf-8")
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["FRESH"]) as mock_rpc:
            assert fetch_dataset_samples("https://tcga.xenahubs.net", "ds") == ["FRESH"]
            assert mock_rpc.call_count == 1
        clear_metadata_cache(include_disk=False)
        cache_file.write_text("{corrupt", encoding="utf-8")
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["RECOVERED"]) as mock_rpc:
            assert fetch_dataset_samples("https://tcga.xenahubs.net", "ds") == ["RECOVERED"]
            assert mock_rpc.call_count == 1

    def test_clear_metadata_cache_clears_disk_by_default(self, tmp_path):
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["S1"]) as mock_rpc:
            fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            assert list((tmp_path / "meta").glob("*.json"))
            clear_metadata_cache()
            assert list((tmp_path / "meta").glob("*.json")) == []
            fetch_dataset_samples("https://tcga.xenahubs.net", "ds")
            assert mock_rpc.call_count == 2


class TestFetchDenseNoDuplicateMetadata:
    def test_samples_none_with_check_true_fetches_samples_once(self):
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["S1", "S2"]) as mock_samples, \
             patch("ucscxenatoolspy.fetch.dense._p_dataset_field", return_value=["TP53"]) as mock_fields, \
             patch("ucscxenatoolspy.fetch.dense._p_dataset_fetch", return_value=[[1.5, 2.5]]):
            df = fetch_dense_values(
                "https://tcga.xenahubs.net",
                "ds",
                identifiers=["TP53"],
                samples=None,
                check=True,
                use_probeMap=False,
            )
            assert isinstance(df, pd.DataFrame)
            assert df.loc["TP53"].tolist() == [1.5, 2.5]
            mock_samples.assert_called_once()
            mock_fields.assert_called_once()

    def test_both_none_with_check_true_fetches_each_once(self):
        with patch("ucscxenatoolspy.fetch.dense._p_dataset_samples", return_value=["S1", "S2"]) as mock_samples, \
             patch("ucscxenatoolspy.fetch.dense._p_dataset_field", return_value=["TP53"]) as mock_fields, \
             patch("ucscxenatoolspy.fetch.dense._p_dataset_fetch", return_value=[[3.0, 4.0]]):
            df = fetch_dense_values(
                "https://tcga.xenahubs.net",
                "ds",
                identifiers=None,
                samples=None,
                check=True,
                use_probeMap=False,
            )
            assert df.loc["TP53"].tolist() == [3.0, 4.0]
            mock_samples.assert_called_once()
            mock_fields.assert_called_once()


class TestRetryQuery:
    def test_client_exhausted_runtime_error_not_retried(self):
        calls = 0

        def fail():
            nonlocal calls
            calls += 1
            raise RuntimeError("Failed to query https://gdc.xenahubs.net/data/ after 3 attempt(s): timed out")

        with pytest.raises(RuntimeError, match="Failed to query"):
            _retry_query(fail, time_limit=30.0)
        assert calls == 1

    def test_value_error_not_retried(self):
        calls = 0

        def fail():
            nonlocal calls
            calls += 1
            raise ValueError("bad query")

        with pytest.raises(ValueError, match="bad query"):
            _retry_query(fail, time_limit=30.0)
        assert calls == 1

    def test_generic_transient_error_retries(self):
        calls = 0

        def flaky():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("reset")
            return "ok"

        with patch("ucscxenatoolspy.fetch.dense.time.sleep"):
            assert _retry_query(flaky, time_limit=5.0) == "ok"
        assert calls == 2
