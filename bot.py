import sys

if __name__ == "__main__":
    if sys.argv[1:2] == ["--install"]:
        del sys.argv[1]
        from app.setup.setup_host import main
    else:
        from app.main import cli as main
    main()
