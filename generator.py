"""Compatibility wrapper for :mod:`split_encode.generator`."""

from split_encode.generator import main as _main


def main() -> int:
    """Entry point that forwards to :func:`split_encode.generator.main`."""
    return _main()


if __name__ == "__main__":
    raise SystemExit(main())
