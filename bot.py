import sys

if __name__ == "__main__":
    if "--watch" in sys.argv[1:]:
        if sys.argv[1:] != ["--watch"]:
            raise SystemExit("--watch is used on its own.")
        sys.dont_write_bytecode = True
        from app.setup.watch import main
    elif sys.argv[1:2] == ["--install"]:
        del sys.argv[1]
        from app.setup.setup_host import main
    else:
        from app.main import cli as main
    main()
