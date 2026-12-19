"""Abstract EHRConnector interface for EHR-agnostic multi-tenant integrations."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class EHRConnector(ABC):
    """Common capability contract for all EHR providers (FHIR R4, Epic, Athenahealth, etc.)."""

    clinic_id: str

    @abstractmethod
    async def health_check(self) -> tuple[bool, str]:
        """Verify connectivity and permissions against this clinic's EHR."""

    @abstractmethod
    async def call_tool(self, tool: str, params: dict[str, Any], raw: dict[str, Any]) -> str:
        """Dispatch one of the 5 shared orchestrator tools and return JSON text."""

    @abstractmethod
    async def save_message(
        self,
        name: str,
        phone: str,
        text: str,
        loc_code: str = "",
    ) -> dict[str, Any]:
        """Store an office message, refill request, or escalation note."""

    @abstractmethod
    async def query(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Scoped read query for dashboard operational views."""

    @abstractmethod
    async def close(self) -> None:
        """Release underlying HTTP resources."""
