from django.core.exceptions import ValidationError

__all__ = ('AbortScript', 'ValidationError')


class AbortScript(Exception):
    """
    Raised inside run() to end a Script early.

    The exception carries a message that explains the stop.
    """
