"""Tests for nexus_deploy.hetzner_snapshot.

The module now only finds and deletes Hetzner disk snapshots left over
from the removed snapshot lifecycle (``snapshot-purge`` in
destroy-all.yml). Every network call goes through the ``http_request``
DI seam, so all of this runs offline against fixture payloads shaped
like the real Hetzner responses.

The tests are weighted towards the path where a bug costs data: the
label selector. Purge deletes what :func:`list_snapshots` returns, so a
selector that is too wide would delete another stack's images.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from nexus_deploy.hetzner_snapshot import (
    LABEL_DOMAIN,
    LABEL_ROLE,
    ROLE_VALUE,
    HetznerSnapshotError,
    Snapshot,
    delete_snapshot,
    list_snapshots,
)


def _image(
    image_id: int,
    *,
    created: str,
    disk: int = 160,
    arch: str = "x86",
    status: str = "available",
) -> dict[str, Any]:
    """One ``/v1/images`` entry, shaped like the real API."""
    return {
        "id": image_id,
        "type": "snapshot",
        "status": status,
        "description": f"nexus-example-com-2026080{image_id}T210000Z",
        "created": created,
        "disk_size": disk,
        "image_size": 12.5,
        "architecture": arch,
        "labels": {
            LABEL_ROLE: ROLE_VALUE,
            LABEL_DOMAIN: "example-com",
        },
    }


class _Recorder:
    """Canned-response http_request that records every call.

    ``responses`` maps a substring of the URL to a payload.
    """

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(
        self,
        method: str,
        url: str,
        token: str,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        self.calls.append((method, url, payload))
        for fragment, response in self.responses.items():
            if fragment in url:
                return response
        raise AssertionError(f"unexpected request: {method} {url}")


# ---------------------------------------------------------------------------
# list_snapshots
# ---------------------------------------------------------------------------


def test_list_snapshots_parses_and_sorts_newest_first() -> None:
    http = _Recorder(
        {
            "/images": {
                "images": [
                    _image(1, created="2026-08-01T21:00:00+00:00"),
                    _image(3, created="2026-08-03T21:00:00+00:00"),
                    _image(2, created="2026-08-02T21:00:00+00:00"),
                ],
            },
        },
    )
    snaps = list_snapshots("tok", domain_slug="example-com", http_request=http)
    assert [s.image_id for s in snaps] == [3, 2, 1]
    assert snaps[0].disk_gb == 160
    assert snaps[0].architecture == "x86"


def test_list_snapshots_scopes_by_label_selector() -> None:
    """Multi-tenant safety: one stack must not see another's images."""
    http = _Recorder({"/images": {"images": []}})
    list_snapshots("tok", domain_slug="example-com", http_request=http)
    _method, url, _payload = http.calls[0]
    assert f"{LABEL_ROLE}%3D{ROLE_VALUE}" in url
    assert f"{LABEL_DOMAIN}%3Dexample-com" in url
    assert "type=snapshot" in url


def test_list_snapshots_always_scopes_by_role() -> None:
    """Without the role, purge could enumerate — and delete — a foreign
    snapshot that merely carried a matching nexus_domain label."""
    http = _Recorder({"/images": {"images": []}})
    list_snapshots("tok", http_request=http)
    _method, url, _payload = http.calls[0]
    assert f"{LABEL_ROLE}%3D{ROLE_VALUE}" in url


def test_list_snapshots_skips_malformed_entries() -> None:
    """One odd image must not take down a purge."""
    http = _Recorder(
        {
            "/images": {
                "images": [
                    _image(1, created="2026-08-01T21:00:00+00:00"),
                    {"no_id": True},
                    "not-a-dict",
                ],
            },
        },
    )
    snaps = list_snapshots("tok", domain_slug="example-com", http_request=http)
    assert [s.image_id for s in snaps] == [1]


def test_list_snapshots_rejects_bad_slug() -> None:
    http = _Recorder({"/images": {"images": []}})
    with pytest.raises(HetznerSnapshotError, match="domain_slug"):
        list_snapshots("tok", domain_slug="Example Com", http_request=http)


def test_list_snapshots_schema_drift_raises() -> None:
    http = _Recorder({"/images": {"unexpected": []}})
    with pytest.raises(HetznerSnapshotError, match="missing 'images' list"):
        list_snapshots("tok", http_request=http)


def test_parse_carries_status() -> None:
    """An image still `creating` is listed, so purge can name it."""
    http = _Recorder(
        {
            "/images": {
                "images": [_image(1, created="2026-08-01T21:00:00+00:00", status="creating")]
            }
        },
    )
    snaps = list_snapshots("tok", domain_slug="example-com", http_request=http)
    assert snaps[0].status == "creating"
    assert snaps[0].is_available is False


def test_parse_carries_billed_image_size() -> None:
    """image_size is the billed figure and is fractional."""
    http = _Recorder(
        {"/images": {"images": [_image(1, created="2026-08-01T21:00:00+00:00")]}},
    )
    snaps = list_snapshots("tok", domain_slug="example-com", http_request=http)
    assert snaps[0].image_gb == 12.5
    assert snaps[0].disk_gb == 160


def test_parse_tolerates_missing_image_size() -> None:
    """Absent while an image is still `creating`."""
    payload = _image(1, created="2026-08-01T21:00:00+00:00", status="creating")
    del payload["image_size"]
    http = _Recorder({"/images": {"images": [payload]}})
    snaps = list_snapshots("tok", domain_slug="example-com", http_request=http)
    assert snaps[0].image_gb == 0.0


def test_str_reports_both_sizes() -> None:
    snap = Snapshot(
        image_id=7,
        description="snap-7",
        created="2026-08-07T21:00:00+00:00",
        disk_gb=320,
        architecture="x86",
        status="available",
        image_gb=12.5,
    )
    assert str(snap) == "#7 snap-7 (disk 320GB, billed 12.5GB, x86)"


# ---------------------------------------------------------------------------
# delete_snapshot
# ---------------------------------------------------------------------------


def test_delete_snapshot_issues_delete() -> None:
    http = _Recorder({"/images/99": None})
    delete_snapshot(99, "tok", http_request=http)
    assert http.calls == [("DELETE", "https://api.hetzner.cloud/v1/images/99", None)]


# ---------------------------------------------------------------------------
# _default_http_request — the real urllib path
#
# Mirrors the _default_http_get tests in test_hetzner_capacity.py: the
# production HTTP seam is exercised by monkeypatching urlopen, not left
# uncovered.
# ---------------------------------------------------------------------------


class _FakeUrlopenContext:
    """Stand-in for ``urllib.request.urlopen()`` — the ``with ... as
    resp`` pattern needs both ``__enter__`` and ``__exit__``."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> _FakeUrlopenContext:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def test_default_http_request_get(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_deploy.hetzner_snapshot import _default_http_request

    captured: dict[str, Any] = {}

    def _fake_urlopen(req: Any, timeout: float = 0) -> _FakeUrlopenContext:
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["auth"] = req.headers.get("Authorization")
        captured["timeout"] = timeout
        captured["data"] = req.data
        return _FakeUrlopenContext(b'{"ok": true}')

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    result = _default_http_request("GET", "https://api.hetzner.cloud/v1/images/1", "tok")
    assert result == {"ok": True}
    assert captured["method"] == "GET"
    assert captured["auth"] == "Bearer tok"
    assert captured["timeout"] == 30.0
    assert captured["data"] is None


def test_default_http_request_sends_json_body(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_deploy.hetzner_snapshot import _default_http_request

    captured: dict[str, Any] = {}

    def _fake_urlopen(req: Any, timeout: float = 0) -> _FakeUrlopenContext:
        captured["method"] = req.get_method()
        captured["body"] = json.loads(req.data.decode())
        captured["content_type"] = req.headers.get("Content-type")
        return _FakeUrlopenContext(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    _default_http_request("POST", "https://api.hetzner.cloud/v1/x", "tok", {"a": 1})
    assert captured["method"] == "POST"
    assert captured["body"] == {"a": 1}
    assert captured["content_type"] == "application/json"


def test_default_http_request_empty_body_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """DELETE returns 204 No Content — must not raise a JSON error."""
    from nexus_deploy.hetzner_snapshot import _default_http_request

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _req, timeout=0: _FakeUrlopenContext(b""),
    )
    assert _default_http_request("DELETE", "https://api.hetzner.cloud/v1/images/1", "tok") is None


def test_default_http_request_wraps_http_error_with_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hetzner puts a machine-readable reason in the error body."""
    import io
    import urllib.error

    from nexus_deploy.hetzner_snapshot import _default_http_request

    def _fake_urlopen(_req: Any, timeout: float = 0) -> _FakeUrlopenContext:
        raise urllib.error.HTTPError(
            url="https://api.hetzner.cloud/v1/images",
            code=403,
            msg="Forbidden",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"error":{"code":"forbidden"}}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    with pytest.raises(HetznerSnapshotError, match=r"HTTP 403.*forbidden"):
        _default_http_request("GET", "https://api.hetzner.cloud/v1/images", "tok")


def test_default_http_request_survives_unreadable_error_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading the body is best-effort and must never mask the HTTP error."""
    import urllib.error

    from nexus_deploy.hetzner_snapshot import _default_http_request

    class _Exploding:
        def read(self) -> bytes:
            raise OSError("socket gone")

    def _fake_urlopen(_req: Any, timeout: float = 0) -> _FakeUrlopenContext:
        err = urllib.error.HTTPError(
            url="https://api.hetzner.cloud/v1/images",
            code=500,
            msg="Server Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,
        )
        err.read = _Exploding().read  # type: ignore[assignment]
        raise err

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    with pytest.raises(HetznerSnapshotError, match=r"HTTP 500"):
        _default_http_request("GET", "https://api.hetzner.cloud/v1/images", "tok")


def test_default_http_request_wraps_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error

    from nexus_deploy.hetzner_snapshot import _default_http_request

    def _fake_urlopen(_req: Any, timeout: float = 0) -> _FakeUrlopenContext:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    with pytest.raises(HetznerSnapshotError, match=r"request failed.*URLError"):
        _default_http_request("GET", "https://api.hetzner.cloud/v1/images", "tok")


def test_default_http_request_wraps_non_utf8_body(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_deploy.hetzner_snapshot import _default_http_request

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _req, timeout=0: _FakeUrlopenContext(b"\xff\xfe\x00binary"),
    )
    with pytest.raises(HetznerSnapshotError, match=r"non-UTF-8"):
        _default_http_request("GET", "https://api.hetzner.cloud/v1/images", "tok")


def test_default_http_request_wraps_non_json_body(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_deploy.hetzner_snapshot import _default_http_request

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _req, timeout=0: _FakeUrlopenContext(b"<html>502 Bad Gateway</html>"),
    )
    with pytest.raises(HetznerSnapshotError, match=r"non-JSON"):
        _default_http_request("GET", "https://api.hetzner.cloud/v1/images", "tok")
