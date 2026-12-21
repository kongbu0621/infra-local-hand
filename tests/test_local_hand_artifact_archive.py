"""Optional consumer integration against the installed public Ledger library."""
import hashlib
from contextlib import redirect_stdout
from dataclasses import replace
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

from local_hand_jobs import artifact_archive as consumer

HAS_LEDGER = importlib.util.find_spec("infra_artifact_ledger") is not None
if sys.platform == "linux":
    from local_hand_jobs.evidence import EvidenceError
    from local_hand_jobs.evidence_client import verify_local_bundle
    from test_local_hand_jobs_evidence import EvidenceFixture, OP


def source_zip(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, body in entries:
            archive.writestr(name, body)
    return stream.getvalue()


def source_blobs(files):
    return {name: hashlib.sha1(b"blob " + str(len(value)).encode() + b"\0" + value).hexdigest()
             for name, value in files.items()}


def source_digest(files):
    return consumer._sha(json.dumps(source_blobs(files), sort_keys=True, separators=(",", ":")).encode())


def stage_capture(execution, preparation, *, interpreters=("/python", "/build", "/runtime")):
    probes = ["temp-" + consumer._sha(path.encode())[:12] for path in interpreters]
    names = ([probes[0], "create-build-venv", "create-runtime-venv", probes[1], "install-build-cache",
              "build-wheel", probes[2], "install-wheel", "inspect-runtime"] if preparation
             else [probes[0], "source-unittest", "source-compile"])
    prefix = "business-" + consumer._sha(execution.encode())[:16] + "/"
    checks, logs = [], {}
    for name in names:
        logs[prefix + name + ".stdout"] = b"ok\n"
        logs[prefix + name + ".stderr"] = b""
        checks.append(dict(name=name, outcome="SUCCEEDED", exit_code=0, truncated=False, drain_incomplete=False,
                           bytes_seen=dict(stdout=3, stderr=0), bytes_retained=dict(stdout=3, stderr=0),
                           bytes_discarded=dict(stdout=0, stderr=0)))
    return checks, logs


class BundleFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture = EvidenceFixture(self.root)
        self.descriptor = self.fixture.sealed()
        sealed = self.fixture.store.root / self.descriptor["seal_id"]
        self.evidence = self.root / "downloaded"
        self.evidence.mkdir()
        self.raw = {name: (sealed / stored).read_bytes() for name, stored in
                    (("evidence.zip", "evidence.zip"), ("evidence.manifest", "manifest.json"),
                     ("evidence.seal", "seal.json"))}
        for name, raw in self.raw.items():
            (self.evidence / name).write_bytes(raw)

    def verify(self, files):
        return verify_local_bundle(files["evidence.zip"], files["evidence.manifest"], files["evidence.seal"],
            operation_id=OP, seal_id=self.descriptor["seal_id"], seal_sha256=self.descriptor["seal_sha256"])

    def sealed_job(self, fixture=None):
        fixture = fixture or self.fixture
        record = fixture.store.seal(OP)
        directory = fixture.store.root / record["seal_id"]
        files = {name: (directory / stored).read_bytes() for name, stored in
                 (("evidence.zip", "evidence.zip"), ("evidence.manifest", "manifest.json"),
                  ("evidence.seal", "seal.json"))}
        status = dict(operation_id=OP, request_digest="a" * 64, lifecycle="TERMINAL",
            phase="EXITED", outcome="SUCCEEDED", evidence="SEALED", event_seq=10,
            seal_refs=[{key: record[key] for key in ("seal_id", "seal_sha256")}])
        raw = consumer._json(dict(structuredContent=status, isError=False))
        files["status.json"] = raw
        return files, raw, record

    def workspace_job(self, *, report=None, edit=None, workspace=None, stage=None, facts=None,
                      omit=(), prefix=None, extra=None, duplicate=False, no_op=False, bindings=None):
        """Seal after applying the differences so even negative cases verify as bundles."""
        from local_hand_jobs.result_reader import result_name
        fixture = EvidenceFixture(Path(tempfile.mkdtemp(dir=self.root)))
        snapshot = replace(fixture.snapshot, bindings=bindings or fixture.snapshot.bindings)
        execution = f"job-{OP}-business"
        prefix = prefix or "business-" + consumer._sha(execution.encode())[:16]
        before, after = b"old\n", b"old\n" if no_op else b"new\n"
        proposal = dict(schema_version="lh-workspace-edit-v1", scope="TASK_OWNED_COPY",
            source_ref="project:test", source_commit="a" * 40, relative_path="hello.txt",
            validation_ref="core", original_modified=False, read_back_verified=True,
            before_sha256=consumer._sha(before), after_sha256=consumer._sha(after))
        final = dict(proposal, validation_succeeded=True, edited_file_unchanged_by_validation=True,
                     git_status="" if no_op else " M hello.txt\n?? generated.txt\n")
        payload = {"workspace-before.txt": before, "workspace-after.txt": after,
                   "workspace.patch": b"" if no_op else b"proposal",
                   "workspace-final.patch": b"" if no_op else b"includes test output",
                   "workspace-edit.json": consumer._json(dict(proposal, **(edit or {}))),
                   "workspace-result.json": json.dumps(dict(final, **(report or {})), indent=1).encode(),
                   "workspace-validation.stdout": b"", "workspace-validation.stderr": b"OK\n"}
        payload.update(extra or {})
        sizes = dict(stdout=0, stderr=3)
        check = dict(name="workspace-validation", exit_code=0, outcome="SUCCEEDED",
                     truncated=False, drain_incomplete=False, bytes_seen=sizes, bytes_retained=sizes,
                     bytes_discarded=dict(stdout=0, stderr=0))
        check.update(stage or {})
        result = dict(execution_id=execution, phase="business", outcome="SUCCEEDED",
            effects_checked=True, business_started=True, bindings=snapshot.bindings,
            facts=dict(source_commit=proposal["source_commit"], inputs_stable=True),
            stages=[check, check] if duplicate else [check], workspace=dict(final, **(workspace or {})))
        result["facts"].update(facts or {})
        for key in omit:
            if key in result:
                del result[key]
            else:
                del payload[key]
        name = result_name(execution)
        content = {prefix + "/" + key: raw for key, raw in payload.items()}
        members = (*snapshot.members, name, *content)
        result["evidence_snapshot"] = dict(members=list(members))
        content[name] = consumer._json(result)
        (fixture.source / prefix).mkdir(mode=0o700, exist_ok=True)
        for member, raw in content.items():
            path = fixture.source / member
            path.write_bytes(raw)
            path.chmod(0o600)
        proof = dict(state="EXITED", execution_id=execution, helper_result_verified=True,
                     future_start_blocked=True, tree_exited=True, collectors_stopped=True,
                     writers_stopped=True, effects_checked=True, exit_code=0, result=result)
        events = ((1, "ACCEPTED", {}),
                  (4, "EXECUTION_INTENT", dict(phase="BUSINESS", handles={"business": {"execution_id": execution}})),
                  (7, "EXECUTION_EXIT", dict(phase="AWAITING_SEAL", outcome="SUCCEEDED",
                                             runner_result=result, exit_proof=proof)))
        fixture.snapshot = replace(snapshot, members=members,
            quiescence=replace(snapshot.quiescence, execution_id=execution),
            broker_events=tuple(dict(snapshot.broker_events[-1], seq=seq, kind=kind, data_json=json.dumps(data))
                                for seq, kind, data in events))
        files, raw, seal = self.sealed_job(fixture)
        verify_local_bundle(files["evidence.zip"], files["evidence.manifest"], files["evidence.seal"],
            operation_id=OP, seal_id=seal["seal_id"], seal_sha256=seal["seal_sha256"])
        return files, consumer._sha(raw)


@unittest.skipUnless(sys.platform == "linux", "Linux local evidence consumer")
class LocalBundleTests(BundleFixture, unittest.TestCase):
    def test_retained_bundle_and_each_changed_artifact(self):
        self.assertEqual(self.verify(self.raw)["operation_id"], OP)
        for name in self.raw:
            with self.subTest(name=name):
                changed = dict(self.raw)
                changed[name] += b"x"
                with self.assertRaises(EvidenceError):
                    self.verify(changed)

    def test_completed_task_excludes_reconciliation_status_and_evidence(self):
        # Observations have the parent's operation ID and request digest, but
        # their own outcome. A successful observation can follow a cancelled job.
        rid = "e013f084-1e57-4c43-8edc-361a363d658d"
        snapshot = self.fixture.snapshot
        self.fixture.snapshot = replace(snapshot, reconcile_id=rid, event_seq=9,
            previous_seal_id=self.descriptor["seal_id"],
            quiescence=replace(snapshot.quiescence, event_seq=9),
            broker_events=({"seq": 9, "namespace": "reconcile", "id": rid,
                            "kind": "OBSERVATION_EXIT", "observed_at": 2, "data_json": "{}"},))
        observation = self.fixture.store.seal(OP)
        directory = self.fixture.store.root / observation["seal_id"]
        files = {"evidence.zip": (directory / "evidence.zip").read_bytes(),
                 "evidence.manifest": (directory / "manifest.json").read_bytes(),
                 "evidence.seal": (directory / "seal.json").read_bytes()}
        manifest = verify_local_bundle(files["evidence.zip"], files["evidence.manifest"], files["evidence.seal"],
            operation_id=OP, seal_id=observation["seal_id"], seal_sha256=observation["seal_sha256"])
        self.assertEqual(manifest["reconcile_id"], rid)

        def source(bundle, descriptor, **fields):
            status = dict(operation_id=OP, request_digest="a" * 64, lifecycle="TERMINAL",
                phase="EXITED", outcome="SUCCEEDED", evidence="SEALED",
                seal_refs=[{key: descriptor[key] for key in ("seal_id", "seal_sha256")}], **fields)
            raw = consumer._json(dict(structuredContent=status, isError=False))
            return consumer._source({**bundle, "status.json": raw}, "test:local-hand", consumer._sha(raw))

        parent = source(self.raw, self.descriptor, reconciliations=[{"reconcile_id": rid}])
        self.assertEqual(parent["seal_id"], self.descriptor["seal_id"])
        for label, bundle, descriptor, fields in (
            ("observation", files, observation, dict(reconcile_id=rid)),
            ("status only", self.raw, self.descriptor, dict(reconcile_id=rid)),
            ("seal only", files, observation, {}),
        ):
            with self.subTest(label=label):
                with self.assertRaises(consumer.ArchiveError) as raised:
                    source(bundle, descriptor, **fields)
                self.assertEqual(raised.exception.code, "INVALID_INPUT")

    def test_workspace_reports_must_belong_to_the_executed_edit(self):
        for no_op in (False, True):
            files, digest = self.workspace_job(no_op=no_op)
            source = consumer._source(files, "test:instance", digest)
            self.assertEqual(source["workspace"]["git_status"], "" if no_op else " M hello.txt\n?? generated.txt\n")
        for change in (
            dict(report={"relative_path": "other.txt"}), dict(edit={"validation_ref": "other"}),
            dict(edit={"original_modified": 0}), dict(workspace={"validation_succeeded": 1}),
            dict(facts={"source_commit": "b" * 40}), dict(facts={"inputs_stable": 1}),
            dict(prefix="business-0123456789abcdef"), dict(omit=["workspace"]),
            dict(omit=["workspace-result.json"]), dict(omit=["workspace-edit.json"]),
            dict(omit=["workspace.patch"]), dict(omit=["workspace-final.patch"]),
            dict(omit=["workspace", "workspace-result.json"]),
            dict(omit=["workspace", "stages", "workspace-result.json", "workspace-edit.json"]),
            dict(bindings={"source_commit": "b" * 40}),
        ):
            with self.subTest(change=change):
                files, digest = self.workspace_job(**change)
                with self.assertRaises(consumer.ArchiveError):
                    consumer._source(files, "test:instance", digest)

    def test_workspace_validation_requires_complete_successful_capture(self):
        for change in (
            dict(omit=["stages"]), dict(duplicate=True), dict(stage={"name": "other"}),
            dict(stage={"outcome": "FAILED"}), dict(stage={"exit_code": 1}), dict(stage={"exit_code": False}),
            dict(stage={"truncated": True}), dict(stage={"drain_incomplete": True}),
            dict(stage={"bytes_retained": dict(stdout=False, stderr=3)}),
            dict(stage={"bytes_seen": dict(stdout=0, stderr=4)}),
            dict(stage={"bytes_discarded": dict(stdout=1, stderr=0)}),
            dict(omit=["workspace-validation.stdout"]), dict(extra={"workspace-validation.stderr": b""}),
        ):
            with self.subTest(change=change):
                files, digest = self.workspace_job(**change)
                with self.assertRaises(consumer.ArchiveError):
                    consumer._source(files, "test:instance", digest)

    def test_success_requires_the_original_frozen_execution_exit(self):
        snapshot = self.fixture.snapshot
        exit_event = snapshot.broker_events[-1]
        # All of these archives have valid ZIP, manifest and seal digests.
        # Only the successful original execution can support the supplied status.
        for case, event, digest in (
            ("success", exit_event, "a" * 64),
            ("failed", dict(exit_event, data_json='{"outcome":"FAILED"}'), "a" * 64),
            ("cancelled", dict(exit_event, data_json='{"outcome":"CANCELLED"}'), "a" * 64),
            ("unknown", dict(exit_event, data_json='{"outcome":"UNKNOWN"}'), "a" * 64),
            ("no outcome", dict(exit_event, data_json='{}'), "a" * 64),
            ("ambiguous", dict(exit_event, data_json='{"outcome":"FAILED","outcome":"SUCCEEDED"}'), "a" * 64),
            ("wrong event", dict(exit_event, kind="OBSERVATION_EXIT"), "a" * 64),
            ("different request", exit_event, "b" * 64),
        ):
            with self.subTest(case=case):
                self.fixture.snapshot = replace(snapshot, broker_events=(event,), bindings={"request_digest": digest})
                files, raw, record = self.sealed_job()
                if case == "success":
                    self.assertEqual(consumer._source(files, "test:local-hand", consumer._sha(raw))["seal_id"],
                                     record["seal_id"])
                else:
                    with self.assertRaises(consumer.ArchiveError):
                        consumer._source(files, "test:local-hand", consumer._sha(raw))

    def test_sealed_execution_members_must_match_the_original_job_and_cutoff(self):
        from local_hand_jobs import evidence
        encode = evidence._json
        for case, member, change in (
            ("log owner", "events", lambda log: log.update(operation_id="different")),
            ("round", "events", lambda log: log.update(reconcile_id="other-round")),
            ("cutoff type", "events", lambda log: log.update(event_seq=7.0)),
            ("namespace", "events", lambda log: log["events"][0].update(namespace="reconcile")),
            ("last event", "events", lambda log: log["events"][0].update(seq=6)),
            ("proof owner", "proof", lambda stop: stop.update(operation_id="other")),
            ("proof cutoff", "proof", lambda stop: stop["proof"].update(event_seq=8)),
            ("writer flag", "proof", lambda stop: stop["proof"].update(writers_stopped=1)),
        ):
            def inconsistent(value):
                if isinstance(value, dict) and member in value and value.get("schema_version") in (
                        "lh-evidence-events-v1", "lh-evidence-stop-proof-v1"):
                    value = json.loads(encode(value))
                    change(value)
                return encode(value)

            with self.subTest(case=case):
                # Introduce the inconsistency before the store computes any digests.
                with mock.patch.object(evidence, "_json", inconsistent):
                    files, raw, record = self.sealed_job()
                verify_local_bundle(files["evidence.zip"], files["evidence.manifest"], files["evidence.seal"],
                    operation_id=OP, seal_id=record["seal_id"], seal_sha256=record["seal_sha256"])
                with self.assertRaises(consumer.ArchiveError) as raised:
                    consumer._source(files, "test:local-hand", consumer._sha(raw))
                self.assertEqual(raised.exception.code, "INVALID_INPUT")

    def test_job_exit_must_match_business_intent_proof_and_sealed_result(self):
        from local_hand_jobs.result_reader import result_name
        snapshot = self.fixture.snapshot
        execution = f"job-{OP}-business"
        other = "reconcile-e013f084-1e57-4c43-8edc-361a363d658d-reconcile"
        name = result_name(execution)
        members = (*snapshot.members, name)
        payload = self.fixture.source / name

        def event(seq, kind, data):
            return dict(snapshot.broker_events[0], seq=seq, kind=kind, data_json=json.dumps(data))

        cases = (
            "valid", "late helper error", "lost launch receipt", "foreign proof", "preflight proof", "wrong intent",
            "wrong launch", "unstarted", "wrong status", "unverified error", "unchecked effects",
            "different result", "round result", "failed result", "foreign exit", "missing result",
            "wrong file", "typed file", "wrong members", "wrong bindings", "wrong phase",
            "foreign grant", "foreign budget", "wrong verification type", "omitted verification",
        )
        for case in cases:
            with self.subTest(case=case):
                handle = dict(execution_id=execution)
                owner = dict(namespace="job", operation_id=OP, record_id=OP)
                grant = dict(owner, phase="business", execution_id=execution)
                intent = dict(phase="BUSINESS", handles={"business": dict(handle)},
                              execution_budget=dict(owner, grants={"business": grant}))
                launch = dict(handles={"business": dict(handle, phase="business", job_key=OP)})
                result = dict(execution_id=execution, phase="business", outcome="SUCCEEDED",
                    effects_checked=True, business_started=True, facts={}, bindings=dict(snapshot.bindings),
                    evidence_snapshot=dict(members=list(members)))
                proof = dict(state="EXITED", execution_id=execution, helper_result_verified=True,
                    future_start_blocked=True, tree_exited=True, collectors_stopped=True,
                    writers_stopped=True, effects_checked=True, exit_code=0, result=result)
                data = dict(phase="AWAITING_SEAL", outcome="SUCCEEDED", business_started=True,
                            runner_result=result, exit_proof=proof)
                stop = execution
                if case == "foreign proof":
                    stop = other
                elif case == "preflight proof":
                    stop = f"job-{OP}-preflight"
                elif case == "wrong intent":
                    intent["handles"]["business"]["execution_id"] = other
                elif case == "wrong launch":
                    launch["handles"]["business"]["job_key"] = "other"
                elif case == "unstarted":
                    data["business_started"] = False
                elif case in ("unverified error", "late helper error"):
                    proof.update(exit_code=1, helper_result_verified=case == "late helper error")
                elif case == "unchecked effects":
                    proof["effects_checked"] = 1
                elif case == "different result":
                    proof["result"] = dict(result, outcome="FAILED")
                elif case == "round result":
                    result.update(phase="reconcile", execution_id=other)
                elif case == "failed result":
                    result["outcome"] = "FAILED"
                elif case == "foreign exit":
                    proof["execution_id"] = other
                elif case == "wrong members":
                    result["evidence_snapshot"]["members"] = [name]
                elif case == "wrong bindings":
                    result["bindings"] = {"source_sha256": "b" * 64}
                elif case == "wrong phase":
                    intent["phase"] = "RECONCILE"
                elif case == "foreign grant":
                    grant["execution_id"] = other
                elif case == "foreign budget":
                    intent["execution_budget"]["record_id"] = "other"
                elif case == "wrong verification type":
                    proof["helper_result_verified"] = 1
                elif case == "omitted verification":
                    del proof["helper_result_verified"]
                missing = case in ("missing result", "omitted verification")
                if missing:
                    payload.unlink(missing_ok=True)
                    result["evidence_snapshot"]["members"] = list(snapshot.members)
                else:
                    stored = dict(result)
                    if case == "wrong file":
                        stored["outcome"] = "FAILED"
                    if case == "typed file":
                        stored["effects_checked"] = 1
                    payload.write_text(json.dumps(stored))
                    payload.chmod(0o600)
                events = (event(1, "ACCEPTED", {}), event(4, "EXECUTION_INTENT", intent),
                          event(5, "LAUNCH_ENQUEUED", launch), event(7, "EXECUTION_EXIT", data))
                if case == "lost launch receipt":
                    events = events[:2] + events[-1:]
                self.fixture.snapshot = replace(snapshot, broker_events=events,
                    members=snapshot.members if missing else members,
                    quiescence=replace(snapshot.quiescence, execution_id=stop))
                files, raw, record = self.sealed_job()
                if case == "wrong status":
                    response = json.loads(raw)
                    response["structuredContent"]["business_started"] = False
                    files["status.json"] = raw = consumer._json(response)
                if case in ("valid", "late helper error", "lost launch receipt"):
                    self.assertEqual(consumer._source(files, "test:local-hand", consumer._sha(raw))["seal_id"],
                                     record["seal_id"])
                else:
                    with self.assertRaises(consumer.ArchiveError) as raised:
                        consumer._source(files, "test:local-hand", consumer._sha(raw))
                    self.assertEqual(raised.exception.code, "INVALID_INPUT")

    def test_compact_exit_cannot_use_another_broker_execution(self):
        snapshot = self.fixture.snapshot
        for execution in (f"reconcile-{OP}-reconcile", f"job-{OP}-evidence",
                          "job-e013f084-1e57-4c43-8edc-361a363d658d-business"):
            with self.subTest(execution=execution):
                self.fixture.snapshot = replace(snapshot, quiescence=replace(
                    snapshot.quiescence, execution_id=execution))
                files, raw, _ = self.sealed_job()
                with self.assertRaises(consumer.ArchiveError) as raised:
                    consumer._source(files, "test:local-hand", consumer._sha(raw))
                self.assertEqual(raised.exception.code, "INVALID_INPUT")

    def test_status_sequence_when_present_must_follow_the_frozen_exit(self):
        for seq in (True, 7.5, 6, 7):
            with self.subTest(seq=seq):
                status = dict(operation_id=OP, request_digest="a" * 64, lifecycle="TERMINAL",
                    phase="EXITED", outcome="SUCCEEDED", evidence="SEALED", event_seq=seq,
                    seal_refs=[{k: self.descriptor[k] for k in ("seal_id", "seal_sha256")}])
                raw = consumer._json(status)
                with self.assertRaises(consumer.ArchiveError):
                    consumer._source({**self.raw, "status.json": raw}, "test:local-hand", consumer._sha(raw))

    def test_seal_reference_fields_cannot_supply_verifier_arguments(self):
        reference = {key: self.descriptor[key] for key in ("seal_id", "seal_sha256")}
        for extra in ({"operation_id": OP}, {"reconcile_id": None}, {"maximum": 1024}):
            status = dict(operation_id=OP, request_digest="a" * 64, lifecycle="TERMINAL",
                phase="EXITED", outcome="SUCCEEDED", evidence="SEALED", seal_refs=[dict(reference, **extra)])
            raw = consumer._json(status)
            with self.subTest(extra):
                with self.assertRaises(consumer.ArchiveError) as caught:
                    consumer._source({**self.raw, "status.json": raw}, "test:local-hand", consumer._sha(raw))
                self.assertEqual(caught.exception.code, "INVALID_INPUT")

    def test_wrong_operation_and_expansion_budget_rejected(self):
        with self.assertRaises(EvidenceError):
            verify_local_bundle(*[self.raw[n] for n in ("evidence.zip", "evidence.manifest", "evidence.seal")],
                operation_id="another-task", seal_id=self.descriptor["seal_id"],
                seal_sha256=self.descriptor["seal_sha256"])
        with self.assertRaises(EvidenceError):
            verify_local_bundle(*[self.raw[n] for n in ("evidence.zip", "evidence.manifest", "evidence.seal")],
                operation_id=OP, seal_id=self.descriptor["seal_id"],
                seal_sha256=self.descriptor["seal_sha256"], maximum=1)


@unittest.skipUnless(sys.platform == "linux", "Linux local evidence consumer")
class PublishedStatusTests(unittest.TestCase):
    """Exercise the public broker view and actual seals with the synthetic OS manager."""

    def new_jobs(self):
        from test_local_hand_jobs_integration import JobIntegrationTests
        jobs = JobIntegrationTests()
        jobs.setUp()
        self.addCleanup(jobs.tearDown)
        return jobs

    def prepare(self, key):
        return self.jobs.run_job(key, "ledger.prepare", {"source_ref": "source", "build_cache_ref": "cache"})

    def source(self, status):
        ref, = status["seal_refs"]
        directory = self.jobs.store.root / ref["seal_id"]
        files = {name: (directory / stored).read_bytes() for name, stored in
                 (("evidence.zip", "evidence.zip"), ("evidence.manifest", "manifest.json"),
                  ("evidence.seal", "seal.json"))}
        raw = consumer._json(status)
        return consumer._source(dict(files, **{"status.json": raw}), "test:broker", consumer._sha(raw))

    def rejected(self, status):
        with self.assertRaises(consumer.ArchiveError) as error:
            self.source(status)
        self.assertEqual(error.exception.code, "INVALID_INPUT")

    def test_published_exit_is_distinct_from_the_frozen_business_exit(self):
        self.jobs = self.new_jobs()
        status = self.jobs.run_job("inspect", "host.inspect")
        proof = status["exit_proof"]
        self.assertEqual(self.source(status)["operation_id"], status["operation_id"])
        # Compact responses can omit the proof or its helper exit code.
        self.source({k: v for k, v in status.items() if k != "exit_proof"})
        self.source(dict(status, exit_proof={k: v for k, v in proof.items() if k != "exit_code"}))
        for key, value in (("future_start_blocked", False), ("tree_exited", False),
                           ("collectors_stopped", False), ("writers_stopped", 1), ("effects_checked", False),
                           ("exit_code", 1), ("exit_code", False), ("exit_code", None)):
            with self.subTest(key=key, value=value):
                self.rejected(dict(status, exit_proof=dict(proof, **{key: value})))
        for change in (dict(exit_proof=None), dict(exit_proof={}), dict(helper_started=False),
                       dict(helper_started=1), dict(side_effects="UNOBSERVED")):
            with self.subTest(change=change):
                self.rejected(dict(status, **change))

    def test_prepared_output_belongs_to_the_original_seal(self):
        self.jobs = self.new_jobs()
        status = self.prepare("prepare-one")
        other = self.prepare("prepare-two")
        output = status["outputs"]
        ref = self.jobs.client.prepared_reference(status)
        tested = self.jobs.run_job("source", "ledger.test.source", {"prepared_ref": ref})
        starts = list(self.jobs.manager.started)
        for original in (status, other, tested):
            self.assertEqual(self.source(original)["operation_id"], original["operation_id"])
        self.source({k: v for k, v in status.items() if k != "outputs"})
        with self.subTest(case="consumer of the prepared version"):
            self.rejected(dict(tested, outputs=output))
        for changed in (None, {}, other["outputs"], dict(output, schema_version="unknown"),
                        dict(output, prepared_ref=other["outputs"]["prepared_ref"]),
                        dict(output, source_operation_id=other["operation_id"]),
                        dict(output, seal_ref=other["seal_refs"][0]["seal_id"]),
                        dict(output, source_commit="b" * 40), dict(output, bindings={})):
            with self.subTest(output=changed):
                self.rejected(dict(status, outputs=changed))
        for key in output["bindings"]:
            with self.subTest(binding=key):
                values = dict(output["bindings"], **{key: "d" * 64})
                self.rejected(dict(status, outputs=dict(output, bindings=values)))
        self.assertEqual(self.jobs.manager.started, starts)

    def test_preparation_conflicts_do_not_publish_a_successful_reference(self):
        from local_hand_jobs.contract import JobError

        def changed(handle, plan):
            result = program(handle, plan)
            prepared = result["prepared"]
            if case == "commit":
                prepared["source_commit"] = "b" * 40
            elif case == "digest":
                prepared["bindings"]["wheel_digest"] = "e" * 64
            elif case == "inventory":
                prepared["wheel_digest"] = "e" * 64
            elif case == "scripts":
                prepared["source_blobs"] = {}
            else:
                prepared["readonly_enforced"] = False
            return result

        for case in ("commit", "digest", "inventory", "scripts", "writable"):
            with self.subTest(case=case):
                # Each unresolved publication intentionally retains the original resource barrier.
                jobs = self.new_jobs()
                program = jobs.manager._program
                with mock.patch.object(jobs.manager, "_program", changed):
                    client = jobs.client
                    client.preflight()
                    record = client.reserve_job(case, kind="ledger.prepare", profile_ref="fixture",
                        inputs={"source_ref": "source", "build_cache_ref": "cache"})
                    operation = record["request"]["operation_id"]
                    client.submit(case)
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        jobs.broker.tick()
                        status = jobs.broker.status(operation, jobs.owner)
                        if status["phase"] == "EXITED":
                            break
                        time.sleep(0.005)
                    self.assertEqual(status["phase"], "EXITED")
                    self.assertEqual(status["lifecycle"], "RECONCILE_REQUIRED")
                    self.assertEqual(status["outcome"], "SUCCEEDED")
                    self.assertEqual(status["evidence"], "DURABILITY_UNKNOWN")
                    self.assertEqual(status["outputs"], {})
                    self.assertEqual(status["seal_refs"], [])
                    with self.assertRaises(JobError):
                        client.prepared_reference(status)
                    starts = list(jobs.manager.started)
                    events = jobs.state.events("job", operation)
                    self.assertEqual(events[-1]["kind"], "EVIDENCE_UNCERTAIN")
                    jobs.broker.tick()
                    self.assertEqual(jobs.state.events("job", operation), events)
                    self.assertEqual(jobs.manager.started, starts)
                    if case == "commit":
                        # A prior release already replaced the reason on restart.
                        with jobs.state.transaction() as tx:
                            jobs.state.update(tx, "job", operation, "RECOVERY_BARRIER", dict(recovered=True,
                                gaps=["Business result retained; evidence publication requires recovery"]))
                    jobs.broker.recover()
                    restored = jobs.broker.status(operation, jobs.owner)
                    self.assertEqual(restored["gaps"], status["gaps"])
                    self.assertEqual(restored["exit_proof"], status["exit_proof"])
                    self.assertEqual(restored["evidence"], "DURABILITY_UNKNOWN")
                    self.assertFalse(restored["outputs"])
                    jobs.broker.recover()
                    self.assertEqual(jobs.broker.status(operation, jobs.owner), restored)
                    self.assertEqual(jobs.state.events("job", operation)[:len(events)], events)
                    self.assertEqual(jobs.manager.started, starts)

    def test_prepared_registration_and_catalog_require_the_original_plan(self):
        from local_hand_jobs.contract import JobError
        from local_hand_jobs.ledger_jobs import manifest_digest
        from local_hand_jobs.result_reader import result_name
        self.jobs = self.new_jobs()
        status = self.prepare("plan")
        operation = status["operation_id"]
        before = self.jobs.state.events("job", operation)
        broker = self.jobs.broker
        for case in ("valid", "cache", "source", "wheel path", "missing pair"):
            with self.subTest(case=case):
                # Work on a detached copy of the compact fixture's record.
                row = self.jobs.state.get("job", operation)
                record, plan = row["record"], row["plan"]["execution"]
                result = record["runner_result"]
                prepared = result["prepared"]
                execution = "job-" + operation + "-business"
                site = {"runtime-venv/lib/python3.12/site-packages/test.py": "c" * 64}
                prepared["files"].update(site)
                bound = prepared["bindings"]
                bound.update(source_commit=prepared["source_commit"],
                             runtime_digest=prepared["files"]["runtime-venv/bin/python"],
                             installed_payload_digest=consumer._sha(json.dumps(site).encode()),
                             source_digest=manifest_digest(plan["source"]["blobs"]))
                facts = dict(bound, inputs_stable=True, cache_digest=manifest_digest(plan["build_cache"]["files"]))
                checks, logs = stage_capture(execution, True, interpreters=(
                    plan["python"], prepared["build_python"], prepared["runtime_python"]))
                result.update(execution_id=execution, facts=facts, bindings=bound, phase="business",
                              effects_checked=True, helper_started=True, stages=checks)
                result["evidence_snapshot"]["members"].extend(logs)
                result["evidence_snapshot"]["members"].append(result_name(execution))
                if case != "missing pair":
                    result["evidence_snapshot"]["members"].extend(["prepared-source.zip", "prepared-wheel.whl"])
                if case == "cache":
                    plan["build_cache"]["files"]["extra.whl"] = "f" * 64
                if case == "source":
                    plan["source"]["blobs"]["extra.py"] = "e" * 40
                if case == "wheel path":
                    plan["prepared"]["wheel"] += ".other"
                seal, = record["seals"]
                seal["bindings"].update(bound)
                record["frozen_snapshot"]["bindings"] = seal["bindings"]
                pending = dict(row, record=dict(record, seals=[]))
                if case == "valid":
                    self.assertIn("prepared_facts", broker._seal_changes(pending, seal, "SUCCEEDED"))
                else:
                    with self.assertRaises(JobError) as caught:
                        broker._seal_changes(pending, seal, "SUCCEEDED")
                    self.assertEqual(caught.exception.code, "CONFLICT")
                record["prepared_facts"].update(prepared)
                with mock.patch.object(broker, "registry") as catalog:
                    broker._catalog(row)
                    self.assertEqual(catalog.register_prepared.call_count, int(case == "valid"))
                    catalog.register_evidence.assert_called_once()
        self.assertEqual(self.jobs.state.events("job", operation), before)
        self.assertEqual(broker.status(operation, self.jobs.owner), status)

    def test_prepared_wheel_bytes_are_checked_before_publication(self):
        from local_hand_jobs.result_reader import result_name
        sources = {"source.py": b"pass\n"}
        for case in ("valid", "changed", "no-source", "no-wheel", "no-payload"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root:
                fixture = EvidenceFixture(Path(root))
                members = ["stdout.log"]
                payload = {result_name(fixture.snapshot.quiescence.execution_id): b"{}"}
                if case not in ("no-wheel", "no-payload"):
                    payload["prepared-wheel.whl"] = b"other" if case == "changed" else b"wheel"
                if case not in ("no-source", "no-payload"):
                    payload["prepared-source.zip"] = source_zip(sources.items())
                for name, raw in payload.items():
                    members.append(name)
                    (fixture.source / name).write_bytes(raw)
                    (fixture.source / name).chmod(0o600)
                fixture.snapshot = replace(fixture.snapshot, members=tuple(members),
                    bindings=dict(prepared_ref="prepared-" + OP, source_operation_id=OP,
                                  wheel_digest=consumer._sha(b"wheel"), source_digest=source_digest(sources)))
                if case == "valid":
                    fixture.sealed()
                else:
                    with self.assertRaises(EvidenceError) as caught:
                        fixture.sealed()
                    self.assertEqual(caught.exception.code, "CONFLICT")
                    self.assertIn("wheel digest", str(caught.exception))
                    self.assertEqual(fixture.registered, {})

    def test_source_stage_conflict_retains_evidence_without_confirming_success(self):
        from local_hand_jobs.ledger_jobs import manifest_digest
        from local_hand_jobs.result_reader import result_name

        def program(handle, plan):
            result = original(handle, plan)
            execution = handle["execution_id"]
            prepared = plan["execution"]["prepared"]
            checks, logs = stage_capture(execution, False, interpreters=[prepared["build_python"]])
            facts = {k: result["bindings"][k] for k in ("source_commit", "source_digest", "environment_fingerprint")}
            facts.update(inputs_stable=True, prepared_digest=manifest_digest(prepared["files"]))
            if case == "compile":
                checks[-1].update(exit_code=1, outcome="FAILED")
            elif case == "inventory":
                facts["prepared_digest"] = "a" * 64
            result.update(phase="business", execution_id=execution, stages=checks, facts=facts,
                          helper_started=True, effects_checked=True)
            snapshot = result["evidence_snapshot"]
            snapshot["members"].extend([*logs, result_name(execution)])
            logs[result_name(execution)] = consumer._json(result)
            for name, body in logs.items():
                path = Path(snapshot["root"]) / name
                path.parent.mkdir(mode=0o700, exist_ok=True)
                path.write_bytes(body)
                path.chmod(0o600)
            return result

        for case in ("valid", "compile", "inventory"):
            with self.subTest(case=case):
                self.jobs = jobs = self.new_jobs()
                prepared = self.prepare("prepare")
                ref = jobs.client.prepared_reference(prepared)
                original = jobs.manager._program
                with mock.patch.object(jobs.manager, "_program", program):
                    jobs.client.preflight()
                    request = jobs.client.reserve_job(case, kind="ledger.test.source", profile_ref="fixture",
                        inputs={"prepared_ref": ref})["request"]
                    operation = request["operation_id"]
                    jobs.client.submit(case)
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        jobs.broker.tick()
                        status = jobs.broker.status(operation, jobs.owner)
                        if status["phase"] == "EXITED":
                            break
                        time.sleep(0.005)
                self.assertFalse(jobs.manager.errors)
                self.assertEqual(status["evidence"], "SEALED")
                if case == "valid":
                    self.assertEqual(self.source(status)["outcome"], "SUCCEEDED")
                else:
                    self.assertEqual(status["outcome"], "UNKNOWN")
                    self.assertEqual(status["lifecycle"], "RECONCILE_REQUIRED")
                    self.assertEqual(len(status["seal_refs"]), 1)
                    self.rejected(status)
                    starts = list(jobs.manager.started)
                    jobs.broker.recover()
                    jobs.broker.tick()
                    self.assertEqual(jobs.manager.started, starts)
                    self.assertEqual(jobs.broker.status(operation, jobs.owner)["outcome"], "UNKNOWN")


@unittest.skipUnless(sys.platform == "linux", "Linux local evidence consumer")
class PreparedSourceTests(BundleFixture, unittest.TestCase):
    admitted = {"README.md": b"original\n", "src/示例.py": b"x = 1\n", "empty": b""}

    def source_fixture(self, raw):
        fixture = EvidenceFixture(Path(tempfile.mkdtemp(dir=self.root)))
        wheel = b"test wheel"
        bindings = dict(prepared_ref="prepared-" + OP, source_operation_id=OP, source_commit="a" * 40,
            wheel_digest=consumer._sha(wheel), installed_payload_digest="a" * 64,
            runtime_digest="b" * 64, environment_fingerprint="c" * 64,
            source_digest=source_digest(self.admitted))
        members = {"prepared-wheel.whl": wheel, "prepared-source.zip": raw}
        for name, body in members.items():
            path = fixture.source / name
            path.write_bytes(body)
            path.chmod(0o600)
        fixture.snapshot = replace(fixture.snapshot, bindings=bindings, members=(*fixture.snapshot.members, *members))
        return fixture

    def invalid_sources(self):
        entries = list(self.admitted.items())
        yield "same length", source_zip([("README.md", b"modified\n"), *entries[1:]])
        yield "missing", source_zip(entries[1:])
        yield "renamed", source_zip([("OTHER.md", entries[0][1]), *entries[1:]])
        yield "extra", source_zip([*entries, ("extra", b"")])
        with self.assertWarns(UserWarning):
            repeated = source_zip([*entries, entries[0]])
        yield "duplicate", repeated
        yield "empty archive", source_zip([])
        yield "broken archive", b"incomplete"
        yield "CRC", source_zip(entries).replace(b"original\n", b"modified\n")
        link = zipfile.ZipInfo("README.md")
        link.external_attr = 0o120777 << 16
        yield "link", source_zip([(link, entries[0][1]), *entries[1:]])

    def test_source_inventory_precedes_publication(self):
        for case, raw in self.invalid_sources():
            with self.subTest(case=case):
                fixture = self.source_fixture(raw)
                with self.assertRaises(EvidenceError) as caught:
                    fixture.store.seal(OP)
                self.assertEqual(caught.exception.code, "CONFLICT")
                self.assertEqual(fixture.registered, {})
                self.assertEqual((fixture.source / "prepared-source.zip").read_bytes(), raw)

    def test_read_checks_legacy_payload_after_validating_outer_digests(self):
        from local_hand_jobs import evidence_client
        for case, raw in self.invalid_sources():
            with self.subTest(case=case):
                fixture = self.source_fixture(raw)
                # Model the previous publisher. All seal, ZIP and member digests
                # are real. Restore the normal reader before any verification.
                with mock.patch.object(evidence_client, "validate_prepared_source", create=True):
                    files, status, seal = self.sealed_job(fixture)
                verify_local_bundle(files["evidence.zip"], files["evidence.manifest"], files["evidence.seal"],
                    operation_id=OP, seal_id=seal["seal_id"], seal_sha256=seal["seal_sha256"])
                with self.assertRaises(consumer.ArchiveError) as caught:
                    consumer._source(files, "test:prepared", consumer._sha(status))
                self.assertEqual(caught.exception.code, "INVALID_INPUT")

    def helper_inventory(self, snapshot):
        site = {"runtime-venv/lib/python3.12/site-packages/示例.py": "d" * 64}
        snapshot.bindings["installed_payload_digest"] = consumer._sha(json.dumps(site, sort_keys=True).encode())
        bindings = {k: v for k, v in snapshot.bindings.items() if k not in ("prepared_ref", "source_operation_id")}
        files = {"source/" + name: consumer._sha(body) for name, body in self.admitted.items()}
        files.update({"build-venv/bin/python": "b" * 64, "runtime-venv/bin/python": "b" * 64,
                      "wheels/test.whl": bindings["wheel_digest"], **site})
        root = "/work/" + OP
        prepared = dict(root=root, source_root=root + "/source", build_python=root + "/build-venv/bin/python",
                        runtime_python=root + "/runtime-venv/bin/python", wheel=root + "/wheels/test.whl",
                        source_commit=bindings["source_commit"], wheel_digest=bindings["wheel_digest"],
                        readonly_enforced=True, source_blobs=source_blobs(self.admitted), files=files, bindings=bindings)
        facts = {key: bindings[key] for key in ("source_digest", "source_commit", "environment_fingerprint")}
        return prepared, dict(facts, inputs_stable=True)

    def test_prepared_source_must_match_the_helper_inventory_and_input_observation(self):
        self.helper_result("valid").sealed()
        for case in ("blobs", "files", "input", "commit"):
            with self.subTest(case=case):
                fixture = self.helper_result(case)
                with self.assertRaises(EvidenceError) as caught:
                    fixture.store.seal(OP)
                self.assertEqual(caught.exception.code, "CONFLICT")
                self.assertEqual(fixture.registered, {})

    def helper_result(self, case, *, followup=False, change=None):
        from local_hand_jobs.result_reader import result_name
        fixture = self.source_fixture(source_zip(self.admitted.items()))
        snapshot = fixture.snapshot
        prepared, facts = self.helper_inventory(snapshot)
        files = prepared["files"]
        if case == "blobs":
            prepared["source_blobs"] = {}
        elif case == "files":
            del files["source/README.md"]
        elif case == "input":
            facts["source_digest"] = "e" * 64
        elif case == "commit":
            facts["source_commit"] = "e" * 40
        elif case == "environment":
            facts["environment_fingerprint"] = "e" * 64
        elif case == "unstable":
            facts["inputs_stable"] = 1
        elif case == "missing interpreter":
            del files["build-venv/bin/python"]
        elif case == "site":
            files[next(name for name in files if "/site-packages/" in name)] = "f" * 64
        elif case == "empty site":
            prepared["files"] = {k: v for k, v in files.items() if "/site-packages/" not in k}
        elif case == "wheel":
            files["wheels/test.whl"] = "f" * 64
        elif case == "runtime":
            files["runtime-venv/bin/python"] = "f" * 64
        elif case == "build path":
            prepared["build_python"] = prepared["runtime_python"]
        elif case == "runtime path":
            prepared["runtime_python"] = prepared["build_python"]
        elif case == "source path":
            prepared["source_root"] = prepared["root"] + "/build-source"
        elif case == "wheel path":
            prepared["wheel"] = prepared["root"] + "/wheels/missing.whl"
        else:
            self.assertEqual(case, "valid")
        execution = f"job-{OP}-business"
        name = result_name(execution)
        checks, logs = stage_capture(execution, not followup)
        result = dict(execution_id=execution, phase="business", outcome="SUCCEEDED", effects_checked=True,
                      helper_started=True, business_started=True, prepared=prepared, facts=facts,
                      bindings=prepared["bindings"], stages=checks)
        if followup:
            for filename in ("prepared-source.zip", "prepared-wheel.whl"):
                (fixture.source / filename).unlink()
            snapshot = replace(snapshot, members=("stdout.log",), bindings=prepared["bindings"])
            del result["prepared"]
            facts["prepared_digest"] = "a" * 64
        if change:
            change(result, logs)
        for filename, content in logs.items():
            target = fixture.source / filename
            target.parent.mkdir(exist_ok=True, mode=0o700)
            target.write_bytes(content)
            target.chmod(0o600)
        members = (*snapshot.members, name, *logs)
        result["evidence_snapshot"] = dict(members=list(members))
        (fixture.source / name).write_bytes(consumer._json(result))
        (fixture.source / name).chmod(0o600)
        proof = dict(state="EXITED", execution_id=execution, helper_result_verified=True,
                     future_start_blocked=True, tree_exited=True, collectors_stopped=True,
                     writers_stopped=True, effects_checked=True, exit_code=0, result=result)
        if "phase" not in result:
            del proof["helper_result_verified"]  # Early helper predates verified late results.
        data = dict(phase="AWAITING_SEAL", outcome="SUCCEEDED", business_started=True,
                    runner_result=result, exit_proof=proof)
        intent = dict(phase="BUSINESS", handles=dict(business=dict(execution_id=execution)))
        event, = snapshot.broker_events
        events = (dict(event, seq=4, kind="EXECUTION_INTENT", data_json=json.dumps(intent)),
                  dict(event, data_json=json.dumps(data)))
        fixture.snapshot = replace(snapshot, broker_events=events, members=members,
                                   quiescence=replace(snapshot.quiescence, execution_id=execution))
        return fixture

    conflicts = ("environment", "unstable", "missing interpreter", "site", "empty site", "wheel",
                 "runtime", "build path", "runtime path", "source path", "wheel path")

    def test_prepared_installation_checked_before_seal(self):
        files, raw, seal = self.sealed_job(self.helper_result("valid"))
        self.assertEqual(consumer._source(files, "test:prepared", consumer._sha(raw))["seal_id"], seal["seal_id"])
        for case in self.conflicts:
            with self.subTest(case=case):
                fixture = self.helper_result(case)
                with self.assertRaises(EvidenceError) as caught:
                    fixture.store.seal(OP)
                self.assertEqual(caught.exception.code, "CONFLICT")
                self.assertEqual(fixture.registered, {})

    def test_legacy_prepared_installation_checked_after_outer_verification(self):
        from local_hand_jobs import ledger_jobs
        for case in self.conflicts:
            with self.subTest(case=case):
                fixture = self.helper_result(case)
                with mock.patch.object(ledger_jobs, "validate_prepared_observation", create=True):
                    files, raw, seal = self.sealed_job(fixture)
                verify_local_bundle(files["evidence.zip"], files["evidence.manifest"], files["evidence.seal"],
                    operation_id=OP, seal_id=seal["seal_id"], seal_sha256=seal["seal_sha256"])
                with self.assertRaises(consumer.ArchiveError) as caught:
                    consumer._source(files, "test:prepared", consumer._sha(raw))
                self.assertEqual(caught.exception.code, "INVALID_INPUT")
                self.assertIn("Prepared output differs", str(caught.exception))

    def test_source_identity_uses_paths_and_bytes_in_any_order(self):
        for entries in (self.admitted.items(), reversed(self.admitted.items())):
            fixture = self.source_fixture(source_zip(entries))
            files, status, seal = self.sealed_job(fixture)
            source = consumer._source(files, "test:prepared", consumer._sha(status))
            self.assertEqual(source["seal_sha256"], seal["seal_sha256"])

    def test_ledger_stages_and_capture_must_confirm_success(self):
        from local_hand_jobs import ledger_jobs
        changes = {
            "failed": lambda r, logs: r["stages"][-1].update(outcome="FAILED"),
            "nonzero": lambda r, logs: r["stages"][-1].update(exit_code=1),
            "boolean": lambda r, logs: r["stages"][-1].update(exit_code=False),
            "missing": lambda r, logs: r["stages"].pop(),
            "order": lambda r, logs: r["stages"].append(r["stages"].pop(-2)),
            "duplicate": lambda r, logs: r["stages"].append(r["stages"][-1]),
            "probe": lambda r, logs: r["stages"][0].update(exit_code=9),
            "truncated": lambda r, logs: r["stages"][-1].update(truncated=True),
            "drain": lambda r, logs: r["stages"][-1].update(drain_incomplete=True),
            "discarded": lambda r, logs: r["stages"][-1]["bytes_discarded"].update(stderr=1),
            "counter": lambda r, logs: r["stages"][-1]["bytes_seen"].update(stderr=False),
            "helper": lambda r, logs: r.update(helper_started=False),
            "log": lambda r, logs: logs.update({next(iter(logs)): b"shorter or longer"}),
            "missing log": lambda r, logs: logs.popitem(),
            "extra log": lambda r, logs: logs.update({next(iter(logs)).split("/")[0] + "/extra.stderr": b""}),
        }
        for followup in (False, True):
            if followup:
                changes.update(source=lambda r, logs: r["facts"].update(source_digest="b" * 64),
                               commit=lambda r, logs: r["facts"].update(source_commit="c" * 40),
                               stable=lambda r, logs: r["facts"].update(inputs_stable=1),
                               inventory=lambda r, logs: r["facts"].pop("prepared_digest"))
            for case, change in changes.items():
                fixture = self.helper_result("valid", followup=followup, change=change)
                with self.subTest(followup=followup, case=case, path="publish"):
                    with self.assertRaises(EvidenceError) as error:
                        fixture.store.seal(OP)
                    self.assertEqual(error.exception.code, "CONFLICT")
                    self.assertFalse(fixture.registered)
                with self.subTest(followup=followup, case=case, path="read"):
                    with mock.patch.object(ledger_jobs, "validate_ledger_success", create=True):
                        files, raw, seal = self.sealed_job(fixture)
                    verify_local_bundle(files["evidence.zip"], files["evidence.manifest"], files["evidence.seal"],
                        operation_id=OP, seal_id=seal["seal_id"], seal_sha256=seal["seal_sha256"])
                    with self.assertRaises(consumer.ArchiveError) as error:
                        consumer._source(files, "test:stages", consumer._sha(raw))
                    self.assertEqual(error.exception.code, "INVALID_INPUT")
                    self.assertIn("Ledger stages", str(error.exception))

    def test_fixed_ledger_success_and_early_transcripts_without_probe_entries(self):
        def early(result, logs):
            del result["phase"]
            result["stages"] = [s for s in result["stages"] if not s["name"].startswith("temp-")]
        for followup in (False, True):
            for change in (None, early):
                with self.subTest(followup=followup, early=bool(change)):
                    fixture = self.helper_result("valid", followup=followup, change=change)
                    files, raw, _ = self.sealed_job(fixture)
                    self.assertEqual(consumer._source(files, "test:stages", consumer._sha(raw))["outcome"], "SUCCEEDED")


@unittest.skipUnless(sys.platform == "linux" and HAS_LEDGER, "Install verified optional Ledger wheel for integration")
class ArchiveTests(BundleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        import infra_artifact_ledger
        self.api = infra_artifact_ledger
        self.store = self.root / "archive"
        self.status = dict(operation_id=OP, request_digest="a" * 64,
            lifecycle="TERMINAL", phase="EXITED", outcome="SUCCEEDED", evidence="SEALED",
            observed_at=1.5, seal_refs=[{key: self.descriptor[key] for key in ("seal_id", "seal_sha256")}])
        self.status_path = self.root / "status.json"
        self.save_status()

    def save_status(self):
        self.status_path.write_bytes(consumer._json(self.status))
        self.digest = hashlib.sha256(self.status_path.read_bytes()).hexdigest()

    def archive(self):
        return consumer.archive_result(self.store, producer="test:local-hand", status_path=self.status_path,
                                       status_sha256=self.digest, evidence_dir=self.evidence)

    def resume(self):
        return consumer.resume_archive(self.store, producer="test:local-hand", operation_id=OP)

    def read(self, result, name="restored"):
        return consumer.read_version(self.store, artifact_id=result["artifact_id"],
                                     version_id=result["version_id"], output=self.root / name)

    def verification(self):
        with self.api.open(self.store / "ledger.sqlite") as ledger:
            return ledger.verify()

    def test_archive_restart_precise_read_and_retry_without_original_inputs(self):
        result = self.archive()
        self.assertFalse(result["reused"])
        counts = self.verification()
        self.assertEqual(counts["counts"]["versions"], 1)
        self.assertEqual(counts["counts"]["idempotency_records"], 2)
        shutil.rmtree(self.fixture.store.root)
        shutil.rmtree(self.evidence)
        self.status_path.unlink()
        arguments = ["read", "--store", str(self.store), "--artifact-id", result["artifact_id"],
                     "--version-id", result["version_id"], "--output", str(self.root / "reopened")]
        # A genuinely new interpreter uses the same public command. It receives
        # no callback and has neither original inputs nor an executing service.
        script = "import sys; sys.path.insert(0, sys.argv.pop(1)); from local_hand_jobs.artifact_archive import main; raise SystemExit(main())"
        output = subprocess.run([sys.executable, "-I", "-B", "-c", script,
            str(Path(consumer.__file__).parents[1]), *arguments], capture_output=True, timeout=30)
        self.assertEqual(output.returncode, 0, output.stdout + output.stderr)
        self.assertTrue(json.loads(output.stdout)["content_verified"])
        for name, raw in self.raw.items():
            self.assertEqual((self.root / "reopened" / name).read_bytes(), raw)
        recovered = self.resume()
        self.assertTrue(recovered["reused"])
        self.assertEqual((recovered["artifact_id"], recovered["version_id"], recovered["recorded_at"]),
                         (result["artifact_id"], result["version_id"], result["recorded_at"]))
        self.assertEqual(self.verification(), counts)

    def test_initialization_guard_failure_can_resume_an_empty_database(self):
        publish = consumer._publish_files
        def interrupted(parent, name, files):
            if name == "database-initialized":
                raise OSError("interrupted before initialization guard publication")
            return publish(parent, name, files)
        with mock.patch.object(consumer, "_publish_files", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.archive()
        self.assertFalse((self.store / "database-initialized").exists())
        self.assertTrue((self.store / "ledger.sqlite").is_file())
        self.assertEqual(self.verification()["counts"]["idempotency_records"], 0)
        result = self.resume()
        self.assertEqual(result["status"], "ARCHIVED")
        self.assertEqual(self.verification()["counts"]["idempotency_records"], 2)
        self.assertEqual(consumer.recovery_checkpoint(self.store)["status"], "RECOVERY_CHECKPOINT")

    def legacy_device_number(self, *, version=2):
        """Model a prior boot's device number; keep the actual DB inode/bytes."""
        marker = self.store / "database-initialized"
        identity = consumer._database_identity(self.store / "ledger.sqlite")
        identity = dict(identity, device=identity["device"] + 1)
        if version == 1:
            (marker / "format.json").write_bytes(consumer._json(dict(schema_version="lh-artifact-store-v1")))
            (marker / "database-identity").mkdir(mode=0o700)
            (marker / "database-identity/identity.json").write_bytes(consumer._json(identity))
        else:
            (marker / "format.json").write_bytes(consumer._json(dict(
                schema_version="lh-artifact-store-v2", database_identity=identity)))
        for reservation in self.store.glob("request-task-*"):
            saved = json.loads((reservation / "identity.json").read_bytes())
            saved["database_identity"] = identity
            (reservation / "identity.json").write_bytes(consumer._json(saved))
        return hashlib.sha256((self.store / "ledger.sqlite").read_bytes()).hexdigest()

    def test_new_store_survives_device_renumbering_but_rejects_other_filesystem(self):
        first = self.archive()
        physical = consumer._physical_database_identity(self.store / "ledger.sqlite")
        with mock.patch.object(consumer, "_physical_database_identity",
                               return_value=dict(physical, device=physical["device"] + 1)):
            self.assertTrue(self.read(first)["content_verified"])
            self.assertTrue(self.resume()["reused"])
        with mock.patch.object(consumer, "_physical_database_identity",
                               return_value=dict(physical, filesystem_id=physical["filesystem_id"] + 1)):
            with self.assertRaises(consumer.ArchiveError):
                self.read(first, "wrong-fs")

    def test_new_store_missing_filesystem_binding_cannot_silently_rebind(self):
        first = self.archive()
        path = self.store / "database-initialized/format.json"
        value = json.loads(path.read_bytes()); value.pop("filesystem_binding")
        path.write_bytes(consumer._json(value))
        with self.assertRaises(consumer.ArchiveError):
            self.read(first)

    def test_legacy_trusted_binding_preserves_records_and_restores_exact_read_resume(self):
        for version in (1, 2):
            with self.subTest(version=version):
                self.store = self.root / ("legacy-" + str(version))
                first = self.archive()
                checkpoint = self.legacy_device_number(version=version)
                before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                with self.assertRaises(consumer.ArchiveError):
                    self.read(first, "not-bound-" + str(version))
                with mock.patch.object(self.api, "initialize", side_effect=AssertionError("must not initialize")):
                    result = consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
                self.assertFalse(result["reused"])
                self.assertEqual(result["ledger_writes"], 0)
                self.assertTrue(consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)["reused"])
                self.assertTrue(self.read(first, "bound-" + str(version))["content_verified"])
                resumed = self.resume()
                self.assertEqual(resumed["version_id"], first["version_id"])
                self.assertEqual(resumed["recorded_at"], first["recorded_at"])
                self.assertTrue(resumed["reused"])
                for path, raw in before.items():
                    self.assertEqual(path.read_bytes(), raw, str(path))

    def test_legacy_binding_rejects_wrong_checkpoint_replacement_and_sidecars(self):
        self.archive()
        checkpoint = self.legacy_device_number()
        before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
        with self.assertRaises(consumer.ArchiveError):
            consumer.bind_filesystem(self.store, expected_database_sha256="0" * 64)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.store / "ledger.sqlite") + suffix)
            sidecar.symlink_to(self.root / "missing")
            with self.assertRaises(consumer.ArchiveError):
                consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
            sidecar.unlink()
        path = self.store / "ledger.sqlite"
        path.rename(self.root / "original-database")
        shutil.copy2(self.root / "original-database", path)
        with self.assertRaises(consumer.ArchiveError):
            consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
        self.assertFalse((self.store / "database-initialized/filesystem-binding").exists())
        for path, raw in before.items():
            self.assertEqual(path.read_bytes(), raw)

    def test_legacy_binding_rejects_missing_confirmed_operation_without_replay(self):
        original = self.store / "ledger.sqlite"
        # Keep a valid empty DB checkpoint, then roll back only its bytes after
        # archiving. A matching caller hash must not overrule an external receipt.
        self.store.mkdir(mode=0o700)
        with self.api.initialize(original):
            pass
        empty = original.read_bytes()
        self.archive()
        self.legacy_device_number()
        original.write_bytes(empty)
        checkpoint = hashlib.sha256(empty).hexdigest()
        with self.assertRaises(consumer.ArchiveError):
            consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
        self.assertEqual(original.read_bytes(), empty)
        self.assertFalse((self.store / "database-initialized/filesystem-binding").exists())

    def test_filesystem_binding_cli_in_a_separate_process(self):
        first = self.archive()
        checkpoint = self.legacy_device_number()
        script = "import sys;sys.path.insert(0,sys.argv.pop(1));from local_hand_jobs.artifact_archive import main;raise SystemExit(main())"
        result = subprocess.run([sys.executable, "-I", "-B", "-c", script,
            str(Path(consumer.__file__).parents[1]), "bind-filesystem", "--store", str(self.store),
            "--expected-database-sha256", checkpoint], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "FILESYSTEM_BOUND")
        self.assertTrue(self.read(first)["content_verified"])

    def test_filesystem_binding_rejects_crosswired_requests_without_receipt_writes(self):
        for missing_append_receipt in (False, True):
            with self.subTest(missing_append_receipt=missing_append_receipt):
                self.store = self.root / ("crosswired-" + str(missing_append_receipt))
                self.archive()
                checkpoint = self.legacy_device_number()
                task = next(self.store.glob("task-*"))
                reservation = next(self.store.glob("request-task-*"))
                # The DB is intact, but a copied append request occupies the
                # create slot. Its claimed kind must not select another receipt.
                (task / "create.json").write_bytes((task / "append.json").read_bytes())
                if missing_append_receipt:
                    (reservation / "append_version").rename(self.root / "saved-append-receipt")
                before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                with self.assertRaises(consumer.ArchiveError):
                    consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
                self.assertEqual(before, {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()})

    def test_filesystem_binding_checks_create_implied_by_append_receipt(self):
        self.archive()
        self.legacy_device_number()
        reservation = next(self.store.glob("request-task-*"))
        (reservation / "create_artifact").rename(self.root / "saved-create-receipt")
        database = self.store / "ledger.sqlite"
        with sqlite3.connect(database) as connection:
            connection.execute("DELETE FROM operations WHERE kind='create_artifact'")
        # Valid Ledger structure alone does not prove the consumer's original
        # create exists: imported records need not have a local create operation.
        self.verification()
        before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
        with self.assertRaises(consumer.ArchiveError):
            consumer.bind_filesystem(self.store,
                expected_database_sha256=hashlib.sha256(database.read_bytes()).hexdigest())
        self.assertEqual(before, {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()})

    def test_filesystem_binding_rejects_requests_from_another_task(self):
        for case in ("create_artifact", "append_version", "implied-create"):
            with self.subTest(case=case):
                self.store = self.root / ("foreign-request-" + case)
                self.archive()
                consumer.archive_result(self.store, producer="test:another-hand", status_path=self.status_path,
                    status_sha256=self.digest, evidence_dir=self.evidence)
                self.legacy_device_number()
                task = self.store / consumer._task_name("test:local-hand", OP)
                other = self.store / consumer._task_name("test:another-hand", OP)
                reservation = self.store / ("request-" + task.name)
                other_reservation = self.store / ("request-" + other.name)
                kind = "create_artifact" if case == "implied-create" else case
                filename = "create.json" if kind == "create_artifact" else "append.json"
                original = json.loads((task / filename).read_bytes())
                (task / filename).write_bytes((other / filename).read_bytes())
                if case == "implied-create":
                    (reservation / kind).rename(self.root / "saved-implied-create-receipt")
                    with sqlite3.connect(self.store / "ledger.sqlite") as connection:
                        connection.execute("DELETE FROM operations WHERE scope=? AND kind=? AND key=?",
                            (original["idempotency_scope_ref"], kind, original["idempotency_key"]))
                else:
                    (reservation / kind / "commit.json").write_bytes(
                        (other_reservation / kind / "commit.json").read_bytes())
                # Each substituted request/receipt pair is valid for the other
                # task; neither may establish this task's original history.
                self.verification()
                before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                with self.assertRaises(consumer.ArchiveError):
                    consumer.bind_filesystem(self.store,
                        expected_database_sha256=hashlib.sha256((self.store / "ledger.sqlite").read_bytes()).hexdigest())
                self.assertEqual(before, {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()})

    def test_filesystem_binding_rejects_changed_mapping_and_allows_repaired_retry(self):
        self.archive()
        checkpoint = self.legacy_device_number()
        task = next(self.store.glob("task-*"))
        reservation = next(self.store.glob("request-task-*"))
        mapping = task / "binding.json"
        guard = reservation / "identity.json"
        original_mapping, original_guard = mapping.read_bytes(), guard.read_bytes()
        for field, value in (("token", "f" * 32), ("schema_version", "unknown"),
                             ("status_sha256", "not-a-digest"), ("token", None)):
            with self.subTest(field=field, value=value):
                changed = dict(json.loads(original_mapping), **{field: value})
                mapping.write_bytes(consumer._json(changed))
                guard.write_bytes(consumer._json(dict(json.loads(original_guard), binding=changed)))
                before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                with self.assertRaises(consumer.ArchiveError):
                    consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
                self.assertEqual(before, {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()})
        mapping.write_bytes(original_mapping)
        guard.write_bytes(original_guard)
        self.assertFalse(consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)["reused"])
        self.assertTrue(self.resume()["reused"])

    def test_filesystem_binding_requires_original_reservation_bytes(self):
        for version in (1, 2):
            for mutation in ("whitespace", "extra-field", "device-type", "inode-type"):
                with self.subTest(version=version, mutation=mutation):
                    self.store = self.root / ("reservation-" + str(version) + "-" + mutation)
                    first = self.archive()
                    checkpoint = self.legacy_device_number(version=version)
                    guard = next(self.store.glob("request-task-*")) / "identity.json"
                    original = guard.read_bytes()
                    changed = json.loads(original)
                    if mutation == "whitespace":
                        raw = original + b"\n"
                    elif mutation == "extra-field":
                        raw = consumer._json(dict(changed, extra=True))
                    else:
                        field = mutation.removesuffix("-type")
                        changed["database_identity"][field] = float(changed["database_identity"][field])
                        raw = consumer._json(changed)
                    guard.write_bytes(raw)
                    before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                    with self.api.open(self.store / "ledger.sqlite") as ledger:
                        ledger_type = type(ledger)
                    with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("binding cannot replay")):
                        with self.assertRaises(consumer.ArchiveError) as denied:
                            consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
                        self.assertEqual(denied.exception.code, "INTEGRITY_FAILURE")
                        self.assertEqual(before, {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()})
                        guard.write_bytes(original)
                        self.assertFalse(consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)["reused"])
                        self.assertTrue(consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)["reused"])
                        resumed = self.resume()
                    self.assertTrue(resumed["reused"])
                    self.assertEqual((first["artifact_id"], first["version_id"], first["recorded_at"]),
                                     (resumed["artifact_id"], resumed["version_id"], resumed["recorded_at"]))
                    self.assertEqual(original, guard.read_bytes())
                    self.assertEqual(checkpoint, hashlib.sha256((self.store / "ledger.sqlite").read_bytes()).hexdigest())

    def test_existing_filesystem_binding_still_checks_original_reservation_bytes(self):
        self.archive()
        checkpoint = self.legacy_device_number()
        consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
        guard = next(self.store.glob("request-task-*")) / "identity.json"
        original = guard.read_bytes()
        guard.write_bytes(original + b"\n")
        before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
        with self.assertRaises(consumer.ArchiveError) as denied:
            consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
        self.assertEqual(denied.exception.code, "INTEGRITY_FAILURE")
        self.assertEqual(before, {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()})
        guard.write_bytes(original)
        self.assertTrue(consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)["reused"])
        self.assertTrue(self.resume()["reused"])

    def test_filesystem_binding_preserves_partial_archives_and_missing_receipts(self):
        for state in ("create-only", "missing-create-receipt", "missing-append-receipt"):
            with self.subTest(state=state):
                self.store = self.root / state
                if state == "create-only":
                    ensure = consumer._ensure_operation
                    def stop_after_create(ledger, raw, **kwargs):
                        result = ensure(ledger, raw, **kwargs)
                        if json.loads(raw)["operation_kind"] == "create_artifact":
                            raise OSError("interrupted before append")
                        return result
                    with mock.patch.object(consumer, "_ensure_operation", side_effect=stop_after_create):
                        with self.assertRaises(OSError):
                            self.archive()
                else:
                    self.archive()
                    reservation = next(self.store.glob("request-task-*"))
                    kind = "create_artifact" if state == "missing-create-receipt" else "append_version"
                    (reservation / kind).rename(self.root / ("saved-" + state))
                checkpoint = self.legacy_device_number()
                before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                with self.api.open(self.store / "ledger.sqlite") as ledger:
                    ledger_type = type(ledger)
                with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("verification cannot execute")):
                    result = consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
                self.assertEqual(result["ledger_writes"], 0)
                after = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                binding_file = self.store / "database-initialized/filesystem-binding/identity.json"
                self.assertEqual(set(after) - set(before), {binding_file})
                self.assertEqual(before, {p: raw for p, raw in after.items() if p != binding_file})

    def test_filesystem_binding_publication_failure_retries_without_replay(self):
        from local_hand_jobs import evidence
        for after_rename in (False, True):
            with self.subTest(after_rename=after_rename):
                self.store = self.root / ("publish-" + str(after_rename))
                first = self.archive()
                checkpoint = self.legacy_device_number()
                before = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                publish = evidence._publish_create_only
                def interrupted(source, target):
                    if after_rename:
                        publish(source, target)
                    raise OSError("filesystem binding publication interrupted")
                with mock.patch.object(evidence, "_publish_create_only", side_effect=interrupted):
                    with self.assertRaises(OSError):
                        consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
                failed = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}
                with self.api.open(self.store / "ledger.sqlite") as ledger:
                    ledger_type = type(ledger)
                with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("retry cannot execute")):
                    result = consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)
                self.assertEqual(result["reused"], after_rename)
                for path, raw in before.items():
                    self.assertEqual(path.read_bytes(), raw)
                for path, raw in failed.items():
                    self.assertEqual(path.read_bytes(), raw)
                self.assertTrue(self.read(first, "publication-read-" + str(after_rename))["content_verified"])

    def test_lost_response_after_either_commit_reconciles_original_requests(self):
        original = consumer._ensure_operation
        for kind in ("create_artifact", "append_version"):
            self.store = self.root / kind
            def lose_response(ledger, raw, **kwargs):
                result = original(ledger, raw, **kwargs)
                if json.loads(raw)["operation_kind"] == kind:
                    raise OSError("response lost after commit")
                return result
            with mock.patch.object(consumer, "_ensure_operation", side_effect=lose_response):
                with self.assertRaises(OSError):
                    self.archive()
            staged = next(self.store.glob("task-*"))
            requests = {name: (staged / name).read_bytes() for name in ("create.json", "append.json")}
            result = self.resume()
            self.read(result, name=kind + "-read")
            self.assertEqual(self.verification()["counts"]["versions"], 1)
            self.assertEqual(self.verification()["counts"]["idempotency_records"], 2)
            self.assertEqual(requests, {name: (staged / name).read_bytes() for name in requests})

    def test_read_failure_after_append_can_retry_without_another_write(self):
        with mock.patch.object(consumer, "_load_version", side_effect=OSError("temporary read failure")):
            with self.assertRaises(OSError):
                self.archive()
        counts = self.verification()
        with self.api.open(self.store / "ledger.sqlite") as handle:
            ledger_type = type(handle)
        with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("must reuse commits")):
            self.assertTrue(self.resume()["content_verified"])
        self.assertEqual(self.verification(), counts)

    def test_known_commit_with_damaged_payload_never_returns_success_or_repairs(self):
        result = self.archive()
        # Deliberate offline corruption of this test's private database.
        with sqlite3.connect(self.store / "ledger.sqlite") as connection:
            columns = connection.execute("PRAGMA table_info(payloads)").fetchall()
            data_column = next(row[1] for row in columns if row[1] != "blob_ref")
            connection.execute('UPDATE payloads SET "' + data_column + '" = ?', (b"damaged",))
        for call in (self.resume, lambda: self.read(result)):
            with self.assertRaises(self.api.LedgerError) as error:
                call()
            self.assertEqual(error.exception.code, "INTEGRITY_FAILURE")
        self.assertFalse((self.root / "restored").exists())
        with self.api.open(self.store / "ledger.sqlite") as ledger:
            request = json.loads(next(self.store.glob("task-*/append.json")).read_bytes())
            record = ledger.get_operation(request["idempotency_scope_ref"], "append_version", "append")
            self.assertEqual(record["idempotency_record"]["result_ref"], result["version_id"])

    def test_changed_status_observation_reuses_original_snapshot(self):
        first = self.archive()
        self.status["observed_at"] = 2.5
        self.save_status()
        second = self.archive()
        self.assertEqual(first["version_id"], second["version_id"])
        self.assertTrue(second["reused"])
        self.assertEqual(second["files"]["status.json"], first["files"]["status.json"])

    def test_changed_request_binding_rejected_without_changing_history(self):
        self.archive()
        counts = self.verification()
        self.status["request_digest"] = "b" * 64
        self.save_status()
        with self.assertRaises(consumer.ArchiveError):
            self.archive()
        self.assertEqual(self.verification(), counts)

    def test_unknown_running_unsealed_or_wrong_trusted_digest_rejected_before_staging(self):
        original = dict(self.status)
        for key, value in (("outcome", "UNKNOWN"), ("lifecycle", "RUNNING"),
                           ("phase", "BUSINESS"), ("evidence", "STAGING"),
                           ("reconcile_id", "e013f084-1e57-4c43-8edc-361a363d658d")):
            self.status = dict(original, **{key: value})
            self.save_status()
            with self.assertRaises(consumer.ArchiveError):
                self.archive()
            self.assertFalse(self.store.exists())
        self.status = original
        self.save_status()
        self.digest = "0" * 64
        with self.assertRaises(consumer.ArchiveError):
            self.archive()
        self.assertFalse(self.store.exists())

    def test_wrong_task_seal_or_tool_error_cannot_be_archived(self):
        self.status["operation_id"] = "another-task"
        self.save_status()
        with self.assertRaises(EvidenceError):
            self.archive()
        self.status = dict(structuredContent=self.status, isError=True)
        self.save_status()
        with self.assertRaises(consumer.ArchiveError):
            self.archive()
        self.assertFalse(self.store.exists())

    def test_output_conflict_or_wrong_artifact_preserves_existing_files(self):
        result = self.archive()
        self.read(result)
        original = (self.root / "restored" / "evidence.zip").read_bytes()
        with self.assertRaises(OSError):
            self.read(result)
        self.assertEqual((self.root / "restored" / "evidence.zip").read_bytes(), original)
        with self.assertRaises(self.api.LedgerError):
            self.read(dict(result, artifact_id="artifact:wrong"), "wrong")
        self.assertFalse((self.root / "wrong").exists())

    def test_cli_reports_safe_directory_error_and_allows_corrected_read(self):
        result = self.archive()
        counts = self.verification()
        parent = self.root / "read-output"
        parent.mkdir()
        parent.chmod(0o775)
        args = ["read", "--store", str(self.store), "--artifact-id", result["artifact_id"],
                "--version-id", result["version_id"], "--output", str(parent / "readback")]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(consumer.main(args), 1)
        error = json.loads(output.getvalue())
        self.assertEqual(error["code"], "CONFLICT")
        self.assertIn("directory is not protected", error["message"])
        self.assertNotIn(str(self.root), output.getvalue())
        self.assertFalse((parent / "readback").exists())
        parent.chmod(0o700)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(consumer.main(args), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "READ")
        self.assertEqual(self.verification(), counts)

    def test_changed_journal_cannot_replace_original_request(self):
        self.archive()
        counts = self.verification()
        next(self.store.glob("task-*/append.json")).write_bytes(b"{}")
        with self.assertRaises(consumer.ArchiveError):
            self.resume()
        self.assertEqual(self.verification(), counts)

    def test_missing_database_is_not_recreated(self):
        self.archive()
        (self.store / "ledger.sqlite").rename(self.root / "retained.sqlite")
        with self.assertRaises(consumer.ArchiveError):
            self.resume()
        self.assertFalse((self.store / "ledger.sqlite").exists())

    def test_missing_recovery_directory_cannot_create_a_second_version(self):
        first = self.archive()
        counts = self.verification()
        journal = next(self.store.glob("task-*"))
        retained = self.root / "retained-request"
        journal.rename(retained)
        reservation = next(self.store.glob("request-task-*"))
        for lose_reservation in (False, True):
            if lose_reservation:
                reservation.rename(self.root / "retained-reservation")
            with self.assertRaises(consumer.ArchiveError):
                self.archive()
            self.assertFalse(journal.exists())
            self.assertEqual(self.verification(), counts)
        retained.rename(journal)
        recovered = self.resume()
        self.assertTrue(recovered["reused"])
        self.assertEqual(recovered["recorded_at"], first["recorded_at"])

    def test_missing_recovery_directory_after_create_commit_cannot_allocate_new_identity(self):
        original = consumer._ensure_operation
        def lose_create(ledger, raw, **kwargs):
            original(ledger, raw, **kwargs)
            raise OSError("lost create response")
        with mock.patch.object(consumer, "_ensure_operation", side_effect=lose_create):
            with self.assertRaises(OSError):
                self.archive()
        counts = self.verification()
        self.assertEqual(counts["counts"]["artifacts"], 1)
        self.assertEqual(counts["counts"]["versions"], 0)
        for pattern in ("task-*", "request-task-*"):
            path = next(self.store.glob(pattern))
            path.rename(self.root / path.name)
        with self.assertRaises(consumer.ArchiveError):
            self.archive()
        self.assertEqual(self.verification(), counts)
        for path in self.root.glob("task-*"):
            path.rename(self.store / path.name)
        self.assertEqual(self.resume()["status"], "ARCHIVED")
        self.assertEqual(self.verification()["counts"]["artifacts"], 1)

    def test_replaced_database_is_not_replayed_and_original_can_resume(self):
        first = self.archive()
        original = self.root / "original.sqlite"
        database = self.store / "ledger.sqlite"
        database.rename(original)
        self.api.initialize(database).close()
        empty = self.verification()
        for call in (self.resume, self.archive, lambda: self.read(first)):
            with self.assertRaises(consumer.ArchiveError):
                call()
            self.assertEqual(self.verification(), empty)
        database.rename(self.root / "replacement.sqlite")
        original.rename(database)
        recovered = self.resume()
        self.assertTrue(recovered["reused"])
        self.assertEqual(recovered["recorded_at"], first["recorded_at"])
        self.read(first)

    def test_reservation_checks_missing_global_marker_before_database_mutation(self):
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                self.store = self.root / ("missing" if not replacement else "replaced")
                first = self.archive()
                database = self.store / "ledger.sqlite"
                marker = self.store / "database-initialized"
                saved_database = self.root / (self.store.name + ".sqlite")
                saved_marker = self.root / (self.store.name + "-marker")
                database.rename(saved_database)
                marker.rename(saved_marker)
                if replacement:
                    self.api.initialize(database).close()
                before = {path: path.read_bytes() for path in self.store.rglob("*") if path.is_file()}
                with self.assertRaises(consumer.ArchiveError):
                    self.resume()
                self.assertEqual(database.exists(), replacement)
                self.assertFalse(marker.exists())
                self.assertEqual(before, {path: path.read_bytes() for path in self.store.rglob("*") if path.is_file()})
                if replacement:
                    database.rename(self.root / "retained-replacement.sqlite")
                saved_database.rename(database)
                saved_marker.rename(marker)
                self.assertEqual(self.resume()["recorded_at"], first["recorded_at"])

    def test_in_place_database_rollback_cannot_replay_confirmed_operations(self):
        empty = self.root / "empty.sqlite"
        self.api.initialize(empty).close()
        snapshots = [empty.read_bytes()]
        original = consumer._ensure_operation
        def capture_create(ledger, raw, **kwargs):
            result = original(ledger, raw, **kwargs)
            if json.loads(raw)["operation_kind"] == "create_artifact":
                snapshots.append((self.store / "ledger.sqlite").read_bytes())
            return result
        with mock.patch.object(consumer, "_ensure_operation", side_effect=capture_create):
            first = self.archive()
        database = self.store / "ledger.sqlite"
        complete = database.read_bytes()
        inode = database.stat().st_ino
        for snapshot in snapshots:
            database.write_bytes(snapshot)
            self.assertEqual(database.stat().st_ino, inode)
            with self.api.open(database) as ledger:
                ledger_type = type(ledger)
            with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("confirmed operations must not execute")):
                for call in (self.resume, self.archive):
                    with self.assertRaises(consumer.ArchiveError) as raised:
                        call()
                    self.assertEqual(raised.exception.code, "INTEGRITY_FAILURE")
                    self.assertEqual(database.read_bytes(), snapshot)
        database.write_bytes(complete)
        recovered = self.resume()
        self.assertTrue(recovered["reused"])
        self.assertEqual(recovered["recorded_at"], first["recorded_at"])

    def test_commit_receipt_publication_failure_reconciles_without_repeating_commit(self):
        for kind in ("create_artifact", "append_version"):
            for after_publication in (False, True):
                with self.subTest(kind=kind, after_publication=after_publication):
                    self.store = self.root / (kind + str(after_publication))
                    publish = consumer._publish_files
                    def interrupted(parent, name, files):
                        if name != kind or after_publication:
                            publish(parent, name, files)
                        if name == kind:
                            raise OSError("commit receipt publication interrupted")
                    with mock.patch.object(consumer, "_publish_files", side_effect=interrupted):
                        with self.assertRaises(OSError):
                            self.archive()
                    with self.api.open(self.store / "ledger.sqlite") as ledger:
                        ledger_type = type(ledger)
                    execute = ledger_type.execute
                    calls = []
                    def observed_execute(handle, raw, **kwargs):
                        calls.append(json.loads(raw)["operation_kind"])
                        return execute(handle, raw, **kwargs)
                    with mock.patch.object(ledger_type, "execute", new=observed_execute):
                        recovered = self.resume()
                    self.assertEqual(calls, ["append_version"] if kind == "create_artifact" else [])
                    self.assertEqual(self.verification()["counts"]["versions"], 1)
                    self.assertEqual(self.verification()["counts"]["idempotency_records"], 2)
                    self.read(recovered, name=kind + str(after_publication) + "-read")

    def test_append_receipt_protects_missing_create_receipt_from_reexecution(self):
        first = self.archive()
        database = self.store / "ledger.sqlite"
        complete = database.read_bytes()
        reservation = next(self.store.glob("request-task-*"))
        (reservation / "create_artifact").rename(self.root / "saved-create-receipt")
        empty = self.root / "empty.sqlite"
        self.api.initialize(empty).close()
        database.write_bytes(empty.read_bytes())
        with self.api.open(database) as ledger:
            ledger_type = type(ledger)
        with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("known create must not execute")):
            with self.assertRaises(consumer.ArchiveError) as raised:
                self.resume()
            self.assertEqual(raised.exception.code, "INTEGRITY_FAILURE")
            self.assertEqual(database.read_bytes(), empty.read_bytes())
            database.write_bytes(complete)
            recovered = self.resume()
        self.assertEqual(recovered["recorded_at"], first["recorded_at"])
        self.assertEqual((reservation / "create_artifact/commit.json").read_bytes(),
                         (self.root / "saved-create-receipt/commit.json").read_bytes())

    def test_changed_commit_timestamp_is_not_accepted_as_original_history(self):
        first = self.archive()
        database = self.store / "ledger.sqlite"
        complete = database.read_bytes()
        # Coherent, same-inode rollback/rewrite of this fixture's history.
        with sqlite3.connect(database) as connection:
            raw = connection.execute("SELECT data FROM operations WHERE kind='append_version'").fetchone()[0]
            record = json.loads(raw)
            record["recorded_at"] = "2020-01-01T00:00:00.000000Z"
            connection.execute("UPDATE operations SET data=? WHERE kind='append_version'",
                               (json.dumps(record),))
        changed = database.read_bytes()
        with self.assertRaises(consumer.ArchiveError) as raised:
            self.resume()
        self.assertEqual(raised.exception.code, "INTEGRITY_FAILURE")
        self.assertEqual(database.read_bytes(), changed)
        database.write_bytes(complete)
        self.assertEqual(self.resume()["recorded_at"], first["recorded_at"])

    def test_changed_result_timestamp_is_rejected_before_continuing_archive(self):
        for kind, create_only in (("artifact", False), ("version", False), ("artifact", True)):
            with self.subTest(kind=kind, create_only=create_only):
                self.store = self.root / (kind + str(create_only))
                ensure = consumer._ensure_operation
                def stop_after_create(ledger, raw, **kwargs):
                    result = ensure(ledger, raw, **kwargs)
                    if json.loads(raw)["operation_kind"] == "create_artifact":
                        raise OSError("interrupted before append")
                    return result
                if create_only:
                    with mock.patch.object(consumer, "_ensure_operation", side_effect=stop_after_create):
                        with self.assertRaises(OSError):
                            self.archive()
                else:
                    self.archive()
                database = self.store / "ledger.sqlite"
                original = database.read_bytes()
                # Change only the primary record; its operation and external
                # receipt still retain the original successful timestamp.
                with sqlite3.connect(database) as connection:
                    identity, raw = connection.execute(
                        "SELECT id, data FROM records WHERE kind=?", (kind,)).fetchone()
                    record = json.loads(raw)
                    record["recorded_at"] = "2020-01-01T00:00:00.000000Z"
                    connection.execute("UPDATE records SET data=? WHERE id=?", (json.dumps(record), identity))
                changed = {path: path.read_bytes() for path in self.store.rglob("*") if path.is_file()}
                with self.api.open(database) as ledger:
                    ledger_type = type(ledger)
                with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("inconsistent history must not write")):
                    for call in (self.resume, self.archive):
                        with self.assertRaises(consumer.ArchiveError) as raised:
                            call()
                        self.assertEqual(raised.exception.code, "INTEGRITY_FAILURE")
                        self.assertEqual(changed, {path: path.read_bytes() for path in self.store.rglob("*") if path.is_file()})
                database.write_bytes(original)
                self.assertEqual(self.resume()["status"], "ARCHIVED")
                self.assertEqual(self.verification()["counts"]["versions"], 1)
                self.assertEqual(self.verification()["counts"]["idempotency_records"], 2)

    def test_reservation_publication_failure_can_resume_without_a_prior_write(self):
        original = consumer._publish_files
        def interrupted(parent, name, files):
            original(parent, name, files)
            if name.startswith("request-task-"):
                raise OSError("reservation visible but sync/return failed")
        with mock.patch.object(consumer, "_publish_files", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.archive()
        self.assertEqual(self.verification()["counts"]["artifacts"], 0)
        self.assertEqual(self.resume()["status"], "ARCHIVED")
        self.assertEqual(self.verification()["counts"]["versions"], 1)

    def test_same_operation_from_distinct_producers_has_separate_identity(self):
        first = self.archive()
        second = consumer.archive_result(self.store, producer="test:other-instance",
            status_path=self.status_path, status_sha256=self.digest, evidence_dir=self.evidence)
        self.assertNotEqual(first["artifact_id"], second["artifact_id"])
        self.assertNotEqual(first["version_id"], second["version_id"])
        self.assertEqual(self.verification()["counts"]["versions"], 2)
        self.assertTrue(self.resume()["reused"])
        self.read(second)

    def test_legacy_requests_and_database_remain_readable_without_rewriting_history(self):
        files = dict(self.raw, **{"status.json": self.status_path.read_bytes()})
        files["source.json"] = consumer._json(consumer._source(files, "test:local-hand", self.digest))
        binding = dict(schema_version="lh-artifact-request-v1", producer="test:local-hand",
                       operation_id=OP, status_sha256=self.digest, token="c" * 32)
        create, append, payloads = consumer._requests(binding, files)
        with consumer._locked_store(self.store, create=True):
            consumer._publish_files(self.store, consumer._task_name("test:local-hand", OP),
                dict(files, **{"binding.json": consumer._json(binding), "create.json": create, "append.json": append}))
            consumer._publish_files(self.store, "database-initialized", {
                "format.json": consumer._json(dict(schema_version="lh-artifact-store-v1"))})
            with self.api.initialize(self.store / "ledger.sqlite") as ledger:
                consumer._ensure_operation(ledger, create)
                appended = consumer._ensure_operation(ledger, append, payloads=payloads)
                ledger_type = type(ledger)
        original_files = {path: path.read_bytes() for path in self.store.rglob("*") if path.is_file()}
        counts = self.verification()
        with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("must not rewrite history")):
            recovered = self.resume()
            self.read(recovered)
        self.assertEqual(recovered["recorded_at"], appended["recorded_at"])
        self.assertEqual(self.verification(), counts)
        self.assertEqual(original_files, {path: path.read_bytes() for path in original_files})
        self.assertTrue((self.store / "database-initialized/database-identity/identity.json").is_file())
        # Filesystem maintenance must accept this unchanged v1 token-scoped
        # request, rather than reinterpret it with the newer task-scoped key.
        before_binding = {path: path.read_bytes() for path in self.store.rglob("*") if path.is_file()}
        checkpoint = hashlib.sha256((self.store / "ledger.sqlite").read_bytes()).hexdigest()
        with mock.patch.object(ledger_type, "execute", side_effect=AssertionError("binding must not replay")):
            self.assertFalse(consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)["reused"])
            self.assertTrue(consumer.bind_filesystem(self.store, expected_database_sha256=checkpoint)["reused"])
        self.assertEqual(before_binding, {path: path.read_bytes() for path in before_binding})
        self.assertEqual(self.verification(), counts)
        # The independent reservation also protects older token-scoped requests.
        next(self.store.glob("task-*")).rename(self.root / "legacy-request")
        with self.assertRaises(consumer.ArchiveError):
            self.archive()
        self.assertEqual(self.verification(), counts)

    def test_interruption_after_request_publication_preserves_ids_before_any_ledger_write(self):
        original = consumer._publish_files
        def interrupted(parent, name, files):
            original(parent, name, files)
            if name.startswith("task-"):
                raise OSError("request directory visible, response lost")
        with mock.patch.object(consumer, "_publish_files", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.archive()
        self.assertFalse((self.store / "ledger.sqlite").exists())
        request = json.loads(next(self.store.glob("task-*/append.json")).read_bytes())
        result = self.resume()
        self.assertEqual(result["version_id"], request["body"]["version"]["version_id"])
        self.assertEqual(self.verification()["counts"]["versions"], 1)

    def test_conflicting_committed_request_is_not_accepted_by_metadata_query(self):
        self.archive()
        request = json.loads(next(self.store.glob("task-*/create.json")).read_bytes())
        request["body"]["artifact"]["type_ref"]["type_version"] = "2"
        counts = self.verification()
        with self.api.open(self.store / "ledger.sqlite") as ledger:
            with self.assertRaises(consumer.ArchiveError) as error:
                consumer._ensure_operation(ledger, consumer._json(request))
            self.assertEqual(error.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.verification(), counts)

    def test_oversize_input_rejected_before_creating_store(self):
        with mock.patch.dict(consumer.LIMITS, {"evidence.zip": 1}):
            with self.assertRaises(consumer.LocalHandError):
                self.archive()
        self.assertFalse(self.store.exists())

    def test_read_version_preserves_workspace_boolean_types(self):
        files, digest = self.workspace_job()
        source = consumer._source(files, "test:local-hand", digest)
        # Model a committed version with a self-consistent manifest and blob digests.
        source["workspace"]["original_modified"] = 0
        files["source.json"] = consumer._json(source)
        binding = dict(schema_version="lh-artifact-request-v2", producer="test:local-hand",
                       operation_id=OP, status_sha256=digest, token="d" * 32)
        create, append, payloads = consumer._requests(binding, files)
        with consumer._locked_store(self.store, create=True) as root:
            with consumer._database(root, create=True) as ledger:
                artifact = consumer._ensure_operation(ledger, create)
                version = consumer._ensure_operation(ledger, append, payloads=payloads)
        with self.assertRaises(consumer.ArchiveError) as caught:
            consumer.read_version(self.store, artifact_id=artifact["result_ref"],
                                  version_id=version["result_ref"], output=self.root / "read")
        self.assertEqual(caught.exception.code, "INTEGRITY_FAILURE")
        self.assertFalse((self.root / "read").exists())

    def test_workspace_source_and_before_after_are_bound_to_sealed_members(self):
        for valid in (True, False):
            case = self.root / ("valid" if valid else "invalid")
            case.mkdir()
            fixture = EvidenceFixture(case)
            business = fixture.source / "business"
            business.mkdir(mode=0o700)
            before, after = b"old\n", b"new\n"
            result = dict(schema_version="lh-workspace-edit-v1", scope="TASK_OWNED_COPY",
                source_ref="project:test", source_commit="a" * 40, relative_path="hello.txt",
                validation_ref="core", original_modified=False, read_back_verified=True,
                validation_succeeded=True, edited_file_unchanged_by_validation=True,
                before_sha256=consumer._sha(before) if valid else "0" * 64,
                after_sha256=consumer._sha(after))
            members = {"workspace-result.json": consumer._json(result),
                       "workspace-before.txt": before, "workspace-after.txt": after}
            for name, raw in members.items():
                (business / name).write_bytes(raw)
                (business / name).chmod(0o600)
            fixture.snapshot = replace(fixture.snapshot,
                members=("stdout.log", *("business/" + n for n in members)))
            descriptor = fixture.sealed()
            sealed = fixture.store.root / descriptor["seal_id"]
            status = dict(self.status, seal_refs=[{k: descriptor[k] for k in ("seal_id", "seal_sha256")}])
            files = {"status.json": consumer._json(status), "evidence.zip": (sealed / "evidence.zip").read_bytes(),
                     "evidence.manifest": (sealed / "manifest.json").read_bytes(),
                     "evidence.seal": (sealed / "seal.json").read_bytes()}
            if valid:
                source = consumer._source(files, "test:instance", consumer._sha(files["status.json"]))
                self.assertEqual(source["workspace"]["source_commit"], "a" * 40)
            else:
                with self.assertRaises(consumer.ArchiveError):
                    consumer._source(files, "test:instance", consumer._sha(files["status.json"]))

    def test_concurrent_consumer_is_bounded_and_lock_released_after_failure(self):
        with consumer._locked_store(self.store, create=True):
            with self.assertRaises(consumer.ArchiveError) as raised:
                self.archive()
            self.assertEqual(raised.exception.code, "BUSY")
        self.assertEqual(self.archive()["status"], "ARCHIVED")

    def test_store_symlink_and_symlinked_input_rejected(self):
        destination = self.root / "destination"
        destination.mkdir()
        self.store.symlink_to(destination, target_is_directory=True)
        with self.assertRaises(OSError):
            self.archive()
        self.assertEqual(list(destination.iterdir()), [])
        self.store.unlink()
        self.status_path.rename(self.root / "original-status.json")
        self.status_path.symlink_to(self.root / "original-status.json")
        with self.assertRaises(consumer.LocalHandError):
            self.archive()
        self.assertFalse(self.store.exists())


if __name__ == "__main__":
    unittest.main()
