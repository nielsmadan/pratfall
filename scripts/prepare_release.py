import re
import sys
from pathlib import Path

VERSION_PATTERN = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
EXPECTED_ARGUMENT_COUNT = 2


def main(argv: list[str] | None = None) -> None:
    args = sys.argv if argv is None else argv
    if len(args) != EXPECTED_ARGUMENT_COUNT:
        raise SystemExit("usage: prepare_release.py VERSION")
    version = args[1]
    if not VERSION_PATTERN.fullmatch(version):
        raise SystemExit(f"Invalid release version: {version!r}")
    path = Path("pyproject.toml")
    content, count = re.subn(
        r'^version = "[^"]+"$',
        lambda _: f'version = "{version}"',
        path.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    if count != 1:
        raise SystemExit("Expected one project version in pyproject.toml.")
    path.write_text(content, encoding="utf-8")


if __name__ == "__main__":
    main()
