"""Sub-ASGI application mounting: prefix validation, matching, and scope rewriting."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from lettia.core.asgi import ASGIApp, Scope

_PREFIX_SAFE = "/!$&'()+,;=:@-._~%"


@dataclass(frozen=True, slots=True)
class MountSpec:
    """A registered sub-ASGI mount before ``App.build()``."""

    prefix: str
    app: ASGIApp


@dataclass(frozen=True, slots=True)
class MountedASGI:
    """A compiled sub-ASGI mount ready for request-time prefix matching."""

    prefix: str
    prefix_bytes: bytes
    app: ASGIApp


def _has_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def normalize_mount_prefix(prefix: str) -> str:
    """Validate and normalize a ``mount_asgi`` prefix.

    ``"/"`` is accepted as a root fallback and normalized to ``""``. Any other
    prefix must start with ``"/"``, must not end with ``"/"``, and must not
    contain query, fragment, wildcard, brace, or control characters.
    """
    if not prefix.startswith("/"):
        raise ValueError(f"invalid mount prefix {prefix!r}: it must start with '/'")
    if _has_control(prefix) or any(ch in prefix for ch in "?#*{}"):
        raise ValueError(
            f"invalid mount prefix {prefix!r}: it must be a plain path without "
            "query, fragment, control characters, '*' or braces"
        )
    if prefix == "/":
        return ""
    if prefix.endswith("/"):
        raise ValueError(
            f"invalid mount prefix {prefix!r}: "
            "it must not end with '/' unless it is '/'"
        )
    return prefix


def encode_prefix(prefix: str) -> bytes:
    """Encode a normalized static prefix to match percent-encoded ``raw_path``."""
    return quote(prefix, safe=_PREFIX_SAFE).encode("ascii") if prefix else b""


def compile_mounts(
    specs: Sequence[MountSpec],
) -> tuple[tuple[MountedASGI, ...], list[str]]:
    """Validate mount specs, detect duplicates, and sort longest-prefix first."""
    seen: set[str] = set()
    compiled: list[MountedASGI] = []
    problems: list[str] = []
    for spec in specs:
        try:
            normalized = normalize_mount_prefix(spec.prefix)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if normalized in seen:
            display = normalized or "/"
            problems.append(f"mount_asgi prefix {display!r} is already registered")
            continue
        seen.add(normalized)
        compiled.append(MountedASGI(normalized, encode_prefix(normalized), spec.app))
    compiled.sort(key=lambda item: len(item.prefix_bytes), reverse=True)
    return tuple(compiled), problems


def strip_raw_prefix(raw_path: bytes, prefix_bytes: bytes) -> bytes:
    """Strip a static prefix from ``raw_path`` at a segment boundary."""
    if not prefix_bytes:
        return raw_path
    if raw_path == prefix_bytes:
        return b"/"
    n = len(prefix_bytes)
    if raw_path.startswith(prefix_bytes) and raw_path[n : n + 1] == b"/":
        return raw_path[n:]
    return raw_path


def strip_path_prefix(path: str, prefix: str) -> str:
    """Strip a static prefix from decoded ``path`` at a segment boundary."""
    if not prefix:
        return path or "/"
    if path == prefix:
        return "/"
    n = len(prefix)
    if path.startswith(prefix) and path[n : n + 1] == "/":
        return path[n:]
    return path or "/"


def match_mount(
    mounts: Sequence[MountedASGI], route_raw_path: bytes
) -> MountedASGI | None:
    """Return the most specific mounted sub-ASGI app matching ``route_raw_path``."""
    if not route_raw_path.startswith(b"/"):
        return None
    for mount in mounts:
        prefix = mount.prefix_bytes
        if not prefix:
            return mount
        n = len(prefix)
        if route_raw_path == prefix or (
            route_raw_path.startswith(prefix) and route_raw_path[n : n + 1] == b"/"
        ):
            return mount
    return None


def rewrite_mount_scope(
    scope: Scope, mount: MountedASGI, route_raw_path: bytes
) -> dict[str, Any]:
    """Build a child ASGI 3.0 scope with rewritten root_path, path, and raw_path."""
    raw_parent_root = str(scope.get("root_path", ""))
    parent_root = raw_parent_root.rstrip("/")
    child_root = f"{parent_root}{mount.prefix}"

    raw_remainder = route_raw_path[len(mount.prefix_bytes) :]
    child_raw_path = raw_remainder if raw_remainder else b"/"

    decoded_path = str(scope.get("path", "/"))
    stripped_parent = strip_path_prefix(decoded_path, parent_root)
    child_path = strip_path_prefix(stripped_parent, mount.prefix)

    return {
        **scope,
        "root_path": child_root,
        "path": child_path,
        "raw_path": child_raw_path,
    }
