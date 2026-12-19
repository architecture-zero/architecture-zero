"""What az_core takes from the backend that installs it.

The modules in this package came here byte for byte from the backends that
shared them (1.0.0), and most of them import their host's own modules by
name: its logger, its metrics, its alerting, its settings, its database.
Those host modules differ from one backend to the next, so the names below
are a contract: a backend that pins az_core offers every one of them.

check() imports each name and raises once, naming every one that is missing,
so a backend that lacks one fails at boot instead of in the code path that
needs it weeks later. A backend calls it at startup and in its own tests. This
package's tests keep HOST exact: every `app` import in its modules is listed,
and nothing is listed that no module uses.
"""

import importlib

# module -> the names az_core reads from it (an empty tuple: the module is
# imported for what importing it does, e.g. registering every table).
HOST = {
    "app.alerting": ("DISK_ALERT_THRESHOLD_PCT", "fire", "get_config"),
    "app.audit": (),
    "app.config": ("instance_name",),
    "app.db": ("Base", "engine"),
    "app.env_flags": ("flag",),
    "app.logger": ("log", "log_error"),
    "app.metrics": ("increment",),
    "app.models": (),
    "app.providers": ("_anthropic_headers", "get_provider_config"),
    "app.runtime_config": ("_DATA_DIR",),
    "app.state_store": ("get", "put", "put_if_absent", "update"),
}

# Names a module reads only behind hasattr(): some backends offer them, some
# do not, and the module works either way. Listed so the contract is whole;
# check() does not require them. The package's tests hold that each one is
# read behind its guard.
OPTIONAL = {
    # restore_flag writes a security_events row where the backend's audit
    # module has the writer; elsewhere its log line is the record.
    "app.audit": ("record_security_event",),
}


def missing(host=None) -> list:
    """Every contract entry this process cannot resolve, as 'module.name'
    (or 'module (the import error)' when the module itself will not import).
    Empty when the contract is met."""
    out = []
    for module, names in (HOST if host is None else host).items():
        try:
            mod = importlib.import_module(module)
        except Exception as exc:  # noqa: BLE001 - every failure is reported, none hidden
            out.append(f"{module} ({type(exc).__name__}: {exc})")
            continue
        out.extend(f"{module}.{name}" for name in names if not hasattr(mod, name))
    return out


def check() -> None:
    """Raise RuntimeError naming each missing entry; return None when met."""
    gone = missing()
    if gone:
        raise RuntimeError(
            "az_core's host contract is not met (az_core/host_contract.py): "
            + ", ".join(gone))
