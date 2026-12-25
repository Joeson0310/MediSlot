"""Tiny cache-backed fixed-window rate limiter (no external dependency)."""
from django.core.cache import cache


def hit(key, limit, window_seconds):
    """Count a hit for ``key``. Returns True while within ``limit``."""
    full_key = f"rl:{key}"
    cache.add(full_key, 0, timeout=window_seconds)
    try:
        count = cache.incr(full_key)
    except ValueError:  # key expired between add and incr
        cache.set(full_key, 1, timeout=window_seconds)
        count = 1
    return count <= limit


def blocked(key, limit, window_seconds):
    """Return True if the key has already reached ``limit`` (does not count)."""
    return (cache.get(f"rl:{key}") or 0) >= limit


def clear(key):
    cache.delete(f"rl:{key}")


def client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")
