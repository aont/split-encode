"""Compatibility wrapper for :mod:`split_encode.cli`."""

from split_encode.cli import main as _main


def main() -> None:
    """Entry point that forwards to :func:`split_encode.cli.main`."""
    _main()


if __name__ == "__main__":
    main()
