"""Domain exception hierarchy separating retryable transient errors from permanent errors."""


class AutoFlowError(Exception):
    """Base exception for all AutoFlow AI domain errors."""


class TransientExternalError(AutoFlowError):
    """Retryable error caused by transient downstream issues (HTTP 429/5xx, timeouts, network blips)."""


class PermanentProcessingError(AutoFlowError):
    """Non-retryable error caused by invalid inputs, corrupted documents, or configuration faults."""


class DocumentParsingError(PermanentProcessingError):
    """Raised when an uploaded PDF or text document cannot be parsed or is empty."""


class PayloadValidationError(PermanentProcessingError):
    """Raised when incoming webhook content cannot be validated or normalized."""


class NotificationDeliveryError(TransientExternalError):
    """Raised when an external notification channel (Slack/Telegram) rejects or times out."""
