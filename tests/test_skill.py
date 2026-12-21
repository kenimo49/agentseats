import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(ROOT, ".claude", "skills", "agentseats", "SKILL.md")


class SkillTest(unittest.TestCase):
    """Claude Code の skill (.claude/skills/agentseats/SKILL.md)"""

    def setUp(self):
        with open(SKILL, encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith("---\n"))
        self.front, self.body = text[len("---\n"):].split("\n---\n", 1)

    def test_frontmatter_has_name_and_description(self):
        fields = dict(line.split(": ", 1) for line in self.front.splitlines() if ": " in line)
        self.assertEqual(fields["name"], "agentseats")
        self.assertTrue(fields["description"].strip())

    def test_covers_judging_why_and_ignore(self):
        for word in ("agentseats; echo", "exit", "agentseats why", "ignore add", "ignore remove", "ignore list"):
            self.assertIn(word, self.body)

    def test_ignore_add_only_after_asking(self):
        self.assertIn("**`ignore add` は、人に確かめて了承を得てから使う。**", self.body)
        self.assertIn("自分の判断で除外しない", self.body)
        self.assertIn("**自分で kill・停止しない**", self.body)

    def test_no_machine_specific_details(self):
        # ある 1 台のパスや、ある日の数字は入れない
        for word in ("iris", "/home/", "12/21", "~/repos/", "~/.local/bin/agentseats", "venv"):
            self.assertNotIn(word, self.front + self.body)


if __name__ == "__main__":
    unittest.main()
