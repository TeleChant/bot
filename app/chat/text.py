"""Text splitting for Telegram message limits."""


def split_text(text, limit):
    """Split at line breaks, counting UTF-16 units as Telegram does."""
    parts = []
    while text:
        end = used = 0
        for char in text:
            used += 2 if char > "\uffff" else 1
            if used > limit:
                break
            end += 1
        if end < len(text) and (line := text.rfind("\n", 0, end + 1)) > 0:
            parts.append(text[:line])
            text = text[line + 1 :]
        else:
            parts.append(text[:end])
            text = text[end:]
    return parts
