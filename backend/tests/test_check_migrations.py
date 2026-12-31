import importlib.util
from pathlib import Path
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location(
    'check_migrations', Path(__file__).parents[1] / 'check_migrations.py',
)
check_migrations = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_migrations)


class OnlineMigrationTests(unittest.TestCase):
    def write(self, directory: Path, name: str, revision: str, down: str | None,
              online: bool = False) -> None:
        value = repr(down) if down is not None else 'None'
        marker = '\nonline_migration = True\n' if online else ''
        (directory / name).write_text(
            f"revision = {revision!r}\ndown_revision = {value}{marker}\n",
            encoding='utf-8',
        )

    def test_requires_an_explicit_online_marker_for_every_new_revision(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            self.write(directory, 'base.py', 'base', None)
            self.write(directory, 'safe.py', 'safe', 'base', online=True)
            self.write(directory, 'unsafe.py', 'unsafe', 'safe')
            self.assertTrue(check_migrations.online_migration_path(
                ['base'], ['safe'], directory,
            ))
            self.assertFalse(check_migrations.online_migration_path(
                ['base'], ['unsafe'], directory,
            ))

    def test_branch_change_is_not_treated_as_an_online_path(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            self.write(directory, 'base.py', 'base', None)
            self.write(directory, 'one.py', 'one', 'base', online=True)
            self.write(directory, 'two.py', 'two', 'base', online=True)
            self.assertFalse(check_migrations.online_migration_path(
                ['one'], ['two'], directory,
            ))


if __name__ == '__main__':
    unittest.main()
