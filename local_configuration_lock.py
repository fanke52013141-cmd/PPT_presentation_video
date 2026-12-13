"""Serialize this application's local configuration reads and mutations."""

from functools import wraps
from threading import RLock


configuration_lock = RLock()


def synchronized_configuration(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with configuration_lock:
            return function(*args, **kwargs)
    return locked
