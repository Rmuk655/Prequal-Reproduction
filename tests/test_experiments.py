import importlib.util
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "runner", Path(__file__).resolve().parents[1] / "experiments" / "run_experiment.py"
)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class RunnerTests(unittest.TestCase):
    def test_ten_servers_do_not_take_client_smt_sibling(self):
        cores = [[2 * i, 2 * i + 1] for i in range(11)]
        with patch.object(runner, "physical_cores", return_value=cores):
            topology = runner.placement(10)
        self.assertEqual(topology["server_cpus"], list(range(0, 20, 2)))
        self.assertEqual(topology["client_cpus"], [20, 21])
        self.assertTrue(topology["clients_share_one_physical_core"])

    def test_insufficient_physical_cores_fail_instead_of_oversubscribing(self):
        with patch.object(runner, "physical_cores", return_value=[[0, 1], [2, 3]]):
            with self.assertRaises(ValueError):
                runner.placement(2)

    def test_rpc_accepts_fragmented_header_and_payload(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()

            def serve():
                with listener.accept()[0] as conn:
                    runner.receive_exact(conn, 13)
                    for byte in struct.pack("!BQI", 8, 1, 32) + struct.pack("!QQQII", 2, 100, 200, 1, 250000):
                        conn.sendall(bytes([byte]))

            thread = threading.Thread(target=serve)
            thread.start()
            payload, _ = runner.rpc(listener.getsockname()[1], 7, 8)
            thread.join()
        self.assertEqual(struct.unpack("!QQQII", payload), (2, 100, 200, 1, 250000))

    def test_owned_children_are_reaped_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(RuntimeError):
                with runner.Processes() as processes:
                    child, _ = processes.launch(
                        ["/bin/sleep", "60"], [min(__import__("os").sched_getaffinity(0))],
                        Path(directory) / "child.log",
                    )
                    raise RuntimeError("intentional failure")
            self.assertIsNotNone(child.poll())


if __name__ == "__main__":
    unittest.main()
