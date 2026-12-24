"""
Why a supplier could not do what was asked.
"""

from __future__ import annotations

from enum import StrEnum


class Code(StrEnum):
    """
    The `error.code` values of the JSON output.
    """

    NOT_CONFIGURED = "not_configured"
    INVALID_QUERY = "invalid_query"
    AUTH = "auth"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    # McMaster-Carr shows a part only to accounts that have subscribed to it.
    NOT_SUBSCRIBED = "not_subscribed"
    REJECTED = "rejected"
    RATE_LIMITED = "rate_limited"
    DAILY_QUOTA = "daily_quota"
    UNAVAILABLE = "unavailable"
    BAD_RESPONSE = "bad_response"
    # The answer to a change was lost, so it may have been made.
    UNCERTAIN = "uncertain"
    # The supplier has no such feature, or cuttape does not support it.
    UNSUPPORTED = "unsupported"
    # A safety rule of cuttape itself forbids the call.
    NOT_ALLOWED = "not_allowed"
    # The call counts, the token or an output file cannot be read or written here.
    LOCAL_STATE = "local_state"


class SupplierError(Exception):
    """
    A supplier could not answer. The message is shown to the user and holds no credentials.

    `retry_after_s` is None when nothing says when to try again.
    """

    def __init__(self, code: Code, message: str, retry_after_s: float | None = None) -> None:
        """
        `message` is shown to the user.
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s


class ConfigError(Exception):
    """
    The config file cannot be used.
    """
