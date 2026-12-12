from __future__ import annotations


class PipelineError(RuntimeError):
    code = "PIPELINE_ERROR"
    retryable = False

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


class SourceError(PipelineError):
    code = "SOURCE_ERROR"


class RetryableSourceError(SourceError):
    code = "SOURCE_UNAVAILABLE"
    retryable = True

    def __init__(
        self, message: str, *, detail: str = "", retry_after: float | None = None
    ) -> None:
        super().__init__(message, detail=detail)
        self.retry_after = retry_after


class SchemaDriftError(SourceError):
    code = "SCHEMA_DRIFT"


class SourceDisabled(PipelineError):
    code = "SOURCE_DISABLED"


class UnknownSource(PipelineError):
    code = "UNKNOWN_SOURCE"


class PipelineConflict(PipelineError):
    code = "SYNC_ALREADY_RUNNING"

    def __init__(self, message: str, *, run_id: str = "") -> None:
        super().__init__(message)
        self.run_id = run_id


class QuarantineUnresolved(PipelineError):
    code = "QUARANTINE_UNRESOLVED"
