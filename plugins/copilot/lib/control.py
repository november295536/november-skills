"""The control channel of an SDK-engine run (plan §1 Control channel, M12), both sides. Stdlib only.

A command writes `<run_dir>/control/<seq>-<request_id>.json` ({v, request_id, type, at, ...}) atomically. The
supervisor polls the inbox, acts, writes one receipt `control/done/<request_id>.json` ({request_hash, reply})
atomically and then removes the request file. A request id names one request: a retry with the same payload gets the
stored reply, read only from the receipt; another payload under a used id is refused. At run end the supervisor stops
admitting requests, answers every request left (`run ended`) and then writes `control/closed`; a command that sees
`closed` looks for its receipt once more, so a request acted on while the run closed still gets its reply (R5-13)."""
import hashlib
import json
import os
import re
import tempfile
import time

VERSION = 1


STOP_SECONDS = 10  # the runtime's stop, then its force stop, each get this long


def scaled(seconds):
    """A run's shutdown and sampling bound; tests shorten them all with COPILOT_DELEGATE_TEST_SCALE, which only ever
    shortens: any value outside (0, 1] is ignored."""
    try:
        scale = float(os.environ.get("COPILOT_DELEGATE_TEST_SCALE") or 1)
    except ValueError:
        scale = 1
    return seconds * (scale if 0 < scale <= 1 else 1)


REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
REQUEST_FILE = re.compile(r"([0-9]{20})-([A-Za-z0-9._-]{1,64})\.json")
POLL = 0.25          # the supervisor's inbox poll
CLIENT_POLL = 0.1    # a command's poll for its receipt
REPLY_TIMEOUT = 15
RUN_ENDED = "run ended"
CLOSED = "closed"
DONE = "done"


def inbox(run_dir):
    return os.path.join(run_dir, "control")


def receipt_path(run_dir, request_id):
    return os.path.join(inbox(run_dir), DONE, request_id + ".json")


def closed(run_dir):
    return os.path.exists(os.path.join(inbox(run_dir), CLOSED))


def request_hash(request):
    """What makes two requests under one id the same request: their type and payload."""
    payload = {k: request.get(k) for k in ("type", "mode", "prompt")}
    # The caller's decisions (answer, approve, deny); absent from send and interrupt, whose hash is unchanged.
    payload.update({k: request[k] for k in ("id", "text", "choice", "reason") if k in request})
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def write_atomic(path, obj):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def read(path):
    try:
        with open(path) as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def stamp(t=None):
    t = time.time() if t is None else t
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


# --- the command's side ------------------------------------------------------------------------------------------

class Mismatch(Exception):
    """The request id was used with another payload."""


def receipt(run_dir, request_id, digest):
    """The stored reply for this request, None without a receipt; Mismatch for another payload under the id."""
    r = read(receipt_path(run_dir, request_id))
    if r is None:
        return None
    if r.get("request_hash") != digest:
        raise Mismatch(request_id)
    return r.get("reply")


def pending_files(run_dir, request_id=None):
    try:
        names = sorted(os.listdir(inbox(run_dir)))
    except FileNotFoundError:
        return []
    out = []
    for name in names:
        m = REQUEST_FILE.fullmatch(name)
        if m and (request_id is None or m.group(2) == request_id):
            out.append(os.path.join(inbox(run_dir), name))
    return out


def submit(run_dir, request):
    """Put the request in the inbox unless it is there already (a retry while the first is pending). Mismatch when a
    pending request under its id carries another payload."""
    digest = request_hash(request)
    for path in pending_files(run_dir, request["request_id"]):
        other = read(path)
        if other is not None and request_hash(other) != digest:
            raise Mismatch(request["request_id"])
        if other is not None:
            return
    os.makedirs(os.path.join(inbox(run_dir), DONE), exist_ok=True)
    write_atomic(os.path.join(inbox(run_dir), f"{time.time_ns():020d}-{request['request_id']}.json"),
                 dict(request, v=VERSION))


def outcome(run_dir, request_id, digest):
    """("reply", reply), ("closed", None) or None (no answer yet). The receipt is read before `closed` and once more
    after seeing it: the supervisor writes every receipt before `closed`."""
    reply = receipt(run_dir, request_id, digest)
    if reply is not None:
        return "reply", reply
    if closed(run_dir):
        reply = receipt(run_dir, request_id, digest)
        return ("reply", reply) if reply is not None else ("closed", None)
    return None


def await_reply(run_dir, request_id, digest, timeout, ended):
    """The outcome within `timeout` seconds: as outcome(), or ("ended", None) once `ended()` (the run has a summary)
    and no receipt came, or None on timeout."""
    deadline = time.monotonic() + timeout
    while True:
        got = outcome(run_dir, request_id, digest)
        if got is not None:
            return got
        if ended():
            got = outcome(run_dir, request_id, digest)
            return got if got is not None else ("ended", None)
        if time.monotonic() >= deadline:
            return None
        time.sleep(min(CLIENT_POLL, max(0.0, deadline - time.monotonic())))


# --- the supervisor's side ---------------------------------------------------------------------------------------

def prepare(run_dir):
    os.makedirs(os.path.join(inbox(run_dir), DONE), exist_ok=True)


def take(run_dir):
    """The requests waiting, oldest first: [(path, request or None when unreadable)]."""
    return [(path, read(path)) for path in pending_files(run_dir)]


def answer(run_dir, path, request, reply):
    """Write the request's receipt, then remove its file. A request whose id has a receipt already (a duplicate) only
    loses its file: the receipt stays the canonical answer."""
    rid = (request or {}).get("request_id")
    if isinstance(rid, str) and REQUEST_ID.fullmatch(rid) and not os.path.exists(receipt_path(run_dir, rid)):
        prepare(run_dir)
        write_atomic(receipt_path(run_dir, rid), {"request_hash": request_hash(request), "reply": reply})
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def answered(run_dir, request):
    rid = (request or {}).get("request_id")
    return isinstance(rid, str) and os.path.exists(receipt_path(run_dir, rid))


def close(run_dir):
    """Run end, steps 2 and 3 (the caller has stopped admitting): answer every request left, then write `closed`.
    Idempotent; also used by finalize for a run whose supervisor is gone."""
    if not os.path.isdir(inbox(run_dir)):
        return
    for path, request in take(run_dir):
        if request is None or not answered(run_dir, request):
            answer(run_dir, path, request, refusal(request, RUN_ENDED))
        else:
            answer(run_dir, path, request, None)
    if not closed(run_dir):
        write_atomic(os.path.join(inbox(run_dir), CLOSED), {"at": stamp()})


def refusal(request, reason):
    reply = {"accepted": False, "reason": reason}
    if (request or {}).get("type") == "interrupt":
        reply.update(interrupted=False, continues=False)
    return reply
