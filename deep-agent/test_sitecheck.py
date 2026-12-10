import tempfile
import unittest
from pathlib import Path

from sitecheck import check_site


class FormChecks(unittest.TestCase):
    def errors(self, markup, script=""):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory)
            (site / "index.html").write_text(
                '<!doctype html><html lang="en"><head><title>Bookings</title>'
                '<meta name="viewport" content="width=device-width"></head>'
                f'<body><h1>Bookings</h1>{markup}</body></html>',
                encoding="utf-8",
            )
            (site / "submit.js").write_text(script, encoding="utf-8")
            return check_site(site)["errors"]

    def test_placeholder_action_fails_even_with_handler(self):
        self.assertIn(
            "placeholder action",
            self.errors('<form action="#" onsubmit="event.preventDefault()"></form>')[0],
        )

    def test_direct_endpoint_passes(self):
        self.assertEqual(self.errors('<form action="/api/booking"><input required></form>'), [])

    def test_handler_on_other_form_does_not_count(self):
        errors = self.errors(
            '<form id="booking"></form><form id="signup"></form><script src="submit.js"></script>',
            'const booking = document.querySelector("#booking");'
            'booking.addEventListener("submit", event => { event.preventDefault(); showDemo(); });',
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("#signup", errors[0])

    def test_linked_handler_checks_its_own_form(self):
        markup = (
            '<form id="booking" novalidate><input type="email"></form>'
            '<form id="signup" action="/signup"></form><script src="submit.js"></script>'
        )
        script = (
            'const booking = document.getElementById("booking");'
            'const signup = document.getElementById("signup");'
            'booking.addEventListener("submit", event => {'
            'event.preventDefault(); if (!FORM.reportValidity()) return; showDemo(); });'
        )
        self.assertEqual(self.errors(markup, script.replace("FORM", "event.currentTarget")), [])
        errors = self.errors(markup, script.replace("FORM", "signup"))
        self.assertEqual(len(errors), 1)
        self.assertIn("enable native validation", errors[0])

    def test_submitter_cannot_bypass_validation(self):
        errors = self.errors(
            '<form id="booking" action="/api/booking"></form>'
            '<input form="booking" required><button form="booking" formnovalidate>Book</button>'
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("enable native validation", errors[0])
