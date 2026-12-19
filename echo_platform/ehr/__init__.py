"""EHR-agnostic connector package."""
from .base import EHRConnector
from .fhir_connector import FHIRConnector, get_connector_for_clinic

__all__ = ["EHRConnector", "FHIRConnector", "get_connector_for_clinic"]
