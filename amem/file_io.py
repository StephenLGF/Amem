"""Open a single non-redirected file in binary mode, including on Windows."""
import os


def open_regular(path, *, append=False):
    if os.name == "nt":
        from amem.win_private import open_file
        return open_file(path, append=append)
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY if append else os.O_RDONLY
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
