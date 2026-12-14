"""The reader chain: who answers, in what order, and when it stops."""

from __future__ import annotations

from typing import Any

import httpx

from hoshimi.core.providers.base import Account, BalanceOutcome, Provider, QuotaWindow
from hoshimi.core.quota_readers import LaneReader, ProfileReader, account_base_url, account_key, read_quota


class Lane(Provider):
    id = "lane"
    display_name = "Lane"
    base_url = ""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.answer: BalanceOutcome | None = None

    def stream_raw(self, account: Account, model: str, body: dict[str, Any]):  # pragma: no cover - unused here
        yield {}

    def balance_of(self, account: Account) -> BalanceOutcome | None:
        return self.answer


class Stub:
    """A reader that answers exactly what the test says."""

    def __init__(self, answer: BalanceOutcome | None) -> None:
        self.answer, self.asked = answer, 0

    def read(self, provider_id: str, provider: Provider, account: Account) -> BalanceOutcome | None:
        self.asked += 1
        return self.answer


def _lane(accounts: list[Account], base_url: str = "") -> Lane:
    return Lane(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404, json={}))), accounts, {"base_url": base_url} if base_url else {})


def test_the_first_reader_with_something_to_say_answers_and_the_rest_are_not_asked() -> None:
    first = Stub(BalanceOutcome("p", "a", 7))
    second = Stub(BalanceOutcome("p", "a", 99))
    lane = _lane([Account({"id": "a"})])
    assert read_quota([first, second], "p", lane, lane.accounts[0]).available == 7
    assert second.asked == 0


def test_a_silent_reader_hands_over_and_the_chain_continues() -> None:
    first, second = Stub(None), Stub(BalanceOutcome("p", "a", 5))
    lane = _lane([Account({"id": "a"})])
    assert read_quota([first, second], "p", lane, lane.accounts[0]).available == 5
    assert first.asked == 1 and second.asked == 1


def test_a_lane_that_refused_this_credential_hands_over_rather_than_ending_the_chain() -> None:
    """MiniMax's sign-in endpoint answers 401 to a pasted key; the station's own
    quota endpoint is what answers for that key."""
    lane = _lane([Account({"id": "a", "api_key": "sk-cp-x"})])
    lane.answer = BalanceOutcome("lane", "a", None, message="HTTP 401")
    follow = Stub(BalanceOutcome("p", "a", None, windows=[QuotaWindow("5h", percent_used=0.0)]))
    outcome = read_quota([LaneReader(), follow], "lane", lane, lane.accounts[0])
    assert outcome is follow.answer


def test_a_lane_that_answered_with_a_number_ends_the_chain() -> None:
    lane = _lane([Account({"id": "a"})])
    lane.answer = BalanceOutcome("lane", "a", 169, unit="credits")
    follow = Stub(BalanceOutcome("p", "a", 999))
    assert read_quota([LaneReader(), follow], "lane", lane, lane.accounts[0]).available == 169
    assert follow.asked == 0


def test_the_accounts_own_address_decides_the_station() -> None:
    account = Account({"id": "a", "base_url": "https://open.bigmodel.cn/api/v1", "api_key": "z"})
    lane = _lane([account], base_url="https://api.openai.com/v1")
    assert account_base_url(lane, account) == "https://open.bigmodel.cn/api/v1"
    # ...and the lane's is only what an account inherits when it names none.
    plain = Account({"id": "b", "api_key": "z"})
    assert account_base_url(lane, plain) == "https://api.openai.com/v1"


def test_the_key_is_whichever_of_the_three_field_names_the_lane_uses() -> None:
    assert [account_key(Account({field: "k"})) for field in ("api_key", "access_token", "token")] == ["k", "k", "k"]
    assert account_key(Account({"id": "x"})) == ""


def test_a_profile_reader_without_an_address_or_key_says_nothing(tmp_path: Any) -> None:
    """No base URL or no key is not a refusal — there is simply nothing to ask."""
    from hoshimi.core.quota_profiles.store import QuotaEndpointStore

    store = QuotaEndpointStore(tmp_path / "q.db")
    lane = _lane([Account({"id": "a", "api_key": "k"})])
    assert ProfileReader(store).read("p", lane, lane.accounts[0]) is None
    lane2 = _lane([Account({"id": "a", "base_url": "https://relay.test/v1"})])
    assert ProfileReader(store).read("p", lane2, lane2.accounts[0]) is None
    store.close()
