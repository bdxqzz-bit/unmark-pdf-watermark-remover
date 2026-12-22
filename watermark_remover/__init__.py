"""Unmark — a text-safe PDF watermark remover."""

__version__ = "1.2.0"


class ToolError(Exception):
    """An error with a message that is safe to show to the user."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
