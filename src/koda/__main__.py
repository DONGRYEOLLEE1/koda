def main() -> int:
    """The entry point. The libraries take their time to load, most of all at the first start, and Ctrl+C is no error then either."""
    try:
        from .cli import main
        return main()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
