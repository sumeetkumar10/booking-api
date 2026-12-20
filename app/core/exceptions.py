"""Domain exceptions. Services raise these; the API layer maps them to HTTP responses."""


class DomainError(Exception):
    code: str = "error"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if code is not None:
            self.code = code


class NotFoundError(DomainError):
    code = "not_found"


class ConflictError(DomainError):
    code = "conflict"


class PermissionDeniedError(DomainError):
    code = "permission_denied"


class AuthenticationError(DomainError):
    code = "not_authenticated"


class RateLimitedError(DomainError):
    """Too many requests for a rate-limited action (HTTP 429)."""

    code = "rate_limited"

    def __init__(self, detail: str, *, retry_after: int, code: str | None = None) -> None:
        super().__init__(detail, code=code)
        self.retry_after = retry_after


class BusinessRuleError(DomainError):
    """Input that is well-formed but violates a business rule (HTTP 422)."""

    code = "business_rule_violation"
