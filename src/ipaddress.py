import sys

if getattr(sys, "implementation", None) and sys.implementation.name != "micropython":
    import importlib.util
    import os as _os
    import sysconfig as _sysconfig

    _spec = importlib.util.spec_from_file_location(
        __name__, _os.path.join(_sysconfig.get_paths()["stdlib"], "ipaddress.py")
    )
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[__name__] = _mod
    _spec.loader.exec_module(_mod)
else:

    class IPv4Address:
        def __init__(self, address):
            self.address = str(address).strip()

        @property
        def is_loopback(self):
            return self.address.startswith("127.") or self.address == "::1"

    class IPv6Address:
        def __init__(self, address):
            self.address = str(address).strip()

        @property
        def is_loopback(self):
            return self.address == "::1" or self.address.startswith("0:0:0:0:0:0:0:1")

    def ip_address(address):
        addr_str = str(address)
        if ":" in addr_str:
            return IPv6Address(address)
        parts = addr_str.split(".")
        if len(parts) == 4:
            try:
                if all(0 <= int(p) <= 255 for p in parts):
                    return IPv4Address(address)
            except ValueError:
                pass
        raise ValueError(f"{address} does not appear to be an IPv4 or IPv6 address")
