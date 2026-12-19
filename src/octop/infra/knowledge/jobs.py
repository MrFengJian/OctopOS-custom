"""In-process document indexing jobs."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from octop.infra.db.lease import RENEW_SECONDS
from octop.infra.db.repos.ha_state import ha_state_for_services
from octop.infra.instance import get_instance_id
from octop.infra.knowledge.blobs import KnowledgeBlobs
from octop.infra.knowledge.chunk import chunk_text
from octop.infra.knowledge.embed import embed_knowledge_texts
from octop.infra.knowledge.gate import assert_knowledge_usable
from octop.infra.knowledge.graph import enqueue_document_graph, mark_document_reindexed
from octop.infra.knowledge.ocr import optional_ocr_extractor
from octop.infra.knowledge.params import get_advanced_settings
from octop.infra.knowledge.parse import parse_document
from octop.infra.knowledge.plane import open_knowledge_index
from octop.infra.users.llm_metering import llm_metering_scope, metering_context_for_services

logger = logging.getLogger(__name__)

# Parsing/OCR also consumes memory; only one document should be in flight.
INDEX_CONCURRENCY = 1
INDEX_JOB_LEASE_SECONDS = 600
_index_semaphore: asyncio.Semaphore | None = None


def _index_job_key(doc_id: str) -> str:
    return f"knowledge_index:{doc_id}"


def reset_index_semaphore_for_tests() -> None:
    """Drop the cached semaphore so tests can change INDEX_CONCURRENCY."""
    global _index_semaphore
    _index_semaphore = None


def _get_index_semaphore() -> asyncio.Semaphore:
    global _index_semaphore
    if _index_semaphore is None:
        _index_semaphore = asyncio.Semaphore(INDEX_CONCURRENCY)
    return _index_semaphore


def process_document(services: Any, kb_id: str, doc_id: str) -> None:
    """Synchronously parse, embed, and atomically replace one document's chunks."""
    repo = services.knowledge_repo
    assert_knowledge_usable(services.settings_repo.get, getattr(services, "provider_repo", None))
    document = repo.get_document(doc_id)
    base = repo.get_base(kb_id)
    if document is None or base is None:
        raise LookupError("knowledge document or base not found")
    if document.kb_id != kb_id or document.is_dir:
        # Moved to another base after this job was queued; the move queued it there.
        return
    repo.update_document(doc_id, status="processing", error_message="")
    try:
        path = KnowledgeBlobs.from_services(services).ensure_local(kb_id, doc_id, document.filename)
        meter = metering_context_for_services(
            services,
            source="knowledge_ocr",
            user_id=int(getattr(base, "owner_user_id", 0) or 0),
            thread_id=doc_id,
        )
        with llm_metering_scope(meter):
            text = parse_document(path, ocr=optional_ocr_extractor(services))
        knobs = get_advanced_settings(services.settings_repo.get)
        chunks = chunk_text(text, size=knobs["chunk_size"], overlap=knobs["chunk_overlap"])
        if not (text or "").strip() or not chunks:
            raise ValueError("knowledge document has no extractable text")
        embeddings = embed_knowledge_texts(services, chunks)
        open_knowledge_index(services, kb_id).replace_doc_chunks(doc_id, chunks, embeddings)
        dimension = len(embeddings[0]) if embeddings else 0
        repo.update_document(doc_id, status="ready", error_message="", chunk_count=len(chunks))
        if dimension and base.embedding_dim != dimension:
            repo.update_base(kb_id, embedding_dim=dimension)
    except Exception as exc:
        repo.update_document(doc_id, status="failed", error_message=str(exc), chunk_count=0)
        raise


def enqueue_index_document(services: Any, kb_id: str, doc_id: str) -> asyncio.Task[None]:
    """Schedule CPU- and I/O-bound indexing outside the event loop.

    A DB job claim (``job_claims``, owner = instance id) keeps other replicas
    from indexing the same document while this one is queued or running.
    """
    loop = asyncio.get_running_loop()
    sem = _get_index_semaphore()
    ha = ha_state_for_services(services)
    owner = get_instance_id()
    job_key = _index_job_key(doc_id)
    if ha is not None and not ha.claim_job(
        job_key, owner, lease_seconds=INDEX_JOB_LEASE_SECONDS, allow_same_owner=True
    ):

        async def _skip() -> None:
            return None

        return asyncio.create_task(_skip())

    async def _run() -> None:
        async with sem:
            if ha is not None and not ha.claim_job(
                job_key, owner, lease_seconds=INDEX_JOB_LEASE_SECONDS, allow_same_owner=True
            ):
                return
            future = loop.run_in_executor(None, process_document, services, kb_id, doc_id)
            try:
                while True:
                    done, _pending = await asyncio.wait({future}, timeout=RENEW_SECONDS)
                    if done:
                        future.result()
                        break
                    if ha is not None:
                        await asyncio.to_thread(
                            ha.renew_job,
                            job_key,
                            owner,
                            lease_seconds=INDEX_JOB_LEASE_SECONDS,
                        )
            finally:
                if ha is not None:
                    await asyncio.to_thread(ha.release_job, job_key, owner)
        # The document is searchable now; its graph is refreshed outside the index slot.
        try:
            stale = await loop.run_in_executor(
                None, mark_document_reindexed, services, kb_id, doc_id
            )
        except Exception:
            logger.warning("knowledge graph refresh skipped for %s", doc_id, exc_info=True)
            return
        if stale:
            enqueue_document_graph(services, kb_id, doc_id)

    return asyncio.create_task(_run())


def reindex_all_documents(services: Any, embedding_model: str) -> None:
    """Reset every index to use ``embedding_model`` and schedule fresh work."""
    documents = services.knowledge_repo.reindex_all_documents(embedding_model)
    for document in documents:
        enqueue_index_document(services, document.kb_id, document.id)


def resume_pending_index_jobs(services: Any) -> None:
    """Resume pending work and jobs interrupted by a prior process shutdown."""
    documents = services.knowledge_repo.resume_pending_documents()
    for document in documents:
        enqueue_index_document(services, document.kb_id, document.id)
