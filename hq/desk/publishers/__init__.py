"""Publishers register themselves here; the executor asks for one by the name stored on the account (desk_accounts.publisher)."""

import importlib

from .base import Attempt, PreSendError, ProviderUnknown, Publisher, Result, get, names, register, secret, slug  # noqa: F401

for _mod in ("instagram", "x", "buffer", "metricool", "manual"):
    try:
        importlib.import_module(f"{__name__}.{_mod}")
    except ModuleNotFoundError as e:   # a publisher not written yet is simply not available
        if e.name != f"{__name__}.{_mod}":
            raise
