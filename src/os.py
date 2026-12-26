from uos import *  # noqa: F401,F403
import uos

name = "posix"


class DummyPath:
    def join(self, *args):
        filtered = [a for a in args if a is not None and a != ""]
        if not filtered:
            return ""
        return "/".join(filtered).replace("//", "/")

    def dirname(self, p):
        parts = p.rstrip("/").split("/")
        if len(parts) <= 1:
            return ""
        return "/".join(parts[:-1])

    def basename(self, p):
        parts = p.rstrip("/").split("/")
        return parts[-1] if parts else ""

    def exists(self, p):
        try:
            uos.stat(p)
            return True
        except Exception:
            return False

    def abspath(self, p):
        return p


path = DummyPath()


def makedirs(target_path, exist_ok=False):
    parts = target_path.strip("/").split("/")
    curr = ""
    for p in parts:
        if not p:
            continue
        curr += "/" + p
        try:
            uos.mkdir(curr)
        except Exception:
            if not exist_ok and not path.exists(curr):
                raise
