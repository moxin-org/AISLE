"""The gateway's limits and policy identifiers cover everything that decides a
command (THR-4, THR-8): two gateways that would decide differently never
record the same identity.

Evidence kind: unit."""

from __future__ import annotations

from dataclasses import fields, replace

import pytest

from aisle.harness.actuation_gateway import AuditStream, limits_identity, policy_identity
from aisle.harness.gateway_wire import LiveGateway, mint_capability
from aisle.nodes.budget_guard import GuardLimits, load_limits

pytestmark = pytest.mark.unit

LIMITS = load_limits("franka")


def identifiers(limits=LIMITS, **settings):
    gateway = LiveGateway(mint_capability("fixture"), limits, AuditStream()).gateway
    for name, value in settings.items():
        setattr(gateway, name, value)
    return gateway.limits_hash, gateway.policy_hash


def changed(value):
    if isinstance(value, tuple):
        return tuple(0.95 * v + 0.01 for v in value)
    if isinstance(value, str):
        return value + "-other"
    return value + 1 if isinstance(value, int) else 0.95 * value + 0.01


@pytest.mark.parametrize("name", [f.name for f in fields(GuardLimits)])
def test_changing_any_limit_changes_the_limits_identifier(name):
    """THR-8: every field of the limits the guard enforces is bound, not only
    the minimum joint positions."""
    other = replace(LIMITS, **{name: changed(getattr(LIMITS, name))})
    assert limits_identity(other) != limits_identity(LIMITS)
    assert identifiers(other)[0] != identifiers()[0]


def test_equal_limits_have_the_same_identifier():
    """CON-5: the identifier is a function of the values alone."""
    assert limits_identity(replace(LIMITS)) == limits_identity(LIMITS)
    assert identifiers() == identifiers()


def test_the_policy_identifier_covers_the_staleness_window():
    """THR-8: the window inside which a stamped command is accepted decides
    commands too."""
    assert policy_identity(200_000_000) != policy_identity(100_000_000)
    assert policy_identity(200_000_000) == policy_identity(200_000_000)


def test_the_capability_carries_the_complete_identifiers():
    """THR-4: the capability every command is signed under carries both identifiers."""
    gateway = LiveGateway(mint_capability("fixture"), LIMITS, AuditStream()).gateway
    assert gateway.capability.limits_hash == limits_identity(LIMITS)
    assert gateway.capability.policy_hash == policy_identity(gateway.max_stamp_age_ns)
