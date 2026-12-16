"""Native Windows launcher. Also usable directly as a stdio MCP entrypoint."""
import runpy
import sys
from pathlib import Path


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    if sys.platform == "win32":
        try:
            from amem import win_private  # noqa: F401
        except OSError as exc:
            raise SystemExit(str(exc)) from exc
    modules = {"hot": "amem.hot_context", "maintenance": "amem.maintenance",
               "autosync": "amem.autosync"}
    target = "amem"
    if sys.argv[1:2] and sys.argv[1] in modules:
        target = modules[sys.argv.pop(1)]
        if target != "amem.hot_context" and len(sys.argv) > 1:
            raise SystemExit("Scheduled commands accept no arguments")
    runpy.run_module(target, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
