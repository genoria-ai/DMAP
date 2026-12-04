"""Abstract sandbox interface for worker tool execution."""

from abc import ABC, abstractmethod
from typing import Optional


class BaseSandboxManager(ABC):
    """Common interface implemented by concrete sandbox backends."""

    @abstractmethod
    def ensure_sandbox(self) -> str:
        """Ensure the sandbox exists and return its identifier."""

    @abstractmethod
    def run_code(
        self,
        code: str,
        language: str = "python",
        timeout: int = 300,
    ) -> dict:
        """Execute source code inside the sandbox."""

    @abstractmethod
    def run_command(
        self,
        command: str,
        timeout: int = 600,
    ) -> dict:
        """Execute a shell command inside the sandbox."""

    @abstractmethod
    def kill_sandbox(self) -> None:
        """Destroy the current sandbox instance."""

    @abstractmethod
    def pause_sandbox(self) -> bool:
        """Pause the sandbox when supported by the backend."""

    def is_running(self) -> bool:
        """Return whether the current sandbox is available."""
        return False

    def get_sandbox_id(self) -> Optional[str]:
        """Return the current sandbox identifier, or an empty value if absent."""
        return None

    def read_file_bytes(self, sandbox_path: str, max_bytes: int = 10_000_000) -> bytes:
        """Read one confined sandbox artifact for runtime contract validation."""
        raise NotImplementedError

    def write_file_bytes(
        self,
        sandbox_path: str,
        content: bytes,
        max_bytes: int = 10_000_000,
    ) -> None:
        """Write one immutable confined runtime artifact into the sandbox."""
        raise NotImplementedError
