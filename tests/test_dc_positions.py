import json
import unittest

from ev_price_data import dc_positions

# Also used by the app: the power classes of a site as published, and whether it has DC charging.
DC_CASES = json.loads("""
[
  {"name": "DC", "classes": [{"kw": 150, "current": "DC", "points": 2}], "dc": true},
  {"name": "slow DC", "classes": [{"kw": 24, "current": "DC", "points": 1}], "dc": true},
  {"name": "DC without power", "classes": [{"current": "DC", "points": 1}], "dc": true},
  {"name": "AC", "classes": [{"kw": 22, "current": "AC", "points": 2}], "dc": false},
  {"name": "strong AC", "classes": [{"kw": 63, "current": "AC", "points": 1}], "dc": false},
  {"name": "AC without power", "classes": [{"current": "AC", "points": 1}], "dc": false},
  {"name": "mixed", "classes": [{"kw": 22, "current": "AC", "points": 2}, {"kw": 50, "current": "DC", "points": 1}], "dc": true},
  {"name": "AC and unknown", "classes": [{"kw": 22, "current": "AC", "points": 2}, {"points": 1}], "dc": false},
  {"name": "unknown current, 22 kW", "classes": [{"kw": 22, "points": 1}], "dc": false},
  {"name": "unknown current, 49.9 kW", "classes": [{"kw": 49.9, "points": 1}], "dc": false},
  {"name": "unknown current, 50 kW", "classes": [{"kw": 50, "points": 1}], "dc": true},
  {"name": "unknown current, no power", "classes": [{"points": 1}], "dc": false}
]
""")


class DcRuleTest(unittest.TestCase):
    def test_sites_with_dc(self) -> None:
        for case in DC_CASES:
            with self.subTest(case["name"]):
                self.assertIs(dc_positions.has_dc({"classes": case["classes"]}), case["dc"])


if __name__ == "__main__":
    unittest.main()
