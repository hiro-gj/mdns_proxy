import sys

if getattr(sys, "implementation", None) and sys.implementation.name != "micropython":
    import importlib.util
    import os as _os
    import sysconfig as _sysconfig

    _spec = importlib.util.spec_from_file_location(
        __name__, _os.path.join(_sysconfig.get_paths()["stdlib"], "subprocess.py")
    )
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[__name__] = _mod
    _spec.loader.exec_module(_mod)
else:
    STDOUT = -2
    DEVNULL = -3

    def check_output(*args, **kwargs):
        raise NotImplementedError("subprocess is not available on Pico")
