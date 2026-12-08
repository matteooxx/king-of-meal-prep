"""Errors whose text is written for the person using the app."""
from __future__ import annotations


class UserMessage:
    """Mixin for domain errors that carry a message authored for the user.

    Routes return ``exc.message`` and nothing else. The text of any other
    exception - an ``OSError`` carrying a filesystem path, a network error
    carrying a URL - is logged and replaced by a fixed sentence, so only
    wording chosen in this codebase can reach a response.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
