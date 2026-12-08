"""Compatibility facade: ``silk_cocoon_recall.intercept_order``.

The canonical implementation lives in
:mod:`silk_cocoon_recall.cocoon_intercept_order`; this module re-exports its
public API for callers that import the feature under the shorter name.
"""

from silk_cocoon_recall.cocoon_intercept_order import *  # noqa: F401,F403
from silk_cocoon_recall.cocoon_intercept_order import (  # noqa: F401
    BanTimeWindow,
    InterceptBatchInput,
    InterceptOrder,
    InterceptOrderLine,
    InterceptOrderRequest,
    InterceptOrderStore,
    InterceptRules,
    ShipmentArrangement,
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
    "InterceptBatchInput",
    "InterceptRules",
    "InterceptOrderStore",
    "BanTimeWindow",
    "ShipmentArrangement",
    "build_intercept_order",
    "build_intercept_order_dict",
    "create_intercept_order",
    "generate_intercept_order",
    "make_intercept_order",
    "issue_intercept_order",
    "plan_batch_destinations",
    "resolve_batch_destinations",
]
