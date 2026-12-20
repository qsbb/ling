"""Audience scopes independent of the stores that establish a grant."""

from ling.contracts.v1 import Visibility


def readable_visibilities(*, is_group: bool, cross_device_granted: bool) -> set[Visibility]:
    """Cross-device consent applies only to private conversations, never admin data."""
    if is_group:
        return {Visibility.group_scope, Visibility.public}
    base = {Visibility.subject_private, Visibility.window_private, Visibility.public}
    if cross_device_granted:
        base.add(Visibility.actor_private)
    return base
