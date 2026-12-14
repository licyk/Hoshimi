"""One answer for "how does an operator get into this lane", derived once."""

from __future__ import annotations

import pytest

from hoshimi.core.login.manager import login_providers
from hoshimi.core.provider_capabilities import CredentialKind, capability_of, credential_kind, lane_capabilities
from hoshimi.core.provider_forms import credential_forms
from hoshimi.core.providers import PROVIDER_CLASSES


def test_every_lane_is_exactly_one_of_the_three_kinds() -> None:
    capabilities = lane_capabilities()
    assert set(capabilities) == set(PROVIDER_CLASSES)
    for provider, capability in capabilities.items():
        assert isinstance(capability.kind, CredentialKind), provider
        # The kind is not a separate fact from the two it is derived from.
        assert capability.kind == credential_kind(loginable=capability.loginable, addable=capability.addable), provider


def test_the_kind_agrees_with_what_the_lane_can_actually_do() -> None:
    """No lane claims a sign-in it has no flow for, or a key form it never publishes."""
    capabilities = lane_capabilities()
    loginable, forms = set(login_providers()), set(credential_forms())
    for provider, capability in capabilities.items():
        assert capability.loginable is (provider in loginable), provider
        assert capability.addable is (provider in forms), provider
        if capability.kind is CredentialKind.BOTH:
            assert provider in loginable and provider in forms, provider
        if capability.kind is CredentialKind.KEY:
            assert provider not in loginable, provider
        if capability.kind is CredentialKind.SIGN_IN:
            assert provider in loginable and provider not in forms, provider


@pytest.mark.parametrize(
    "provider,kind",
    [
        # Both ways in, because the station issues a key to the same account.
        ("minimax", CredentialKind.BOTH),
        ("openai", CredentialKind.BOTH),
        ("anthropic", CredentialKind.BOTH),
        ("xai", CredentialKind.BOTH),
        ("kimi-coding", CredentialKind.BOTH),
        # A sign-in only: ChatGPT's own backend has no API key.
        ("codex", CredentialKind.SIGN_IN),
        # A key only: an ordinary relay or cloud account.
        ("deepseek", CredentialKind.KEY),
        ("siliconflow", CredentialKind.KEY),
    ],
)
def test_the_lanes_that_show_the_three_kinds(provider: str, kind: CredentialKind) -> None:
    assert capability_of(provider).kind is kind


def test_an_unknown_lane_is_key_only_and_offers_nothing_by_default() -> None:
    capability = capability_of("no-such-lane")
    assert capability.kind is CredentialKind.KEY
    assert not capability.addable and not capability.loginable
