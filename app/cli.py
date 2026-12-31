"""Command-line entry points that can run before loading Bot settings."""

import argparse
import os
import re
import sys

from app.paths import COMMAND, INSTALLED, PROJECT, action_hint, require_home
from app.storage.data_files import DATA, check_data_format
from app.translations import system_language, translate

_VERSION = os.environ.get("TELECHANT_VERSION")
if _VERSION is None and INSTALLED and PROJECT.name.startswith("test-"):
    _VERSION = PROJECT.name
TEST_VERSION = _VERSION if (_VERSION or "").startswith("test-") else None


def version():
    if _VERSION is not None:
        return _VERSION
    # Read the version field in this project's [project] table on Python 3.10 too.
    metadata = (PROJECT / "pyproject.toml").read_text(encoding="utf-8")
    project = metadata.split("[project]\n", 1)[1].split("\n[", 1)[0]
    return re.search(r'^version\s*=\s*"([^"]+)"', project, re.M)[1]


def version_text(number, language):
    if number.startswith("test-"):
        return translate(language, "host_test_version", version=number)
    beta = re.fullmatch(r"(\d+\.\d+\.\d+)b(\d+)", number)
    if beta:
        return f"{beta[1]} beta {beta[2]}"
    return number


class BotArguments(argparse.ArgumentParser):
    def error(self, _message):
        # A misplaced token must not be echoed back as an unknown argument.
        super().error("Invalid arguments. Use --help for the supported options.")


def cli(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("watch", "setup", "install", "update", "report"):
        args[0] = "--" + args[0]

    if "--watch" in args:
        if args != ["--watch"]:
            raise SystemExit(f"{action_hint('watch')} is used on its own.")
        require_home()
        from app.setup.watch import main

        return main()
    if args[:1] == ["--install"]:
        from app.setup.setup_host import main

        return main(args[1:])

    parser = BotArguments(
        prog=COMMAND,
        description="Run TeleChant.",
        allow_abbrev=False,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--setup", action="store_true", help="choose the host language and ComfyUI"
    )
    mode.add_argument(
        "--report", action="store_true", help="print the latest installation summary"
    )
    mode.add_argument("--version", action="store_true", help="print the version")
    mode.add_argument(
        "--update", action="store_true", help="update an installed copy (also: update)"
    )
    parser.epilog = (
        f"Use {action_hint('watch')} on its own to view a running Bot. "
        "Set TELECHANT_TEXT=1 in the environment or .env to disable terminal animation."
    )
    options = parser.parse_args(args)
    if options.report:
        from app.setup.install_report import main

        return main(DATA)
    if options.version:
        print(version_text(version(), system_language()))
        return
    if options.update:
        from app.setup import releases

        if not INSTALLED:
            releases.configure_output()
            print(releases.message("update_checkout"))
            return
        from app.setup.update import main

        raise SystemExit(main())

    require_home()
    check_data_format(DATA)
    from app import main

    if options.setup:
        return main.setup_host()
    try:
        main.main()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
