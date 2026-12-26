import sys

if getattr(sys, "implementation", None) and sys.implementation.name != "micropython":
    import importlib.util
    import os as _os
    import sysconfig as _sysconfig

    _spec = importlib.util.spec_from_file_location(
        __name__, _os.path.join(_sysconfig.get_paths()["stdlib"], "threading.py")
    )
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[__name__] = _mod
    _spec.loader.exec_module(_mod)
else:
    import _thread

    class Thread:
        def __init__(self, target, args=(), daemon=True):
            self.target = target
            self.args = args
            self.daemon = daemon

        def start(self):
            _thread.start_new_thread(self.target, self.args)

        def is_alive(self):
            return True
