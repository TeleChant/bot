"""Define exceptions shared by Telegram request and transport code."""


class RequestNotSent(OSError):
    """The connection failed before any part of the HTTP request was sent."""


class PollInterrupted(Exception):
    """An upload outage requires a new Telegram poll."""
