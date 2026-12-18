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
                computer = cloud.return_value.__enter__.return_value
                computer.run.side_effect = [Mock(exit_code=code) for code in codes]
                self.assertEqual(runner.main(), expected)
                cloud.return_value.__exit__.assert_called_once()
                self.assertEqual(computer.run.call_count, len(codes))
                self.assertNotIn("fixture", str(computer.run.call_args_list))
                if len(codes) == 2:
                    computer.run.assert_called_with(
                        "cd /tmp/checkout && bash .celesto/ci.sh", timeout=300
                    )
