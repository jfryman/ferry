"""Code-host errors that may clear without a change to the request."""

from math import isfinite


class AccessUnavailable(Exception):
    """The code host didn't say who may do this: nothing is queued."""


def cause(error):
    return error.__cause__ if isinstance(error, AccessUnavailable) else error


def rate_limited(error):
    error = cause(error)
    return getattr(error, "status", None) == 429 or getattr(error, "rate_limited", False)


def passing(error):
    error = cause(error)
    status = getattr(error, "status", None)
    return (getattr(error, "rate_limited", False) or isinstance(error, OSError)
            or (isinstance(status, int) and (status >= 500 or status in (408, 429))))


def retry_delay(error, now, attempts):
    """Honor either server deadline (the later if both apply), or back off from one minute."""
    headers = getattr(cause(error), "headers", {})
    delays = []
    for name, offset in (("retry-after", 0), ("x-ratelimit-reset", now), ("ratelimit-reset", now)):
        if name == "x-ratelimit-reset" and headers.get("x-ratelimit-remaining") != "0":
            continue
        try:
            delay = float(headers[name]) - offset
        except (KeyError, ValueError, TypeError):
            continue
        if isfinite(delay) and delay >= 0:
            delays.append(delay)
    return max(0.01, max(delays)) if delays else 60 * 2 ** min(attempts, 6)


def unpack(response):
    """Legacy/custom transports may omit the response headers."""
    status, body, *rest = response
    return status, body, {k.lower(): str(v) for k, v in (rest[0].items() if rest else ())}
