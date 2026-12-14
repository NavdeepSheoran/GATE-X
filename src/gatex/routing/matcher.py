"""Method and longest segment-boundary path prefix route matcher."""

from gatex.models.domain import ConfigSnapshot, Route


def _normalize_prefix(prefix: str) -> str:
    if prefix != "/" and prefix.endswith("/"):
        return prefix.rstrip("/")
    return prefix


def matches_segment_prefix(path: str, prefix: str) -> bool:
    """Return True if path matches prefix on a segment boundary."""
    norm_prefix = _normalize_prefix(prefix)
    if norm_prefix == "/":
        return path.startswith("/")
    if path == norm_prefix:
        return True
    return path.startswith(norm_prefix + "/")


def match_route(
    snapshot: ConfigSnapshot,
    method: str,
    path: str,
) -> Route | None:
    """Find the enabled route with matching method and longest segment-boundary prefix."""
    upper_method = method.upper()
    candidates: list[Route] = []

    for route in snapshot.routes.values():
        if not route.enabled:
            continue
        service = snapshot.services.get(route.service_id)
        if service is None or not service.enabled:
            continue
        route_methods = {m.upper() for m in route.methods}
        if (
            "ANY" not in route_methods
            and "*" not in route_methods
            and upper_method not in route_methods
        ):
            continue
        if matches_segment_prefix(path, route.path_prefix):
            candidates.append(route)

    if not candidates:
        return None

    return max(candidates, key=lambda r: len(_normalize_prefix(r.path_prefix)))

