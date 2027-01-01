import os
import unittest
from unittest.mock import Mock, patch

import runner


class RunnerTest(unittest.TestCase):
    def test_sandbox_lifecycle(self) -> None:
        env = {
            "PLUGIN_ORIGIN": "https://ci.example.com",
            "SOURCE_TOKEN": "once",
            "CELESTO_API_KEY": "fixture",
        }
        for codes, expected in [([1], 1), ([0, 0], 0), ([0, 1], 2)]:
            with (
                self.subTest(codes=codes),
                patch.dict(os.environ, env),
                patch.object(runner, "CloudComputer") as cloud,
            ):
                computer = cloud.return_value
                computer.run.side_effect = [Mock(exit_code=code) for code in codes]
                self.assertEqual(runner.main(), expected)
                computer.delete.assert_called_once()
                self.assertEqual(computer.run.call_count, len(codes))
                self.assertNotIn("fixture", str(computer.run.call_args_list))
                if len(codes) == 2:
                    computer.run.assert_called_with(
                        "cd /tmp/checkout && bash .celesto/ci.sh", timeout=300
                    )

    def test_timeout_and_denied_cleanup(self) -> None:
        with (
            patch.dict(os.environ, CELESTO_API_KEY="fixture"),
            patch.object(runner, "CloudComputer") as cloud,
            patch.object(runner, "run_check", side_effect=TimeoutError),
        ):
            computer = cloud.return_value
            self.assertEqual(runner.main(), 1)
            computer.delete.assert_called_once()
            computer.stop.assert_not_called()
            computer.delete.side_effect = PermissionError
            self.assertEqual(runner.main(), 3)
            computer.stop.assert_called_once()
