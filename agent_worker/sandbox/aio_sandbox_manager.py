"""Docker-backed sandbox manager for local AIO deployments.

Unlike hosted E2B, this implementation maintains a long-lived container per
session namespace and executes commands through ``docker exec``. File exchange
uses bind mounts rather than network transfer.
"""

import io
import json
import os
import posixpath
import re
import shlex
import subprocess
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import BinaryIO, Optional

import docker
from docker.errors import NotFound, APIError, DockerException
from loguru import logger

from agent_worker.sandbox.base_manager import BaseSandboxManager
from infra.release_fingerprint import (
    ReleaseFingerprintError,
    load_release_fingerprint,
)


class SandboxUnavailableError(Exception):
    """Raised when a sandbox container cannot be created or reached."""

    def __init__(self, reason: str, recoverable: bool = False):
        self.reason = reason
        self.recoverable = recoverable
        super().__init__(reason)


# Local sandbox container runtime configuration.
SANDBOX_IMAGE = os.getenv("SANDBOX_IMAGE", "bio-agent-sandbox:latest")
SANDBOX_CONTAINER_NAME = os.getenv("SANDBOX_CONTAINER_NAME", "bio-sandbox")
SANDBOX_WORK_DIR = os.getenv("SANDBOX_WORK_DIR", "/home/user/workspace")
SANDBOX_VOLUME_HOST = os.getenv("SANDBOX_VOLUME_HOST", "")
SANDBOX_VOLUME_CONTAINER = os.getenv("SANDBOX_VOLUME_CONTAINER", "/home/user/bucket")
SANDBOX_SKILLS_HOST = os.getenv("SANDBOX_SKILLS_HOST", "")
SANDBOX_SKILLS_CONTAINER = "/home/user/skills"
SANDBOX_CONTRACTS_HOST = os.getenv("SANDBOX_CONTRACTS_HOST", "")
SANDBOX_CONTRACTS_CONTAINER = "/home/user/contracts"
SANDBOX_PROJECT_ROOT = "/home/user"
SANDBOX_STARTUP_TIMEOUT = int(os.getenv("SANDBOX_STARTUP_TIMEOUT", "60"))

# Worker-managed sandboxes are compute-only. No registered AIO_DNA tool calls
# the base image's Chromium or browser MCP services; network-backed search tools
# use their dedicated HTTP clients instead. Keep this profile explicit so an old
# browser-enabled container is rejected and recreated on its next use.
SANDBOX_RUNTIME_PROFILE = "headless-compute-v1"
SANDBOX_MANAGED_LABEL = "com.aio-dna.sandbox.managed"
SANDBOX_PROFILE_LABEL = "com.aio-dna.sandbox.profile"
SANDBOX_SESSION_LABEL = "com.aio-dna.sandbox.session-id"
SANDBOX_IMAGE_ID_LABEL = "com.aio-dna.sandbox.image-id"
SANDBOX_RELEASE_ID_LABEL = "org.aio-dna.release-id"
SANDBOX_SOURCE_SHA256_LABEL = "org.aio-dna.sandbox-source-sha256"
SANDBOX_BROWSER_TMPFS = "/home/gem/.config/browser"

# Keep large object restores and generated Python source out of ``docker exec``
# argv. Archive payloads spill to a temporary file after this small in-memory
# threshold and are streamed to the Docker API.
_ARCHIVE_SPOOL_MAX_MEMORY_BYTES = 1024 * 1024
_FILE_TRANSFER_CHUNK_BYTES = 1024 * 1024
_DOWNLOAD_WRITABLE_ROOTS = (
    "/home/user/bucket",
    "/home/gem/bucket",
    "/home/user/workspace",
)

# GNU `timeout` exit codes for a command that exceeded its wall-clock budget:
# 124 = terminated on the primary signal, 137 = killed (128+SIGKILL) after the
# `-k` grace window. Either means "hard timeout".
_TIMEOUT_EXIT_CODES = (124, 137)

_LAB_AUTOMATION_SANDBOX_ENV_KEYS = (
    "LAB_AUTOMATION_DEVICE_SOP_ENABLED",
    "LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED",
    "LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED",
)

_SANDBOX_PROFILE_ENVIRONMENT = {
    "AIO_DNA_SANDBOX_PROFILE": SANDBOX_RUNTIME_PROFILE,
    "DISABLE_BROWSER": "true",
    "DISABLE_MCP_BROWSER": "true",
}

_SANDBOX_SERVICE_ENTRYPOINT = [
    "/bin/bash",
    "-c",
    "mkdir -p /home/user/bucket && "
    "chown 1000:1000 /home/user /home/user/bucket && "
    "chmod 775 /home/user /home/user/bucket && "
    "chown -R 1000:1000 /home/gem 2>/dev/null; "
    "exec /opt/gem/run.sh",
]


@dataclass(frozen=True)
class _SandboxRuntimeIdentity:
    """Immutable image and release evidence required by one sandbox runtime."""

    image_id: str
    release_id: str
    source_sha256: str


def _sandbox_profile_environment() -> dict[str, str]:
    """Return the compute-only execution profile passed to the base image."""

    return dict(_SANDBOX_PROFILE_ENVIRONMENT)


def _sandbox_browser_tmpfs() -> dict[str, str]:
    """Bound browser profile writes even if an older base image ignores flags."""

    try:
        from infra.config import settings

        size_mb = max(1, int(settings.SANDBOX_BROWSER_TMPFS_SIZE_MB))
    except Exception:
        size_mb = 64
    return {
        SANDBOX_BROWSER_TMPFS: (
            f"rw,size={size_mb}m,mode=0700,uid=1000,gid=1000"
        )
    }


def _docker_size_bytes(value: str) -> int | None:
    """Parse Docker size syntax used in normalized tmpfs inspect output."""

    match = re.fullmatch(r"([0-9]+)([kKmMgGtT])?[bB]?", str(value).strip())
    if not match:
        return None
    amount = int(match.group(1))
    unit = (match.group(2) or "").lower()
    multiplier = {
        "": 1,
        "k": 1024,
        "m": 1024**2,
        "g": 1024**3,
        "t": 1024**4,
    }[unit]
    return amount * multiplier


def _tmpfs_size_bytes(options: str) -> int | None:
    """Extract a tmpfs size regardless of daemon option ordering/normalization."""

    for option in str(options or "").split(","):
        key, separator, value = option.strip().partition("=")
        if separator and key == "size":
            return _docker_size_bytes(value)
    return None


def _sandbox_storage_opt() -> dict[str, str]:
    """Return an operator-enabled writable-layer quota.

    Docker only supports the overlay2 ``size`` option on compatible backing
    filesystems (commonly XFS with project quotas). An empty setting therefore
    omits the option. If an operator enables it, invalid syntax or daemon
    rejection fails sandbox creation instead of silently dropping the bound.
    """

    try:
        from infra.config import settings

        value = str(settings.SANDBOX_WRITABLE_LAYER_SIZE or "").strip()
    except Exception:
        value = ""
    if not value:
        return {}
    if not re.fullmatch(r"[1-9][0-9]*(?:[kKmMgGtT])?[bB]?", value):
        raise SandboxUnavailableError(
            "SANDBOX_WRITABLE_LAYER_SIZE must be a positive Docker size such "
            "as 20G",
            recoverable=False,
        )
    return {"size": value}


def _lab_automation_sandbox_environment() -> dict[str, str]:
    """Return the worker-authoritative automation release gates for Docker."""

    try:
        from infra.config import settings

        return {
            key: "true" if bool(getattr(settings, key, False)) else "false"
            for key in _LAB_AUTOMATION_SANDBOX_ENV_KEYS
        }
    except Exception:
        # A settings import/read failure must never enable an automation stage.
        return {key: "false" for key in _LAB_AUTOMATION_SANDBOX_ENV_KEYS}


def _sandbox_command_timeout_ceiling() -> int:
    """Return the configured hard ceiling (seconds) for one sandbox command."""
    try:
        from infra.config import settings

        return max(1, int(settings.SANDBOX_COMMAND_TIMEOUT_SECONDS))
    except Exception:
        return 900


def _effective_command_timeout(requested: Optional[int]) -> int:
    """Clamp a requested per-call timeout to a sane, configurable ceiling.

    An omitted / non-positive / unpar. request falls back to the ceiling so a
    hung command can never run unbounded; an explicit smaller request is
    honored but still capped by the ceiling.
    """
    ceiling = _sandbox_command_timeout_ceiling()
    if requested is None:
        return ceiling
    try:
        value = int(requested)
    except (TypeError, ValueError):
        return ceiling
    if value <= 0:
        return ceiling
    return min(value, ceiling)


def _spool_binary_stream(source: object) -> tuple[BinaryIO, int]:
    """Copy a readable body into a rewindable, memory-bounded spool."""

    spool = tempfile.SpooledTemporaryFile(
        max_size=_ARCHIVE_SPOOL_MAX_MEMORY_BYTES,
        mode="w+b",
    )
    try:
        while True:
            chunk = source.read(_FILE_TRANSFER_CHUNK_BYTES)  # type: ignore[attr-defined]
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode()
            spool.write(bytes(chunk))
        size = spool.tell()
        spool.seek(0)
        return spool, size
    except Exception:
        spool.close()
        raise


def _put_file_archive(
    container: object,
    *,
    target_path: str,
    source: BinaryIO,
    size: int,
    mode: int,
) -> None:
    """Stream one file into a container without placing bytes in process argv."""

    parent, filename = posixpath.split(target_path)
    if not parent or not filename or filename in {".", ".."}:
        raise ValueError(f"Invalid sandbox file target: {target_path}")

    archive = tempfile.SpooledTemporaryFile(
        max_size=_ARCHIVE_SPOOL_MAX_MEMORY_BYTES,
        mode="w+b",
    )
    try:
        source.seek(0)
        with tarfile.open(fileobj=archive, mode="w") as tar:
            member = tarfile.TarInfo(name=filename)
            member.size = int(size)
            member.mode = mode
            member.mtime = int(time.time())
            member.uid = 0
            member.gid = 0
            member.uname = ""
            member.gname = ""
            tar.addfile(member, source)
        archive.seek(0)
        if not container.put_archive(parent, archive):  # type: ignore[attr-defined]
            raise RuntimeError(
                f"Docker did not accept the archive for sandbox path {target_path}"
            )
    finally:
        archive.close()


def _confined_download_file_path(path: str) -> str | None:
    """Return a normalized writable sandbox file path, or reject traversal."""

    if not path or "\x00" in path or not posixpath.isabs(path):
        return None
    normalized = posixpath.normpath(path)
    for root in _DOWNLOAD_WRITABLE_ROOTS:
        if normalized.startswith(f"{root}/"):
            return normalized
    return None


def _docker_host_candidates() -> list[str | None]:
    """Return Docker endpoints to try, matching Docker CLI context on desktops."""
    candidates: list[str | None] = []
    env_host = os.getenv("DOCKER_HOST")
    if env_host:
        candidates.append(env_host)

    try:
        proc = subprocess.run(
            ["docker", "context", "inspect"],
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
        contexts = json.loads(proc.stdout)
        host = (
            contexts[0]
            .get("Endpoints", {})
            .get("docker", {})
            .get("Host")
            if contexts
            else None
        )
        if host:
            candidates.append(str(host))
    except Exception as exc:
        logger.debug(f"Unable to inspect Docker context for sandbox: {exc}")

    home = os.path.expanduser("~")
    candidates.extend(
        [
            None,
            "unix:///var/run/docker.sock",
            f"unix://{home}/.docker/run/docker.sock",
            f"unix://{home}/.orbstack/run/docker.sock",
        ]
    )

    deduped: list[str | None] = []
    seen: set[str | None] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        deduped.append(candidate)
    return deduped


class AIOSandboxManager(BaseSandboxManager):
    """Manage local Docker sandbox lifecycle and file/command I/O."""

    def __init__(
        self,
        cwd: str = SANDBOX_WORK_DIR,
        container_name: str = SANDBOX_CONTAINER_NAME,
        image: str = SANDBOX_IMAGE,
        volume_host: str = SANDBOX_VOLUME_HOST,
        volume_container: str = SANDBOX_VOLUME_CONTAINER,
        skills_host: str = SANDBOX_SKILLS_HOST,
        contracts_host: str = SANDBOX_CONTRACTS_HOST,
        user_id: str = "",
        session_id: str = "",
    ):
        self.cwd = cwd
        self.container_name = container_name
        self.image = image
        self.volume_host = volume_host
        self.volume_container = volume_container
        self.skills_host = skills_host
        self.contracts_host = contracts_host
        self.user_id = user_id
        self.session_id = session_id
        self._container = None
        self._docker_client: Optional[docker.DockerClient] = None

    def _prepare_runtime_dirs(self) -> None:
        """Create directories expected by command execution in reused containers."""
        self._exec(f"mkdir -p {self.cwd}")

    def _host_path(self, path: str) -> str:
        """Normalize a host path used in a bind mount."""
        return os.path.abspath(os.path.expanduser(path))

    def _mount_source_for(self, container, destination: str) -> str | None:
        """Return the host source mounted at a container destination, if any."""
        container.reload()
        for mount in container.attrs.get("Mounts", []):
            if mount.get("Destination") == destination:
                return mount.get("Source")
        return None

    def _mount_is_read_only(self, container, destination: str) -> bool:
        """Return whether a container mount is explicitly read-only."""

        container.reload()
        for mount in container.attrs.get("Mounts", []):
            if mount.get("Destination") != destination:
                continue
            if "RW" in mount:
                return mount.get("RW") is False
            return mount.get("Mode") == "ro"
        return False

    def _validate_runtime_mount_sources(self) -> None:
        """Fail closed when a skill runtime cannot receive shared contracts."""

        if self.skills_host and not self.contracts_host:
            raise SandboxUnavailableError(
                "SANDBOX_CONTRACTS_HOST is required when SANDBOX_SKILLS_HOST is set",
                recoverable=False,
            )
        for label, source in (
            ("skills", self.skills_host),
            ("contracts", self.contracts_host),
        ):
            if source and not os.path.isdir(self._host_path(source)):
                raise SandboxUnavailableError(
                    f"Sandbox {label} directory does not exist: {self._host_path(source)}",
                    recoverable=False,
                )

    def _image_environment_value(
        self, key: str, *, image_reference: str | None = None
    ) -> str:
        """Read one inherited environment value from the configured image."""

        try:
            image = self.docker_client.images.get(image_reference or self.image)
            items = image.attrs.get("Config", {}).get("Env") or []
        except Exception as exc:
            logger.debug(
                f"Unable to inspect sandbox image environment for {key}: {exc}"
            )
            return ""
        for item in items:
            if item.startswith(f"{key}="):
                return item.split("=", 1)[1]
        return ""

    def _sandbox_pythonpath(self, *, image_reference: str | None = None) -> str:
        """Expose ``/home/user/contracts`` without dropping image tool paths."""

        inherited = (
            self._image_environment_value(
                "PYTHONPATH", image_reference=image_reference
            )
            or "/opt/tools"
        )
        entries = [SANDBOX_PROJECT_ROOT, *inherited.split(os.pathsep)]
        return os.pathsep.join(dict.fromkeys(entry for entry in entries if entry))

    def _resolve_runtime_identity(self) -> _SandboxRuntimeIdentity:
        """Resolve and validate the exact image selected for new sandboxes.

        ``self.image`` may be a mutable tag. Docker's resolved image ID and the
        release labels embedded in that image are therefore checked against the
        current canonical release fingerprint before any session container is
        reused or created.
        """

        try:
            fingerprint = load_release_fingerprint()
        except ReleaseFingerprintError as exc:
            raise SandboxUnavailableError(
                "The current release fingerprint is unavailable; regenerate the "
                "release before starting a sandbox.",
                recoverable=False,
            ) from exc

        release_id = str(fingerprint["release_id"])
        source_sha256 = str(
            fingerprint["components"]["sandbox_source"]["sha256"]
        )
        try:
            image = self.docker_client.images.get(self.image)
        except docker.errors.ImageNotFound as exc:
            raise SandboxUnavailableError(
                f"Sandbox image '{self.image}' not found. Please build it first.",
                recoverable=False,
            ) from exc
        except DockerException as exc:
            raise SandboxUnavailableError(
                f"Docker API error while resolving sandbox image: {exc}",
                recoverable=True,
            ) from exc

        attrs = image.attrs if isinstance(image.attrs, dict) else {}
        image_id = str(attrs.get("Id") or getattr(image, "id", "") or "").strip()
        config = attrs.get("Config") if isinstance(attrs.get("Config"), dict) else {}
        labels = config.get("Labels") if isinstance(config.get("Labels"), dict) else {}
        if not image_id:
            raise SandboxUnavailableError(
                "The selected sandbox image has no immutable Docker image ID.",
                recoverable=False,
            )
        if (
            labels.get(SANDBOX_RELEASE_ID_LABEL) != release_id
            or labels.get(SANDBOX_SOURCE_SHA256_LABEL) != source_sha256
        ):
            raise SandboxUnavailableError(
                "The selected sandbox image does not match the current release "
                "fingerprint. Rebuild the sandbox image before retrying.",
                recoverable=False,
            )
        return _SandboxRuntimeIdentity(
            image_id=image_id,
            release_id=release_id,
            source_sha256=source_sha256,
        )

    def _container_matches_runtime_identity(
        self,
        container: object,
        expected: _SandboxRuntimeIdentity,
    ) -> bool:
        """Verify an actual container was created from the selected release image."""

        try:
            container.reload()  # type: ignore[attr-defined]
            attrs = getattr(container, "attrs", {}) or {}
        except Exception as exc:
            logger.warning(
                f"Unable to inspect sandbox {self.container_name} identity: {exc}"
            )
            return False

        actual_image_id = str(attrs.get("Image") or "").strip()
        if not actual_image_id:
            # A few Docker API proxies omit ``Image`` from the inspect payload;
            # the SDK's attached image object is an equivalent immutable source
            # when available. Never fall back to the mutable configured tag.
            image_obj = getattr(container, "image", None)
            actual_image_id = str(
                getattr(image_obj, "id", "")
                or (getattr(image_obj, "attrs", {}) or {}).get("Id", "")
            ).strip()
        config = attrs.get("Config") if isinstance(attrs.get("Config"), dict) else {}
        labels = config.get("Labels") if isinstance(config.get("Labels"), dict) else {}
        expected_labels = {
            SANDBOX_IMAGE_ID_LABEL: expected.image_id,
            SANDBOX_RELEASE_ID_LABEL: expected.release_id,
            SANDBOX_SOURCE_SHA256_LABEL: expected.source_sha256,
        }
        if actual_image_id != expected.image_id:
            logger.warning(
                f"Sandbox {self.container_name} was created from a stale image; "
                "recreating it from the currently selected image ID."
            )
            return False
        if any(labels.get(key) != value for key, value in expected_labels.items()):
            logger.warning(
                f"Sandbox {self.container_name} has stale release identity labels; "
                "recreating it."
            )
            return False
        return True

    def _has_expected_mounts(
        self,
        container,
        runtime_identity: _SandboxRuntimeIdentity | None = None,
    ) -> bool:
        """Validate mounts and execution profile before reusing a sandbox.

        The optional identity is supplied by :meth:`ensure_sandbox` after the
        mutable image reference has been resolved. Keeping it explicit avoids
        resolving the image repeatedly for ordinary mount probes while still
        allowing callers to enforce the full release binding.
        """
        if self.skills_host and not self.contracts_host:
            logger.warning(
                f"Sandbox {self.container_name} cannot run mounted skills without "
                "the shared contracts mount."
            )
            return False

        if self.volume_host:
            expected = self._host_path(self._session_host_dir())
            mounted = self._mount_source_for(container, self.volume_container)
            if mounted != expected:
                logger.warning(
                    f"Sandbox {self.container_name} has stale workspace mount: "
                    f"expected {expected} -> {self.volume_container}, got {mounted}"
                )
                return False

        if self.skills_host:
            expected = self._host_path(self.skills_host)
            mounted = self._mount_source_for(container, SANDBOX_SKILLS_CONTAINER)
            if mounted != expected:
                logger.warning(
                    f"Sandbox {self.container_name} has stale skills mount: "
                    f"expected {expected} -> {SANDBOX_SKILLS_CONTAINER}, got {mounted}"
                )
                return False
            probe = container.exec_run(
                cmd=["test", "-f", f"{SANDBOX_SKILLS_CONTAINER}/uniprot-search/SKILL.md"],
            )
            if getattr(probe, "exit_code", 1) != 0:
                logger.warning(
                    f"Sandbox {self.container_name} skills mount is unreadable "
                    f"inside container at {SANDBOX_SKILLS_CONTAINER}"
                )
                return False

        if self.contracts_host:
            expected = self._host_path(self.contracts_host)
            mounted = self._mount_source_for(container, SANDBOX_CONTRACTS_CONTAINER)
            if mounted != expected:
                logger.warning(
                    f"Sandbox {self.container_name} has stale contracts mount: "
                    f"expected {expected} -> {SANDBOX_CONTRACTS_CONTAINER}, got {mounted}"
                )
                return False
            if not self._mount_is_read_only(container, SANDBOX_CONTRACTS_CONTAINER):
                logger.warning(
                    f"Sandbox {self.container_name} has writable contracts mount; "
                    "recreating it read-only."
                )
                return False

            probe = container.exec_run(
                cmd=[
                    "test",
                    "-f",
                    f"{SANDBOX_CONTRACTS_CONTAINER}/sequence_identity.py",
                ],
            )
            if getattr(probe, "exit_code", 1) != 0:
                logger.warning(
                    f"Sandbox {self.container_name} contracts mount is unreadable "
                    f"inside container at {SANDBOX_CONTRACTS_CONTAINER}"
                )
                return False

        container.reload()
        labels = container.attrs.get("Config", {}).get("Labels") or {}
        expected_labels = self._sandbox_labels(runtime_identity)
        if any(labels.get(key) != value for key, value in expected_labels.items()):
            logger.warning(
                f"Sandbox {self.container_name} lacks the current managed "
                "runtime labels; recreating it."
            )
            return False

        host_config = container.attrs.get("HostConfig", {}) or {}
        restart_name = (host_config.get("RestartPolicy") or {}).get("Name") or "no"
        if restart_name != "no":
            logger.warning(
                f"Sandbox {self.container_name} has restart policy "
                f"{restart_name!r}; recreating it under worker-owned lifecycle."
            )
            return False

        configured_tmpfs = host_config.get("Tmpfs") or {}
        expected_tmpfs = _sandbox_browser_tmpfs()
        expected_browser_size = _tmpfs_size_bytes(
            expected_tmpfs[SANDBOX_BROWSER_TMPFS]
        )
        configured_browser_size = _tmpfs_size_bytes(
            configured_tmpfs.get(SANDBOX_BROWSER_TMPFS, "")
        )
        if (
            expected_browser_size is None
            or configured_browser_size != expected_browser_size
        ):
            logger.warning(
                f"Sandbox {self.container_name} lacks the bounded browser-profile "
                "tmpfs; recreating it."
            )
            return False

        expected_storage_opt = _sandbox_storage_opt()
        configured_storage_opt = host_config.get("StorageOpt") or {}
        if any(
            str(configured_storage_opt.get(key) or "").lower()
            != str(value).lower()
            for key, value in expected_storage_opt.items()
        ):
            logger.warning(
                f"Sandbox {self.container_name} lacks the configured writable-layer "
                "quota; recreating it."
            )
            return False

        configured_environment = {
            item.split("=", 1)[0]: item.split("=", 1)[1]
            for item in (container.attrs.get("Config", {}).get("Env") or [])
            if "=" in item
        }
        expected_automation_environment = _lab_automation_sandbox_environment()
        if any(
            configured_environment.get(key) != value
            for key, value in expected_automation_environment.items()
        ):
            logger.warning(
                f"Sandbox {self.container_name} has stale lab-automation "
                "release-gate environment; recreating it."
            )
            return False

        expected_profile_environment = _sandbox_profile_environment()
        if any(
            configured_environment.get(key) != value
            for key, value in expected_profile_environment.items()
        ):
            logger.warning(
                f"Sandbox {self.container_name} has a stale execution profile; "
                "recreating it with browser services disabled."
            )
            return False

        pythonpath = configured_environment.get("PYTHONPATH", "")
        if SANDBOX_PROJECT_ROOT not in pythonpath.split(os.pathsep):
            logger.warning(
                f"Sandbox {self.container_name} has stale PYTHONPATH; "
                f"{SANDBOX_PROJECT_ROOT} is missing."
            )
            return False

        return True

    def _sandbox_labels(
        self,
        runtime_identity: _SandboxRuntimeIdentity | None = None,
    ) -> dict[str, str]:
        """Return lifecycle labels plus immutable release identity when known."""

        labels = {
            SANDBOX_MANAGED_LABEL: "true",
            SANDBOX_PROFILE_LABEL: SANDBOX_RUNTIME_PROFILE,
            SANDBOX_SESSION_LABEL: self.session_id,
        }
        if runtime_identity is not None:
            labels.update(
                {
                    SANDBOX_IMAGE_ID_LABEL: runtime_identity.image_id,
                    SANDBOX_RELEASE_ID_LABEL: runtime_identity.release_id,
                    SANDBOX_SOURCE_SHA256_LABEL: runtime_identity.source_sha256,
                }
            )
        return labels

    def _reuse_existing_container(
        self,
        container,
        runtime_identity: _SandboxRuntimeIdentity,
    ) -> str | None:
        """Prepare an existing container or remove it if its mounts are stale."""
        if not self._container_matches_runtime_identity(container, runtime_identity):
            container.remove(force=True)
            self._container = None
            return None

        if container.status == "running":
            self._container = container
        elif container.status in ("exited", "created"):
            container.start()
            self._wait_healthy()
            self._container = container
        elif container.status == "paused":
            container.unpause()
            self._container = container
        else:
            logger.warning(
                f"Container {self.container_name} in unexpected state "
                f"'{container.status}', removing and recreating."
            )
            container.remove(force=True)
            return None

        if not self._has_expected_mounts(container, runtime_identity):
            container.remove(force=True)
            self._container = None
            return None

        self._prepare_runtime_dirs()
        return container.id

    def _session_host_dir(self) -> str:
        """Return the per-session host directory used for mount isolation."""
        if not self.volume_host or not self.user_id or not self.session_id:
            return self.volume_host
        return os.path.join(self.volume_host, self.user_id, self.session_id)

    def _r2_key_from_sandbox_path(self, sandbox_path: str) -> str:
        """Convert a sandbox path to its persistent object-storage key."""
        relative = sandbox_path
        for strip_prefix in ("/home/user/bucket/", "/home/gem/bucket/"):
            if relative.startswith(strip_prefix):
                relative = relative[len(strip_prefix):]
                break
        if self.user_id and self.session_id:
            return f"{self.user_id}/{self.session_id}/{relative}"
        return relative

    def _resolve_download_target(self, server_path: str, sandbox_path: str) -> str:
        """Resolve a download destination to a file path, not a directory."""
        if not sandbox_path or sandbox_path.rstrip("/") in {
            "/home/user/bucket",
            "/home/gem/bucket",
        }:
            if server_path.startswith(("/home/user/bucket/", "/home/gem/bucket/")):
                return server_path
            return posixpath.join("/home/user/bucket", posixpath.basename(server_path))

        if sandbox_path.endswith("/"):
            return posixpath.join(sandbox_path, posixpath.basename(server_path))

        return sandbox_path

    @property
    def docker_client(self) -> docker.DockerClient:
        if self._docker_client is None:
            errors: list[str] = []
            for host in _docker_host_candidates():
                client: Optional[docker.DockerClient] = None
                label = host or "docker.from_env()"
                try:
                    client = (
                        docker.from_env()
                        if host is None
                        else docker.DockerClient(base_url=host)
                    )
                    client.ping()
                    if host:
                        logger.info(f"Connected Docker sandbox client via {host}")
                    else:
                        logger.info("Connected Docker sandbox client via docker.from_env()")
                    self._docker_client = client
                    break
                except DockerException as exc:
                    errors.append(f"{label}: {exc}")
                except Exception as exc:
                    errors.append(f"{label}: {type(exc).__name__}: {exc}")
                if client is not None:
                    try:
                        client.close()
                    except Exception as close_exc:
                        logger.warning(
                            "Failed to close rejected Docker sandbox client via "
                            f"{label}: {type(close_exc).__name__}: {close_exc}"
                        )
            if self._docker_client is None:
                raise SandboxUnavailableError(
                    "Docker daemon unavailable for sandbox. Tried "
                    + "; ".join(errors),
                    recoverable=True,
                )
        return self._docker_client

    def ensure_sandbox(self) -> str:
        """Ensure that the session container exists and is healthy.

        Returns:
            Docker container ID for the running sandbox.

        Raises:
            SandboxUnavailableError: Docker cannot create or start a healthy
                container.
        """
        self._validate_runtime_mount_sources()
        runtime_identity = self._resolve_runtime_identity()

        try:
            container = self.docker_client.containers.get(self.container_name)
            container_id = self._reuse_existing_container(
                container,
                runtime_identity,
            )
            if container_id:
                logger.info(f"Reusing running container: {self.container_name}")
                return container_id
        except NotFound:
            pass
        except DockerException as e:
            raise SandboxUnavailableError(
                f"Docker API error: {e}. Docker daemon may be unavailable.",
                recoverable=True,
            )

        logger.info(f"Creating new sandbox container: {self.container_name}")
        volumes = {}
        session_host = self._session_host_dir()
        if session_host:
            # Each container sees only its own session subtree.
            session_host = self._host_path(session_host)
            os.makedirs(session_host, exist_ok=True)
            volumes[session_host] = {
                "bind": self.volume_container,
                "mode": "rw",
            }
        if self.skills_host:
            skills_host = self._host_path(self.skills_host)
            volumes[skills_host] = {
                "bind": SANDBOX_SKILLS_CONTAINER,
                "mode": "ro",
            }
        if self.contracts_host:
            contracts_host = self._host_path(self.contracts_host)
            volumes[contracts_host] = {
                "bind": SANDBOX_CONTRACTS_CONTAINER,
                "mode": "ro",
            }

        try:
            run_options = {
                # Use the immutable ID resolved above instead of the mutable tag
                # so a concurrent retag cannot create a mixed-release runtime.
                "image": runtime_identity.image_id,
                "name": self.container_name,
                "detach": True,
                "volumes": volumes,
                "shm_size": "2g",
                "security_opt": ["seccomp=unconfined"],
                # The worker and DB own pause/removal/recreation. Docker daemon
                # restarts must not resurrect an abandoned session container.
                "restart_policy": {"Name": "no"},
                "labels": self._sandbox_labels(runtime_identity),
                "tmpfs": _sandbox_browser_tmpfs(),
                "entrypoint": list(_SANDBOX_SERVICE_ENTRYPOINT),
                "environment": {
                    "TQDM_DISABLE": "1",
                    "PYTHONPATH": self._sandbox_pythonpath(
                        image_reference=runtime_identity.image_id
                    ),
                    **_sandbox_profile_environment(),
                    **_lab_automation_sandbox_environment(),
                    # Forward selected API-key / identity env into the sandbox so
                    # skill scripts (e.g. NCBI E-utilities) can authenticate.
                    **{
                        k: os.environ[k]
                        for k in (
                            "NCBI_API_KEY",
                            "NCBI_EMAIL",
                            "NCBI_TOOL",
                            "NCBI_DISABLED",
                            "TAVILY_API_KEY",
                            "SWISS_MODEL_TOKEN",
                            "MINERU_API_TOKEN",
                            "REMOTE_TOOL_HOST",
                            "OMEGA_MAX_LIBRARY_SIZE",
                            "OMEGA_SUBPROCESS_TIMEOUT_SECONDS",
                        )
                        if os.environ.get(k)
                    },
                },
            }
            storage_opt = _sandbox_storage_opt()
            if storage_opt:
                run_options["storage_opt"] = storage_opt

            container = self.docker_client.containers.run(
                **run_options,
            )
        except docker.errors.ImageNotFound:
            raise SandboxUnavailableError(
                f"Sandbox image '{self.image}' not found. Please build it first.",
                recoverable=False,
            )
        except docker.errors.APIError as e:
            raise SandboxUnavailableError(
                f"Docker API error: {e}. Docker daemon may be unavailable.",
                recoverable=True,
            )
        except Exception as e:
            raise SandboxUnavailableError(
                f"Failed to create sandbox container: {e}",
                recoverable=True,
            )

        try:
            self._wait_healthy()
        except TimeoutError as e:
            raise SandboxUnavailableError(
                str(e),
                recoverable=True,
            )
        if not self._container_matches_runtime_identity(container, runtime_identity):
            try:
                container.remove(force=True)
            except Exception as exc:
                logger.warning(
                    f"Failed to remove identity-mismatched sandbox "
                    f"{self.container_name}: {exc}"
                )
            raise SandboxUnavailableError(
                "Sandbox runtime image identity failed validation",
                recoverable=False,
            )
        if not self._has_expected_mounts(container, runtime_identity):
            try:
                container.remove(force=True)
            except Exception as exc:
                logger.warning(
                    f"Failed to remove invalid sandbox {self.container_name}: {exc}"
                )
            raise SandboxUnavailableError(
                "Sandbox runtime mounts or environment failed validation",
                recoverable=False,
            )
        self._container = container
        # Commands assume the workspace already exists inside the container.
        self._prepare_runtime_dirs()
        logger.info(f"Container created: {container.id[:12]}")
        return container.id

    def run_code(
        self,
        code: str,
        language: str = "python",
        timeout: Optional[int] = None,
    ) -> dict:
        """Execute Python code inside the running sandbox container.

        The call is bounded by a hard, configurable timeout
        (``SANDBOX_COMMAND_TIMEOUT_SECONDS``): a frozen interpreter is killed
        inside the container and a structured timeout observation is returned
        instead of blocking the worker indefinitely.
        """
        if language != "python":
            raise ValueError("Only python code execution is supported.")

        try:
            self.ensure_sandbox()
        except SandboxUnavailableError as e:
            return {
                "exit_code": -1,
                "stdout": "",
                "stderr": "",
                "error": f"SANDBOX_UNAVAILABLE: {e.reason}",
                "results": [],
            }

        effective_timeout = _effective_command_timeout(timeout)

        # Mirror the E2B behavior by always executing from the session workspace.
        chdir_prefix = f"import os\nos.chdir('{self.cwd}')\n"
        wrapped_code = chdir_prefix + code

        exit_code, stdout, stderr = self._exec_python(
            wrapped_code, effective_timeout, enforce_timeout=True
        )

        if exit_code in _TIMEOUT_EXIT_CODES:
            message = (
                f"Code execution exceeded {effective_timeout} seconds and was "
                "terminated by the sandbox. Reduce the workload, split the task, "
                "or raise the configured timeout before retrying."
            )
            logger.warning(
                f"Code execution timed out after {effective_timeout}s "
                f"(exit_code={exit_code})"
            )
            return {
                "exit_code": exit_code,
                "status": "timeout",
                "timeout": True,
                "stdout": stdout,
                "stderr": stderr or message,
                "error": message,
                "results": [],
            }

        error = None
        if exit_code != 0:
            error = stderr or f"Process exited with code {exit_code}"

        result = {
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "error": error,
            "results": [],  # Local Docker mode currently returns text-only output.
        }
        logger.info(f"Code execution result: exit_code={exit_code}")
        return result

    def run_command(
        self,
        command: str,
        timeout: Optional[int] = None,
    ) -> dict:
        """Execute a shell command inside the sandbox container.

        The call is bounded by a hard, configurable timeout
        (``SANDBOX_COMMAND_TIMEOUT_SECONDS``, default 900s). A hung command —
        e.g. a frozen OMEGA/BLAST run or a deadlocked script — is killed inside
        the container and a structured timeout observation is returned, so the
        agent sees a readable error instead of the worker blocking forever.
        """
        try:
            self.ensure_sandbox()
        except SandboxUnavailableError as e:
            return {
                "exit_code": -1,
                "stdout": "",
                "stderr": "",
                "error": f"SANDBOX_UNAVAILABLE: {e.reason}",
            }

        effective_timeout = _effective_command_timeout(timeout)

        exit_code, stdout, stderr = self._exec(
            command,
            timeout=effective_timeout,
            workdir=self.cwd,
            enforce_timeout=True,
        )

        if exit_code in _TIMEOUT_EXIT_CODES:
            message = (
                f"Command execution exceeded {effective_timeout} seconds and was "
                "terminated by the sandbox. Reduce the workload, split the step, "
                "or raise the configured timeout before retrying."
            )
            logger.warning(
                f"Command timed out after {effective_timeout}s "
                f"(exit_code={exit_code}): {command[:120]}"
            )
            return {
                "exit_code": exit_code,
                "status": "timeout",
                "timeout": True,
                "stdout": stdout,
                "stderr": stderr or message,
                "error": message,
            }

        return {
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "error": stderr if exit_code != 0 else None,
        }

    def read_file_bytes(
        self,
        sandbox_path: str,
        max_bytes: int = 10_000_000,
    ) -> bytes:
        """Read one confined artifact without exposing a shell command lane."""

        normalized = _confined_download_file_path(sandbox_path)
        if normalized is None or not normalized.startswith("/home/user/bucket/"):
            raise ValueError("sandbox artifact path is outside /home/user/bucket")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        self.ensure_sandbox()
        container = self.docker_client.containers.get(self.container_name)
        stat_result = container.exec_run(
            cmd=["stat", "-c", "%s", "--", normalized],
            demux=True,
        )
        if stat_result.exit_code != 0:
            raise FileNotFoundError(normalized)
        raw_size = stat_result.output[0] or b""
        try:
            size = int(raw_size.decode("ascii").strip())
        except (UnicodeError, ValueError) as exc:
            raise OSError("sandbox artifact size is unreadable") from exc
        if size < 1 or size > max_bytes:
            raise ValueError("sandbox artifact size is outside the validation limit")
        read_result = container.exec_run(cmd=["cat", "--", normalized], demux=True)
        if read_result.exit_code != 0:
            raise OSError("sandbox artifact could not be read")
        content = read_result.output[0] or b""
        if len(content) != size:
            raise OSError("sandbox artifact changed while it was read")
        return bytes(content)

    def write_file_bytes(
        self,
        sandbox_path: str,
        content: bytes,
        max_bytes: int = 10_000_000,
    ) -> None:
        """Write immutable worker-authored bytes under ``/home/user/bucket``.

        Replaying a checkpoint may request the same aggregate artifact again;
        identical existing bytes are accepted, while different bytes at the
        same path fail closed instead of being overwritten.
        """

        normalized = _confined_download_file_path(sandbox_path)
        if normalized is None or not normalized.startswith("/home/user/bucket/"):
            raise ValueError("sandbox artifact path is outside /home/user/bucket")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        if not isinstance(content, bytes) or not content or len(content) > max_bytes:
            raise ValueError("sandbox artifact bytes are outside the write limit")

        self.ensure_sandbox()
        container = self.docker_client.containers.get(self.container_name)
        existing = container.exec_run(cmd=["test", "-e", normalized])
        if existing.exit_code == 0:
            if self.read_file_bytes(normalized, max_bytes=max_bytes) != content:
                raise FileExistsError(
                    "sandbox artifact path already contains different bytes"
                )
            return

        parent = posixpath.dirname(normalized)
        mkdir_result = container.exec_run(cmd=["mkdir", "-p", "--", parent])
        if mkdir_result.exit_code != 0:
            raise OSError("sandbox artifact parent could not be created")
        with io.BytesIO(content) as source:
            _put_file_archive(
                container,
                target_path=normalized,
                source=source,
                size=len(content),
                mode=0o644,
            )
        if self.read_file_bytes(normalized, max_bytes=max_bytes) != content:
            raise OSError("sandbox artifact bytes failed post-write verification")

    def upload_file_from_sandbox_to_server(
        self,
        sandbox_path: str,
        server_path: str = "",
    ) -> str:
        """Upload one sandbox file into object storage.

        Files must be copied into object storage before they appear in the
        frontend artifact list. The storage key remains namespaced by user and
        session.
        """
        if not server_path:
            return "Error: server_path is required"

        # Resolve and reject the destination before reading any sandbox bytes.
        # The API is the sole writer allowed to establish ``user_upload``
        # provenance; agent/sandbox writes must use an output namespace.
        r2_key = self._r2_key_from_sandbox_path(server_path)
        session_prefix = (
            f"{self.user_id}/{self.session_id}/"
            if self.user_id and self.session_id
            else ""
        )
        relative_key = (
            r2_key[len(session_prefix) :]
            if session_prefix and r2_key.startswith(session_prefix)
            else r2_key.lstrip("/")
        )
        if relative_key == "uploads" or relative_key.startswith("uploads/"):
            return "Error: uploads/ is reserved for immutable user inputs"

        self.ensure_sandbox()

        # Read bytes through `docker exec` because the file may only exist inside
        # the mounted sandbox namespace.
        try:
            container = self.docker_client.containers.get(self.container_name)
            exec_result = container.exec_run(
                cmd=["cat", sandbox_path],
                demux=True,
            )
            if exec_result.exit_code != 0:
                stderr = exec_result.output[1].decode("utf-8", errors="replace") if exec_result.output[1] else ""
                return f"Error reading file from sandbox: {stderr}"
            file_data = exec_result.output[0]
            if not file_data:
                return f"Error: file is empty or not found: {sandbox_path}"
        except Exception as e:
            return f"Error reading file from sandbox: {e}"

        try:
            from infra.config import settings
            from infra.r2_client import get_r2_client

            s3 = get_r2_client()
            s3.put_object(
                Bucket=settings.R2_GLOBAL_BUCKET,
                Key=r2_key,
                Body=file_data,
            )
            logger.info(f"Uploaded sandbox:{sandbox_path} → MinIO:{r2_key}")
            return f"File uploaded to storage: {r2_key}"
        except Exception as e:
            logger.error(f"Failed to upload to MinIO: {e}")
            return f"Error uploading to storage: {e}"

    def download_file_from_server_to_sandbox(
        self,
        server_path: str,
        sandbox_path: str = "/home/user/bucket",
    ) -> str:
        """Materialize one workspace object into the sandbox execution view."""
        self.ensure_sandbox()

        r2_key = self._r2_key_from_sandbox_path(server_path)
        requested_target = self._resolve_download_target(server_path, sandbox_path)
        target_path = _confined_download_file_path(requested_target)
        if target_path is None:
            return f"Error: destination path not allowed: {requested_target}"

        file_source: BinaryIO | None = None
        try:
            from infra.config import settings
            from infra.r2_client import get_r2_client

            s3 = get_r2_client()
            response = s3.get_object(
                Bucket=settings.R2_GLOBAL_BUCKET,
                Key=r2_key,
            )
            body = response["Body"]
            try:
                file_source, file_size = _spool_binary_stream(body)
            finally:
                close_body = getattr(body, "close", None)
                if callable(close_body):
                    try:
                        close_body()
                    except Exception as close_exc:
                        logger.debug(
                            f"Failed to close downloaded object body: {close_exc}"
                        )
        except Exception as e:
            if file_source is not None:
                file_source.close()
            logger.error(f"Failed to download from MinIO: {e}")
            return f"Error downloading from storage: {e}"

        assert file_source is not None
        try:
            container = self.docker_client.containers.get(self.container_name)
            # Pre-create the target directory because `docker exec` does not.
            dst_dir = posixpath.dirname(target_path)
            if dst_dir:
                mkdir_result = container.exec_run(cmd=["mkdir", "-p", dst_dir])
                if getattr(mkdir_result, "exit_code", 0) != 0:
                    output = getattr(mkdir_result, "output", b"")
                    if isinstance(output, bytes):
                        output = output.decode(errors="replace")
                    return f"Error creating target directory {dst_dir}: {output}"

            _put_file_archive(
                container,
                target_path=target_path,
                source=file_source,
                size=file_size,
                mode=0o644,
            )

            verify_result = container.exec_run(cmd=["test", "-f", target_path])
            if getattr(verify_result, "exit_code", 0) != 0:
                return f"Error verifying downloaded file: {target_path}"

            logger.info(f"Downloaded MinIO:{r2_key} → sandbox:{target_path}")
            return f"File downloaded to {target_path}"
        except Exception as e:
            return f"Error writing file to sandbox: {e}"
        finally:
            file_source.close()

    def kill_sandbox(self) -> None:
        """Stop and remove the sandbox container if it exists."""
        try:
            container = self.docker_client.containers.get(self.container_name)
            container.stop(timeout=10)
            container.remove()
            logger.info(f"Container {self.container_name} killed and removed.")
        except NotFound:
            logger.info(f"Container {self.container_name} not found, nothing to kill.")
        self._container = None

    def pause_sandbox(self) -> bool:
        """Pause the sandbox container for API compatibility."""
        try:
            container = self.docker_client.containers.get(self.container_name)
            container.pause()
            logger.info(f"Container {self.container_name} paused.")
            return True
        except (NotFound, APIError) as e:
            logger.warning(f"Failed to pause container: {e}")
            return False

    def is_running(self, deep_check: bool = False) -> bool:
        try:
            container = self.docker_client.containers.get(self.container_name)
            if container.status != "running":
                return False
            if deep_check:
                return self.health_check()
            return True
        except NotFound:
            return False

    def health_check(self, timeout: int = 10) -> bool:
        """Check whether the sandbox service responds, not just the container.

        The probe runs inside the container so it validates the application
        endpoint rather than Docker metadata alone.
        """
        try:
            container = self.docker_client.containers.get(self.container_name)
            if container.status != "running":
                return False
            runtime_identity = self._resolve_runtime_identity()
            if not self._container_matches_runtime_identity(
                container, runtime_identity
            ):
                return False
            if not self._has_expected_mounts(container, runtime_identity):
                return False
        except (NotFound, SandboxUnavailableError):
            return False
        try:
            exit_code, _, _ = self._exec(
                "curl -sf http://localhost:8080/ -o /dev/null 2>/dev/null || "
                "python3 -c \"import urllib.request; urllib.request.urlopen('http://localhost:8080/', timeout=5)\" 2>/dev/null"
            )
            return exit_code == 0
        except Exception:
            return False

    def get_sandbox_id(self) -> Optional[str]:
        try:
            container = self.docker_client.containers.get(self.container_name)
            return container.id
        except NotFound:
            return None

    # Internal helpers.

    def _exec(
        self,
        command: str,
        timeout: int = 300,
        workdir: Optional[str] = None,
        enforce_timeout: bool = False,
    ) -> tuple:
        """Run a shell command via `docker exec`.

        Returns:
            Tuple of `(exit_code, stdout, stderr)`.

        Note:
            When ``enforce_timeout`` is set, the command is wrapped in the
            in-container GNU ``timeout`` so a hung command is killed (exit code
            124, or 137 after the follow-up KILL) instead of blocking the
            calling worker thread forever. Internal short-lived calls keep the
            previous best-effort behavior (``enforce_timeout=False``).
        """
        container = self.docker_client.containers.get(self.container_name)
        if enforce_timeout and timeout and int(timeout) > 0:
            wrapped = (
                f"timeout -k 10 {int(timeout)} bash -lc {shlex.quote(command)}"
            )
            cmd = ["bash", "-lc", wrapped]
        else:
            cmd = ["bash", "-lc", command]
        exec_result = container.exec_run(
            cmd=cmd,
            workdir=workdir,
            demux=True,
        )
        stdout = exec_result.output[0].decode("utf-8", errors="replace") if exec_result.output[0] else ""
        stderr = exec_result.output[1].decode("utf-8", errors="replace") if exec_result.output[1] else ""
        return exec_result.exit_code, stdout, stderr

    def _exec_python(
        self, code: str, timeout: int = 300, enforce_timeout: bool = False
    ) -> tuple:
        """Run Python code from a short-lived archive-staged stdin file.

        The source is sent through Docker's archive API, never encoded into the
        ``docker exec`` argument vector. This avoids the host ``ARG_MAX`` limit
        for generated programs while retaining ``python3 -`` stdin semantics.
        When ``enforce_timeout`` is set, the whole pipeline is wrapped in the
        in-container GNU ``timeout`` so a frozen interpreter is killed rather
        than hanging the worker.
        """
        container = self.docker_client.containers.get(self.container_name)
        source_bytes = code.encode()
        source_path = posixpath.join(
            self.cwd,
            f".aio-python-{uuid.uuid4().hex}.py",
        )
        try:
            with io.BytesIO(source_bytes) as source:
                _put_file_archive(
                    container,
                    target_path=source_path,
                    source=source,
                    size=len(source_bytes),
                    mode=0o600,
                )
        except Exception as exc:
            return 1, "", f"Failed to stage Python code in sandbox: {exc}"

        quoted_source_path = shlex.quote(source_path)
        python_command = "python3 -"
        if enforce_timeout and timeout and int(timeout) > 0:
            python_command = f"timeout -k 10 {int(timeout)} python3 -"
        cleanup_command = f"rm -f -- {quoted_source_path}"
        script = (
            f"trap {shlex.quote(cleanup_command)} EXIT; "
            f"{python_command} < {quoted_source_path}"
        )
        try:
            exec_result = container.exec_run(
                cmd=["bash", "-c", script],
                workdir=self.cwd,
                demux=True,
            )
        finally:
            # The shell trap handles normal execution and timeouts; this is a
            # best-effort fallback for shells that fail before installing it.
            try:
                container.exec_run(cmd=["rm", "-f", "--", source_path])
            except Exception as cleanup_exc:
                logger.debug(
                    f"Failed to remove staged sandbox Python source: {cleanup_exc}"
                )
        stdout = exec_result.output[0].decode("utf-8", errors="replace") if exec_result.output[0] else ""
        stderr = exec_result.output[1].decode("utf-8", errors="replace") if exec_result.output[1] else ""
        return exec_result.exit_code, stdout, stderr

    def _wait_healthy(self, timeout: int = SANDBOX_STARTUP_TIMEOUT) -> None:
        """Wait until the container is running and the sandbox service responds."""
        start = time.time()

        # Phase 1: wait for Docker to report a running container.
        while time.time() - start < timeout:
            try:
                container = self.docker_client.containers.get(self.container_name)
                if container.status == "running":
                    break
            except NotFound:
                pass
            time.sleep(1)
        else:
            raise TimeoutError(
                f"Container {self.container_name} did not start within {timeout}s"
            )

        # Phase 2: wait for the application inside the container to answer.
        app_timeout = min(30, timeout)
        app_start = time.time()
        while time.time() - app_start < app_timeout:
            try:
                exit_code, _, _ = self._exec(
                    "curl -sf http://localhost:8080/ -o /dev/null 2>/dev/null || "
                    "python3 -c \"import urllib.request; urllib.request.urlopen('http://localhost:8080/', timeout=5)\" 2>/dev/null"
                )
                if exit_code == 0:
                    return
            except Exception:
                pass
            time.sleep(2)

        raise TimeoutError(
            f"Container {self.container_name} started but service "
            f"did not respond within {app_timeout}s"
        )
