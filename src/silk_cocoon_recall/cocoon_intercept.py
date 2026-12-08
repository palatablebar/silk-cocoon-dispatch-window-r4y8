"""Compatibility facade: ``silk_cocoon_recall.cocoon_intercept``.

Canonical implementation:
:mod:`silk_cocoon_recall.cocoon_intercept_order`.
"""

from silk_cocoon_recall.cocoon_intercept_order import *  # noqa: F401,F403
from silk_cocoon_recall.cocoon_intercept_order import (  # noqa: F401
    InterceptOrder,
    InterceptOrderLine,
    InterceptOrderRequest,
    InterceptOrderStore,
    build_intercept_order,
    build_intercept_order_dict,
    create_intercept_order,
    generate_intercept_order,
    issue_intercept_order,
    make_intercept_order,
    plan_batch_destinations,
    resolve_batch_destinations,
)

__all__ = [
    "InterceptOrder",
    "InterceptOrderLine",
    "InterceptOrderRequest",
    "InterceptOrderStore",
    "build_intercept_order",
    "build_intercept_order_dict",
    "create_intercept_order",
    "generate_intercept_order",
    "make_intercept_order",
    "issue_intercept_order",
    "plan_batch_destinations",
    "resolve_batch_destinations",
]
