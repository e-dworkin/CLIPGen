"""The technology module the generator draws with: laygo2_tech_<pdk>, chosen by name.

Every generator file reads the module through techlib.tech when it runs, so one call
to techlib.use(name), from a --tech option, switches all of them. There is no default
module: give --tech laygo2_tech_<pdk> or set LAYGO2_TECH. The module is imported on
first use. The generator uses only the module's public API (README, "Tech module
interface").
"""

import importlib
import os

# LAYGO2_TECH picks the module for every generator file and test (regress.sh --tech sets it); the module's parent
# folder must be on PYTHONPATH.
DEFAULT = os.environ.get("LAYGO2_TECH") or None


def use(name=None):
    """Switch to the tech module `name` (default LAYGO2_TECH) and return it."""
    global tech
    name = name or DEFAULT
    if not name:
        raise ModuleNotFoundError("no laygo2 tech module given: pass --tech laygo2_tech_<pdk> (or set LAYGO2_TECH) and "
                                  "put the folder that contains the module on PYTHONPATH (the laygo2_tech_skill builds it)")
    try:
        tech = importlib.import_module(name)
    except ModuleNotFoundError as e:
        if e.name != name:   # the module exists but something it imports does not
            raise
        raise ModuleNotFoundError(
            f"no laygo2 tech module {name!r}: pass --tech laygo2_tech_<pdk> (or set LAYGO2_TECH) and put the "
            f"folder that contains the module on PYTHONPATH", name=name) from None
    return tech


def __getattr__(attr):
    """techlib.tech before any use(): import the LAYGO2_TECH module then (PEP 562)."""
    if attr == "tech":
        return use()
    raise AttributeError(f"module {__name__!r} has no attribute {attr!r}")
