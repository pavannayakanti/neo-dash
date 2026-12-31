import ast
import unittest
from pathlib import Path


class HistoryReadyTests(unittest.TestCase):
    def test_end_of_day_replays_wait_for_history(self):
        """Started after 15:30, the app used to replay the few stocks that had loaded and show it as the result."""
        tree = ast.parse((Path(__file__).parents[1] / "app.py").read_text(encoding="utf-8"))
        job = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "broadcast")
        names = {"refresh_replay", "refresh_compare"}
        uses = lambda node: {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)} & names
        guarded = [n for n in ast.walk(job) if isinstance(n, ast.If) and isinstance(n.test, ast.Name) and n.test.id == "history_ready"]
        self.assertEqual(uses(job), names)
        self.assertEqual(set().union(*(uses(g) for g in guarded)), names)
        self.assertEqual(sum(isinstance(n, ast.Attribute) and n.attr in names for n in ast.walk(job)), 2)


if __name__ == "__main__":
    unittest.main()
