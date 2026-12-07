"""Table Booker: an example app that acts for people (docs/ACTION_APPS.md).

It books a table at a pretend restaurant in Pippa's booking sandbox, and
cancels one, the way every app that acts for people works:

  1. It looks things up with `call.http.get`, at the one host its manifest
     declares (GET only): the restaurants, then the free tables.
  2. It asks for the person's details with `call.data.require(...)` and gets
     references back (`{"$pippa": "phone"}`), never the values: Pippa fills
     them in when the request leaves. If the person has not said yes yet,
     `ConsentNeeded` goes up to Pippa, which shows its consent card and runs
     the question again. Nothing here catches it.
  3. It proposes the booking with `call.actions.propose(...)`. Nothing is sent
     until the person presses Confirm on Pippa's card; then Pippa sends the
     exact request it stored, once, and tells them how it went from the
     `result` pointers in the manifest. The app is not run again.

What it adds to the template's example: it finds a restaurant from a cuisine
or an area as well as a name, says when a restaurant is fully booked or the
party is too big before anything is asked of the person, and offers the free
times when no time was given. Logic only: it uses none of Pippa's AI models.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pippa_agentapp_sdk import AgentAppError, Call, Manifest, Result, load_manifest_file, validate_manifest

MANIFEST_PATH = Path(__file__).with_name("manifest.yaml")

#: The one service this app talks to: exactly the host under `destinations`.
SANDBOX = "https://sandbox.getpippa.ai"
#: The sandbox's clock: dates and times are London's.
LONDON = ZoneInfo("Europe/London")
#: The sandbox takes bookings from today up to this many days ahead.
DAYS_AHEAD = 60
#: The sandbox keeps notes up to this length.
MAX_NOTES = 500
#: How many other free times to offer when the one asked for is taken.
OTHER_TIMES = 6
#: How many restaurants matching a cuisine or an area to ask for free tables.
#: Each question to a restaurant can take up to 15 seconds and the whole run
#: has 30, so never more than two.
MAX_CANDIDATES = 2

_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_TIME = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")
_REFERENCE = re.compile(r"^[A-Z]{3}-[A-Z0-9]{5}$")
#: Apostrophes people type, straight and curly, written by code point.
_APOSTROPHES = ("'", chr(0x2019), chr(0x2018))


class MissingDetail(AgentAppError):
    """Something the booking needs is not in the message. The sentence says what to type."""

    user_message = "Which restaurant, which day, what time and for how many people?"
    retryable = False


class UnknownRestaurant(AgentAppError):
    user_message = "I couldn't find that restaurant in Pippa's booking sandbox."
    retryable = False


class CannotBook(AgentAppError):
    user_message = "That restaurant can't take that booking."
    retryable = False


class SandboxUnavailable(AgentAppError):
    user_message = "The booking service isn't answering just now. Try again in a moment."
    retryable = True


def _said(error_class: type[AgentAppError], sentence: str, log: str) -> AgentAppError:
    """An error whose `user_message` is `sentence`. `log` goes to the logs: never the person's words."""
    error = error_class(log)
    error.user_message = sentence
    return error


#: What the person reads when the sandbox says no to a lookup, by its error code.
REFUSALS = {
    "bad_party_size": "Say how many people the table is for, from 1 upwards.",
    "bad_date": f"Pick a day from today up to {DAYS_AHEAD} days ahead.",
}


class App:
    """Finds, books and cancels tables at the sandbox's pretend restaurants."""

    def __init__(self) -> None:
        self._manifest = validate_manifest(load_manifest_file(MANIFEST_PATH))

    @property
    def manifest(self) -> Manifest:
        return self._manifest

    def handle(self, call: Call) -> Result:
        if call.outcome_id == "tables.cancel":
            return self._cancel(call)
        return self._book(call)

    # ── booking ──────────────────────────────────────────────────────────────

    def _book(self, call: Call) -> Result:
        inputs = call.inputs
        wanted = _text(inputs.get("restaurant"))
        cuisine = _text(inputs.get("cuisine"))
        area = _text(inputs.get("area"))
        day = _text(inputs.get("date"))
        at = _text(inputs.get("time"))
        party = inputs.get("party_size")
        notes = _text(inputs.get("notes"))

        # Every input is checked before anything is looked up or asked for.
        if not (wanted or cuisine or area):
            raise _said(MissingDetail, "Which restaurant? Name one, such as Luigi's, or say what food "
                                       "and where, such as Italian in Soho.", "no restaurant, cuisine or area")
        if not day:
            raise _said(MissingDetail, "Which day? Say a date, such as 2026-12-24.", "no date")
        booking_day = self._check_day(call, day)
        if at and not _TIME.match(at):
            raise _said(MissingDetail, "What time? Say one such as 19:30.", "time unreadable")
        if at and at[-2:] not in ("00", "30"):
            raise _said(CannotBook, "Tables here are booked on the hour or the half hour, such as 19:00 "
                                    "or 19:30.", "time not on a half hour")
        if not isinstance(party, int) or isinstance(party, bool) or party < 1:
            raise _said(MissingDetail, "How many people is the table for?", "no party size")
        if len(notes) > MAX_NOTES:
            raise _said(CannotBook, f"Your note for the restaurant is too long: keep it under {MAX_NOTES} "
                                    "characters.", f"notes of {len(notes)} characters")

        candidates = self._find_restaurants(call, wanted, cuisine, area)
        fits = [r for r in candidates if _max_party(r) >= party]
        if not fits:
            first = candidates[0]
            return Result(
                data={"status": "party_too_large", "restaurant": first["name"], "date": booking_day.isoformat(),
                      "party_size": party},
                narrative=(f"{first['name']} takes parties of at most {_max_party(first)}, so it can't seat "
                           f"{party} at one table."),
            )

        # The first restaurant with the time free, or the first one's free times.
        tried: list[tuple[dict, list[str]]] = []
        for restaurant in fits[:MAX_CANDIDATES]:
            free = self._free_times(call, restaurant, booking_day, party)
            if at and at in free:
                return self._propose(call, restaurant, booking_day, at, party, notes)
            tried.append((restaurant, free))

        when = _pretty(booking_day)
        with_times = [(r, times) for r, times in tried if times]
        if not with_times:
            names = _listed([r["name"] for r, _ in tried])
            return Result(
                data={"status": "fully_booked", "restaurant": tried[0][0]["name"],
                      "date": booking_day.isoformat(), "party_size": party, "free_times": []},
                narrative=f"{names} has no free table for {party} on {when}: it is fully booked that day.",
            )
        restaurant, free = with_times[0]
        base = {"restaurant": restaurant["name"], "date": booking_day.isoformat(), "party_size": party}
        if not at:
            shown = free[:OTHER_TIMES * 2]
            return Result(data={**base, "status": "pick_a_time", "free_times": shown},
                          narrative=(f"{restaurant['name']} has tables for {party} on {when} at {_listed(shown)}. "
                                     "Which time would you like?"))
        shown = free[:OTHER_TIMES]
        return Result(
            data={**base, "status": "unavailable", "free_times": shown},
            narrative=(f"There is no table for {party} at {at} on {when} at "
                       f"{_listed([r['name'] for r, _ in tried])}. {restaurant['name']} has tables that day at "
                       f"{_listed(shown)}."),
        )

    def _check_day(self, call: Call, day: str) -> date:
        if not _DATE.match(day):
            raise _said(MissingDetail, "Which day? Say a date, such as 2026-12-24.", "date unreadable")
        try:
            wanted = date.fromisoformat(day)
        except ValueError:
            raise _said(MissingDetail, "That date does not exist. Say another, such as 2026-12-24.",
                        "date does not exist") from None
        today = call.context.now.astimezone(LONDON).date()
        if wanted < today:
            raise _said(CannotBook, "That day has already passed. Pick a day from today onwards.", "date passed")
        if wanted > today + timedelta(days=DAYS_AHEAD):
            raise _said(CannotBook, f"Restaurants here take bookings up to {DAYS_AHEAD} days ahead. Pick an "
                                    "earlier day.", "date too far ahead")
        return wanted

    def _find_restaurants(self, call: Call, wanted: str, cuisine: str, area: str) -> list[dict]:
        """The restaurants that match, best first: one lookup, matched here, so that "Luigis",
        "luigi's" and "Luigi's in Soho" all find Luigi's."""
        answer = call.http.get(f"{SANDBOX}/v1/restaurants")
        if not answer.ok:
            raise SandboxUnavailable(f"restaurant list answered {answer.status}")
        restaurants = [r for r in answer.json().get("restaurants", []) if isinstance(r, dict) and r.get("id")]
        if wanted:
            found = _by_name(restaurants, wanted)
            if not found:
                raise _said(UnknownRestaurant, f"I couldn't find a restaurant called {wanted[:60]} in Pippa's "
                                               "booking sandbox.", "no restaurant matched the name")
            return found
        found = [r for r in restaurants
                 if (not cuisine or _matches_cuisine(r, cuisine)) and (not area or _matches_area(r, area))]
        if not found:
            what = " ".join(part for part in (cuisine, "restaurant" if cuisine else "a restaurant",
                                               f"in {area}" if area else "") if part)
            raise _said(UnknownRestaurant, f"I couldn't find {_article(what)} in Pippa's booking sandbox.",
                        "no restaurant matched the cuisine or area")
        return found

    def _free_times(self, call: Call, restaurant: dict, day: date, party: int) -> list[str]:
        answer = call.http.get(
            f"{SANDBOX}/v1/restaurants/{restaurant['id']}/availability",
            params={"date": day.isoformat(), "party_size": party},
        )
        if answer.status == 404:
            raise _said(UnknownRestaurant, f"{restaurant['name']} is no longer in Pippa's booking sandbox.",
                        "availability answered 404")
        if answer.status == 422:
            code = _code(answer)
            if code == "party_too_large":
                return []
            raise _said(CannotBook, REFUSALS.get(code, CannotBook.user_message), f"availability refused: {code}")
        if not answer.ok:
            raise SandboxUnavailable(f"availability answered {answer.status}")
        slots = answer.json().get("slots", [])
        return [s for s in slots if isinstance(s, str)]

    def _propose(self, call: Call, restaurant: dict, day: date, at: str, party: int, notes: str) -> Result:
        # References, not values: Pippa fills them in when the booking leaves.
        # ConsentNeeded, if the person has not said yes yet, goes up to Pippa.
        details = call.data.require("name", "phone")
        body = {"name": details["name"], "phone": details["phone"], "party_size": party,
                "date": day.isoformat(), "time": at}
        if notes:
            body["notes"] = notes
        call.actions.propose("book_table", path_params={"restaurant_id": restaurant["id"]}, json=body)
        people = "person" if party == 1 else "people"
        return Result(
            data={"status": "waiting_for_confirm", "restaurant": restaurant["name"], "date": day.isoformat(),
                  "time": at, "party_size": party},
            narrative=(f"{restaurant['name']} has a table for {party} {people} at {at} on {_pretty(day)}. "
                       "Press Confirm on the card below to book it: nothing is booked until you do."),
        )

    # ── cancelling ───────────────────────────────────────────────────────────

    def _cancel(self, call: Call) -> Result:
        reference = _text(call.inputs.get("reference")).upper()
        if not _REFERENCE.match(reference):
            raise _said(MissingDetail, "Which booking? Give its reference, such as LUI-8F3K2.",
                        "no readable reference")
        # A reference with no round trip: whether the person said yes is
        # checked when the proposal reaches Pippa.
        call.actions.propose("cancel_booking", path_params={"reference": reference},
                             json={"phone": call.data.ref("phone")})
        return Result(
            data={"status": "waiting_for_confirm", "reference": reference},
            narrative=(f"Press Confirm on the card below to cancel booking {reference}. The restaurant checks "
                       "it against the phone number the booking was made with."),
        )


# ── small helpers ─────────────────────────────────────────────────────────────


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _fold(text: str) -> str:
    """Text for matching: lower case, no apostrophes, other punctuation as spaces, no leading "the"."""
    text = text.casefold()
    for mark in _APOSTROPHES:
        text = text.replace(mark, "")
    words = "".join(ch if ch.isalnum() else " " for ch in text).split()
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def _contains(haystack: str, needle: str) -> bool:
    return bool(needle) and f" {needle} " in f" {haystack} "


def _by_name(restaurants: list[dict], wanted: str) -> list[dict]:
    folded = _fold(wanted)
    exact = [r for r in restaurants if folded in (_fold(r.get("name", "")), _fold(r.get("id", "")))]
    if exact:
        return exact
    # "luigis in soho" holds "luigis"; "green room" is held in "green room".
    return [r for r in restaurants
            if _contains(folded, _fold(r.get("name", ""))) or _contains(_fold(r.get("name", "")), folded)]


def _matches_cuisine(restaurant: dict, cuisine: str) -> bool:
    folded = _fold(cuisine)
    if folded == _fold(restaurant.get("cuisine", "")):
        return True
    words = " ".join(_fold(restaurant.get(key, "")) for key in ("name", "cuisine", "description"))
    return _contains(words, folded)


def _matches_area(restaurant: dict, area: str) -> bool:
    folded = _fold(area)
    return folded in (_fold(restaurant.get("area", "")), _fold(restaurant.get("city", "")))


def _max_party(restaurant: dict) -> int:
    value = restaurant.get("max_party")
    return value if isinstance(value, int) and not isinstance(value, bool) else 99


def _code(answer) -> str:
    """The sandbox's error code in an answer, or ""."""
    try:
        error = answer.json().get("error", {})
    except (ValueError, AttributeError):
        return ""
    return error.get("code", "") if isinstance(error, dict) else ""


def _pretty(day: date) -> str:
    # Built by hand: `%-d` is a GNU extension that raises on Windows.
    return f"{day.strftime('%A')} {day.day} {day.strftime('%B')}"


def _listed(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " or " + items[-1]


def _article(text: str) -> str:
    return ("an " if text[:1].lower() in "aeiou" else "a ") + text if not text.startswith("a ") else text
