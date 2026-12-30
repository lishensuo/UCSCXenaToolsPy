"""Unit tests for XenaClient timeout splitting and transient-only retry."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from ucscxenatoolspy.api.client import XenaClient


def _http_status_error(code: int, url: str = "https://tcga.xenahubs.net/data/") -> httpx.HTTPStatusError:
    req = httpx.Request("POST", url)
    resp = httpx.Response(code, request=req)
    return httpx.HTTPStatusError(f"HTTP {code}", request=req, response=resp)


def _ok_response(payload, url: str = "https://tcga.xenahubs.net/data/") -> httpx.Response:
    req = httpx.Request("POST", url)
    return httpx.Response(200, json=payload, request=req)


class TestXenaClientTimeouts:
    def test_default_split_timeout(self):
        client = XenaClient()
        try:
            t = client._client.timeout
            assert isinstance(t, httpx.Timeout)
            assert t.connect == 10.0
            assert t.read == 30.0
            assert t.write == 15.0
            assert t.pool == 10.0
        finally:
            client.close()

    def test_custom_connect_timeout_clamped_to_read(self):
        client = XenaClient(timeout=5.0, connect_timeout=12.0)
        try:
            t = client._client.timeout
            assert t.connect == 5.0
            assert t.read == 5.0
            assert t.write == 5.0
            assert t.pool == 5.0
        finally:
            client.close()

    def test_explicit_httpx_timeout_passthrough(self):
        explicit = httpx.Timeout(connect=3.0, read=45.0, write=8.0, pool=4.0)
        client = XenaClient(timeout=explicit)
        try:
            assert client._client.timeout == explicit
        finally:
            client.close()

    def test_invalid_max_retries_raises(self):
        with pytest.raises(ValueError, match="max_retries"):
            XenaClient(max_retries=0)


class TestXenaClientRetry:
    def test_retries_on_connect_timeout_with_backoff_then_succeeds(self):
        client = XenaClient(max_retries=3, backoff_factor=0.25)
        try:
            mock_post = MagicMock(
                side_effect=[
                    httpx.ConnectTimeout("timed out"),
                    httpx.ConnectTimeout("timed out"),
                    _ok_response(["S1", "S2"]),
                ]
            )
            client._client.post = mock_post
            with patch("ucscxenatoolspy.api.client.time.sleep") as mock_sleep:
                res = client.post("https://gdc.xenahubs.net", "(+ 1 2)")
            assert res == ["S1", "S2"]
            assert mock_post.call_count == 3
            assert [c.args[0] for c in mock_sleep.call_args_list] == [0.25, 0.5]
        finally:
            client.close()

    @pytest.mark.parametrize("status_code", [429, 503])
    def test_retries_on_transient_http_status(self, status_code: int):
        client = XenaClient(max_retries=2, backoff_factor=0.1)
        try:
            err_resp = MagicMock()
            err_resp.raise_for_status.side_effect = _http_status_error(status_code)
            client._client.post = MagicMock(side_effect=[err_resp, _ok_response({"ok": True})])
            with patch("ucscxenatoolspy.api.client.time.sleep") as mock_sleep:
                res = client.post("https://tcga.xenahubs.net", "(+ 1 2)")
            assert res == {"ok": True}
            assert client._client.post.call_count == 2
            mock_sleep.assert_called_once_with(0.1)
        finally:
            client.close()

    @pytest.mark.parametrize("status_code", [400, 404, 451])
    def test_fails_fast_on_non_retryable_http_status(self, status_code: int):
        client = XenaClient(max_retries=3, backoff_factor=0.5)
        try:
            err_resp = MagicMock()
            err_resp.raise_for_status.side_effect = _http_status_error(status_code)
            client._client.post = MagicMock(return_value=err_resp)
            with patch("ucscxenatoolspy.api.client.time.sleep") as mock_sleep:
                with pytest.raises(RuntimeError, match="after 1 attempt"):
                    client.post("https://tcga.xenahubs.net", "(+ 1 2)")
            assert client._client.post.call_count == 1
            mock_sleep.assert_not_called()
        finally:
            client.close()

    def test_fails_fast_on_invalid_json(self):
        client = XenaClient(max_retries=3, backoff_factor=0.5)
        try:
            bad_resp = MagicMock()
            bad_resp.raise_for_status.return_value = None
            bad_resp.json.side_effect = ValueError("Expecting value")
            client._client.post = MagicMock(return_value=bad_resp)
            with patch("ucscxenatoolspy.api.client.time.sleep") as mock_sleep:
                with pytest.raises(RuntimeError, match="after 1 attempt"):
                    client.post("https://tcga.xenahubs.net", "(+ 1 2)")
            assert client._client.post.call_count == 1
            mock_sleep.assert_not_called()
        finally:
            client.close()
