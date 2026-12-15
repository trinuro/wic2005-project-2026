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

    def test_static_reconcile_uses_static_network_factory(self):
        args = argparse.Namespace(
            verify=False,
            reconcile=True,
            static=True,
            intent_file="config/intent.yaml",
            venv=".env",
            underlay="ipv4",
        )
        pipeline = Mock()
        pipeline.network = Mock()
        pipeline.plan.return_value = Mock(changes=[])
        pipeline.apply.return_value = Mock(applied=[])
        pipeline.verify.return_value = Mock(matches=True)

        with (
            patch("main.ChangePipeline", return_value=pipeline) as pipeline_class,
            patch("main.Network") as static_network,
            patch("main.OpenFlowNetwork") as openflow_network,
            patch("builtins.input", side_effect=["n", "n", "y"]),
        ):
            status = main.main(args)

        self.assertEqual(status, 0)
        self.assertIs(pipeline_class.call_args.kwargs["network_factory"], static_network)
        openflow_network.assert_not_called()


if __name__ == "__main__":
    unittest.main()
