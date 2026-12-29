"""Run tests the same way, whatever Python environment starts them."""

import os
from unittest.mock import patch


def without_environment():
    """Hide the active environment, which the Bot uses if ComfyUI has none itself."""
    names = ("VIRTUAL_ENV", "CONDA_PREFIX")
    kept = {key: value for key, value in os.environ.items() if key not in names}
    return patch.dict(os.environ, kept, clear=True)
