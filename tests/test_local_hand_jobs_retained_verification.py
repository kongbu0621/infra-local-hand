"""Linux job retention: real SQLite/sealed bytes and authenticated routing."""
import copy
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from local_hand_jobs import cli, maintenance, retained_probe, startup
from local_hand_jobs.broker import Broker
from local_hand_jobs.contract import JobError, canonical_bytes
from local_hand_jobs.state import StateStore
from local_hand_jobs.policy import Policy
from local_hand_mcp.resident import ResidentBroker
from admin.local_hand_deploy.runtime import PlanningEnvironment
import test_local_hand_jobs_integration as integration_fixtures


def production_fixture():
    """Real production storage layout; only the task process is synthetic."""
    class Fixture(integration_fixtures.JobIntegrationTests):
        # Production composition keeps its real filesystem admission. CI
        # supplies a local build root even when the default /tmp is tmpfs.
        temporary_parent = os.environ.get('LOCAL_HAND_VERIFY_ROOT') or None

        def open_backend(self, initialize=False):
            self.policy = Policy(copy.deepcopy(self.config))
            self.registry = integration_fixtures.Registry()
            for name in ("state", "authority", "work", "job-evidence", "temporary", "source-cache", "build-cache"):
                (self.root / name).mkdir(mode=0o700)
            for name in ("synthetic-python", "synthetic-broker.py"):
                (self.root / name).write_text("# synthetic execution fixture\n")
                (self.root / name).chmod(0o600)
            anchor = self.root / "authority" / "authority.json"
            anchor.write_text(json.dumps({"authority_id": self.policy.authority_id,
                "ledger_id": "synthetic-ledger", "state_root": self.policy.broker_root}))
            anchor.chmod(0o600)
            self.manager = integration_fixtures.SyntheticManager(self.root)
            self.manager.scan = lambda units: {"status": "READY"}
            self.broker = cli._compose_broker(self.policy, self.manager, initialize=initialize)
            self.state, self.store = self.broker.state, self.broker.evidence
            self.runner = self.broker.runner
            self.manager.store = self.store
        def tearDown(self):
            if self.broker is not None:
                cli.close_service(self.broker, None)
                self.broker = self.state = None
            super().tearDown()
    return Fixture()


class RetainedReadbackTests(unittest.TestCase):
    def setUp(self):
        self.f = integration_fixtures.JobIntegrationTests(); self.f.setUp(); self.addCleanup(self.f.tearDown)
        self.status = self.f.run_job("retained-probe", "host.inspect")
        self.state = StateStore(self.f.state.path, self.f.policy.authority_id, "synthetic-ledger", read_only=True)
        self.addCleanup(self.state.close)
        self.broker = Broker(self.state, self.f.policy, self.f.registry, None, evidence=self.f.store)
        self.addCleanup(self.broker.close)
        def authorize(principal, operation):
            with self.state.transaction() as tx:
                self.broker._row(tx, "job", operation, principal, "lh:evidence")
        self.f.store.authorize = authorize
        self.events = self.f.state.events("job", self.status["operation_id"])
        self.starts = list(self.f.manager.started)

    def call(self, request):
        return retained_probe.handle(self.broker, request)

    def capture(self, call=None, **kwargs):
        return retained_probe.collect(call or self.call, deadline=time.monotonic()+10, **kwargs)

    def test_index_checks_stored_requests_and_parent_even_without_evidence(self):
        from local_hand_jobs.contract import request_digest
        op = self.status["operation_id"]
        rid = "82307f70-ea5a-47d0-8ef8-f23c172e6f26"
        request = self.state.get("job", op)["request"]
        # Historical requests remain readable after expiry, including retired kinds.
        request.update(expires_at=1, kind="ledger.test.local_a2", inputs={"runtime_ref": "original"})
        digest = request["request_digest"] = request_digest(request)
        observation = dict(operation_id=op, reconcile_id=rid, expected_request_digest=digest)
        for case in ("valid", "wrong column", "changed input", "different id", "orphan",
                     "wrong owner", "wrong round", "wrong expected digest", "wrong parent"):
            with self.subTest(case=case):
                path = self.f.root / (case + ".sqlite")
                writer = StateStore(path, self.f.policy.authority_id, "synthetic-ledger", initialize=True)
                try:
                    job, check = dict(request), dict(observation)
                    if case == "changed input":
                        job["expires_at"] += 1
                    if case == "different id":
                        job["operation_id"] = rid
                        job["request_digest"] = request_digest(job)
                    if case == "wrong round":
                        check["reconcile_id"] = op
                    if case == "wrong expected digest":
                        check["expected_request_digest"] = "b"*64
                    with writer.transaction() as tx:
                        if case != "orphan":
                            writer.insert(tx, "job", op, op, "owner",
                                          "b"*64 if case == "wrong column" else job["request_digest"],
                                          job, {}, 10)
                        writer.insert(tx, "reconcile", rid, rid if case == "wrong parent" else op,
                                      "other" if case == "wrong owner" else "owner",
                                      job["request_digest"], check, {}, 10)
                finally:
                    writer.close()
                state = StateStore(path, self.f.policy.authority_id, "synthetic-ledger", read_only=True)
                reader = None
                try:
                    reader = Broker(state, self.f.policy, integration_fixtures.Registry(), None)
                    if case == "valid":
                        self.assertEqual(retained_probe.index(reader), [
                            dict(operation_id=op, principal_id="owner", request_digest=digest)])
                    else:
                        with self.assertRaises(JobError) as caught:
                            retained_probe.index(reader)
                        self.assertEqual(caught.exception.code, "CONFLICT")
                finally:
                    if reader is not None:
                        reader.close()
                    state.close()

    def test_damaged_current_record_cannot_hide_registered_seals_or_change_outcome(self):
        from local_hand_jobs.state import encoded
        op = self.status["operation_id"]
        rid = "6b0347b8-2190-4253-b87d-77f534d26a42"
        self.f.callback("lh_job_reconcile", dict(operation_id=op, reconcile_id=rid,
            expected_request_digest=self.status["request_digest"]))
        self.f.finish(op, rid)
        self.f.store.list_seals = self.broker.list_seals
        baseline = self.capture()
        self.assertEqual(len(baseline["tasks"][0]["artifacts"]), 6)
        starts = list(self.f.manager.started)
        for namespace, identity in (("job", op), ("reconcile", rid)):
            events = self.f.state.events(namespace, identity)
            original = self.state.get(namespace, identity)["record"]

            def replace(record):
                with self.f.state.transaction() as tx:
                    tx.execute("UPDATE operations SET record_json=? WHERE namespace=? AND id=?",
                               (encoded(record), namespace, identity))

            for change in (dict(seals=[], evidence="STAGING"), dict(outcome="CANCELLED"),
                           dict(phase="QUEUED"), dict(lifecycle="ACCEPTED"), dict(event_seq=True),
                           dict(business_started=not original["business_started"]), dict(helper_started=False),
                           dict(side_effects="CHANGED"), dict(gaps=["unrecorded gap"]),
                           dict(exit_proof=None), dict(observed_at=0), dict(cancel_requested=0),
                           dict(outputs={"prepared_ref": "other"}), dict(unregistered=True),
                           dict(frozen_snapshot={}), dict(gaps=None)):
                with self.subTest(namespace=namespace, change=change):
                    altered = dict(original, **change)
                    replace(altered)
                    try:
                        with self.assertRaises(JobError) as caught:
                            self.capture()
                        self.assertEqual(caught.exception.code, "CONFLICT")
                        self.assertEqual(encoded(self.state.get(namespace, identity)["record"]), encoded(altered))
                    finally:
                        replace(original)
            with self.subTest(namespace=namespace, missing="gaps"):
                incomplete = dict(original)
                del incomplete["gaps"]
                replace(incomplete)
                try:
                    with self.assertRaises(JobError) as caught:
                        self.capture()
                    self.assertEqual(caught.exception.code, "CONFLICT")
                finally:
                    replace(original)
            self.assertEqual(events, self.f.state.events(namespace, identity))
        self.assertEqual(self.capture(), baseline)
        self.assertEqual(self.f.manager.started, starts)

    def test_consistent_but_wrong_status_replies_do_not_pass_the_inventory(self):
        op = self.status["operation_id"]
        rid = "6e1ea711-0c68-4285-ade8-71387be015c8"
        self.f.callback("lh_job_reconcile", dict(operation_id=op, reconcile_id=rid,
            expected_request_digest=self.status["request_digest"]))
        self.f.finish(op, rid)
        baseline = self.capture()
        for case in ("job", "round and summary", "wrong phase", "round event", "empty proof"):
            def altered(request):
                result = self.call(request)
                if request["action"] == "deployment_retention_index" and case == "empty proof":
                    return dict(result, status_digests={})
                if request.get("tool") == "lh_job_status":
                    if "reconcile_id" in request["arguments"]:
                        if case == "round and summary":
                            result["outcome"] = "FAILED"
                        if case == "round event":
                            result["event_seq"] += 1
                    elif case == "round and summary":
                        result["reconciliations"][0]["outcome"] = "FAILED"
                    elif case == "job":
                        result["outcome"] = "FAILED"
                    elif case == "wrong phase":
                        result["phase"] = "QUEUED"
                return result
            with self.subTest(case=case):
                with self.assertRaises(JobError) as raised:
                    self.capture(altered)
                self.assertEqual(raised.exception.code, "CONFLICT")

        for fields in (("tasks",), ("tasks", "seal_digests")):
            def older(request):
                result = self.call(request)
                if request["action"] == "deployment_retention_index":
                    return {key: result[key] for key in fields}
                return result
            self.assertEqual(self.capture(older), baseline)

    def test_exact_full_byte_readback_does_not_execute_or_write_original_ledger(self):
        snapshot = self.capture()
        self.assertEqual(1, len(snapshot["tasks"]))
        self.assertEqual(3, len(snapshot["tasks"][0]["artifacts"]))
        self.assertGreater(snapshot["bytes_verified"], 0)
        self.assertEqual(snapshot, self.capture())
        self.assertEqual(self.events, self.f.state.events("job", self.status["operation_id"]))
        self.assertEqual(self.starts, self.f.manager.started)

    def test_original_status_and_each_seal_must_survive_mixed_readback(self):
        op = self.status["operation_id"]
        rid = "6adca24c-ba09-44ad-8118-bb15f8fcee72"
        self.f.callback("lh_job_reconcile", dict(operation_id=op, reconcile_id=rid,
            expected_request_digest=self.status["request_digest"]))
        observation = self.f.finish(op, rid)
        self.assertEqual(observation["request_digest"], self.status["request_digest"])
        starts = list(self.f.manager.started)
        baseline = self.capture()
        self.assertEqual(len(baseline["tasks"][0]["artifacts"]), 6)

        def swapped(request):
            if request.get("tool") == "lh_job_status" and "reconcile_id" not in request["arguments"]:
                return observation
            return self.call(request)

        with self.subTest("same task and digest, wrong status"), self.assertRaises(JobError):
            self.capture(swapped)
        def inconsistent(request):
            result = self.call(request)
            if request.get("tool") == "lh_job_status" and request["arguments"].get("reconcile_id") == rid:
                return dict(result, outcome="FAILED")
            return result

        with self.assertRaisesRegex(JobError, "original summary"):
            self.capture(inconsistent)
        for label, status in (("job", self.status), ("observation", observation)):
            # This standalone evidence reader enumerates published directories.
            # Only one of the two real seals is available during each read.
            directory = self.f.store.root / status["seal_refs"][0]["seal_id"]
            missing = self.f.root / "offline"
            directory.rename(missing)
            try:
                with self.subTest(label), self.assertRaises(JobError):
                    self.capture()
            finally:
                missing.rename(directory)
        self.assertEqual(self.capture(), baseline)
        self.assertEqual(self.f.manager.started, starts)

    def test_inventory_includes_seals_older_than_the_recent_status_summary(self):
        op = self.status["operation_id"]
        for i in range(11):
            rid = f"6adca24c-ba09-44ad-8118-{i:012d}"
            self.f.callback("lh_job_reconcile", dict(operation_id=op, reconcile_id=rid,
                expected_request_digest=self.status["request_digest"]))
            result = self.f.finish(op, rid)
            if not i:
                first = result
        summary = self.f.callback("lh_job_status", {"operation_id": op})["reconciliations"]
        self.assertEqual(len(summary), 10)
        self.assertNotIn(first["reconcile_id"], [row["reconcile_id"] for row in summary])
        baseline = self.capture()
        self.assertEqual(len(baseline["tasks"][0]["artifacts"]), 36)
        directory = self.f.store.root / first["seal_refs"][0]["seal_id"]
        missing = self.f.root / "offline"
        directory.rename(missing)
        try:
            with self.assertRaisesRegex(JobError, "registered seals"):
                self.capture()
        finally:
            missing.rename(directory)
        self.assertEqual(self.capture(), baseline)

    def test_cancelled_job_without_a_seal_can_retain_only_observation_evidence(self):
        request = self.f.client.reserve_job("second", kind="host.inspect", profile_ref="fixture", inputs={})["request"]
        self.f.callback("lh_job_submit", request)
        op = request["operation_id"]
        args = dict(operation_id=op, expected_request_digest=request["request_digest"])
        job = self.f.callback("lh_job_cancel", dict(args, target={"kind": "job"}))
        self.assertEqual(job["outcome"], "CANCELLED")
        self.assertEqual(job["seal_refs"], [])

        def artifacts(snapshot):
            return next(row["artifacts"] for row in snapshot["tasks"] if row["operation_id"] == op)

        self.assertEqual(artifacts(self.capture()), [])
        rid = "b0ab89bb-0adc-45b1-a65f-0cd2be0ef1f8"
        self.f.callback("lh_job_reconcile", dict(args, reconcile_id=rid))
        self.f.finish(op, rid)
        baseline = self.capture()
        self.assertEqual([item["reconcile_id"] for item in artifacts(baseline)], [rid] * 3)

        def legacy(request):
            result = self.call(request)
            if request["action"] == "deployment_retention_index":
                return {"tasks": result["tasks"]}
            return result

        self.assertEqual(self.capture(legacy), baseline)
        self.assertEqual(self.f.callback("lh_job_status", {"operation_id": op})["outcome"], "CANCELLED")

    def test_retained_catalog_is_checked_across_pages_before_chunk_reads(self):
        def paged(request):
            if request.get("tool") == "lh_evidence_manifest":
                request = dict(request, arguments=dict(request["arguments"], page_size=1))
            return self.call(request)

        self.assertEqual(self.capture(paged), self.capture())

        def omitted(request):
            result = self.call(request)
            if request["action"] == "deployment_retention_index":
                return dict(result, tasks=[])
            return result

        with self.assertRaisesRegex(JobError, "seal inventory"):
            self.capture(omitted)
        for change in ("empty", "missing", "duplicate", "other task", "wrong seal", "wrong digest"):
            chunks = []
            def altered(request):
                if request.get("tool") == "lh_evidence_read_chunk":
                    chunks.append(request)
                result = self.call(request)
                if request.get("tool") != "lh_evidence_manifest":
                    return result
                items = result["artifacts"]
                if change == "empty":
                    items.clear()
                elif change == "missing":
                    items.pop()
                elif change == "duplicate":
                    items[1] = items[0]
                elif change == "other task":
                    items[1]["operation_id"] = "other"
                elif change == "wrong seal":
                    items[1]["seal_sha256"] = "f" * 64
                digest = self.catalog_digest(result)
                return dict(result, catalog_digest="0" * 64 if change == "wrong digest" else digest)
            with self.subTest(change):
                with self.assertRaises(JobError) as caught:
                    self.capture(altered)
                self.assertEqual(caught.exception.code, "CONFLICT")
                self.assertFalse(chunks)

    def test_status_and_catalog_cannot_reassign_the_original_seal_to_a_round(self):
        op = self.status["operation_id"]
        rid = "3104bbca-4406-404b-b802-806588780762"
        self.f.callback("lh_job_reconcile", dict(operation_id=op, reconcile_id=rid,
            expected_request_digest=self.status["request_digest"]))
        observation = self.f.finish(op, rid)
        self.f.store.list_seals = self.broker.list_seals
        baseline = self.capture()
        for case in ("swap", "legacy swap", "missing summary", "wrong evidence state"):
            def altered(request):
                result = self.call(request)
                tool = request.get("tool")
                if not tool and case == "legacy swap":
                    return {"tasks": result["tasks"]}
                if tool == "lh_job_status":
                    is_round = "reconcile_id" in request["arguments"]
                    if case.endswith("swap"):
                        result["seal_refs"] = (self.status if is_round else observation)["seal_refs"]
                    elif case == "missing summary" and not is_round:
                        result["reconciliations"] = []
                    elif case == "wrong evidence state":
                        result["evidence"] = "STAGING"
                if tool == "lh_evidence_manifest" and case.endswith("swap"):
                    for item in result["artifacts"]:
                        item["reconcile_id"] = None if item["reconcile_id"] else rid
                    result["catalog_digest"] = self.catalog_digest(result)
                return result

            with self.subTest(case):
                with self.assertRaises(JobError) as caught:
                    self.capture(altered)
                self.assertEqual(caught.exception.code, "CONFLICT")
        self.assertEqual(self.capture(), baseline)

    @staticmethod
    def catalog_digest(page):
        return hashlib.sha256(canonical_bytes(page["artifacts"])).hexdigest()

    def test_retained_files_must_match_the_downloaded_seal_even_with_consistent_chunks(self):
        import base64
        bad = b"unrelated file"
        digest = hashlib.sha256(bad).hexdigest()
        for case in ("zip", "manifest", "one sequence", "all sequences", "no sequence"):
            reads = []
            def altered(request):
                tool = request.get("tool")
                if tool == "lh_evidence_read_chunk":
                    reads.append(request["arguments"]["artifact_id"].rsplit(".", 1)[1])
                if tool == "lh_evidence_read_chunk" and request["arguments"]["artifact_id"].endswith("." + case):
                    args = request["arguments"]
                    self.assertEqual(args["expected_sha256"], digest)
                    return dict(artifact_id=args["artifact_id"], sha256=digest, offset=0,
                        total_size=len(bad), length=len(bad), chunk_sha256=digest,
                        data_base64=base64.b64encode(bad).decode("ascii"), eof=True)
                result = self.call(request)
                if tool == "lh_evidence_manifest":
                    for item in result["artifacts"]:
                        if item["role"] == case:
                            item.update(sha256=digest, size=len(bad))
                        if case == "all sequences" or (case == "one sequence" and item["role"] == "manifest"):
                            item["event_seq"] += 1
                        if case == "no sequence":
                            del item["event_seq"]
                    result["catalog_digest"] = self.catalog_digest(result)
                return result

            with self.subTest(case):
                with self.assertRaises(JobError) as caught:
                    self.capture(altered)
                self.assertEqual(caught.exception.code, "CONFLICT")
                self.assertEqual(reads, [] if case in ("one sequence", "no sequence") else ["seal"])

    def test_readback_preserves_json_types_and_allows_partial_chunks(self):
        def partial(request):
            if request.get("tool") == "lh_evidence_read_chunk":
                request = dict(request, arguments=dict(request["arguments"], length=509))
            return self.call(request)

        self.assertEqual(self.capture(partial), self.capture())
        for field in ("offset", "length", "total_size", "cancel_requested"):
            statuses = []
            def altered(request):
                result = self.call(request)
                if request.get("tool") == "lh_job_status":
                    statuses.append(result)
                    if field == "cancel_requested" and len(statuses) == 2:
                        self.assertIs(result[field], False)
                        result[field] = 0
                if request.get("tool") == "lh_evidence_read_chunk" and field != "cancel_requested":
                    result[field] = False if field == "offset" else float(result[field])
                return result

            with self.subTest(field):
                with self.assertRaises(JobError) as caught:
                    self.capture(altered)
                self.assertEqual(caught.exception.code, "CONFLICT")

    def test_offline_readback_must_account_for_its_own_bytes_before_deduplication(self):
        from admin.local_hand_deploy.retained_reader import reader_result

        original = self.capture()
        for case in ("zero", "missing", "bool", "float", "duplicate", "stale catalog",
                     "missing file", "negative size", "wrong task", "duplicated role"):
            report = copy.deepcopy(original)
            task = report["tasks"][0]
            items = task["artifacts"]
            if case == "zero":
                report["bytes_verified"] = 0
            elif case == "missing":
                del report["bytes_verified"]
            elif case == "bool":
                report["bytes_verified"] = False
            elif case == "float":
                report["bytes_verified"] = float(original["bytes_verified"])
            elif case == "duplicate":
                report["tasks"].append(task)
                report["bytes_verified"] *= 2
            elif case == "stale catalog":
                task["catalog_digest"] = "0" * 64
            else:
                # A consistent sum and digest alone cannot establish completeness.
                if case == "missing file":
                    items.pop()
                elif case == "negative size":
                    items[1]["size"] = -1
                elif case == "wrong task":
                    items[0]["operation_id"] = "other"
                else:
                    items[1] = items[0]
                task["catalog_digest"] = self.catalog_digest(task)
                report["bytes_verified"] = sum(item["size"] for item in items)
            with self.subTest(case):
                received = reader_result(json.dumps({"result": report}).encode())
                with self.assertRaises(JobError) as caught:
                    retained_probe.merge_readbacks([received])
                self.assertEqual(caught.exception.code, "CONFLICT")

        with self.assertRaises(JobError):
            retained_probe.merge_readbacks([original, dict(original, bytes_verified=0)])
        self.assertEqual(retained_probe.merge_readbacks([original, copy.deepcopy(original)]), original)

    def test_merge_requires_original_identity_even_without_any_seals(self):
        original = self.capture()
        for sealed in (False, True):
            good = copy.deepcopy(original)
            if not sealed:
                good["tasks"][0].update(catalog_digest=None, artifacts=[])
                good["bytes_verified"] = 0
            self.assertEqual(retained_probe.merge_readbacks([good]), good)
            for field, value in (("principal_id", None), ("request_digest", None), ("status_digest", None),
                                 ("principal_id", []), ("request_digest", "g"*64), ("status_digest", False)):
                report = copy.deepcopy(good)
                task = report["tasks"][0]
                if value is None:
                    del task[field]
                else:
                    task[field] = value
                with self.subTest(sealed=sealed, field=field, value=value), self.assertRaises(JobError):
                    retained_probe.merge_readbacks([report])

    def test_offline_catalog_cannot_double_count_a_seal_or_reassign_its_files(self):
        original = self.capture()
        for case in ("round alias", "digest alias", "other task", "empty round", "invalid digest", "oversize seal"):
            report = copy.deepcopy(original)
            task = report["tasks"][0]
            items = task["artifacts"]
            if case == "round alias":
                rid = "728a6a4b-3dbf-42f0-9bad-f811f9d64aae"
                items.extend([dict(item, reconcile_id=rid) for item in items])
            elif case == "digest alias":
                copies = [dict(item, seal_sha256="f"*64) for item in items]
                next(it for it in copies if it["role"] == "seal")["sha256"] = "f"*64
                items.extend(copies)
            elif case == "other task":
                task["operation_id"] = "81bc0eda-e511-40a0-84b4-70831c6cecc1"
                for item in items:
                    item["operation_id"] = task["operation_id"]
            elif case == "empty round":
                for item in items:
                    item["reconcile_id"] = ""
            elif case == "invalid digest":
                items[0]["sha256"] = "g"*64
            else:
                next(it for it in items if it["role"] == "seal")["size"] = 65537
            task["catalog_digest"] = self.catalog_digest(task)
            report["bytes_verified"] = sum(item["size"] for item in items)
            reports = [original, report] if case == "other task" else [report]
            with self.subTest(case), self.assertRaises(JobError):
                retained_probe.merge_readbacks(reports)

    def test_result_identity_survives_new_mcp_route_without_hiding_conflicts(self):
        snapshot = self.capture()
        # The first MCP may replace a stopped-manager reader or expose the
        # same old ledger twice; neither may change the comparison identity.
        self.assertEqual(snapshot, retained_probe.merge_readbacks([snapshot, copy.deepcopy(snapshot)]))
        changed = copy.deepcopy(snapshot)
        changed["tasks"][0]["status_digest"] = "0" * 64
        with self.assertRaisesRegex(JobError, "disagree"):
            retained_probe.merge_readbacks([snapshot, changed])

    def test_inventory_releases_new_readers_without_caching_unused_preparations(self):
        catalog = self.f.root / "catalog"
        catalog.mkdir(mode=0o700)
        operation = "11111111-1111-4111-8111-111111111111"
        (catalog / (operation + ".json")).write_text(json.dumps({
            "operation_id": operation, "state": "READY", "policy_path": "original-ready"}))
        closed = []
        class EmptyState:
            def transaction(self):
                from contextlib import nullcontext
                return nullcontext(self)
            def execute(self, *_): return self
            def fetchall(self): return []
            def __iter__(self): return iter(())
            def close(self): closed.append("state")
        reader = SimpleNamespace(read_only=True, state=EmptyState(), policy=self.f.policy,
            close=lambda: closed.append("reader"),
            authority_lock=SimpleNamespace(close=lambda: closed.append("authority")))
        self.broker.authority_lock = SimpleNamespace(close=lambda: None)
        adapter = ResidentBroker(self.broker, {"retained": [], "catalog": str(catalog)}, None, lambda _: reader)
        # The descriptor UID gate is covered by its own root fixtures; this
        # nonroot case exercises ownership and lifetime of newly opened readers.
        descriptor = patch("local_hand_jobs.retained_probe.read_descriptor",
                           side_effect=lambda path: json.loads(Path(path).read_bytes()))
        descriptor.start(); self.addCleanup(descriptor.stop)
        # Index acquires the same adapter lock as ordinary routing, and must
        # release new authority descriptors even if an unrelated route fails.
        for broken in (False, True):
            closed.clear()
            with self.subTest(broken=broken):
                if broken:
                    with patch.object(reader.state, "fetchall", side_effect=JobError("CONFLICT", "ledger damaged")), self.assertRaises(JobError):
                        retained_probe.index(adapter)
                else:
                    self.assertEqual(1, len(retained_probe.index(adapter)))
                self.assertEqual({}, adapter.readers)
                self.assertEqual(["reader", "state", "authority"], closed)

    def test_actual_guarded_unix_endpoint_reaches_selected_read_route(self):
        if os.geteuid() != 0:
            self.skipTest("Root-only deployment verifier; independent nonroot rejection also tested")
        path = self.f.root / "verification.sock"
        self.broker.deployment_proof = {**startup.instance(os.getpid()), "component": "mcp", "protocol_ready": True,
            "node_id": "node", "deployment_digest": "a"*64, "configuration_digest": "b"*64, "payload_digest": "c"*64}
        server = cli.MaintenanceServer(self.broker, path, {})
        self.addCleanup(server.close); server.start()
        environment = PlanningEnvironment({"probes": {"mcp": {"kind": "mcp", "socket": str(path), "peer_uid": os.geteuid()}}})
        snapshot = self.capture(lambda request: environment._probe("mcp", retention=request)["readback"])
        self.assertEqual(self.capture(), snapshot)
        self.assertEqual(self.events, self.f.state.events("job", self.status["operation_id"]))

    def test_budget_refuses_before_requesting_any_artifact_bytes(self):
        calls = []
        def call(request):
            calls.append(request.get("tool")); return self.call(request)
        with self.assertRaises(JobError) as caught:
            self.capture(call, maximum_bytes=0)
        self.assertEqual("LIMIT_EXCEEDED", caught.exception.code)
        self.assertNotIn("lh_evidence_read_chunk", calls)

    def test_corrupted_full_stream_not_hidden_by_valid_chunk_hashes(self):
        import base64
        def call(request):
            result = self.call(request)
            if request.get("tool") == "lh_evidence_read_chunk":
                raw = base64.b64decode(result["data_base64"])
                raw = bytes([raw[0] ^ 1]) + raw[1:]
                result.update(data_base64=base64.b64encode(raw).decode(), chunk_sha256=hashlib.sha256(raw).hexdigest())
            return result
        with self.assertRaisesRegex(JobError, "full-byte digest"):
            self.capture(call)

    def test_private_root_protocol_still_rejects_owner_change_and_all_writes(self):
        request = {"action": "deployment_retention_read", "principal_id": "other", "tool": "lh_job_status",
                   "arguments": {"operation_id": self.status["operation_id"]}}
        with self.assertRaises(JobError) as caught:
            self.call(request)
        self.assertEqual("UNAUTHORIZED", caught.exception.code)
        for tool in ("lh_job_prepare", "lh_job_submit", "lh_job_cancel", "lh_job_reconcile"):
            with self.assertRaises(JobError):
                self.call(dict(request, tool=tool, principal_id="owner"))
        self.assertFalse(retained_probe.private_verification())
        self.assertEqual(self.starts, self.f.manager.started)

    def test_private_probe_does_not_exhaust_owner_interactive_rate_budget(self):
        self.broker._rates.clear()
        self.capture(); self.capture()
        self.assertEqual({}, self.broker._rates)
        self.broker.call("lh_job_status", {"operation_id": self.status["operation_id"]}, self.f.owner)
        self.assertEqual(1, len(self.broker._rates["owner"]))

    def test_snapshot_rejects_original_status_drift(self):
        calls = 0
        def call(request):
            nonlocal calls
            result = self.call(request)
            if request.get("tool") == "lh_job_status":
                calls += 1
                if calls > 1: result = dict(result, outcome="UNKNOWN")
            return result
        with self.assertRaisesRegex(JobError, "changed during"):
            self.capture(call)

    def test_current_reader_admission_does_not_rewrite_original_writer_identity(self):
        identity = {"source_commit": "f"*40, "installed_payload_digest": "e"*64, "execution_entrypoint": cli.__file__}
        original = (self.f.policy.source_commit, self.f.policy.installed_payload_digest)
        with patch("local_hand_jobs.deployment.verify_release", return_value=identity) as verify, \
                patch("local_hand_jobs.policy.Policy.from_file", return_value=self.f.policy), \
                patch.object(cli, "_compose_broker", return_value=self.broker) as compose:
            reader = cli.create_retained_broker("original-policy", actual_entrypoint=cli.__file__, reader_identity=identity)
        self.assertIs(reader, self.broker)
        self.assertEqual(original, (reader.policy.source_commit, reader.policy.installed_payload_digest))
        compose.assert_called_once_with(self.f.policy, None, quota_required=True, read_only=True)
        self.assertEqual(identity["source_commit"], verify.call_args.kwargs["expected_source_commit"])
        with patch("local_hand_jobs.deployment.verify_release", side_effect=JobError("PROVENANCE_MISMATCH", "wrong runtime")), \
                patch.object(cli, "_compose_broker") as compose, self.assertRaises(JobError):
            cli.create_retained_broker("original-policy", actual_entrypoint=cli.__file__, reader_identity=identity)
        compose.assert_not_called()


class RetainedCompositionTests(unittest.TestCase):
    def test_production_setup_failure_cleans_its_temporary_directory(self):
        from local_hand_jobs import resources
        f = production_fixture()
        self.addCleanup(f.tearDown)
        nested = type(self)('test_new_reader_composes_original_policy_ledger_and_artifacts_without_writes')
        result = unittest.TestResult()
        with patch(__name__ + '.production_fixture', return_value=f), \
                patch.object(resources, 'verify_local_filesystem',
                             side_effect=JobError('UNSUPPORTED', 'injected filesystem admission failure')):
            nested.run(result)
        self.assertEqual([], result.failures)
        self.assertEqual(1, len(result.errors))
        self.assertIn('injected filesystem admission failure', result.errors[0][1])
        self.assertFalse(f.root.exists(), 'Failed setUp must run its registered cleanup immediately')

    def test_offline_reader_preserves_old_v1_owner_without_inventing_v2_policy(self):
        from admin.local_hand_deploy.retained_reader import data_identity
        from admin.local_hand_deploy.model import DeployError
        import pwd
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            policy = {'broker_root': directory}
            self.assertEqual((os.geteuid(), pwd.getpwuid(os.geteuid()).pw_gid), data_identity(policy))
            self.assertEqual({'broker_root': directory}, policy)
            original = {'uid': os.geteuid(), 'gid': os.getegid()}
            self.assertEqual((os.geteuid(), os.getegid()), data_identity({**policy, 'process_manager': original}))
            with self.assertRaises(DeployError):
                data_identity({**policy, 'process_manager': {**original, 'uid': os.geteuid()+1}})
            Path(directory).chmod(0o755)
            with self.assertRaises(DeployError):
                data_identity(policy)

    def test_reader_cleanup_releases_all_resources_and_preserves_primary_error(self):
        closed = []
        def bad_close(name):
            closed.append(name)
            raise OSError("secondary cleanup failure")
        def reader(name):
            return SimpleNamespace(close=lambda: bad_close(name),
                state=SimpleNamespace(close=lambda: closed.append(name + " state")),
                authority_lock=SimpleNamespace(close=lambda: closed.append(name + " lock")))
        for primary in (False, True):
            closed.clear()
            with self.subTest(primary=primary):
                with self.assertRaisesRegex(JobError if primary else OSError,
                                            "primary read failure" if primary else "secondary cleanup"):
                    with retained_probe.owned_readers() as temporary:
                        temporary(lambda: reader("first"))
                        temporary(lambda: reader("second"))
                        if primary:
                            raise JobError("CONFLICT", "primary read failure")
                self.assertEqual(["second", "second state", "second lock", "first", "first state", "first lock"], closed)

    def test_new_reader_composes_original_policy_ledger_and_artifacts_without_writes(self):
        f = production_fixture(); self.addCleanup(f.tearDown); f.setUp()
        status = f.run_job("prior-writer", "host.inspect")
        policy = f.root / "original-policy.json"
        policy.write_text(json.dumps(f.config)); policy.chmod(0o600)
        cli.close_service(f.broker, None); f.broker = f.state = None
        paths = [policy, *(f.root / "state").rglob("*")]
        original = {str(p): p.read_bytes() for p in paths if p.is_file()}
        identity = {"source_commit": "f"*40, "installed_payload_digest": "e"*64, "execution_entrypoint": cli.__file__}
        with patch("local_hand_jobs.deployment.verify_release", return_value=identity):
            reader = cli.create_retained_broker(policy, actual_entrypoint=cli.__file__, reader_identity=identity)
        try:
            result = retained_probe.collect(lambda r: retained_probe.handle(reader, r), deadline=time.monotonic()+10)
            self.assertEqual(status["operation_id"], result["tasks"][0]["operation_id"])
            self.assertEqual(3, len(result["tasks"][0]["artifacts"]))
            self.assertIsNone(reader.runner)
            self.assertEqual("a"*40, reader.policy.source_commit)
            self.assertEqual(original, {str(p): p.read_bytes() for p in paths if p.is_file()})
        finally:
            cli.close_service(reader, None)
