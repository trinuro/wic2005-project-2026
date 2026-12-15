import argparse
import unittest
from unittest.mock import Mock, patch

import main


class MainTests(unittest.TestCase):
    def test_openflow_build_failure_raises_runtime_error(self):
        args = argparse.Namespace(
            verify=False,
            reconcile=False,
            static=False,
            intent_file="config/intent.yaml",
            venv=".env",
            underlay="ipv4",
        )
        network = Mock()
        network.build_openflow.return_value = False

        with (
            patch("main.OpenFlowNetwork", return_value=network),
            patch("main.traceback.print_exception") as print_exception,
        ):
            status = main.main(args)

        self.assertEqual(status, 1)
        self.assertIsInstance(print_exception.call_args.args[0], RuntimeError)
        network.shutdown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
