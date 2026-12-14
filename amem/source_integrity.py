"""Fail with a clear message before importing code left in a Git conflict."""
from __future__ import annotations

import re
import sys
from pathlib import Path

MARKER = re.compile(rb"^(?:<{7}(?:[ \t]|$)|>{7}(?:[ \t]|$)|\|{7}(?:[ \t]|$)|={7}[ \t]*$)", re.M)


def unresolved_sources(root: Path) -> list[str]:
    return [
        str(path.relative_to(root))
        for path in sorted(root.rglob("*.py"))
        if not path.is_symlink() and MARKER.search(path.read_bytes())
    ]


def assert_clean_code() -> None:
    found = unresolved_sources(Path(__file__).resolve().parent)
    if found:
        raise RuntimeError("AMem 源码存在未解决的 Git 合并冲突："
                           + "、".join(found) + "。请先修复冲突再运行。")


def main() -> int:
    try:
        assert_clean_code()
    except (OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
