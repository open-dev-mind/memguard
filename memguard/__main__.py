"""`python -m memguard` entry point."""

import sys


def main() -> None:
    # Hooks run on every tool call, so they skip the CLI framework: importing
    # click and the full command tree costs more than the hook's own work.
    if len(sys.argv) > 2 and sys.argv[1] == "hook":
        from memguard.hooks import fast_args, run_hook  # noqa: PLC0415

        parsed = fast_args(sys.argv[2:])
        if parsed is not None:
            from memguard.config import load_dotenv  # noqa: PLC0415

            load_dotenv()
            sys.exit(run_hook(*parsed))
    from memguard.cli import cli  # noqa: PLC0415

    cli()


if __name__ == "__main__":
    main()
