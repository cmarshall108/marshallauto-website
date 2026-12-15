import re
import unittest
from collections import Counter
from pathlib import Path

from alembic.script import ScriptDirectory

MIGRATIONS = Path(__file__).resolve().parent.parent / 'migrations'


class MigrationHistoryTests(unittest.TestCase):
    """The deploy runs flask db upgrade. A repeated revision id stopped it on December 15, 2026."""

    def test_every_revision_id_is_used_once(self):
        found = Counter(re.search(r"^revision = '(\w+)'", path.read_text(encoding='utf8'), re.M).group(1)
                        for path in (MIGRATIONS / 'versions').glob('*.py'))
        self.assertEqual([revision for revision, count in found.items() if count > 1], [])

    def test_the_history_has_one_head(self):
        scripts = ScriptDirectory(str(MIGRATIONS))
        self.assertEqual(len(scripts.get_heads()), 1)
        self.assertEqual(len(list(scripts.walk_revisions())), len(list((MIGRATIONS / 'versions').glob('*.py'))))


if __name__ == '__main__':
    unittest.main()
