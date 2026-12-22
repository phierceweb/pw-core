"""Exception raised by the OpenRouter client."""

from pw_foundation.exceptions import ClientError


class OpenRouterError(ClientError):
    """OpenRouter API call failed."""


OpenRouterError.__module__ = "pw_core.clients.openrouter"  # public path for tracebacks and pickles
