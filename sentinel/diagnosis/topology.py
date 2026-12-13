"""The shop's dependency graph: caller → callee.

Static, from the code (each service's *_URL settings and its use of Postgres
and Redis). Blame flows along these edges toward dependencies: if orders is
failing because payments is, the walk moves from orders to payments.
"""

from __future__ import annotations

DEPENDS_ON: dict[str, list[str]] = {
    "frontend": ["orders", "inventory"],
    "orders": ["inventory", "payments", "postgres"],
    "payments": ["postgres", "redis"],
    "inventory": ["postgres", "redis"],
    "postgres": [],
    "redis": [],
}
NODES = list(DEPENDS_ON)
APP_SERVICES = ["frontend", "orders", "payments", "inventory"]
INFRA = ["postgres", "redis"]


def depends_on(caller: str, callee: str) -> bool:
    """True if `caller` reaches `callee` through dependency edges (or is it)."""
    if caller == callee:
        return True
    seen, stack = set(), [caller]
    while stack:
        n = stack.pop()
        for m in DEPENDS_ON.get(n, []):
            if m == callee:
                return True
            if m not in seen:
                seen.add(m)
                stack.append(m)
    return False


def path(caller: str, callee: str) -> list[str] | None:
    """One dependency path caller → … → callee, for explanations."""
    if caller == callee:
        return [caller]
    prev, queue = {caller: None}, [caller]
    while queue:
        n = queue.pop(0)
        for m in DEPENDS_ON.get(n, []):
            if m not in prev:
                prev[m] = n
                if m == callee:
                    out = [m]
                    while prev[out[-1]] is not None:
                        out.append(prev[out[-1]])
                    return out[::-1]
                queue.append(m)
    return None
