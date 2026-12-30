import os
import sys


def main() -> int:
    """The entry point. The libraries take their time to load, most of all at the first start, and Ctrl+C is no error then either."""
    from .textfile import tame
    from .words import phrase

    def say(text: str) -> int:
        print(tame(text), file=sys.stderr)
        return 2

    try:
        os.getcwd()         # rich wants to know it while it is loaded
    except OSError as e:
        return say(phrase("start.no_current_folder", why=e))
    try:
        from .cli import main
        return main()
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        path = os.environ.get("PYTHONPATH")
        if path and isinstance(e, ImportError):         # a package of the user's own that is called mcp or email stands in front of the one koda needs
            return say(phrase("start.python_path", why=e, path=path))
        from .broke import told
        return say(told(e))


if __name__ == "__main__":
    raise SystemExit(main())
