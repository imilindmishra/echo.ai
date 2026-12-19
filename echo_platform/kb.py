"""Per-clinic isolated Knowledge Base powered by Gemini API File Search."""
from __future__ import annotations

import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

from .models import ClinicTenant, KBDocument, utc_now_iso
from .tenants import save_clinic

logger = logging.getLogger("echo.kb")

KB_UPLOAD_DIR = Path(__file__).resolve().parent.parent / "data" / "kb_uploads"
KB_MODEL = os.getenv("GEMINI_KB_MODEL", "gemini-3.5-flash-lite")

_client: genai.Client | None = None


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        _client = genai.Client(api_key=api_key)
    return _client


def ensure_clinic_store(clinic: ClinicTenant) -> str:
    """Ensure this clinic has its own isolated Gemini File Search store."""
    if clinic.knowledge_base.store_id:
        return clinic.knowledge_base.store_id
    client = _get_client()
    display_name = f"echo-kb-{clinic.slug}"
    store = client.file_search_stores.create(config={"display_name": display_name})
    clinic.knowledge_base.store_id = store.name
    clinic.knowledge_base.store_display_name = display_name
    save_clinic(clinic)
    logger.info("Created File Search store %s for clinic %s", store.name, clinic.clinic_id)
    return store.name


def upload_clinic_document(
    clinic: ClinicTenant,
    filename: str,
    content: bytes,
) -> KBDocument:
    """Upload and index a document strictly into this clinic's File Search store."""
    store_id = ensure_clinic_store(clinic)
    clinic_dir = KB_UPLOAD_DIR / clinic.clinic_id
    clinic_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename).name
    doc_id = f"doc-{uuid.uuid4().hex[:8]}"
    local_path = clinic_dir / f"{doc_id}_{safe_name}"
    local_path.write_bytes(content)

    doc = KBDocument(
        id=doc_id,
        filename=safe_name,
        size_bytes=len(content),
        status="indexing",
        uploaded_at=utc_now_iso(),
        local_path=str(local_path),
    )

    try:
        client = _get_client()
        op = client.file_search_stores.upload_to_file_search_store(
            file=str(local_path),
            file_search_store_name=store_id,
            config={"display_name": safe_name},
        )
        # Poll up to 45s for indexing completion
        deadline = time.time() + 45
        while not getattr(op, "done", True) and time.time() < deadline:
            time.sleep(1.5)
            op = client.operations.get(op)
        if getattr(op, "error", None):
            doc.status = "failed"
            doc.error = str(op.error)
        else:
            doc.status = "indexed"
            resp = getattr(op, "response", None)
            if resp and getattr(resp, "document_name", None):
                doc.gemini_file_name = resp.document_name
    except Exception as exc:
        logger.error("KB upload failed for clinic %s (%s): %s", clinic.clinic_id, safe_name, exc)
        doc.status = "failed"
        doc.error = str(exc)[:300]

    # Replace existing doc with same filename or append
    clinic.knowledge_base.documents = [
        d for d in clinic.knowledge_base.documents if d.filename != safe_name
    ] + [doc]
    save_clinic(clinic)
    return doc


def query_clinic_kb(clinic: ClinicTenant, question: str) -> dict[str, Any]:
    """Retrieve a grounded answer strictly from this clinic's File Search store."""
    store_id = clinic.knowledge_base.store_id
    if not store_id or not clinic.knowledge_base.documents:
        return {
            "found": False,
            "answer": f"I don't have that information in {clinic.name}'s knowledge base right now. I'd be happy to take a message for the office.",
            "citations": [],
            "store_id": store_id,
        }

    client = _get_client()
    system_instruction = (
        f"You are the knowledge retriever for {clinic.name}. "
        "Answer the caller's question concisely (1-3 spoken sentences) using ONLY facts retrieved "
        "from the attached File Search store for this clinic. "
        "Never invent fees, hours, doctors, or policies. "
        "If the answer is not present in the retrieved clinic documents, say: "
        "'I do not have that information available for this clinic, but I can take a message for the office.'"
    )

    response = client.models.generate_content(
        model=KB_MODEL,
        contents=question,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.1,
            tools=[
                types.Tool(
                    file_search=types.FileSearch(
                        file_search_store_names=[store_id],
                    )
                )
            ],
        ),
    )

    answer = (response.text or "").strip()
    citations: list[str] = []
    try:
        cand = response.candidates[0]
        gm = getattr(cand, "grounding_metadata", None)
        if gm and getattr(gm, "grounding_chunks", None):
            for chunk in gm.grounding_chunks:
                rc = getattr(chunk, "retrieved_context", None)
                title = getattr(rc, "title", None) if rc else None
                if title and title not in citations:
                    citations.append(title)
    except Exception:
        pass

    unavailable = "do not have that information" in answer.lower() or not answer
    return {
        "found": not unavailable,
        "answer": answer or f"I do not have that information available for {clinic.name}.",
        "citations": citations,
        "store_id": store_id,
        "clinic_id": clinic.clinic_id,
    }
