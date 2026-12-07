"""Tests for Table Booker, an app that acts for people (docs/ACTION_APPS.md).

The `fake_actions` fixture (conftest.py) plays Pippa: its consent card, the
person's made-up details and its confirmation card. `fake_sandbox` is Pippa's
booking sandbox in this process. No test opens a socket.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

sdk = pytest.importorskip("pippa_agentapp_sdk")
if not hasattr(sdk, "SCOPES"):
    pytest.skip(f"Table Booker acts for people, which needs Pippa SDK 0.3.0 or later "
                f"(this one is {getattr(sdk, '__version__', 'older')})", allow_module_level=True)

from pippa_agentapp_sdk.testing import FakeRequest  # noqa: E402

from app import App, CannotBook, MissingDetail, SandboxUnavailable, UnknownRestaurant  # noqa: E402

#: A Friday morning in December. The sandbox takes bookings from today up to
#: 60 days ahead, by the platform's clock, which starts here.
NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
DAY = "2026-12-05"
BOOK = {"restaurant": "Luigi's", "date": DAY, "party_size": 4}
SANDBOX_HOST = "sandbox.getpippa.ai"


def free_times(fake_actions, fake_sandbox, restaurant="luigis-soho", day=DAY, party=4) -> list[str]:
    """The times the sandbox has free, asked directly (not through the app)."""
    if fake_actions.platform is None:
        fake_actions.setup(App(), start=NOW)
    answer = fake_sandbox.get(f"/v1/restaurants/{restaurant}/availability", {"date": day, "party_size": party})
    return answer.json()["slots"]


def taken_time(free: list[str]) -> str:
    """A time on the half hour that is not free (the sandbox's made-up diners have it)."""
    every = [f"{hour:02d}:{minute:02d}" for hour in range(12, 21) for minute in (0, 30)]
    return next(t for t in every if t not in free)


# ── the booking, and the cards ───────────────────────────────────────────────


def test_it_proposes_a_booking_and_nothing_is_booked_before_confirm(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    run = fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    assert run.status == "completed"
    assert run.result.data == {"status": "waiting_for_confirm", "restaurant": "Luigi's", "date": DAY,
                               "time": at, "party_size": 4}
    assert "Press Confirm" in run.result.narrative
    assert run.proposal is not None and run.proposal.action == "book_table"
    assert fake_sandbox.bookings() == []          # the card is up; nothing has been sent


def test_confirm_books_it_once_and_pippa_says_so(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    done = fake_actions.confirm()
    assert done.state == "succeeded" and done.http_status == 201
    assert done.result_text.startswith("Done: Book a table - LUI-")
    assert done.result_text.endswith(f"(Luigi's, {DAY}, {at})")
    [booking] = fake_sandbox.bookings()
    assert booking["time"] == at and booking["party_size"] == 4
    again = fake_actions.confirm()                # a second press sends nothing
    assert not again.executed and len(fake_sandbox.bookings()) == 1


def test_the_card_shows_the_persons_details_filled_in_by_pippa(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at, "notes": "A quiet table"}, now=NOW)
    card = fake_actions.card()
    assert card["title"] == "Book a table" and card["irreversible"] is True
    fields = {field["key"]: field for field in card["fields"]}
    assert fields["restaurant_id"]["value"] == "luigis-soho"
    assert fields["name"]["label"] == "Your name"
    assert fields["phone"]["value"] == fake_actions.profile["phone"]
    assert fields["notes"]["value"] == "A quiet table"
    assert fields["party_size"]["value"] == "4"


def test_the_app_never_sees_the_persons_details(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    run = fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    said = repr(run.result) + repr(fake_actions.ops)
    for value in fake_actions.profile.values():
        assert value not in said


def test_the_first_time_pippa_asks_first(fake_actions, fake_sandbox):
    fake_actions.mode = "none"                    # the person has never been asked
    at = free_times(fake_actions, fake_sandbox)[0]
    run = fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    assert run.status == "needs_consent" and run.consent.scopes == ("name", "phone")
    assert run.proposal is None
    fake_actions.decide("always")                 # "Always allow for Table Booker"
    run = fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    assert run.status == "completed" and run.proposal is not None


def test_just_this_time_is_asked_again_next_time(fake_actions, fake_sandbox):
    fake_actions.mode = "none"
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    fake_actions.decide("once")                   # "Just this time"
    run = fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    assert run.proposal is not None
    # The next question: no consent card, but the confirmation card says the
    # details are shared just this time, and Confirm is the person's OK.
    later = free_times(fake_actions, fake_sandbox)[1]
    run = fake_actions.run(App(), "tables.book", {**BOOK, "time": later}, now=NOW)
    assert run.status == "completed" and run.proposal is not None
    tags = {f["key"]: f["tags"] for f in fake_actions.card()["fields"]}
    assert "shared_just_this_time" in tags["phone"]


def test_dont_allow_shares_nothing(fake_actions, fake_sandbox):
    fake_actions.mode = "none"
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    fake_actions.decide("deny")
    assert fake_actions.history == [] and fake_sandbox.bookings() == []


def test_cancel_on_the_card_sends_nothing(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    assert fake_actions.cancel() == "cancelled"
    assert fake_sandbox.bookings() == [] and fake_actions.history == []


def test_a_card_left_too_long_expires_and_sends_nothing(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    fake_actions.advance(301)                     # five minutes and a second
    assert fake_actions.confirm().state == "expired"
    assert fake_sandbox.bookings() == []


# ── finding the restaurant ───────────────────────────────────────────────────


@pytest.mark.parametrize("written", ["luigis", "LUIGI'S", "Luigi" + chr(0x2019) + "s", "luigis-soho",
                                     "Luigi's in Soho"])
def test_the_restaurant_is_found_however_its_name_is_written(fake_actions, fake_sandbox, written):
    at = free_times(fake_actions, fake_sandbox)[0]
    run = fake_actions.run(App(), "tables.book", {**BOOK, "restaurant": written, "time": at}, now=NOW)
    assert run.result.data["restaurant"] == "Luigi's" and run.proposal is not None


def test_a_cuisine_and_an_area_find_a_restaurant(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    run = fake_actions.run(App(), "tables.book",
                           {"cuisine": "italian", "area": "Soho", "date": DAY, "time": at, "party_size": 4},
                           now=NOW)
    assert run.result.data["restaurant"] == "Luigi's" and run.proposal is not None


def test_a_dish_in_the_description_finds_a_restaurant(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox, restaurant="north-star-ramen", party=2)[0]
    run = fake_actions.run(App(), "tables.book",
                           {"cuisine": "ramen", "date": DAY, "time": at, "party_size": 2}, now=NOW)
    assert run.result.data["restaurant"] == "North Star Ramen" and run.proposal is not None


def test_a_city_counts_as_an_area(fake_actions, fake_sandbox):
    run = fake_actions.run(App(), "tables.book", {"area": "Edinburgh", "date": DAY, "party_size": 2}, now=NOW)
    assert run.result.data["restaurant"] == "Bistro du Coin"
    assert run.result.data["status"] == "pick_a_time" and run.proposal is None


def test_an_unknown_restaurant_is_said_plainly(fake_actions):
    with pytest.raises(UnknownRestaurant) as raised:
        fake_actions.run(App(), "tables.book", {**BOOK, "restaurant": "Nowhere Grill", "time": "19:00"}, now=NOW)
    assert raised.value.user_message == "I couldn't find a restaurant called Nowhere Grill in Pippa's booking sandbox."
    assert fake_actions.history == []


def test_an_unknown_cuisine_is_said_plainly(fake_actions):
    with pytest.raises(UnknownRestaurant) as raised:
        fake_actions.run(App(), "tables.book",
                         {"cuisine": "Peruvian", "area": "Soho", "date": DAY, "time": "19:00", "party_size": 2},
                         now=NOW)
    assert raised.value.user_message == "I couldn't find a Peruvian restaurant in Soho in Pippa's booking sandbox."


# ── the answers that are not a booking ───────────────────────────────────────


def test_a_taken_time_offers_the_free_ones_and_proposes_nothing(fake_actions, fake_sandbox):
    free = free_times(fake_actions, fake_sandbox)
    taken = taken_time(free)
    run = fake_actions.run(App(), "tables.book", {**BOOK, "time": taken}, now=NOW)
    assert run.status == "completed" and run.proposal is None
    assert run.result.data["status"] == "unavailable"
    assert run.result.data["free_times"] == free[:6]
    assert f"no table for 4 at {taken}" in run.result.narrative
    assert fake_actions.consent_requests == []    # nothing was asked of the person


def test_a_full_house_says_it_is_fully_booked(fake_actions, fake_sandbox):
    run = fake_actions.run(App(), "tables.book",
                           {**BOOK, "restaurant": "The Full House", "time": "19:00"}, now=NOW)
    assert run.status == "completed" and run.proposal is None
    assert run.result.data == {"status": "fully_booked", "restaurant": "The Full House", "date": DAY,
                               "party_size": 4, "free_times": []}
    assert run.result.narrative == "The Full House has no free table for 4 on Saturday 5 December: it is fully " \
                                   "booked that day."


def test_a_party_too_large_is_said_before_anything_is_asked(fake_actions, fake_sandbox):
    run = fake_actions.run(App(), "tables.book",
                           {**BOOK, "restaurant": "Tiny Table", "time": "19:00", "party_size": 3}, now=NOW)
    assert run.result.data["status"] == "party_too_large" and run.proposal is None
    assert run.result.narrative == "Tiny Table takes parties of at most 2, so it can't seat 3 at one table."
    assert [lookup["path"] for lookup in fake_actions.lookups] == ["/v1/restaurants"]


def test_with_no_time_it_offers_the_free_times(fake_actions, fake_sandbox):
    free = free_times(fake_actions, fake_sandbox)
    run = fake_actions.run(App(), "tables.book", BOOK, now=NOW)
    assert run.result.data["status"] == "pick_a_time" and run.proposal is None
    assert run.result.data["free_times"] == free[:12]
    assert run.result.narrative.endswith("Which time would you like?")


# ── what the person must type ────────────────────────────────────────────────


@pytest.mark.parametrize("inputs, said", [
    ({"date": DAY, "time": "19:00", "party_size": 2}, "Which restaurant?"),
    ({"restaurant": "Luigi's", "time": "19:00", "party_size": 2}, "Which day?"),
    ({"restaurant": "Luigi's", "date": "next week", "time": "19:00", "party_size": 2}, "Which day?"),
    ({"restaurant": "Luigi's", "date": "2026-02-30", "time": "19:00", "party_size": 2}, "That date does not exist"),
    ({"restaurant": "Luigi's", "date": DAY, "time": "7pm", "party_size": 2}, "What time?"),
    ({"restaurant": "Luigi's", "date": DAY, "time": "19:00"}, "How many people"),
    ({"restaurant": "Luigi's", "date": DAY, "time": "19:00", "party_size": 0}, "How many people"),
])
def test_a_missing_input_says_what_to_type(fake_actions, inputs, said):
    with pytest.raises(MissingDetail) as raised:
        fake_actions.run(App(), "tables.book", inputs, now=NOW)
    assert raised.value.user_message.startswith(said)
    assert fake_actions.ops == []                 # nothing was looked up or asked for


@pytest.mark.parametrize("inputs, said", [
    ({**BOOK, "date": "2026-12-01", "time": "19:00"}, "That day has already passed."),
    ({**BOOK, "date": "2027-03-01", "time": "19:00"}, "Restaurants here take bookings up to 60 days ahead."),
    ({**BOOK, "time": "19:15"}, "Tables here are booked on the hour or the half hour"),
    ({**BOOK, "time": "19:00", "notes": "x" * 501}, "Your note for the restaurant is too long"),
])
def test_a_booking_the_sandbox_would_refuse_is_said_before_any_lookup(fake_actions, inputs, said):
    with pytest.raises(CannotBook) as raised:
        fake_actions.run(App(), "tables.book", inputs, now=NOW)
    assert raised.value.user_message.startswith(said)
    assert fake_actions.ops == []


def test_picked_by_name_it_answers_the_same(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    run = fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW, explicit=True)
    assert run.result.data["status"] == "waiting_for_confirm"


# ── when the sandbox fails ───────────────────────────────────────────────────


def test_a_sandbox_that_is_down_says_try_again(fake_actions):
    fake_actions.destinations = {SANDBOX_HOST: lambda request: (503, {"error": {"code": "temporarily_unavailable",
                                                                               "message": "down"}})}
    with pytest.raises(SandboxUnavailable) as raised:
        fake_actions.run(App(), "tables.book", {**BOOK, "time": "19:00"}, now=NOW)
    assert raised.value.retryable is True
    assert raised.value.user_message == "The booking service isn't answering just now. Try again in a moment."


def test_a_sandbox_that_never_answers_reaches_pippa_with_its_sentence(fake_actions, fake_sandbox):
    def slow_availability(request: FakeRequest):
        if "/availability" in request.url:
            raise TimeoutError("no answer")       # what Pippa's egress sees after 15 seconds
        return fake_sandbox(request)

    fake_actions.destinations = {SANDBOX_HOST: slow_availability}
    with pytest.raises(sdk.DestinationTimeout) as raised:
        fake_actions.run(App(), "tables.book", {**BOOK, "time": "19:00"}, now=NOW)
    assert raised.value.retryable is True
    assert raised.value.user_message.startswith("The service this app uses took too long to answer.")


def test_a_slow_restaurant_still_gets_a_card(fake_actions, fake_sandbox):
    """slow-burn answers in 12 seconds: inside Pippa's 15 per try and the run's 30."""
    at = free_times(fake_actions, fake_sandbox, restaurant="slow-burn")[0]
    run = fake_actions.run(App(), "tables.book", {**BOOK, "restaurant": "Slow Burn", "time": at}, now=NOW)
    assert run.proposal is not None


def test_a_booking_system_that_is_down_on_confirm_is_never_done(fake_actions, fake_sandbox):
    """glitch-kitchen reads fine but answers 503 to a booking: Pippa tries again (the action is marked
    idempotency: honoured) and then cannot tell whether it went through."""
    at = free_times(fake_actions, fake_sandbox, restaurant="glitch-kitchen")[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "restaurant": "Glitch Kitchen", "time": at}, now=NOW)
    done = fake_actions.confirm()
    assert done.state == "unknown" and done.attempts == 3
    assert done.result_text == ('I couldn\'t confirm whether "Book a table" went through. Check with the service '
                                "before trying again.")
    assert fake_sandbox.bookings() == []


def test_a_table_taken_before_confirm_fails_and_is_not_tried_again(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    somebody_else = fake_sandbox.post("/v1/restaurants/luigis-soho/bookings", {
        "name": "Somebody Else", "phone": "+44 7700 900999", "party_size": 4, "date": DAY, "time": at})
    assert somebody_else.status == 201
    done = fake_actions.confirm()
    assert done.state == "failed" and done.http_status == 409 and done.attempts == 1
    assert done.result_text == ('Table Booker couldn\'t complete "Book a table": the service said no (409). '
                                "Nothing else was done.")


# ── cancelling ───────────────────────────────────────────────────────────────


def test_cancel_proposes_a_cancellation_and_confirm_cancels_it(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    reference = fake_actions.confirm().response.json()["booking"]["reference"]
    run = fake_actions.run(App(), "tables.cancel", {"reference": f" {reference.lower()} "}, now=NOW)
    assert run.result.data == {"status": "waiting_for_confirm", "reference": reference}
    assert run.proposal.action == "cancel_booking"
    assert fake_sandbox.bookings()[0]["status"] == "confirmed"     # not before Confirm
    done = fake_actions.confirm()
    assert done.state == "succeeded"
    assert done.result_text == f"Done: Cancel a table booking - {reference} (Luigi's, cancelled)"


def test_cancelling_the_first_time_asks_for_the_phone(fake_actions):
    fake_actions.mode = "none"
    run = fake_actions.run(App(), "tables.cancel", {"reference": "LUI-8F3K2"}, now=NOW)
    assert run.status == "needs_consent" and run.consent.scopes == ("phone",)


def test_cancelling_a_booking_the_restaurant_does_not_know_fails_on_confirm(fake_actions, fake_sandbox):
    fake_actions.run(App(), "tables.cancel", {"reference": "LUI-22222"}, now=NOW)
    done = fake_actions.confirm()
    assert done.state == "failed" and done.http_status == 404


@pytest.mark.parametrize("reference", ["", "my booking", "LUI8F3K2"])
def test_cancel_without_a_reference_says_what_to_type(fake_actions, reference):
    with pytest.raises(MissingDetail) as raised:
        fake_actions.run(App(), "tables.cancel", {"reference": reference}, now=NOW)
    assert raised.value.user_message == "Which booking? Give its reference, such as LUI-8F3K2."


def test_every_request_went_only_to_the_declared_host(fake_actions, fake_sandbox):
    at = free_times(fake_actions, fake_sandbox)[0]
    fake_actions.run(App(), "tables.book", {**BOOK, "time": at}, now=NOW)
    fake_actions.confirm()
    assert {lookup["host"] for lookup in fake_actions.lookups} == {SANDBOX_HOST}
    assert fake_actions.blocked == []
