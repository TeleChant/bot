"""A polling thread can make just its network waits interruptible."""

from contextvars import ContextVar

interrupt = ContextVar("interrupt_network_wait", default=None)
