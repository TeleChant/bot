"""Win32 console modes and Unicode input records."""

import ctypes
from ctypes import wintypes

# Win32 structures use fixed-width fields, including when exercised by a POSIX test.
WORD = ctypes.c_uint16
DWORD = ctypes.c_uint32
BOOL = ctypes.c_int32


class KeyCharacter(ctypes.Union):
    _fields_ = [("UnicodeChar", WORD), ("AsciiChar", ctypes.c_char)]


class KEY_EVENT_RECORD(ctypes.Structure):
    _fields_ = [
        ("bKeyDown", BOOL),
        ("wRepeatCount", WORD),
        ("wVirtualKeyCode", WORD),
        ("wVirtualScanCode", WORD),
        ("uChar", KeyCharacter),
        ("dwControlKeyState", DWORD),
    ]


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_int16), ("Y", ctypes.c_int16)]


class MOUSE_EVENT_RECORD(ctypes.Structure):
    _fields_ = [
        ("dwMousePosition", COORD),
        ("dwButtonState", DWORD),
        ("dwControlKeyState", DWORD),
        ("dwEventFlags", DWORD),
    ]


class WINDOW_BUFFER_SIZE_RECORD(ctypes.Structure):
    _fields_ = [("dwSize", COORD)]


class MENU_EVENT_RECORD(ctypes.Structure):
    _fields_ = [("dwCommandId", DWORD)]


class FOCUS_EVENT_RECORD(ctypes.Structure):
    _fields_ = [("bSetFocus", BOOL)]


class InputEvent(ctypes.Union):
    _fields_ = [
        ("KeyEvent", KEY_EVENT_RECORD),
        ("MouseEvent", MOUSE_EVENT_RECORD),
        ("WindowBufferSizeEvent", WINDOW_BUFFER_SIZE_RECORD),
        ("MenuEvent", MENU_EVENT_RECORD),
        ("FocusEvent", FOCUS_EVENT_RECORD),
    ]


class INPUT_RECORD(ctypes.Structure):
    _fields_ = [("EventType", WORD), ("Event", InputEvent)]


KEY_EVENT = 0x0001
VK_MENU = 0x12
ARROWS = {0x25: "\033[D", 0x26: "\033[A", 0x27: "\033[C", 0x28: "\033[B"}


def console_handle(stream):
    import msvcrt

    return ctypes.windll.kernel32, msvcrt.get_osfhandle(stream.fileno())


def console_mode(stream):
    console, handle = console_handle(stream)
    mode = wintypes.DWORD()
    console.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    console.GetConsoleMode.restype = wintypes.BOOL
    console.SetConsoleMode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    console.SetConsoleMode.restype = wintypes.BOOL
    if not console.GetConsoleMode(handle, ctypes.byref(mode)):
        raise OSError("GetConsoleMode")
    return console, handle, mode.value


class ConsoleInput:
    def __init__(self, stream):
        self.console, self.handle = console_handle(stream)
        self.console.GetNumberOfConsoleInputEvents.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(DWORD),
        )
        self.console.GetNumberOfConsoleInputEvents.restype = wintypes.BOOL
        self.console.ReadConsoleInputW.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(INPUT_RECORD),
            DWORD,
            ctypes.POINTER(DWORD),
        )
        self.console.ReadConsoleInputW.restype = wintypes.BOOL
        self.console.FlushConsoleInputBuffer.argtypes = (wintypes.HANDLE,)
        self.console.FlushConsoleInputBuffer.restype = wintypes.BOOL

    def events(self):
        count = DWORD()
        if not self.console.GetNumberOfConsoleInputEvents(
            self.handle, ctypes.byref(count)
        ):
            raise OSError("GetNumberOfConsoleInputEvents")
        if not count.value:
            return ()
        capacity = min(count.value, 256)
        records = (INPUT_RECORD * capacity)()
        if not self.console.ReadConsoleInputW(
            self.handle, records, capacity, ctypes.byref(count)
        ):
            raise OSError("ReadConsoleInputW")
        return records[: count.value]

    def read(self):
        keys = []
        for record in self.events():
            if record.EventType != KEY_EVENT:
                continue
            key = record.Event.KeyEvent
            char = key.uChar.UnicodeChar
            if key.bKeyDown:
                text = chr(char) if char else ARROWS.get(key.wVirtualKeyCode)
                if text:
                    keys.extend([text] * key.wRepeatCount)
            elif key.wVirtualKeyCode == VK_MENU and char:
                keys.append(chr(char))
        return keys

    def drop(self):
        if not self.console.FlushConsoleInputBuffer(self.handle):
            raise OSError("FlushConsoleInputBuffer")


def cancel_console_write(thread_id):
    """Interrupt synchronous I/O on the terminal's own writer thread."""
    console = ctypes.windll.kernel32
    console.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    console.OpenThread.restype = wintypes.HANDLE
    console.CancelSynchronousIo.argtypes = (wintypes.HANDLE,)
    console.CancelSynchronousIo.restype = wintypes.BOOL
    console.CloseHandle.argtypes = (wintypes.HANDLE,)
    console.CloseHandle.restype = wintypes.BOOL
    handle = console.OpenThread(0x0001, False, thread_id)  # THREAD_TERMINATE
    if handle:
        try:
            console.CancelSynchronousIo(handle)
        finally:
            console.CloseHandle(handle)
