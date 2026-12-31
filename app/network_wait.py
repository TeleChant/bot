"""A polling thread can make just its network waits interruptible."""

from contextvars import ContextVar

interrupt = ContextVar("interrupt_network_wait", default=None)


def wait_for_network(call, *args, **kwargs):
    if wait := interrupt.get():
        return wait(call, *args, **kwargs)
    return call(*args, **kwargs)
