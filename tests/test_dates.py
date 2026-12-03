"""dates.py: a signal's date comes from the page text next to its quote, found by code."""

import datetime as dt

import pytest

from prospect_scout.dates import find_date, find_dates
from prospect_scout.verify import normalize

from conftest import fixture

BLOG = normalize(fixture("acme_blog.txt"))


def date_of(quote: str) -> dt.date | None:
    return find_date(BLOG, normalize(quote))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Posted 2025-03-14 by Acme", dt.date(2025, 3, 14)),
        ("14 March 2025", dt.date(2025, 3, 14)),
        ("March 14, 2025", dt.date(2025, 3, 14)),
        ("Mar. 14th, 2025", dt.date(2025, 3, 14)),
        ("on the 31st of March 2025", dt.date(2025, 3, 31)),
        ("Sept 3 2024", dt.date(2024, 9, 3)),
        ("14 mars 2025", dt.date(2025, 3, 14)),
        ("den 1:a okt 2025", dt.date(2025, 10, 1)),
        ("Updated May 2026", dt.date(2026, 5, 1)),
        ("december 31 2026", dt.date(2026, 12, 31)),
    ],
)
def test_formats(text, expected):
    assert [d for _, _, d in find_dates(normalize(text))] == [expected]


@pytest.mark.parametrize(
    "text",
    [
        "© 2025 Acme",  # bare year
        "Plans from 2025 kr per month",
        "2025-02-30",  # not a real day
        "12025-03-14",
        "march madness",
        "You may 2x your revenue",
    ],
)
def test_not_dates(text):
    assert find_dates(normalize(text)) == []


def test_most_specific_match_wins():
    """'March 2025' inside '14 March 2025' is not a second date."""
    assert [d for _, _, d in find_dates("on 14 march 2025 we")] == [dt.date(2025, 3, 14)]


def test_heading_quote_takes_the_date_below_it():
    """The date line sits between heading and text; the previous post's date is further away."""
    assert date_of("Acme opens an office in Berlin") == dt.date(2025, 12, 17)


def test_paragraph_quote_takes_the_date_above_it():
    assert date_of("Our first office outside the Nordics") == dt.date(2025, 12, 17)
    assert date_of("We are moving all plans to usage-based pricing") == dt.date(2026, 6, 4)


def test_swedish_month_only():
    assert date_of("En ny produkt för att mäta betalningsvilja") == dt.date(2025, 3, 1)


def test_no_date_within_the_window():
    """'A look back' is more than 200 characters from the nearest date, and '2024' is a bare year."""
    assert date_of("In 2024 Acme raised a €2M seed round.") is None


def test_date_inside_the_quote_wins():
    text = normalize("Launched 1 May 2024. On 2 June 2025 we raised a Series B.")
    assert find_date(text, normalize("On 2 June 2025 we raised a Series B")) == dt.date(2025, 6, 2)


def test_tie_prefers_the_date_before():
    text = "1 may 2024 launch 2 june 2025"
    assert find_date(text, "launch") == dt.date(2024, 5, 1)


def test_quote_not_on_page():
    assert find_date(BLOG, "not on this page") is None
    assert find_date(BLOG, "") is None
