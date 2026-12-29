"""Pure tests for the passive Steam polling decision boundary."""
import unittest

from core.steam_sync import changed_progress_apps


class SteamPassiveScenarioTests(unittest.TestCase):

    def test_150_game_fifteen_minute_poll_only_marks_the_changed_game(self):
        library = [
            {'app_id': str(app), 'playtime_minutes': 100, 'last_played': 1}
            for app in range(150)
        ]
        checkpoints = {
            row['app_id']: {
                'observed_playtime_minutes': row['playtime_minutes'],
                'last_played': row['last_played'],
                'work_id': app + 1,
            }
            for app, row in enumerate(library)
        }
        target_ids = {row['app_id'] for row in library}

        self.assertEqual(changed_progress_apps(library, target_ids, checkpoints), set())

        library[73]['playtime_minutes'] += 1
        library[73]['last_played'] = 2
        self.assertEqual(changed_progress_apps(library, target_ids, checkpoints), {'73'})


if __name__ == '__main__':
    unittest.main()
