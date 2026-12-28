"""Keep json.dumps safe on a free-threaded Python.

The C encoder of CPython 3.14 reads a dict or list without a lock. If another thread resizes it at that moment, the
whole process ends with a segmentation fault (B1735). Here the encoder gets a private copy: one copy() of one container
is atomic. json.dump and dumps(indent=...) use the Python encoder, which does not crash. With the interpreter lock on,
this module changes nothing.
"""
import json.encoder
import sys

_PLAIN = frozenset((str, int, float, bool, type(None)))


def copied(value):
    kind = type(value)
    if kind in _PLAIN:
        return value
    if kind is dict:
        return {key: item if type(item) in _PLAIN else copied(item) for key, item in value.copy().items()}
    if kind is list:
        return [item if type(item) in _PLAIN else copied(item) for item in value.copy()]
    if isinstance(value, dict):  # items() keeps the order of an OrderedDict
        return {key: copied(item) for key, item in list(value.items())}
    if isinstance(value, (list, tuple)):
        return [copied(item) for item in list(value)]
    return value


def guarded(make_encoder):
    def make(*args):
        encode = make_encoder(*args)

        def run(value, level):
            try:
                value = copied(value)
            except RecursionError:
                raise ValueError('Circular reference detected') from None
            return encode(value, level)
        return run
    return make


if not getattr(sys, '_is_gil_enabled', lambda: True)() and json.encoder.c_make_encoder:
    json.encoder.c_make_encoder = guarded(json.encoder.c_make_encoder)
