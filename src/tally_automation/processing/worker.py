"""Background processing worker: claims queued jobs and runs the pipeline stages.

One daemon thread inside the app process handles one job at a time. Job state
lives in the database, so the browser follows progress by polling the API.

Lifecycle of a job: ``queued`` → ``running`` → ``succeeded`` | ``failed``.
Stages: text extraction / OCR (page text is saved as soon as it exists), then
AI extraction, then validation and duplicate detection. On success the document becomes ``processed`` (awaiting human
review). Without a configured LLM it stops at ``text_extracted`` and no text
leaves this computer. On failure it becomes ``failed`` with the stage and
reason recorded.

A job still ``running`` at startup was interrupted (crash or shutdown). It is
marked failed, not silently restarted, and can be re-queued from the UI.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload, sessionmaker

from tally_automation.config import Settings
from tally_automation.db.base import utc_now
from tally_automation.db.models import (
    Document, DocumentPage, DocumentStatus, DocumentType, GeneratedVoucher, JobStatus, MediaType,
    ProcessingJob, ProcessingStage, StageStatus, TextSource, ValidationOutcome, ValidationResult,
)
from tally_automation.db.session import transaction
from tally_automation.documents.storage import DocumentStorage
from tally_automation.documents.validation import ALLOWED_MEDIA_TYPES
from tally_automation.extraction.llm import LlmClient
from tally_automation.extraction.records import save_extraction
from tally_automation.extraction.reply_store import ReplyStore
from tally_automation.extraction.service import ExtractionError, PageInput, extract_document
from tally_automation.extraction.table_amounts import (
    correct_amount_columns, correct_from_layout, fill_skipped_amounts, rows_from_layout,
)
from tally_automation.processing.ocr import OcrEngine
from tally_automation.processing.pipeline import OcrOptions, PageResult, StageError, extract_text
from tally_automation.validation.service import validate_document

logger = logging.getLogger(__name__)

STAGE_COLUMN = {
    ProcessingStage.TEXT_EXTRACTION: "text_extraction_status",
    ProcessingStage.OCR: "ocr_status",
    ProcessingStage.AI_EXTRACTION: "ai_extraction_status",
    ProcessingStage.VALIDATION: "validation_status",
}
INTERRUPTED_MESSAGE = "Interrupted: the application stopped while this job was running."


class RequeueError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ProcessingWorker:
    def __init__(
        self, settings: Settings, session_factory: sessionmaker[Session], ocr_engine: OcrEngine,
        llm_client: LlmClient | None = None,
    ) -> None:
        self.settings = settings
        self.llm_client = llm_client
        self.session_factory = session_factory
        self.storage = DocumentStorage(settings.upload_dir)
        self.options = OcrOptions(
            engine=ocr_engine,
            min_text_chars=settings.ocr_min_text_chars,
            render_dpi=settings.ocr_render_dpi,
            max_pixels=settings.max_image_megapixels * 1_000_000,
            low_confidence=settings.ocr_low_confidence,
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- thread control ----------------------------------------------------------

    def start(self) -> None:
        self.recover_interrupted()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="processing-worker", daemon=True)
        self._thread.start()
        logger.info("processing worker started")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                # Daemon thread mid-OCR; its job is marked interrupted on next start.
                logger.warning("processing worker still busy at shutdown")
            self._thread = None
        logger.info("processing worker stopped")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job_id = self.run_once()
            except Exception:
                logger.exception("processing worker loop error")
                job_id = None
            if job_id is None:
                self._stop.wait(self.settings.processing_poll_seconds)

    # ---- jobs --------------------------------------------------------------------

    def recover_interrupted(self) -> int:
        with transaction(self.session_factory) as session:
            jobs = session.scalars(
                select(ProcessingJob).options(selectinload(ProcessingJob.document))
                .where(ProcessingJob.status == JobStatus.RUNNING)
            ).all()
            for job in jobs:
                for column in STAGE_COLUMN.values():
                    if getattr(job, column) is StageStatus.RUNNING:
                        setattr(job, column, StageStatus.FAILED)
                job.status = JobStatus.FAILED
                job.error_message = INTERRUPTED_MESSAGE
                job.finished_at = utc_now()
                job.document.status = DocumentStatus.FAILED
        if jobs:
            logger.warning("interrupted jobs marked failed", extra={"count": len(jobs)})
        return len(jobs)

    def run_once(self) -> int | None:
        """Claim and process the oldest queued job. Returns its id, or None if idle."""
        claimed = self._claim()
        if claimed is None:
            return None
        job_id, relative_path, media_type, document_id, document_type = claimed
        current = {"stage": ProcessingStage.TEXT_EXTRACTION}

        def on_stage(stage: ProcessingStage, status: StageStatus) -> None:
            if status is StageStatus.RUNNING:
                current["stage"] = stage
            self._set_stage(job_id, stage, status)

        started = time.perf_counter()
        try:
            path: Path = self.storage.resolve(relative_path)
            if not path.is_file():
                raise StageError(ProcessingStage.TEXT_EXTRACTION, "The stored original file is missing.")
            outcome = extract_text(path, media_type, self.options, on_stage)
        except StageError as exc:
            self._fail(job_id, exc.stage, exc.message)
        except Exception as exc:
            logger.exception("unexpected processing error", extra={"job_id": job_id})
            self._fail(job_id, current["stage"], f"Unexpected error: {type(exc).__name__}: {exc}")
        else:
            finished = self.llm_client is None
            self._save_text(job_id, outcome.pages, outcome.text_extraction, outcome.ocr, finished=finished)
            ocr_pages = sum(1 for p in outcome.pages if p.ocr_text is not None)
            logger.info(
                "text extracted",
                extra={
                    "job_id": job_id, "document_id": document_id, "pages": len(outcome.pages),
                    "ocr_pages": ocr_pages, "ocr_seconds": round(outcome.ocr_seconds, 1),
                    "seconds": round(time.perf_counter() - started, 1), "warnings": outcome.warnings,
                },
            )
            if not finished:
                self._run_ai_stage(job_id, document_id, document_type, outcome.pages)
        return job_id

    def _run_ai_stage(
        self, job_id: int, document_id: int, document_type: DocumentType, pages: list[PageResult],
    ) -> None:
        assert self.llm_client is not None
        self._set_stage(job_id, ProcessingStage.AI_EXTRACTION, StageStatus.RUNNING)
        threshold = self.settings.ocr_low_confidence
        inputs = [
            PageInput(
                page_number=p.page_number, text=p.normalized_text, from_ocr=p.text_source is TextSource.OCR,
                low_confidence_ocr_lines=tuple(
                    line.text for line in (p.ocr_lines or []) if line.confidence < threshold
                ) if p.text_source is TextSource.OCR else (),
            )
            for p in pages
        ]
        # Replies kept from an attempt that failed midway, so those pages are not read (and paid for) again.
        store = ReplyStore(self.settings.data_dir / "ai_replies" / str(document_id))
        try:
            result = extract_document(
                inputs, document_type, self.llm_client,
                pages_per_call=self.settings.llm_pages_per_call,
                low_confidence=self.settings.llm_low_confidence, store=store,
            )
        except ExtractionError as exc:
            kept = store.count()
            note = f" {kept} part(s) already read are kept: Reprocess continues from there." if kept else ""
            self._fail(job_id, ProcessingStage.AI_EXTRACTION, exc.message[:1900] + note)
            return
        except Exception as exc:
            logger.exception("unexpected extraction error", extra={"job_id": job_id})
            self._fail(job_id, ProcessingStage.AI_EXTRACTION, f"Unexpected error: {type(exc).__name__}: {exc}")
            return
        try:
            # Amounts the model skipped on ruled statement tables, copied from their cells for review.
            filled = fill_skipped_amounts(result, inputs, low_confidence=self.settings.llm_low_confidence)
        except Exception:  # a helper for the reviewer must never discard the extraction
            logger.exception("reading skipped amounts from the table failed", extra={"job_id": job_id})
        else:
            if filled:
                logger.info("amounts read from the statement table", extra={"job_id": job_id, "rows": filled})
        try:
            # Amounts the model put in the wrong column, moved to the column the statement prints them in.
            moved = correct_amount_columns(result, inputs, low_confidence=self.settings.llm_low_confidence)
        except Exception:  # a helper for the reviewer must never discard the extraction
            logger.exception("correcting amount columns from the table failed", extra={"job_id": job_id})
        else:
            if moved:
                logger.info("amount columns corrected from the statement table", extra={"job_id": job_id, "rows": moved})
        try:
            # Statements laid out in text columns: every transaction read from its printed columns, used only
            # when the running balance confirms all of them; otherwise the model's rows are corrected column
            # by column where its own dated line shows the amount.
            proven = rows_from_layout(result, inputs, low_confidence=self.settings.llm_low_confidence)
            laid_out = 0 if proven else correct_from_layout(result, inputs, low_confidence=self.settings.llm_low_confidence)
        except Exception:  # a helper for the reviewer must never discard the extraction
            logger.exception("reading amounts from the statement's columns failed", extra={"job_id": job_id})
        else:
            if proven or laid_out:
                logger.info("amounts read from the statement's columns",
                            extra={"job_id": job_id, "rows_proven": proven, "rows_corrected": laid_out})
        validation = None
        with transaction(self.session_factory) as session:
            job = session.get(ProcessingJob, job_id)
            assert job is not None
            save_extraction(session, job_id, job.document, result)
            job.ai_extraction_status = StageStatus.SUCCEEDED
            job.status = JobStatus.SUCCEEDED
            job.finished_at = utc_now()
            job.document.status = DocumentStatus.PROCESSED
            session.flush()
            # Validation is plain code over the saved data. A failure there must not
            # discard the (paid-for) extraction: it runs in a savepoint, and the stage
            # is marked failed so a person can re-run it from the Review page.
            try:
                with session.begin_nested():
                    outcome = validate_document(session, job.document_id)
                    validation = (outcome.outcome.value, outcome.error_count, outcome.warning_count)
                job.validation_status = StageStatus.SUCCEEDED
            except Exception:
                logger.exception("validation error", extra={"job_id": job_id})
                job.validation_status = StageStatus.FAILED
        store.clear()       # saved: a later reprocess reads the document afresh
        logger.info(
            "AI extraction finished",
            extra={
                "job_id": job_id, "provider": result.provider, "model": result.model, "calls": result.calls,
                "rows": len(result.rows), "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens, "seconds": result.seconds,
                "document_issues": len(result.document_check_issues),
            },
        )
        if validation is not None:
            logger.info(
                "validation finished",
                extra={"job_id": job_id, "outcome": validation[0], "errors": validation[1], "warnings": validation[2]},
            )

    def _claim(self) -> tuple[int, str, MediaType, int, DocumentType] | None:
        with transaction(self.session_factory) as session:
            job = session.scalar(
                select(ProcessingJob)
                .options(selectinload(ProcessingJob.document).selectinload(Document.file))
                .where(ProcessingJob.status == JobStatus.QUEUED)
                .order_by(ProcessingJob.id).limit(1)
            )
            if job is None:
                return None
            # Conditional update: only one claimer can move a job out of 'queued'.
            claimed = session.execute(
                update(ProcessingJob)
                .where(ProcessingJob.id == job.id, ProcessingJob.status == JobStatus.QUEUED)
                .values(
                    status=JobStatus.RUNNING, started_at=utc_now(), updated_at=utc_now(),
                    text_extraction_status=StageStatus.RUNNING,
                )
                .execution_options(synchronize_session=False)
            ).rowcount
            if claimed != 1:
                return None
            job.document.status = DocumentStatus.PROCESSING
            file = job.document.file
            return job.id, file.storage_path, file.media_type, job.document_id, job.document.document_type

    def _set_stage(self, job_id: int, stage: ProcessingStage, status: StageStatus) -> None:
        with transaction(self.session_factory) as session:
            session.execute(
                update(ProcessingJob).where(ProcessingJob.id == job_id)
                .values({STAGE_COLUMN[stage]: status, "updated_at": utc_now()})
            )

    def _save_text(
        self, job_id: int, pages: list[PageResult], text_status: StageStatus, ocr_status: StageStatus,
        *, finished: bool,
    ) -> None:
        """Store page text. ``finished``: no AI stage follows (no LLM configured)."""
        with transaction(self.session_factory) as session:
            job = session.get(ProcessingJob, job_id)
            assert job is not None
            session.add_all(_page_row(job_id, page) for page in pages)
            job.text_extraction_status = text_status
            job.ocr_status = ocr_status
            if finished:
                job.status = JobStatus.SUCCEEDED
                job.finished_at = utc_now()
                job.document.status = DocumentStatus.TEXT_EXTRACTED

    def _fail(self, job_id: int, stage: ProcessingStage, message: str) -> None:
        logger.warning("processing failed", extra={"job_id": job_id, "stage": stage.value, "reason": message})
        with transaction(self.session_factory) as session:
            job = session.get(ProcessingJob, job_id)
            assert job is not None
            setattr(job, STAGE_COLUMN[stage], StageStatus.FAILED)
            # A stage left 'running' by the failure did not finish either.
            for column in STAGE_COLUMN.values():
                if getattr(job, column) is StageStatus.RUNNING:
                    setattr(job, column, StageStatus.FAILED)
            job.status = JobStatus.FAILED
            job.error_stage = stage
            job.error_message = message[:2000]
            job.finished_at = utc_now()
            job.document.status = DocumentStatus.FAILED


def _page_row(job_id: int, page: PageResult) -> DocumentPage:
    return DocumentPage(
        job_id=job_id, page_number=page.page_number, text_source=page.text_source,
        embedded_text=page.embedded_text, ocr_text=page.ocr_text, normalized_text=page.normalized_text,
        char_count=page.char_count, ocr_reason=page.ocr_reason, ocr_engine=page.ocr_engine,
        ocr_lines=None if page.ocr_lines is None else [
            {"text": l.text, "confidence": round(l.confidence, 4), "bbox": list(l.bbox)}
            for l in page.ocr_lines
        ],
        ocr_mean_confidence=page.mean_confidence, ocr_min_confidence=page.min_confidence,
        ocr_low_confidence_lines=page.low_confidence_lines, render_dpi=page.render_dpi,
        image_width=page.image_width, image_height=page.image_height,
    )


# text_extracted: AI extraction did not run (no LLM was configured at the time).
REQUEUEABLE = frozenset({DocumentStatus.FAILED, DocumentStatus.TEXT_EXTRACTED})


def _failed_validation_without_vouchers(session: Session, document: Document) -> bool:
    """A processed document stuck on a failed validation (e.g. its text was misread)
    may be read again, as long as nothing has been generated from it yet."""
    if document.status is not DocumentStatus.PROCESSED:
        return False
    latest = session.scalar(
        select(ValidationResult.outcome).where(ValidationResult.document_id == document.id)
        .order_by(ValidationResult.id.desc()).limit(1)
    )
    if latest is not ValidationOutcome.FAILED:
        return False
    return session.scalar(
        select(GeneratedVoucher.id).where(GeneratedVoucher.document_id == document.id).limit(1)
    ) is None


def requeue_document(session_factory: sessionmaker[Session], document_id: int,
                     document_type: DocumentType | None = None) -> int:
    """Queue a new processing attempt (all stages). Returns the new job id. With ``document_type``, the
    document is first changed to that type (it was uploaded as the wrong kind of document)."""
    with transaction(session_factory) as session:
        document = session.scalar(
            select(Document).options(selectinload(Document.jobs)).where(Document.id == document_id)
        )
        if document is None:
            raise RequeueError("not_found", "Document not found.")
        if document.status not in REQUEUEABLE and not _failed_validation_without_vouchers(session, document):
            raise RequeueError(
                "not_requeueable",
                "Only failed documents, documents whose AI extraction has not run, or processed documents "
                "whose validation failed and that have no generated vouchers can be reprocessed "
                f"(this one is {document.status.value}).",
            )
        if document_type is not None and document_type is not document.document_type:
            if document.file.media_type not in ALLOWED_MEDIA_TYPES[document_type]:
                raise RequeueError("wrong_media", f"A {document.file.media_type} file cannot be processed as a "
                                                  f"{document_type.value.replace('_', ' ')}.")
            logger.info("document type changed", extra={"document_id": document_id, "from": document.document_type.value,
                                                         "to": document_type.value})
            document.document_type = document_type
        attempt = max((job.attempt for job in document.jobs), default=0) + 1
        job = ProcessingJob(document=document, attempt=attempt)
        document.status = DocumentStatus.QUEUED
        session.add(job)
        session.flush()
        logger.info("document re-queued", extra={"document_id": document_id, "attempt": attempt})
        return job.id
