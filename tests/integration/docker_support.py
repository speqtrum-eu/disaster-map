"""Shared docker-availability check and MinIO container helper for tests
that need real Postgres/MinIO instances (testcontainers), mirroring the
`shutil.which("ffmpeg")` skip pattern already used in
tests/integration/test_api.py.

Postgres gets its own container per test via
`testcontainers.community.postgres.PostgresContainer` (image
"postgis/postgis:16-3.4", same as docker/docker-compose.yml). MinIO has no
equivalent well-known testcontainers module that doesn't pull in the
`minio` client package on top of boto3 (already a project dependency), so
it's run directly via the generic `DockerContainer`, matching
docker-compose.yml's `minio/minio:latest` service by hand.
"""

from __future__ import annotations

import shutil
import subprocess  # nosec B404 -- fixed argv, no shell, test-only
from collections.abc import Iterator
from contextlib import contextmanager

from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

from src.data_pipeline.blob_store import BlobStore

MINIO_ACCESS_KEY = "minioadmin"
MINIO_SECRET_KEY = "minioadmin"


def docker_daemon_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        subprocess.run(  # nosec B603 B607
            ["docker", "info"], check=True, capture_output=True, timeout=5
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return False


@contextmanager
def minio_container() -> Iterator[DockerContainer]:
    container = (
        DockerContainer("minio/minio:latest")
        .with_command("server /data --console-address :9001")
        .with_env("MINIO_ROOT_USER", MINIO_ACCESS_KEY)
        .with_env("MINIO_ROOT_PASSWORD", MINIO_SECRET_KEY)
        .with_exposed_ports(9000)
    )
    container.start()
    try:
        wait_for_logs(container, "API:", timeout=30)
        yield container
    finally:
        container.stop()


def minio_blob_store(container: DockerContainer, bucket: str) -> BlobStore:
    endpoint = f"{container.get_container_host_ip()}:{container.get_exposed_port(9000)}"
    return BlobStore(
        endpoint=endpoint,
        bucket=bucket,
        access_key=MINIO_ACCESS_KEY,
        secret_key=MINIO_SECRET_KEY,
    )
