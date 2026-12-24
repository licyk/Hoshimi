"""The public-name layer: what a caller sees for a model, and what a lane sends.

Every lane lists its models by **key** — the id its upstream answers to
(Qoder's ``dfmodel``, ``gmodel``).  A caller, however, is better served by
the name the station itself shows (``DeepSeek-Flash``, ``GLM-5.3``): the
Qoder client and magpie's plugin answer with that display name, and a
client that lists only ids (hanafubuki-agent's picker names each row by
``id``) would otherwise show the bare key.

This module is the one place that translates between the two:

* :func:`public_id` — the id a catalogue advertises for a lane's key;
* :func:`upstream_key` — the key a requested id (public id **or** raw key)
  maps to for that lane;
* :func:`listed` — the catalogue pairs with collisions resolved: a lane
  whose key is literally the name keeps the bare name, and a translated
  name colliding with it (or with another lane's) is published under
  ``provider/name``, as any shadowed id already was.

Providers keep the default (identity) unless they override
:meth:`~hoshimi.core.providers.base.Provider.public_model_id` and
:meth:`~hoshimi.core.providers.base.Provider.upstream_model_key`; the Qoder
lanes map to the listing's display name.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from hoshimi.core.providers.base import Provider


def public_id(provider: Provider, key: str) -> str:
    """The advertised id for the lane's model ``key``."""
    return provider.public_model_id(key)


def upstream_key(provider: Provider, requested: str) -> str:
    """The key ``requested`` (a public id or a raw key) stands for on the lane."""
    return provider.upstream_model_key(requested)


def find_key(provider: Provider, requested: str) -> str | None:
    """The lane's key for ``requested``: its public id or its raw key, else None."""
    key = provider.upstream_model_key(requested)
    if key != requested or requested in provider.models():
        return key
    return None


def raw_key(provider: Provider, requested: str) -> str | None:
    """``requested`` as a key the lane lists verbatim, or None."""
    return requested if requested in provider.models() else None


def claim(providers: Iterable[Provider], requested: str) -> tuple[Provider, str] | None:
    """The lane that owns the bare name ``requested``, and its key.

    A lane whose key is literally ``requested`` owns the bare name — the
    rule the catalogue's listing applies (a real id beats a translated
    name). Only when no lane sells the id verbatim does a translated
    public name (a listing display name) claim it, in lane order.
    """
    ordered = list(providers)
    for provider in ordered:
        key = raw_key(provider, requested)
        if key is not None:
            return provider, key
    for provider in ordered:
        key = find_key(provider, requested)
        if key is not None:
            return provider, key
    return None


def listed(entries: Iterable[tuple[str, str, str, bool]]) -> Iterator[tuple[str, str, str]]:
    """(advertised id, provider id, key) for the whole catalogue.

    ``entries`` are (provider id, public id, key, raw) in lane order, where
    ``raw`` says the lane's key is literally the public id (a real id, not
    a translated name).  A real id owns its bare name even when a
    translated name of a lane that comes earlier claims it too; anything
    shadowed is published as ``provider/name``.  Bare names come first, in
    the order they were first seen, so existing readers keep their list.
    """
    items = [entry for entry in entries if entry[1]]
    owners: dict[str, tuple[str, str]] = {}
    for provider_id, public, key, raw in items:
        if raw and public not in owners:
            owners[public] = (provider_id, key)
    for provider_id, public, key, _raw in items:
        owners.setdefault(public, (provider_id, key))

    emitted: set[str] = set()
    for _provider_id, public, _key, _raw in items:
        if public in emitted:
            continue
        emitted.add(public)
        owner_provider, owner_key = owners[public]
        yield public, owner_provider, owner_key

    for provider_id, public, key, _raw in items:
        if owners[public] == (provider_id, key):
            continue
        alias = f"{provider_id}/{public}"
        if alias in emitted:
            continue
        emitted.add(alias)
        yield alias, provider_id, key
