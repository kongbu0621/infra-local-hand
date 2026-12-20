"""Fixed bounded offline reader; never re-enable an intentionally stopped service."""
import hashlib
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import time

from local_hand_jobs import startup

from .model import DeployError, canonical, decode


def reader_result(output):
    """Keep a bounded reader refusal distinguishable from a malformed reply."""
    if len(output) > 1024 * 1024:
        raise DeployError("RETENTION_READ_FAILED", "Selected offline reader response exceeds its bound")
    response = decode(output)
    if not isinstance(response, dict):
        raise DeployError("RETENTION_READ_FAILED", "Selected offline reader returned an invalid response")
    if set(response) == {"error"}:
        error = response["error"]
        if (isinstance(error, dict) and isinstance(error.get("code"), str)
                and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", error["code"])
                and isinstance(error.get("message"), str) and len(error["message"]) <= 2048):
            from local_hand_jobs.contract import JobError
            # The public summary carries only a stable code. The original
            # message remains in the exception chain for private diagnosis.
            cause = JobError(error["code"], error["message"])
            raise DeployError("RETENTION_READ_FAILED",
                              "Selected offline reader rejected original retained data (" + error["code"] + ")") from cause
        raise DeployError("RETENTION_READ_FAILED", "Selected offline reader returned an invalid error")
    if set(response) != {"result"} or not isinstance(response["result"], dict):
        raise DeployError("RETENTION_READ_FAILED", "Selected offline reader returned an invalid response")
    return response["result"]


def data_identity(policy):
    """Original v1 policies predate the required v2 manager/gid binding."""
    root = Path(policy["broker_root"])
    info = root.lstat()
    manager = policy.get("process_manager", {})
    uid = manager.get("uid", info.st_uid)
    if (type(uid) is not int or uid < 0 or info.st_uid != uid
            or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077):
        raise DeployError("RETENTION_CONFIGURATION", "Original retained data owner is invalid")
    descriptor = startup._protected_directory(root, owner_uid=uid)
    os.close(descriptor)
    try:
        gid = manager["gid"] if "gid" in manager else pwd.getpwuid(uid).pw_gid
    except KeyError as error:
        raise DeployError("RETENTION_CONFIGURATION", "Original v1 data owner no longer has an account") from error
    if type(gid) is not int or gid < 0:
        raise DeployError("RETENTION_CONFIGURATION", "Original retained data group is invalid")
    return uid, gid


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeployError("RETENTION_LIMIT", "Offline verification exhausted its time budget")
    return remaining


def offline_readback(environment, component, selected, *, deadline, candidates=None, original_policies=None, filesystem_bindings=None):
    _remaining(deadline)
    profile, owner = environment.profile, environment.owner
    candidates = candidates or {}
    def read(path, uid=owner):
        return decode(startup.protected_read(candidates.get(path, path), owner_uid=uid))
    path = profile["guarded_components"][component]["configuration"]
    config = read(path)
    if profile["probes"][component]["kind"] == "mcp":
        if config.get("schema") != "local-hand-mcp-startup/v1":
            raise DeployError("RETENTION_CONFIGURATION", "Offline readback requires the selected complete MCP configuration")
        managers = [name for name, probe in profile["probes"].items()
                    if probe["kind"] in {"resident", "prepared"} and probe["socket"] == config["manager_socket"]]
        if len(managers) != 1:
            raise DeployError("RETENTION_CONFIGURATION", "Offline reader has no unique admitted installation")
        manager = read(profile["guarded_components"][managers[0]]["configuration"])
        if filesystem_bindings is None:
            filesystem_bindings = config.get("retained_filesystems", {})
        mode = config["mode"]
        inputs = {name: candidates.get(path, path) for name, path in config["inputs"].items()}
    else:
        manager = config
        tasks = [item for item in environment.preparation_inventory(candidates)["tasks"]
                 if item["component"] == component and item["state"] == "READY"]
        if not tasks:
            _remaining(deadline)
            return {"schema": "local-hand-retained-readback/v1", "tasks": [], "bytes_verified": 0}
        if any(not isinstance(item.get("policy_path"), str) for item in tasks):
            raise DeployError("RETENTION_CONFIGURATION", "Original task policy route is missing")
        mode, inputs = "policies", {"policies": [item["policy_path"] for item in tasks]}
    if original_policies is not None:
        if not isinstance(original_policies, list) or not 1 <= len(original_policies) <= 256:
            raise DeployError("RETENTION_CONFIGURATION", "Original historical routes exceed their fixed bound")
        mode, inputs = "policies", {"policies": original_policies}
    from local_hand_jobs.retained_filesystem import bindings_snapshot
    filesystem_bindings = bindings_snapshot(filesystem_bindings if filesystem_bindings is not None else {})
    installation = manager["installation"]
    installed = installation["installed"]
    expected = selected["selection"]["components"][component]["payload_digest"]
    if installed["payload_digest"] != expected:
        raise DeployError("RETENTION_CONFIGURATION", "Offline reader is not the selected MCP payload")
    policy_path = inputs["policies"][0] if mode == "policies" else inputs["config"]
    # Policies belong to the original protected data owner; read_descriptor in
    # the child performs its full original-policy/path validation again.
    data_owner = manager.get("uid", owner)
    policy = read(policy_path, data_owner)
    uid, gid = data_identity(policy)
    program = installed["programs"]["python"]
    executable = startup.protected_read(program["path"], owner_uid=0, maximum=64 * 1024 * 1024)
    if hashlib.sha256(executable).hexdigest() != program["sha256"]:
        raise DeployError("RETENTION_CONFIGURATION", "Offline interpreter differs from its admitted bytes")
    root = installed["package_root"]
    from local_hand.provenance import full_payload_digest
    if full_payload_digest(Path(root)) != expected:
        raise DeployError("RETENTION_CONFIGURATION", "Offline reader payload changed before launch")
    # The shared task protocol intentionally rejects every JSON float.
    # Round down so the child's integral budget cannot extend the deadline.
    seconds = min(120, int(deadline - time.monotonic()))
    if seconds <= 0:
        raise DeployError("RETENTION_LIMIT", "Offline verification exhausted its time budget")
    spec = {"mode": mode, "inputs": inputs, "seconds": seconds, "filesystem_bindings": filesystem_bindings,
            "reader_identity": {"source_commit": installation["source"]["commit"],
                "installed_payload_digest": expected, "execution_entrypoint": str(Path(root) / "local_hand_jobs/cli.py")}}
    # The parent never imports candidate Python. The selected reader runs as
    # the original data owner, with no extra groups, listener or shell.
    code = ("import sys,os,resource,ctypes; os.umask(0o077); "
            "resource.setrlimit(resource.RLIMIT_CPU,(120,120)); "
            "resource.setrlimit(resource.RLIMIT_FSIZE,(1048576,1048576)); "
            "assert ctypes.CDLL(None).prctl(38,1,0,0,0)==0; "
            "sys.path.insert(0,sys.argv[1]); from local_hand_jobs.retained_offline import main; main()")
    options = {"user": uid, "group": gid, "extra_groups": []} if os.geteuid() == 0 else {}
    if os.geteuid() != 0 and (uid, gid) != (os.geteuid(), os.getegid()):
        raise DeployError("RETENTION_CONFIGURATION", "Offline reader cannot change to the original data owner")
    lock = getattr(getattr(environment, "store", None), "lock_fd", None)
    request = canonical(spec)
    _remaining(deadline)
    with subprocess.Popen([program["path"], "-I", "-B", "-c", code, root],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd="/",
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, start_new_session=True,
            pass_fds=(() if lock is None else (lock,)), **options) as child:
        try:
            # Process creation also consumes the shared verification budget.
            output, _ = child.communicate(request, timeout=min(seconds, _remaining(deadline)))
        except (subprocess.TimeoutExpired, DeployError) as error:
            child.kill(); child.communicate()
            raise DeployError("RETENTION_LIMIT", "Offline read-only verifier timed out and exited") from error
        if child.returncode != 0 or len(output) > 1024 * 1024:
            raise DeployError("RETENTION_READ_FAILED", "Selected offline read-only verifier failed")
    result = reader_result(output)
    _remaining(deadline)
    return result
