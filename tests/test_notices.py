import re
import unittest
from pathlib import Path

from ev_price_data.run import SOURCE_DESCRIPTIONS

ROOT = Path(__file__).resolve().parent.parent


def entries(file: str) -> dict[str, tuple[str, str]]:
    """For each source key of a notice: the text of its entry, and the text of its section before the entries."""
    result = {}
    text = (ROOT / file).read_text(encoding="utf-8")
    for section in re.split(r"^(?=## )", text, flags=re.MULTILINE):
        intro, *blocks = re.split(r"^(?=### )", section, flags=re.MULTILINE)
        for block in blocks:
            key = re.search(r"^- Key in `index\.json`: `(.+)`$", block, flags=re.MULTILINE)
            assert key and key[1] not in result, f"{file}: entry without a key of its own: {block}"
            result[key[1]] = (block, intro)
    return result


class NoticeTest(unittest.TestCase):
    def check(self, file: str, keys: set[str]) -> None:
        found = entries(file)
        self.assertEqual(set(found), keys)
        for key in keys:
            with self.subTest(file=file, source=key):
                source = SOURCE_DESCRIPTIONS[key]
                block, intro = found[key]
                lines = block.splitlines()
                self.assertEqual(lines[0], f"### {source.name}")
                self.assertIn(f"- Credit: {source.credit}", lines)
                self.assertIn(f"- Licence: [{source.licence.name}]({source.licence.url})", lines)
                self.assertIn(f"- Source: <{source.url}>", lines)
                # The note can be written once for all entries of a section.
                self.assertIn(f"Changes: {source.changes}", (intro + block).splitlines())

    def test_notice_lists_every_source(self) -> None:
        self.check("NOTICE.md", set(SOURCE_DESCRIPTIONS))

    def test_swiss_notice_lists_the_swiss_source_only(self) -> None:
        self.check("docs/NOTICE-sfoe.md", {"sfoe"})

    def test_swiss_data_is_stated_as_outside_odbl(self) -> None:
        for file in ("NOTICE.md", "docs/NOTICE-sfoe.md"):
            with self.subTest(file=file):
                self.assertIn("**not** under ODbL", (ROOT / file).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
