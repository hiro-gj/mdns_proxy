import sys

if getattr(sys, "implementation", None) and sys.implementation.name != "micropython":
    import importlib.util
    import os as _os
    import sysconfig as _sysconfig

    _spec = importlib.util.spec_from_file_location(
        __name__, _os.path.join(_sysconfig.get_paths()["stdlib"], "socketserver.py")
    )
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[__name__] = _mod
    _spec.loader.exec_module(_mod)
else:

    class ThreadingMixIn:
        pass

    class TCPServer:
        def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True):
            self.server_address = server_address
            self.RequestHandlerClass = RequestHandlerClass
