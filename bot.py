import os
import sys

if __name__ == "__main__":
    if sys.argv[1:] in (["--watch"], ["watch"]) or os.path.isabs(
        os.environ.get("TELECHANT_HOME", "")
    ):
        sys.dont_write_bytecode = True
    from app.cli import cli

    cli()
