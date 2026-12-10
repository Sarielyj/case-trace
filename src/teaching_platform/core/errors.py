from __future__ import annotations


class PlatformError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        side_effect_state: str = "not_started",
        retry_policy: str = "after_fix",
        details: list[dict[str, str | None]] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.side_effect_state = side_effect_state
        self.retry_policy = retry_policy
        self.details = details or []
