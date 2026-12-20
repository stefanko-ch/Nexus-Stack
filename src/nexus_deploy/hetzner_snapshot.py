"""Find and delete leftover Hetzner disk snapshots of one stack.

Nexus-Stack once had a second lifecycle pair, ``spin-up-snapshot.yml``
and ``teardown-snapshot.yml``, which imaged the server's disk before a
teardown and restored the next server from that image. It was removed:
a teardown now always destroys the server, and only the R2 persistence
layer (:mod:`nexus_deploy.s3_persistence`) carries data across it.

What that lifecycle left behind is not removed with it. A Hetzner
snapshot survives the server it came from, keeps billing, and holds one
of the account's snapshot slots until somebody deletes it. This module
is what ``nexus-deploy snapshot-purge`` (run by ``destroy-all.yml``)
uses to find and delete those images, and nothing else.

Images are recognised by the labels the removed lifecycle stamped on
them: ``nexus_role=stack-snapshot`` and ``nexus_domain=<domain slug>``.
Both are always part of the selector, so a purge can never reach an
image of another stack or one this project did not make.

Every network call goes through an injectable ``http_request`` seam so
the module is unit-testable without touching the network, mirroring
:mod:`nexus_deploy.hetzner_capacity`.
"""

from __future__ import annotations

import contextlib
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_API_BASE = "https://api.hetzner.cloud/v1"
_DEFAULT_TIMEOUT = 30.0

# Label keys the removed snapshot lifecycle stamped on its images.
LABEL_ROLE = "nexus_role"
LABEL_DOMAIN = "nexus_domain"

ROLE_VALUE = "stack-snapshot"

# Values reach a label selector, so anything outside this character set
# is refused at the boundary rather than escaped downstream.
_IDENT = re.compile(r"^[a-z0-9-]+$")

# (method, url, token, payload) -> parsed JSON (or None for 204)
HttpRequest = Callable[[str, str, str, "dict[str, Any] | None"], Any]


class HetznerSnapshotError(Exception):
    """Hetzner API call failed (auth / network / schema drift / timeout)."""


@dataclass(frozen=True)
class Snapshot:
    """One Hetzner snapshot image, with what an operator needs to see.

    ``image_gb`` is ``image_size``, the compressed used space and the
    figure Hetzner bills; ``disk_gb`` is ``disk_size``, the source
    server's disk. Both are printed so a purge shows what it frees.

    ``status`` matters because ``/v1/images`` also lists images that
    are still ``creating``, which the API refuses to delete.
    """

    image_id: int
    description: str
    created: str
    disk_gb: int
    architecture: str
    status: str = ""
    image_gb: float = 0.0

    @property
    def is_available(self) -> bool:
        """Whether this image has finished creating (and can be deleted)."""
        return self.status == "available"

    def __str__(self) -> str:
        return (
            f"#{self.image_id} {self.description} "
            f"(disk {self.disk_gb}GB, billed {self.image_gb:.1f}GB, {self.architecture})"
        )


def _default_http_request(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    """Production HTTP call against the Hetzner API. Returns parsed JSON.

    Raises :class:`HetznerSnapshotError` for every failure mode (HTTP
    4xx/5xx, network, timeout, non-UTF-8 body, malformed JSON) so
    callers have a single error class to handle. The original exception
    is chained via ``__cause__`` so a debugger pass keeps the detail.

    A ``204 No Content`` (what DELETE returns) yields ``None`` rather
    than a JSON parse error.
    """
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(  # noqa: S310 — URL built from literal _API_BASE
        url,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=_DEFAULT_TIMEOUT) as resp:  # noqa: S310
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        # Hetzner puts a machine-readable reason in the body; surfacing
        # it turns "HTTP 403" into something an operator can act on
        # (missing token scope vs. resource_limit_exceeded).
        # Best-effort: reading the body must never mask the HTTP error
        # we are already reporting.
        detail = ""
        with contextlib.suppress(Exception):
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise HetznerSnapshotError(
            f"Hetzner API HTTP {exc.code} for {method} {url}: {exc.reason}"
            + (f" — {detail}" if detail else ""),
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise HetznerSnapshotError(
            f"Hetzner API request failed for {method} {url}: {type(exc).__name__}: {exc}",
        ) from exc

    if not raw:
        return None
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HetznerSnapshotError(
            f"Hetzner API returned non-UTF-8 body for {method} {url}: {exc}",
        ) from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise HetznerSnapshotError(
            f"Hetzner API returned non-JSON for {method} {url}: {exc}",
        ) from exc


def _request(http_request: HttpRequest | None) -> HttpRequest:
    return http_request if http_request is not None else _default_http_request


def _parse_snapshot(image: dict[str, Any]) -> Snapshot | None:
    """Build a :class:`Snapshot` from one ``/v1/images`` entry.

    Returns ``None`` for anything malformed rather than raising: a
    single odd image in a list response should not take down a purge.
    """
    image_id = image.get("id")
    if not isinstance(image_id, int):
        return None
    disk = image.get("disk_size")
    # Hetzner reports disk_size in GB as a number; it has been seen as
    # both int and float across API versions.
    disk_gb = int(disk) if isinstance(disk, (int, float)) else 0

    # image_size is the billed figure and is genuinely fractional
    # (e.g. 12.5), so it must not be truncated to int the way disk_size
    # is. It is also absent while an image is still `creating`.
    billed = image.get("image_size")
    image_gb = float(billed) if isinstance(billed, (int, float)) else 0.0

    arch = image.get("architecture")
    description = image.get("description")
    created = image.get("created")

    return Snapshot(
        image_id=image_id,
        description=description if isinstance(description, str) else "",
        created=created if isinstance(created, str) else "",
        disk_gb=disk_gb,
        architecture=arch if isinstance(arch, str) else "",
        status=str(image.get("status", "")),
        image_gb=image_gb,
    )


def list_snapshots(
    token: str,
    *,
    domain_slug: str | None = None,
    http_request: HttpRequest | None = None,
) -> tuple[Snapshot, ...]:
    """Return this project's snapshots, newest first.

    Both label keys are always required in the selector, never just the
    domain. ``nexus_role`` is what makes an image ours; without it, any
    snapshot in the project that happened to carry a matching
    ``nexus_domain`` would be enumerated — and purge deletes what it
    enumerates. Together they keep two stacks in one Hetzner project
    from ever seeing each other's images.

    Non-``available`` images are returned too, so the caller can name
    them instead of silently leaving them behind.
    """
    req = _request(http_request)
    url = f"{_API_BASE}/images?type=snapshot&per_page=100&sort=created:desc"
    selector = f"{LABEL_ROLE}%3D{ROLE_VALUE}"
    if domain_slug is not None:
        if not _IDENT.match(domain_slug):
            raise HetznerSnapshotError(
                f"domain_slug {domain_slug!r} must be lowercase alphanumeric with dashes",
            )
        selector += f",{LABEL_DOMAIN}%3D{domain_slug}"
    url += f"&label_selector={selector}"

    payload = req("GET", url, token, None)
    images = payload.get("images") if isinstance(payload, dict) else None
    if not isinstance(images, list):
        raise HetznerSnapshotError("Hetzner /v1/images response missing 'images' list")

    out = [s for s in (_parse_snapshot(i) for i in images if isinstance(i, dict)) if s]
    # The API is asked to sort, but do not depend on it.
    out.sort(key=lambda s: (s.created, s.image_id), reverse=True)
    return tuple(out)


def delete_snapshot(
    image_id: int,
    token: str,
    *,
    http_request: HttpRequest | None = None,
) -> None:
    """Delete one snapshot image permanently."""
    req = _request(http_request)
    req("DELETE", f"{_API_BASE}/images/{image_id}", token, None)
