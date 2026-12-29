"""Structured application errors, independent of the HTTP adapter."""

from ling.contracts.v1 import ErrorCode


class LingError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        status_code: int = 400,
        retriable: bool = False,
        detail: str | None = None,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retriable = retriable
        self.detail = detail
        self.field = field


def not_found(message: str = "资源不存在") -> LingError:
    return LingError(ErrorCode.not_found, message, status_code=404)
