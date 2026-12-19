"""Google Cloud Secret Manager helper with keyless ADC fallback."""
from __future__ import annotations

import logging
import os
from functools import lru_cache

logger = logging.getLogger("echo.secrets")


def _project_id() -> str:
    return os.getenv("GOOGLE_CLOUD_PROJECT", "geminisprint26del-4642")


@lru_cache(maxsize=64)
def get_secret(secret_ref: str) -> str | None:
    """Fetch a secret payload from Google Cloud Secret Manager.

    Returns None when secret_ref is empty or 'adc' (signals keyless ADC auth).
    """
    if not secret_ref or secret_ref.strip().lower() == "adc":
        return None
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    name = secret_ref
    if not name.startswith("projects/"):
        name = f"projects/{_project_id()}/secrets/{secret_ref}/versions/latest"
    elif "/versions/" not in name:
        name = f"{name}/versions/latest"
    try:
        response = client.access_secret_version(request={"name": name})
        return response.payload.data.decode("utf-8")
    except Exception as exc:
        logger.error("Failed to read secret %s: %s", secret_ref, exc)
        raise


def mask_secret_ref(secret_ref: str) -> str:
    if not secret_ref or secret_ref.strip().lower() == "adc":
        return "Keyless GCP IAM (ADC)"
    parts = secret_ref.rstrip("/").split("/")
    return f"projects/.../secrets/{parts[-1]}"
