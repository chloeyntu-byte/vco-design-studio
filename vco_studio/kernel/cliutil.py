"""Shared by the command line modules: exit codes of the tool contract, the invalid-request error, argument types.

The codes are described in vco_studio/cli.py. A command module takes them from here, not from cli.py.
"""
import argparse
import math

EXIT_OK, EXIT_ERROR, EXIT_INVALID, EXIT_CANCELLED = 0, 1, 2, 3
EXIT_TIMEOUT = EXIT_ERROR           # contract v1.5: a solver timeout is a failure
EXIT_INTERRUPTED = EXIT_CANCELLED   # contract v1.5: Ctrl-C cancels like SIGTERM
EXIT_MEASURE_FAILED = EXIT_ERROR      # contract v1.5: a failed measurement is a failure; 3 means cancelled
COMMAND_WRAPPER_ENV = 'VCO_COMMAND_WRAPPER'


class InvalidRequest(ValueError):
    pass


def _positive_float(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError('not a number: %r' % text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError('must be a finite positive number: %r' % text)
    return value


def _finite_float(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError('not a number: %r' % text)
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError('must be finite: %r' % text)
    return value


def _fraction(text):
    value = _positive_float(text)
    if value >= 1:
        raise argparse.ArgumentTypeError('relative tolerance must be in (0, 1): %r' % text)
    return value
