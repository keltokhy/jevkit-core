"""Failure types shared by every JevKit tool."""


class JevError(Exception):
    """One request failed; the rest of the run may continue."""


class JevFatal(Exception):
    """Stop the run until configuration, credentials, or metering is corrected."""


class JevBudgetExceeded(Exception):
    """A new request does not fit in the budget; no stored or in-flight answer could stand in for it."""


class ProviderStatus(Exception):
    """An HTTP status the provider answered with, kept structured so tools can word or redact it."""

    def __init__(self, provider: str, status: int, detail: str):
        self.provider, self.status, self.detail = provider, status, detail
        super().__init__(self.message())

    def message(self) -> str:
        return f"HTTP {self.status}: {self.detail}"

    def __reduce__(self):  # rebuilt from its fields, so it survives a trip between processes
        return type(self), (self.provider, self.status, self.detail)


class ProviderError(ProviderStatus, JevError):
    """A status that is neither retryable nor a reason to stop the run, such as a bad request."""


class ProviderFatal(ProviderStatus, JevFatal):
    """Authentication, payment, or permission failed; no further request can succeed."""

    def message(self) -> str:
        return f"{self.provider} said {self.status}: {self.detail}"


class RequestExhausted(JevError):
    """Every attempt within the deadline failed; `last` names the final failure.

    `attempts` is set when the retries ran out before the deadline, and the message then counts them;
    otherwise the deadline stopped it, and the message gives the seconds."""

    def __init__(self, timeout: float, last: str, *, timed_out: bool = False, attempts: int | None = None):
        self.timeout, self.last, self.timed_out, self.attempts = timeout, last, timed_out, attempts
        if attempts is not None and not timed_out:
            limit = f"{attempts} attempt{'s' if attempts != 1 else ''}"
        else:
            limit = f"{timeout:g}s"
        super().__init__(f"gave up after {limit} ({last})")

    def __reduce__(self):
        return _exhausted, (self.timeout, self.last, self.timed_out, self.attempts)


def _exhausted(timeout: float, last: str, timed_out: bool, attempts: int | None = None) -> RequestExhausted:
    return RequestExhausted(timeout, last, timed_out=timed_out, attempts=attempts)
