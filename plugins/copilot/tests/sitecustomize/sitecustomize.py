"""Loaded by every child Python of the offline suite (offline.py puts this directory on PYTHONPATH): the network
guard, then the interpreter's own sitecustomize, which this file shadows."""
import os
import sys

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
try:
    import netguard
finally:
    sys.path.remove(_here)
netguard.install()

for _d in sys.path:
    _p = os.path.join(_d or os.getcwd(), "sitecustomize.py")
    if os.path.realpath(os.path.dirname(_p)) != os.path.realpath(_here) and os.path.isfile(_p):
        with open(_p) as _f:
            exec(compile(_f.read(), _p, "exec"), {"__name__": "sitecustomize", "__file__": _p})
        break
