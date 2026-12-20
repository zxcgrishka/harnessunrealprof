"""Comparison policy for measured geometry, never applied to counts or schema limits."""
import math


def exceeds(value, bound):
    # Allow accumulated arithmetic noise (e.g. centimeters -> scale -> cm).
    return value > bound and not math.isclose(value, bound, rel_tol=1e-12, abs_tol=1e-8)


def outside(value, lower=None, upper=None):
    return ((lower is not None and exceeds(lower, value))
            or (upper is not None and exceeds(value, upper)))


def angular_error(actual, expected):
    return abs((actual - expected + 180) % 360 - 180)
