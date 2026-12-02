"""Common base exception for user-facing errors."""
from __future__ import annotations


class LokingualError(Exception):
    """Error with a message meant for the user."""


CREDENTIALS_IN_URL_MSG = "Do not put credentials in the URL – use the API key (lokingual key set NAME)"
