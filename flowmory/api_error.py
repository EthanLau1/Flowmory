"""Error contract shared by the HTTP transport and local services."""

from http import HTTPStatus
from typing import Any


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, code: str, message: str, detail: Any = None):
        super().__init__(message)
        self.status, self.code, self.detail = status, code, detail
