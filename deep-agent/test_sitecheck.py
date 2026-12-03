from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from sitecheck import check_site

SCAFFOLD = Path(__file__).resolve().parents[1] / "scaffold"
DARK_HERO = ":root { --hero-bg: #2b1a0e; --hero-ink: #fbf8f2; }"


class HeroContrastTests(TestCase):
    def setUp(self):
        site = TemporaryDirectory()
        self.addCleanup(site.cleanup)
        self.root = Path(site.name)
        self.css = (SCAFFOLD / "styles.css").read_text()
        html = (
            (SCAFFOLD / "index.html")
            .read_text()
            .replace(
                "<h1>Nothing here yet</h1>",
                "<h1>Nothing here yet</h1><h2>Visit us</h2>"
                '<div><button class="btn">Book</button>'
                '<button class="btn ghost">Learn more</button></div>',
            )
        )
        (self.root / "index.html").write_text(html)

    def test_scaffold_themes_pass(self):
        for theme in ("", DARK_HERO):
            with self.subTest(theme=theme):
                (self.root / "styles.css").write_text(self.css + theme)
                report = check_site(self.root)
                self.assertTrue(report["ok"], report["errors"])

    def test_accent_overrides_fail_on_dark_hero(self):
        (self.root / "styles.css").write_text(
            self.css
            + DARK_HERO
            + """
            .hero .badge, .hero h2 { color: var(--accent); }
            .hero .btn { background: var(--accent); color: var(--accent-ink); }
            .hero .btn.ghost { background: transparent; color: var(--accent); border-color: var(--accent); }
        """
        )
        report = check_site(self.root)
        self.assertFalse(report["ok"])
        for failure in (
            ".badge text",
            "h2 text",
            ".btn boundary",
            ".btn.ghost text",
            ".btn.ghost boundary",
        ):
            self.assertTrue(
                any(
                    f"hero {failure} contrast is 2.48:1" in error
                    for error in report["errors"]
                )
            )

    def test_filled_button_label_fails_against_its_fill(self):
        (self.root / "styles.css").write_text(
            self.css + DARK_HERO + ".hero .btn { color: var(--hero-ink); }"
        )
        report = check_site(self.root)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any(
                "hero .btn text contrast is 1.00:1" in error
                for error in report["errors"]
            )
        )

    def test_unsupported_hero_background_is_skipped(self):
        (self.root / "styles.css").write_text(
            self.css + ":root { --hero-bg: linear-gradient(black, white); }"
        )
        report = check_site(self.root)
        self.assertTrue(report["ok"], report["errors"])
