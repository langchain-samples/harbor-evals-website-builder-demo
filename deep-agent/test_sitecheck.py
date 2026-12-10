import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from sitecheck import check_site


class CheckSiteTests(unittest.TestCase):
    def test_same_page_fragment_links(self):
        with TemporaryDirectory() as root:
            site = Path(root)
            (site / "index.html").write_text(
                """<!doctype html>
<html lang="en">
<head><title>Example</title><meta name="viewport" content="width=device-width"></head>
<body>
<h1>Example</h1>
<nav>
<a href="#">Placeholder</a>
<a href="#missing">Missing section</a>
<a href="index.html#absent">Absent section</a>
<a href="#hours">Hours</a>
<a href="./index.html?view=full#caf%C3%A9">Café</a>
<a href="index.html">Home</a>
<a href="guide.pdf">Guide</a>
</nav>
<section id="hours">Opening hours</section>
<section id="café">Café menu</section>
</body>
</html>
""",
                encoding="utf-8",
            )
            (site / "guide.pdf").touch()

            self.assertEqual(
                check_site(site)["errors"],
                [
                    "index.html: broken link -> #",
                    "index.html: broken link -> #missing",
                    "index.html: broken link -> index.html#absent",
                ],
            )
