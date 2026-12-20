"""Preserve actual offline protocol refusals without exposing private messages."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from admin.local_hand_deploy import retained_reader, runtime
from admin.local_hand_deploy.model import DeployError
from admin.local_hand_deploy.retained_reader import reader_result
from local_hand_jobs import retained_offline, retained_probe
from local_hand_jobs.contract import JobError


class ReaderResponseTests(unittest.TestCase):
    def test_real_reader_refusal_survives_administrative_boundary(self):
        root = str(Path(retained_offline.__file__).resolve().parents[1])
        child = subprocess.run([sys.executable, '-I', '-B', '-c',
            'import sys; sys.path.insert(0,sys.argv[1]); '
            'from local_hand_jobs.retained_offline import main; main()', root],
            input=b'{"mode":"read_only","inputs":{},"reader_identity":{},"seconds":0}',
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=True)
        self.assertEqual(child.stderr, b'')
        original = json.loads(child.stdout)['error']
        with self.assertRaises(DeployError) as caught:
            reader_result(child.stdout)
        self.assertEqual(caught.exception.code, 'RETENTION_READ_FAILED')
        self.assertIn(original['code'], str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__, JobError)
        self.assertEqual(caught.exception.__cause__.as_dict(), original)

    def test_private_message_is_retained_only_in_cause(self):
        message = 'original private route /private/fixture refused'
        with self.assertRaises(DeployError) as caught:
            reader_result(json.dumps({'error': {'code': 'UNAUTHORIZED', 'message': message}}).encode())
        self.assertNotIn('/private/fixture', str(caught.exception))
        self.assertEqual(caught.exception.__cause__.message, message)

    def test_ambiguous_success_never_hides_an_error(self):
        for value in ({'result': {}, 'error': {'code': 'CONFLICT', 'message': 'refused'}},
                      [], None, {'result': []}, {'result': {}, 'extra': True}):
            with self.subTest(value=value), self.assertRaises(DeployError):
                reader_result(json.dumps(value).encode())

    def test_error_text_cannot_enter_public_summary_through_code(self):
        for error in ({'code': 'CONFLICT\nprivate', 'message': 'refused'},
                      {'code': 'X'*65, 'message': 'refused'},
                      {'code': 'CONFLICT', 'message': 'x'*2049},
                      {'code': ['CONFLICT'], 'message': 'refused'}):
            with self.subTest(error=error), self.assertRaises(DeployError) as caught:
                reader_result(json.dumps({'error': error}).encode())
            self.assertIsNone(caught.exception.__cause__)

    def test_duplicate_error_keys_and_oversized_report_refused(self):
        for output in (b'{"error":{},"error":{}}', b' '*(1024*1024+1)):
            with self.assertRaises(DeployError):
                reader_result(output)

    def test_success_is_preserved(self):
        result = {'schema': 'local-hand-retained-readback/v1', 'tasks': [], 'bytes_verified': 0}
        self.assertEqual(reader_result(json.dumps({'result': result}).encode()), result)


class RetentionDeadlineTests(unittest.TestCase):
    def test_live_probes_share_one_deadline_and_late_offline_results_do_not_pass(self):
        profile = {"timeout_seconds": 3, "probes": {"mcp": {"kind": "mcp"}},
                   "guarded_components": {"mcp": {"configuration": "fixture"}}}
        environment = runtime.PlanningEnvironment(profile)
        component = dict(configuration_digest="a"*64, payload_digest="b"*64, running=True)
        selected = dict(selection=dict(node_id="test", deployment_digest="d"*64, components={"mcp": component}))
        proof = dict(component, node_id="test", deployment_digest="d"*64)
        empty = {"schema": "local-hand-retained-readback/v1", "tasks": [], "bytes_verified": 0}
        now, deadlines = 100, []

        def probe(name, *, retention, deadline=None):
            nonlocal now
            deadlines.append(deadline)
            now += 1
            return {"loaded": proof, "readback": {"tasks": []}}

        def offline(*args, **kwargs):
            nonlocal now
            now = kwargs["deadline"]
            return empty

        clock = SimpleNamespace(monotonic=lambda: now)
        with patch.object(runtime, "time", clock), patch.object(retained_probe, "time", clock), \
                patch.object(runtime.startup, "protected_read", return_value=b"{}"), \
                patch.object(environment, "_probe", side_effect=probe):
            self.assertEqual(environment.retained_results(selected), empty)
            with self.subTest("both index reads"):
                self.assertEqual(deadlines, [103, 103])
            component["running"] = False
            with patch.object(retained_reader, "offline_readback", side_effect=offline), \
                    self.subTest("late response"), self.assertRaises(DeployError):
                environment.retained_results(selected)
            with patch.object(retained_reader, "offline_readback", return_value=empty):
                self.assertEqual(environment.retained_results(selected), empty)

    def test_offline_preparation_and_process_start_consume_the_same_deadline(self):
        executable = b"fixture interpreter"
        program = {"path": "python", "sha256": hashlib.sha256(executable).hexdigest()}
        installed = {"payload_digest": "b"*64, "package_root": "runtime", "programs": {"python": program}}
        manager = {"installation": {"installed": installed, "source": {"commit": "c"*40}}}
        config = {"schema": "local-hand-mcp-startup/v1", "manager_socket": "sock",
                  "mode": "read_only", "inputs": {"config": "policy"}}
        contents = {"config": json.dumps(config).encode(), "manager": json.dumps(manager).encode(),
                    "policy": b"{}", "python": executable}
        env = runtime.PlanningEnvironment({"probes": {"mcp": {"kind": "mcp"},
            "manager": {"kind": "resident", "socket": "sock"}}, "guarded_components": {
            "mcp": {"configuration": "config"}, "manager": {"configuration": "manager"}}})
        selected = {"selection": {"components": {"mcp": {"payload_digest": "b"*64}}}}
        now = 0

        def digest(_):
            nonlocal now
            now += 2
            return installed["payload_digest"]

        def launch(*args, **kwargs):
            nonlocal now
            now += 0.5
            return process

        process = MagicMock()
        child = process.__enter__.return_value
        child.returncode = 0
        child.communicate.return_value = (b'{"result":{"schema":"local-hand-retained-readback/v1","tasks":[],"bytes_verified":0}}', b'')
        with patch.object(retained_reader, "time", SimpleNamespace(monotonic=lambda: now)), \
                patch.object(retained_reader.startup, "protected_read", side_effect=lambda p, **kw: contents[p]), \
                patch.object(retained_reader, "data_identity", return_value=(os.geteuid(), os.getegid())), \
                patch("local_hand.provenance.full_payload_digest", side_effect=digest), \
                patch.object(retained_reader.subprocess, "Popen", side_effect=launch) as popen:
            with self.subTest("expired before launch"), self.assertRaises(DeployError):
                retained_reader.offline_readback(env, "mcp", selected, deadline=2)
            with self.subTest("no late process"):
                popen.assert_not_called()
            now = 0
            retained_reader.offline_readback(env, "mcp", selected, deadline=5)
            args, kwargs = child.communicate.call_args
            with self.subTest("child budget"):
                self.assertEqual(json.loads(args[0])["seconds"], 3)
            with self.subTest("wait budget"):
                self.assertEqual(kwargs["timeout"], 2.5)
            child.reset_mock()
            child.communicate.side_effect = [subprocess.TimeoutExpired("reader", 1), (b"", b"")]
            with self.assertRaises(DeployError) as caught:
                retained_reader.offline_readback(env, "mcp", selected, deadline=now+4)
            self.assertEqual(caught.exception.code, "RETENTION_LIMIT")
            child.kill.assert_called_once_with()
            child.communicate.assert_called_with()


if __name__ == '__main__':
    unittest.main()
