"""Pydantic models for the REST/WebSocket API."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from pydantic import BaseModel, field_validator

from src.utils.config import settings

# rtsp/rtmp are what real callers use (src/data_pipeline/ingest.py dispatches
# on these); an empty scheme means a local filesystem path, which ingest.py
# also accepts and which tests/integration/test_api.py's ffmpeg-backed test
# relies on to exercise the real pipeline without a live camera.
_ALLOWED_SCHEMES = {"rtsp", "rtmp"}


def _resolves_to_disallowed_network(host: str) -> bool:
    """Reject hosts that resolve to loopback/link-local/private/multicast
    ranges, unless explicitly allowlisted.

    This is a reasonable v1 SSRF mitigation (catches "point it at our own
    metadata endpoint or internal network" by far the most common case), not
    complete SSRF protection: DNS can return something different between
    this check and the ffmpeg connection actually made moments later
    (TOCTOU), and nothing here stops a hostile DNS server from answering
    this lookup with a public IP. Treat it as defense in depth on top of the
    scheme check above, not a guarantee.
    """
    if host in settings.stream_url_host_allowlist:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False  # unresolvable now -- ffmpeg will simply fail to connect
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_reserved or ip.is_multicast:
            return True
    return False


class StreamRegistration(BaseModel):
    stream_id: str
    url: str  # rtsp://, rtmp://, or a local file path (see _validate_url)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme == "":
            return value
        if parsed.scheme not in _ALLOWED_SCHEMES:
            raise ValueError(f"unsupported stream URL scheme: {parsed.scheme!r}")
        if not parsed.hostname:
            raise ValueError("rtsp:// / rtmp:// stream URL must include a host")
        if _resolves_to_disallowed_network(parsed.hostname):
            raise ValueError(
                f"stream URL host {parsed.hostname!r} resolves to a disallowed network"
            )
        return value


class TileRef(BaseModel):
    tileset_url: str
    timestamp_s: float
