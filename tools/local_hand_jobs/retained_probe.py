"""Fixed administrator-only verification of existing client read routes.

The Unix transport authenticates root and a guarded runtime before calling
this module. No request in this protocol can prepare, execute, cancel or write.
User authorization/ownership still runs; private probes have a separate finite
transport budget instead of consuming a user's interactive rate allowance.
"""
from contextvars import ContextVar
from contextlib import contextmanager, nullcontext
import hashlib
import os
import re
from pathlib import Path
import time

from .contract import (DIGEST_PATTERN, UUID4_PATTERN, UUID_PATTERN, JobError, MAX_SAFE_INTEGER,
                       Principal, canonical_bytes, validate_submit, validate_tool_args)
from .evidence import DEFAULT_CHUNK, MAX_CHUNK
from .state import decode_object, initial_status
from .task_session import read_descriptor

MAX_TASKS = 128
MAX_BYTES = 256 * 1024 * 1024
_verification = ContextVar("local_hand_retained_verification", default=False)


def private_verification():
    return _verification.get()


@contextmanager
def owned_readers():
    """Close every temporary reader without replacing an earlier read error."""
    from . import cli
    readers, failed = [], False
    try:
        def temporary(factory):
            reader = factory()
            readers.append(reader)
            return reader
        yield temporary
    except BaseException:
        failed = True
        raise
    finally:
        failure = None
        for reader in reversed(readers):
            try:
                cli.close_service(reader, None, failed=failed)
            except BaseException as error:
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure


def _seal_digest(pairs):
    return hashlib.sha256(canonical_bytes(sorted(pairs))).hexdigest()


def index(broker):
    return _inventory(broker)["tasks"]


def _inventory(broker):
    with getattr(broker, "fence", nullcontext()), owned_readers() as temporary:
        return _index(broker, temporary)


def _check_request(row, jobs):
    """Check the saved input, not just two projections of operations.digest."""
    operation = row["parent"]
    if jobs.get(operation) != (row["principal"], row["digest"]):
        raise JobError("CONFLICT", "Retained operation differs from its original job")
    if row["namespace"] == "job":
        # Validate the v1 bytes without re-admitting an expired or retired job.
        try:
            request = validate_submit(row["request"])
        except JobError as error:
            raise JobError("CONFLICT", "Invalid retained job request") from error
        if (row["id"] != operation or request["operation_id"] != operation
                or request["request_digest"] != row["digest"]):
            raise JobError("CONFLICT", "Retained request identity differs from its job")
    elif (row["namespace"] != "reconcile" or not _matches(row["id"], UUID4_PATTERN)
          or row["request"] != {"operation_id": operation, "reconcile_id": row["id"],
                                "expected_request_digest": row["digest"]}):
        raise JobError("CONFLICT", "Invalid retained reconciliation request")


def _field_digests(values):
    # StateStore.update replaces whole top-level fields. Hash the JSON value to
    # preserve types (false vs 0) without retaining logs or frozen snapshots.
    return {name: hashlib.sha256(canonical_bytes(value)).digest() for name, value in values.items()}


def _check_history(reader, tx, rows):
    """Compare the mutable status with the append-only events in one read snapshot."""
    jobs = {op: (owner, digest) for op, owner, digest in rows}
    # Broker.list_seals allows at most 1,000 operations per original job.
    limit = len(jobs) * 1000
    identities = tx.execute("SELECT namespace,id FROM operations ORDER BY rowid LIMIT ?", (limit + 1,)).fetchall()
    if len(identities) > limit:
        if not jobs:
            raise JobError("CONFLICT", "Retained observation has no original job")
        raise JobError("LIMIT_EXCEEDED", "Retained observation inventory exceeds its budget")

    # Replay all fields, including ones omitted or redacted by Broker._view.
    defaults = _field_digests(initial_status())
    history = {tuple(key): None for key in identities}
    for namespace, identity, seq, kind, observed_at, raw in tx.execute(
            "SELECT namespace,id,seq,kind,observed_at,data_json FROM events ORDER BY seq"):
        key = (namespace, identity)
        if key not in history:
            raise JobError("CONFLICT", "Retained event has no operation")
        status = history[key]
        if (status is None) != (kind == "ACCEPTED"):
            raise JobError("CONFLICT", "Retained operation has an inconsistent acceptance history")
        if status is None:
            status = history[key] = defaults.copy()
        try:
            changes = decode_object(raw)
            if kind == "EVIDENCE_SEALED":
                if changes.get("evidence") != "SEALED" or not changes.get("seals"):
                    raise JobError("CONFLICT", "Incomplete retained seal registration")
            elif "seals" in changes:
                raise JobError("CONFLICT", "Retained seal references changed outside registration")
            changes.update(event_seq=seq, observed_at=observed_at)
            status.update(_field_digests(changes))
        except (ValueError, TypeError, RecursionError) as error:
            raise JobError("CONFLICT", "Invalid retained event") from error

    headers = {}
    observations = {op: [] for op in jobs}
    for (namespace, identity), expected in history.items():
        row = reader.state.get(namespace, identity, tx)
        _check_request(row, jobs)
        if _field_digests(row["record"]) != expected:
            raise JobError("CONFLICT", "Retained status differs from its durable events")
        view = reader._view(row)
        if namespace == "job":
            headers[identity] = _fingerprint(view)
        else:
            observations[row["parent"]].append((identity, bool(view["seal_refs"]), _fingerprint(view)))

    # Broker.status exposes the ten latest observations in insertion order.
    # Older sealed observations remain addressable through the catalog.
    digests = {}
    for op, rounds in observations.items():
        recent = [rid for rid, _, _ in rounds[-10:]]
        visible = {rid: digest for rid, sealed, digest in rounds if sealed or rid in recent}
        digests[op] = _fingerprint([headers[op], recent, visible])
    return digests


def _index(broker, temporary):
    readers = [getattr(broker, "retained", broker)]
    readers.extend(getattr(broker, "verification_readers", ()))
    config = getattr(broker, "config", {})
    paths = list(config.get("retained", []))
    if len(paths) > MAX_TASKS:
        raise JobError("LIMIT_EXCEEDED", "Retained policy index exceeds its fixed bound")
    if "catalog" in config:
        with os.scandir(config["catalog"]) as entries:
            count = 0
            for entry in entries:
                count += 1
                if count > MAX_TASKS * 4:
                    raise JobError("LIMIT_EXCEEDED", "Retained catalog scan exceeds its fixed bound")
                if entry.name.endswith(".json"):
                    record = read_descriptor(str(Path(config["catalog"]) / entry.name))
                    if not isinstance(record.get("operation_id"), str) or record["operation_id"] + ".json" != entry.name:
                        raise JobError("CONFLICT", "Retained catalog identity changed")
                    if record.get("state") == "READY":
                        paths.append(record["policy_path"])
                        if len(paths) > MAX_TASKS * 2:
                            raise JobError("LIMIT_EXCEEDED", "Retained policies exceed their fixed bound")
        for path in dict.fromkeys(paths):
            if path == getattr(broker.retained, "retained_policy_path", None):
                continue  # The anchor already owns this ledger lock.
            reader = broker.readers.get(path)
            # Never retain a new reader's authority lock merely to inventory
            # an unused READY. That would block its later first execution.
            readers.append(reader if reader is not None else temporary(lambda: broker.reader_factory(path)))
    elif hasattr(broker, "reader_factory"):
        # Fixed prepared adapter, whose reader opens no execution manager.
        readers.append(broker.reader if broker.reader is not None else temporary(broker.reader_factory))
    found = {}
    for reader in readers:
        if not getattr(reader, "read_only", False):
            raise JobError("UNSUPPORTED", "Deployment inventory requires retained read-only ledgers")
        with reader.state.transaction() as tx:
            rows = tx.execute("SELECT id,principal,digest FROM operations WHERE namespace='job' ORDER BY id LIMIT ?",
                              (MAX_TASKS + 1,)).fetchall()
            if len(rows) > MAX_TASKS:
                raise JobError("LIMIT_EXCEEDED", "Retained ledger exceeds its fixed task bound")
            statuses = _check_history(reader, tx, rows)
        for operation, principal, request_digest in rows:
            key = {"operation_id": operation, "principal_id": principal, "request_digest": request_digest}
            # The public status summarizes only the last ten observations.
            # Bind the full registered set independently of published files.
            digest = _seal_digest((ref["seal_id"], ref["seal_sha256"])
                                  for ref in reader.list_seals(operation))
            route = (reader.policy.broker_root, key, digest, statuses[operation])
            if operation in found and found[operation] != route:
                raise JobError("CONFLICT", "Retained task identity has conflicting ledger routes")
            found[operation] = route
            if len(found) > MAX_TASKS:
                raise JobError("LIMIT_EXCEEDED", "Combined retained task index exceeds its fixed bound")
    return {"tasks": [found[key][1] for key in sorted(found)],
            "seal_digests": {key: route[2] for key, route in found.items()},
            "status_digests": {key: route[3] for key, route in found.items()}}


def handle(broker, request):
    if request == {"action": "deployment_retention_index"}:
        return _inventory(broker)
    if (not isinstance(request, dict) or set(request) != {"action", "tool", "arguments", "principal_id"}
            or request["action"] != "deployment_retention_read"
            or request["tool"] not in {"lh_job_status", "lh_evidence_manifest", "lh_evidence_read_chunk"}
            or not isinstance(request["principal_id"], str)):
        raise JobError("UNAUTHORIZED", "Deployment verifier only reads original task status and sealed evidence")
    args = validate_tool_args(request["tool"], request["arguments"])
    principal = Principal(request["principal_id"], frozenset({"lh:read", "lh:evidence"}))
    token = _verification.set(True)
    try:
        # This is the actual adapter route, including entry revocation, task
        # ownership, retained reader selection and digest-checked evidence IO.
        return broker.call(request["tool"], args, principal)
    finally:
        _verification.reset(token)


def _fingerprint(value):
    try:
        return hashlib.sha256(canonical_bytes(value)).hexdigest()
    except (TypeError, ValueError) as error:
        raise JobError("CONFLICT", "Malformed retained verification data") from error


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _task_identity(task):
    if (not isinstance(task, dict) or not _matches(task.get("operation_id"), UUID4_PATTERN)
            or not isinstance(task.get("principal_id"), str) or not 1 <= len(task["principal_id"]) <= 256
            or not _matches(task.get("request_digest"), DIGEST_PATTERN)):
        raise JobError("CONFLICT", "Retained task identity is incomplete")
    return task["operation_id"]


def _catalog_groups(operation, artifacts, catalog):
    """Validate the same catalog on direct reads and offline reader replies."""
    if not isinstance(artifacts, list) or catalog != (_fingerprint(artifacts) if artifacts else None):
        raise JobError("CONFLICT", "Retained catalog digest differs from its pages")
    groups = {}
    for item in artifacts:
        if (not isinstance(item, dict) or type(item.get("size")) is not int or item["size"] < 0
                or type(item.get("event_seq")) is not int or not 0 <= item["event_seq"] <= MAX_SAFE_INTEGER
                or not _matches(item.get("sha256"), DIGEST_PATTERN)):
            raise JobError("CONFLICT", "Malformed retained evidence descriptor")
        seal, role, rid = item.get("seal_id"), item.get("role"), item.get("reconcile_id")
        digest = item.get("seal_sha256")
        if (item.get("operation_id") != operation or role not in ("zip", "manifest", "seal")
                or not _matches(seal, UUID_PATTERN) or not _matches(digest, DIGEST_PATTERN)
                or "reconcile_id" not in item or (rid is not None and not _matches(rid, UUID4_PATTERN))
                or item.get("artifact_id") != seal + "." + role
                or (role == "seal" and item.get("sha256") != digest)):
            raise JobError("CONFLICT", "Retained evidence descriptor differs from its task or seal")
        if role == "seal" and item["size"] > DEFAULT_CHUNK:
            raise JobError("LIMIT_EXCEEDED", "External seal exceeds its byte budget")
        roles = groups.setdefault((rid, seal, digest), {})
        if role in roles:
            raise JobError("CONFLICT", "Retained evidence role is duplicated")
        roles[role] = item
    for roles in groups.values():
        if len(roles) != 3 or len({item["event_seq"] for item in roles.values()}) != 1:
            raise JobError("CONFLICT", "Retained seal lacks a consistent set of evidence files")
    return groups


def _verified_tasks(snapshot):
    # An offline reader runs in a separate process. Its claimed byte count
    # must match its own complete inventory before overlapping routes collapse.
    if (not isinstance(snapshot, dict) or snapshot.get("schema") != "local-hand-retained-readback/v1"
            or not isinstance(snapshot.get("tasks"), list)):
        raise JobError("CONFLICT", "Unsupported retained readback format")
    total, seen = 0, set()
    if len(snapshot["tasks"]) > MAX_TASKS:
        raise JobError("LIMIT_EXCEEDED", "Retained reader exceeds the task budget")
    for task in snapshot["tasks"]:
        operation = _task_identity(task)
        if (operation in seen or not _matches(task.get("status_digest"), DIGEST_PATTERN)
                or "catalog_digest" not in task):
            raise JobError("CONFLICT", "Retained readback has an ambiguous or incomplete task")
        seen.add(operation)
        _catalog_groups(operation, task.get("artifacts"), task["catalog_digest"])
        total += sum(item["size"] for item in task["artifacts"])
    if type(snapshot.get("bytes_verified")) is not int or snapshot["bytes_verified"] != total:
        raise JobError("CONFLICT", "Retained reader byte count differs from its inventory")
    return snapshot["tasks"]


def merge_readbacks(snapshots):
    """Compare original results, independently of which service exposes them."""
    found = {}
    for snapshot in snapshots:
        for task in _verified_tasks(snapshot):
            operation = task["operation_id"]
            if operation in found and _fingerprint(found[operation]) != _fingerprint(task):
                raise JobError("CONFLICT", "Selected read routes disagree on an original task")
            found[operation] = task
            if len(found) > MAX_TASKS:
                raise JobError("LIMIT_EXCEEDED", "Combined retained routes exceed their task budget")
    tasks = [found[key] for key in sorted(found)]
    # The seal bytes bind one operation and one observation. Check ownership
    # after collapsing equivalent routes, before counting any seal twice.
    seals = [item for task in tasks for item in task["artifacts"] if item["role"] == "seal"]
    if (len({item["seal_id"] for item in seals}) != len(seals)
            or len({item["sha256"] for item in seals}) != len(seals)):
        raise JobError("CONFLICT", "Retained seal belongs to multiple catalog entries")
    total = sum(item["size"] for task in tasks for item in task["artifacts"])
    if total > MAX_BYTES:
        raise JobError("LIMIT_EXCEEDED", "Combined retained routes exceed their byte budget")
    return {"schema": "local-hand-retained-readback/v1", "tasks": tasks, "bytes_verified": total}


def _check_catalog(task, status, groups, read, seal_digests, status_digests):
    """Match each advertised seal to its job or observation before reading bytes."""
    operation = task["operation_id"]
    recent = status["reconciliations"]
    if not isinstance(recent, list) or len(recent) > 10:
        raise JobError("CONFLICT", "Invalid recent reconciliation summary")
    summaries = {item["reconcile_id"]: item for item in recent}
    if len(summaries) != len(recent):
        raise JobError("CONFLICT", "Duplicate reconciliation summary")
    rounds = set(summaries)
    for rid, _, _ in groups:
        if rid is not None:
            # Only a full recent-history window can omit an older observation.
            if rid not in summaries and len(recent) < 10:
                raise JobError("CONFLICT", "Retained observation is absent from the job summary")
            rounds.add(rid)

    # Older guarded endpoints return only tasks. Keep checking their routed
    # statuses and catalog without changing the v1 readback identity.
    if seal_digests is not None:
        digest = _seal_digest((seal, sha) for _, seal, sha in groups)
        if digest != seal_digests[operation]:
            raise JobError("CONFLICT", "Retained catalog differs from the registered seals")

    expected = set()

    def include(result, rid):
        refs = result["seal_refs"]
        if not isinstance(refs, list) or (result["evidence"] == "SEALED") != bool(refs):
            raise JobError("CONFLICT", "Retained evidence state disagrees with its seal references")
        for ref in refs:
            key = (rid, ref["seal_id"], ref["seal_sha256"])
            if key in expected:
                raise JobError("CONFLICT", "Retained seal reference is duplicated")
            expected.add(key)

    include(status, None)
    visible = {}
    for rid in sorted(rounds):
        result = read("lh_job_status", {"operation_id": operation, "reconcile_id": rid})
        if (not isinstance(result, dict) or result.get("operation_id") != operation
                or result.get("request_digest") != task["request_digest"]
                or result.get("reconcile_id") != rid):
            raise JobError("CONFLICT", "Retained reconciliation identity changed")
        if rid in summaries and any(result[key] != summaries[rid][key] for key in ("lifecycle", "outcome")):
            raise JobError("CONFLICT", "Retained reconciliation differs from the original summary")
        include(result, rid)
        visible[rid] = _fingerprint(result)
    if status_digests is not None:
        header = _fingerprint({k: v for k, v in status.items() if k != "reconciliations"})
        if _fingerprint([header, list(summaries), visible]) != status_digests[operation]:
            raise JobError("CONFLICT", "Retained status differs from the original ledger")
    if groups.keys() != expected:
        raise JobError("CONFLICT", "Retained catalog differs from the complete seal references")


def collect(call, *, deadline, maximum_bytes=MAX_BYTES):
    try:
        return _collect(call, deadline=deadline, maximum_bytes=maximum_bytes)
    except (KeyError, TypeError, ValueError) as error:
        raise JobError("CONFLICT", "Retained read route returned malformed verification data") from error


def _collect(call, *, deadline, maximum_bytes):
    """Read back every sealed byte through the selected read API, with bounds."""
    from .evidence_client import EvidenceClient

    def request(value):
        if time.monotonic() >= deadline:
            raise JobError("LIMIT_EXCEEDED", "Retained verification exhausted its time budget")
        result = call(value)
        if time.monotonic() >= deadline:
            raise JobError("LIMIT_EXCEEDED", "Retained response exceeded its verification deadline")
        return result

    inventory = request({"action": "deployment_retention_index"})
    tasks = inventory["tasks"]
    seal_digests = inventory.get("seal_digests")
    status_digests = inventory.get("status_digests")
    if "status_digests" in inventory and (not isinstance(status_digests, dict) or seal_digests is None):
        raise JobError("CONFLICT", "Invalid retained status inventory")
    if "seal_digests" in inventory and not isinstance(seal_digests, dict):
        raise JobError("CONFLICT", "Invalid retained seal inventory")
    if not isinstance(tasks, list) or len(tasks) > MAX_TASKS:
        raise JobError("LIMIT_EXCEEDED", "Retained task index exceeds its fixed bound")
    result, total, artifact_count = [], 0, 0
    seen = set()
    for task in tasks:
        operation = _task_identity(task)
        if set(task) != {"operation_id", "principal_id", "request_digest"} or operation in seen:
            raise JobError("CONFLICT", "Retained task index is ambiguous")
        seen.add(operation)
        def read(tool, arguments):
            return request({"action": "deployment_retention_read", "tool": tool,
                            "principal_id": task["principal_id"], "arguments": arguments})
        status_args = {"operation_id": task["operation_id"]}
        status = read("lh_job_status", status_args)
        if (not isinstance(status, dict) or "reconcile_id" in status
                or any(status.get(key) != task[key] for key in ("operation_id", "request_digest"))):
            raise JobError("CONFLICT", "Client route did not return the original request")
        status_digest = _fingerprint(status)
        artifacts, cursor, cursors, catalog = [], None, set(), None
        while True:
            try:
                page = read("lh_evidence_manifest", {**status_args, **({"cursor": cursor} if cursor else {})})
            except JobError as error:
                if error.code != "NOT_SEALED" or cursor is not None or status.get("seal_refs") or status.get("evidence") == "SEALED":
                    raise
                break
            if (not isinstance(page, dict) or page.get("operation_id") != task["operation_id"]
                    or not isinstance(page.get("catalog_digest"), str)
                    or not isinstance(page.get("artifacts"), list) or not page["artifacts"]
                    or (catalog is not None and catalog != page["catalog_digest"])):
                raise JobError("CONFLICT", "Retained artifact catalog changed during pagination")
            catalog = page["catalog_digest"]
            for item in page["artifacts"]:
                if not isinstance(item, dict):
                    raise JobError("CONFLICT", "Malformed retained evidence descriptor")
                artifact_count += 1
                if (artifact_count > 1024 or type(item.get("size")) is not int or item["size"] < 0
                        or item["size"] > maximum_bytes - total):
                    raise JobError("LIMIT_EXCEEDED", "Retained artifact budget exceeded before reading bytes")
                total += item["size"]
                artifacts.append(item)
            cursor = page["next_cursor"]
            if cursor is None:
                break
            if cursor in cursors or len(cursors) >= 16:
                raise JobError("CONFLICT", "Retained pagination failed to advance")
            cursors.add(cursor)
        groups = _catalog_groups(task["operation_id"], artifacts, catalog)
        _check_catalog(task, status, groups, read, seal_digests, status_digests)
        client = EvidenceClient(read, chunk_size=MAX_CHUNK)
        for group in groups.values():
            client.verify_retained(group)
        if _fingerprint(read("lh_job_status", status_args)) != status_digest:
            raise JobError("CONFLICT", "Original task changed during retained verification")
        result.append({**task, "status_digest": status_digest, "catalog_digest": catalog,
                       "artifacts": artifacts})
    if seal_digests is not None and seal_digests.keys() != seen:
        raise JobError("CONFLICT", "Retained task index differs from the seal inventory")
    if status_digests is not None and status_digests.keys() != seen:
        raise JobError("CONFLICT", "Retained task index differs from the status inventory")
    if request({"action": "deployment_retention_index"}) != inventory:
        raise JobError("CONFLICT", "Retained task routes changed during verification")
    return {"schema": "local-hand-retained-readback/v1", "tasks": result, "bytes_verified": total}
