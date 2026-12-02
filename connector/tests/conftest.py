"""
Make the connector's unit tests runnable without a Frappe bench.

Every test here patches `<module>.frappe` with a MagicMock, so the tests only
need `import frappe` to succeed. On a bench the real Frappe is importable and
this file does nothing. Elsewhere it registers a small stand-in module with
the few names the connector reads at import time.
"""

import datetime
import sys
import types
from unittest.mock import MagicMock

try:  # pragma: no cover - real Frappe wins when installed
    import frappe  # noqa: F401
except ImportError:
    def _module(name):
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        return mod

    frappe = _module("frappe")
    model = _module("frappe.model")
    document = _module("frappe.model.document")
    utils = _module("frappe.utils")
    background_jobs = _module("frappe.utils.background_jobs")

    frappe.model = model
    model.document = document
    frappe.utils = utils
    utils.background_jobs = background_jobs

    class Document:
        def __init__(self, *args, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

        def get(self, key, default=None):
            return getattr(self, key, default)

    document.Document = Document

    def whitelist(*args, **kwargs):
        # Used both as @frappe.whitelist and @frappe.whitelist(allow_guest=...).
        if len(args) == 1 and callable(args[0]) and not kwargs:
            return args[0]
        return lambda fn: fn

    frappe.whitelist = whitelist

    class ValidationError(Exception):
        pass

    class PermissionError(Exception):  # noqa: A001 - mirrors frappe's name
        pass

    class DoesNotExistError(ValidationError):
        pass

    class DuplicateEntryError(Exception):
        pass

    frappe.ValidationError = ValidationError
    frappe.PermissionError = PermissionError
    frappe.DoesNotExistError = DoesNotExistError
    frappe.DuplicateEntryError = DuplicateEntryError

    def now_datetime():
        return datetime.datetime.now()

    def get_datetime(value=None):
        if value is None:
            return now_datetime()
        if isinstance(value, datetime.datetime):
            return value
        return datetime.datetime.fromisoformat(str(value))

    def add_to_date(date, days=0, hours=0, minutes=0, seconds=0, as_datetime=True, **_):
        base = get_datetime(date)
        return base + datetime.timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)

    def getdate(value=None):
        if value is None:
            return datetime.date.today()
        if isinstance(value, datetime.datetime):
            return value.date()
        if isinstance(value, datetime.date):
            return value
        return datetime.date.fromisoformat(str(value)[:10])

    def nowdate():
        return datetime.date.today().isoformat()

    def add_days(date, days):
        return getdate(date) + datetime.timedelta(days=int(days))

    def cstr(value, encoding="utf-8"):
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode(encoding)
        return str(value)

    def flt(value, precision=None):
        try:
            number = float(value or 0)
        except (TypeError, ValueError):
            number = 0.0
        return round(number, precision) if precision is not None else number

    def cint(value, default=0):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default

    utils.now_datetime = now_datetime
    utils.get_datetime = get_datetime
    utils.add_to_date = add_to_date
    utils.getdate = getdate
    utils.nowdate = nowdate
    utils.add_days = add_days
    utils.cstr = cstr
    utils.flt = flt
    utils.cint = cint

    background_jobs.is_job_enqueued = lambda *a, **k: False

    # Anything else touched at runtime (db, logger, enqueue, ...) is a mock;
    # tests replace `<module>.frappe` before exercising real behaviour.
    _fallback = MagicMock(name="frappe")

    def __getattr__(name):
        # Tooling (pytest, inspect, mock) probes modules for these; answer honestly.
        if name.startswith("_") or name.startswith("pytest"):
            raise AttributeError(name)
        return getattr(_fallback, name)

    frappe.__getattr__ = __getattr__
