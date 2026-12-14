"""What kind of credential each lane takes, in one place.

A lane reaches its station with one of three kinds of credential, and the rest
of the gateway — the channel page's buttons, the credential forms, the login
manager, the balance sweep — all need the same answer:

- :attr:`CredentialKind.KEY` — a base URL and an API key, pasted by hand;
- :attr:`CredentialKind.SIGN_IN` — an interactive sign-in that yields a token;
- :attr:`CredentialKind.BOTH` — either, because the station issues keys to the
  same account a sign-in reaches (MiniMax, Anthropic, OpenAI, xAI…).

That answer used to be assembled in three places that could disagree: the
forms came from :func:`hoshimi.core.provider_forms.credential_forms`, the login
button from :func:`hoshimi.core.login.manager.login_providers`, and the page
decided between them with ``v-if`` / ``v-else-if``. ``minimax`` fell through
that gap — it signs in, and its adapters read an ``api_key``, but it is not a
CANONICAL_PROVIDER, so no form was generated for it and the page offered
sign-in alone.

Here the answer is derived once, from the two facts that actually decide it:
whether a login flow is registered, and whether the adapter accepts an
``api_key``. Everything else reads this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class CredentialKind(str, Enum):
    """The ways a lane accepts a credential."""

    KEY = "key"
    """Base URL and API key only."""
    SIGN_IN = "sign_in"
    """An interactive sign-in only."""
    BOTH = "both"
    """Either: the station issues a key for the account a sign-in reaches."""


@dataclass(frozen=True)
class LaneCapability:
    """One lane's credential kinds, and which of them the page may offer."""

    provider: str
    kind: CredentialKind
    addable: bool
    """A credential form is published, so the page can offer "add API key"."""
    loginable: bool
    """A login flow is registered, so the page can offer "sign in"."""

    def as_dict(self) -> dict[str, object]:
        return {"provider": self.provider, "kind": self.kind.value, "addable": self.addable, "loginable": self.loginable}


def credential_kind(*, loginable: bool, addable: bool) -> CredentialKind:
    """Which of the three kinds a lane is, from the two facts that decide it."""
    if loginable and addable:
        return CredentialKind.BOTH
    if loginable:
        return CredentialKind.SIGN_IN
    return CredentialKind.KEY


def lane_capabilities() -> dict[str, LaneCapability]:
    """Every lane this gateway knows, and how an operator gets into it.

    Imported lazily: the login manager imports the provider classes, so asking
    it at module import time would be a cycle.
    """
    from hoshimi.core.login.manager import login_providers
    from hoshimi.core.provider_forms import credential_forms
    from hoshimi.core.providers import PROVIDER_CLASSES

    loginable = set(login_providers())
    forms = set(credential_forms())
    out: dict[str, LaneCapability] = {}
    for provider in PROVIDER_CLASSES:
        takes_key, takes_login = provider in forms, provider in loginable
        out[provider] = LaneCapability(
            provider=provider,
            kind=credential_kind(loginable=takes_login, addable=takes_key),
            addable=takes_key,
            loginable=takes_login,
        )
    return out


def capability_of(provider: str) -> LaneCapability:
    """One lane's capability; a lane nothing knows is key-only, which is what
    a relay configured by base URL and key is."""
    return lane_capabilities().get(provider, LaneCapability(provider=provider, kind=CredentialKind.KEY, addable=False, loginable=False))
