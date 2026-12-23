"""
Why a lookup returned no results.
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
    REJECTED = "rejected"
    RATE_LIMITED = "rate_limited"
    DAILY_QUOTA = "daily_quota"
    UNAVAILABLE = "unavailable"
    BAD_RESPONSE = "bad_response"
    # The call counts or the token cannot be read or saved on this machine.
    LOCAL_STATE = "local_state"


class DistributorError(Exception):
    """
    DigiKey could not answer. The message holds no credentials.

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
