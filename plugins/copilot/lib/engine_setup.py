"""The SDK engine cache: one venv plus the pinned Copilot runtime per engine hash, under
~/.cache/copilot-delegate/engine/<hash>/ (COPILOT_DELEGATE_ENGINE_DIR overrides). Stdlib only: it runs on the system
Python, and so does everything that imports it.

engine_setup.py           hook mode (SessionStart): returns at once, prints nothing, never fails; starts a detached
                          installer when the engine is missing and no install is running or backing off.
engine_setup.py --wait    install in the foreground (waits for a running install, ignores the backoff); one JSON line.
engine_setup.py install   the detached installer."""

import fcntl
import hashlib
import json
import os
import pathlib
import re
import platform
import shutil
import subprocess
import sys
import tempfile
import time

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCK_FILE = os.path.join(PLUGIN, "requirements.lock")
PIN_FILE = os.path.join(PLUGIN, "lib", "engine_pin.json")
ENGINE_FORMAT = 1
GC_DAYS = 14
BACKOFF = (60, 600, 3600)  # seconds before retry after the 1st, 2nd, 3rd and later failures
STEP_TIMEOUT = 1800
LOG_TAIL = 4096
PROBE_TIMEOUT = 60
LOCK_RETRY_SECONDS = 1.0
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
# Variables that redirect or break the install, or that no step needs. Index and find-links settings stay: mirrors
# need them, and --require-hashes guards what they serve.
STEP_DROPPED = ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER",
                "COPILOT_CLI_EXTRACT_DIR", "COPILOT_SKIP_CLI_DOWNLOAD", "COPILOT_CLI_DOWNLOAD_BASE_URL", *TOKEN_VARS)
ENGINE_NAME = re.compile(r"[0-9a-f]{16}")
# The SDK's names for the runtime's release platforms (copilot/_cli_version.py RUNTIME_PLATFORMS).
PLATFORMS = {("darwin", "arm64"): "darwin-arm64", ("darwin", "x86_64"): "darwin-x64",
             ("linux", "x86_64"): "linux-x64", ("linux", "aarch64"): "linux-arm64", ("linux", "arm64"): "linux-arm64"}
# Runs in the engine's venv Python with -I, so nothing outside the venv is imported.
PROBE = """import json
import copilot
out = {"sdk": getattr(copilot, "__version__", None), "protocol": None, "cli": None}
try:
    from copilot._sdk_protocol_version import get_sdk_protocol_version
    out["protocol"] = get_sdk_protocol_version()
except Exception:
    pass
try:
    from copilot._cli_version import CLI_VERSION
    out["cli"] = CLI_VERSION
except Exception:
    pass
print(json.dumps(out))
"""


class SetupFailed(Exception):
    pass


class SetupNeeded(Exception):
    """An SDK-engine command found no complete engine; `args[0]` is the JSON error to print."""


def engine_root():
    # Absolute, so the detached installer (cwd = this root) resolves a relative override the same way.
    return os.path.abspath(os.path.expanduser(
        os.environ.get("COPILOT_DELEGATE_ENGINE_DIR", "~/.cache/copilot-delegate/engine")))


def runtime_platform(system=None, machine=None):
    return PLATFORMS.get((system or sys.platform, machine or platform.machine()),
                         f"{system or sys.platform}-{machine or platform.machine()}")


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, NotADirectoryError):
        return default
    except (OSError, ValueError):
        return default


def write_json_atomic(path, obj):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_pin():
    with open(PIN_FILE) as f:
        return json.load(f)


def engine_hash(lock_bytes, pin_bytes, python_version, platform_tag, interpreter):
    """First 16 hex digits of SHA-256 over the two pin files, the Python major.minor, the platform tag and the
    interpreter's realpath."""
    parts = [hashlib.sha256(lock_bytes).hexdigest(), hashlib.sha256(pin_bytes).hexdigest(), python_version,
             platform_tag, interpreter]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def current(python=None):
    """The engine this plugin copy uses with `python` (default: the running interpreter, the launcher's choice)."""
    python = python or sys.executable
    if python == sys.executable:
        version = "%d.%d" % sys.version_info[:2]
    else:
        version = subprocess.run([python, "-I", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                                 capture_output=True, text=True, check=True).stdout.strip()
    real = os.path.realpath(python)
    plat = runtime_platform()
    h = engine_hash(read_bytes(LOCK_FILE), read_bytes(PIN_FILE), version, plat, real)
    return {"hash": h, "dir": os.path.join(engine_root(), h), "python": python, "python_realpath": real,
            "python_version": version, "platform": plat}


def flock(path, mode=fcntl.LOCK_EX, blocking=True):
    """Open and lock `path`; the fd, or None when non-blocking and already locked."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, mode | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def install_lock_path(eng):
    return os.path.join(engine_root(), eng["hash"] + ".lock")


def acquire_in_use(directory):
    """Shared lock on the engine's in-use.lock, held until the fd is closed (or the process exits), and a fresh
    last-used: gc removes no engine that someone holds or used recently."""
    fd = flock(os.path.join(directory, "in-use.lock"), fcntl.LOCK_SH)
    last = os.path.join(directory, "last-used")
    with open(last, "a"):
        pass
    os.utime(last)
    return fd


def complete(eng):
    """engine.json of a complete engine, else None. engine.json is written last, so an interrupted install has none."""
    info = read_json(os.path.join(eng["dir"], "engine.json"))
    if not isinstance(info, dict) or info.get("hash") != eng["hash"]:
        return None
    if not (os.path.isfile(info.get("venv_python") or "") and os.path.isfile(info.get("runtime") or "")):
        return None
    return info


def installing(eng):
    """Whether an installer holds this engine's install lock."""
    if not os.path.exists(install_lock_path(eng)):
        return False
    fd = flock(install_lock_path(eng), blocking=False)
    if fd is None:
        return True
    os.close(fd)
    return False


def failure(eng):
    """setup-failed.json with `retry_at` added, or None."""
    rec = read_json(os.path.join(eng["dir"], "setup-failed.json"))
    if not isinstance(rec, dict):
        return None
    attempts = max(int(rec.get("attempts") or 1), 1)
    return dict(rec, retry_at=float(rec.get("at") or 0) + BACKOFF[min(attempts, len(BACKOFF)) - 1])


def status(eng):
    info = complete(eng)
    return {"dir": eng["dir"], "hash": eng["hash"], "complete": info is not None, "installing": installing(eng),
            "setup_failed": None if info else failure(eng), "log": os.path.join(eng["dir"], "setup.log"),
            "engine": info}


def spawn_installer():
    """The installer, detached: no pipe of ours stays open in it, so a caller reading our stdout to EOF is not held.
    It gets the resolved root and find-links, so relative values do not resolve again against its own cwd."""
    root = engine_root()
    os.makedirs(root, exist_ok=True)
    subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "install"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
                     cwd=root, env=resolve_find_links(dict(os.environ, COPILOT_DELEGATE_ENGINE_DIR=root)))


def ensure_started(eng, now=None, spawn=None):
    """'complete', 'installing', 'failed' (backing off) or 'started'."""
    if complete(eng):
        return "complete"
    if installing(eng):
        return "installing"
    failed = failure(eng)
    if failed and (now or time.time()) < failed["retry_at"]:
        return "failed"
    (spawn or spawn_installer)()
    return "started"


def require_engine(eng=None):
    """engine.json of the complete engine; otherwise starts the installer (unless one runs or backs off) and raises
    SetupNeeded with the one JSON object an SDK-engine command prints."""
    eng = eng or current()
    state = ensure_started(eng)
    if state == "complete":
        return complete(eng)
    error = "engine setup failed; see log" if state == "failed" else "engine setup in progress; retry shortly"
    raise SetupNeeded({"error": error, "kind": "setup", "log": os.path.join(eng["dir"], "setup.log")})


def manifest_sha256(directory):
    """SHA-256 over the sorted relative paths and file digests of every file under `directory` (a symlink counts
    by its target)."""
    entries = []
    for top, dirs, files in os.walk(directory):
        dirs.sort()
        for name in files + [d for d in dirs if os.path.islink(os.path.join(top, d))]:
            path = os.path.join(top, name)
            rel = os.path.relpath(path, directory).replace(os.sep, "/")
            if os.path.islink(path):
                digest = "link:" + os.readlink(path)
            else:
                h = hashlib.sha256()
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                digest = h.hexdigest()
            entries.append((rel, digest))
    outer = hashlib.sha256()
    for rel, digest in sorted(entries):
        outer.update(f"{rel}\0{digest}\n".encode())
    return outer.hexdigest()


def tail(path, size=LOG_TAIL):
    try:
        with open(path, "rb") as f:
            f.seek(max(os.fstat(f.fileno()).st_size - size, 0))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def local_links(value, sep):
    """Find-links entries with local paths turned into file:// URIs against our cwd (steps run elsewhere); a URI
    escapes spaces and commas, which pip and uv split the list on. URLs are kept, so a second pass changes nothing."""
    def fix(entry):
        if not entry or "://" in entry:
            return entry
        return pathlib.Path(os.path.abspath(os.path.expanduser(entry))).as_uri()
    if sep is None:
        return " ".join(fix(e) for e in value.split())
    return sep.join(fix(e.strip()) for e in value.split(sep))


def resolve_find_links(env):
    if env.get("PIP_FIND_LINKS"):
        env["PIP_FIND_LINKS"] = local_links(env["PIP_FIND_LINKS"], None)
    if env.get("UV_FIND_LINKS"):
        env["UV_FIND_LINKS"] = local_links(env["UV_FIND_LINKS"], ",")
    return env


def step_env():
    env = resolve_find_links({k: v for k, v in os.environ.items() if k not in STEP_DROPPED})
    # Never fetch a Python, never prompt; the interpreter is the one given.
    env.update(UV_PYTHON_DOWNLOADS="never", PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1")
    return env


def run_step(argv, log, env, what, cwd, lock_fd):
    """One step, run from the engine dir (never the caller's cwd); it inherits the install lock, so a retry cannot
    start while a step of a killed installer still writes."""
    log.write(f"$ {' '.join(argv)}\n")
    log.flush()
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
                              timeout=STEP_TIMEOUT, cwd=cwd, pass_fds=(lock_fd,) if lock_fd is not None else ())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SetupFailed(f"{what}: {e}") from None
    if proc.returncode:
        raise SetupFailed(f"{what} exited with {proc.returncode}")


def probe(venv_python, env=None, timeout=None, lock_fd=None):
    """What the venv's SDK reports: {sdk, protocol, cli}. During setup it inherits the install lock (`lock_fd`)."""
    try:
        proc = subprocess.run([venv_python, "-I", "-c", PROBE], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, env=env, timeout=timeout or PROBE_TIMEOUT, cwd=os.path.dirname(venv_python),
                              pass_fds=(lock_fd,) if lock_fd is not None else ())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SetupFailed(f"the engine's SDK probe failed: {e}") from None
    if proc.returncode:
        raise SetupFailed(f"the engine's SDK does not import: {proc.stderr.strip()[-500:]}")
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise SetupFailed(f"the engine's SDK probe printed no result: {proc.stdout.strip()[-200:]!r}") from None
    if not isinstance(out, dict):
        raise SetupFailed(f"the engine's SDK probe printed {out!r}")
    return out


def build(eng, pin, log, lock_fd=None):
    """Venv, locked packages, pinned runtime, checks; returns engine.json's content."""
    d = eng["dir"]
    expected = (pin.get("runtime_manifest_sha256") or {}).get(eng["platform"])
    if not expected:
        raise SetupFailed(f"no pinned Copilot runtime for {eng['platform']}: this release supports macOS only")
    venv, runtime = os.path.join(d, "venv"), os.path.join(d, "runtime")
    venv_python = os.path.join(venv, "bin", "python")
    env = step_env()

    def step(argv, what, extra=None):
        run_step(argv, log, dict(env, **(extra or {})), what, d, lock_fd)

    # The realpath: a relocatable (non-framework) Python finds its stdlib from the venv's `home`, which is the
    # directory of the interpreter it was invoked as; via a symlink elsewhere the venv Python cannot start.
    python = eng["python_realpath"]
    uv = shutil.which("uv", path=env.get("PATH"))
    if uv:
        step([uv, "venv", "--python", python, venv], "uv venv")
        step([uv, "pip", "install", "--python", venv_python, "--require-hashes", "--only-binary", ":all:",
              "-r", LOCK_FILE], "uv pip install")
    else:
        # -I: never import from the cwd or PYTHONPATH.
        step([python, "-I", "-m", "venv", venv], "python -m venv")
        step([venv_python, "-I", "-m", "pip", "install", "--require-hashes", "--only-binary", ":all:",
              "-r", LOCK_FILE], "pip install")
    got = probe(venv_python, env, lock_fd=lock_fd)
    for key in ("sdk", "protocol", "cli"):
        if got.get(key) != pin.get(key):
            raise SetupFailed(f"the installed SDK reports {key} {got.get(key)!r}, the pin is {pin.get(key)!r}")
    step([venv_python, "-I", "-m", "copilot", "download-runtime"], "download-runtime",
         {"COPILOT_CLI_EXTRACT_DIR": runtime})
    prebuilt = os.path.join(runtime, "prebuilds", eng["platform"])
    binary = os.path.join(prebuilt, "copilot-runtime")
    if not os.path.isfile(binary):
        raise SetupFailed(f"download-runtime left no {binary}")
    actual = manifest_sha256(prebuilt)
    if actual != expected:
        raise SetupFailed(f"runtime manifest hash mismatch for {eng['platform']}: expected {expected}, got {actual}")
    return {"format": ENGINE_FORMAT, "hash": eng["hash"], "python": eng["python_realpath"],
            "python_version": eng["python_version"], "platform": eng["platform"], "sdk": pin["sdk"],
            "cli": pin["cli"], "protocol": pin["protocol"], "venv_python": venv_python, "runtime": binary,
            "runtime_manifest_sha256": actual, "installer": "uv" if uv else "pip", "created": time.time()}


def install(eng=None, wait=False):
    """Install the engine unless it is complete. Without `wait` it gives up at once when another installer runs."""
    eng = eng or current()
    os.makedirs(engine_root(), exist_ok=True)
    lock = flock(install_lock_path(eng), blocking=wait)
    deadline = time.time() + LOCK_RETRY_SECONDS
    while lock is None and time.time() < deadline:  # a hook's brief probe of the lock is not an installer
        time.sleep(0.1)
        lock = flock(install_lock_path(eng), blocking=False)
    if lock is None:
        return {"status": "installing", "dir": eng["dir"]}
    try:
        if complete(eng):
            return {"status": "complete", "dir": eng["dir"]}
        failed = None if wait else failure(eng)
        if failed and time.time() < failed["retry_at"]:  # another installer failed meanwhile
            return {"status": "failed", "dir": eng["dir"], "error": failed.get("error"),
                    "log": os.path.join(eng["dir"], "setup.log")}
        d = eng["dir"]
        os.makedirs(d, exist_ok=True)
        in_use = acquire_in_use(d)
        try:
            for name in ("engine.json", "venv", "runtime"):  # leftovers of an interrupted or failed attempt
                path = os.path.join(d, name)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                elif os.path.lexists(path):
                    os.unlink(path)
            log_path = os.path.join(d, "setup.log")
            with open(log_path, "w") as log:
                log.write(f"setup of engine {eng['hash']} at {time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n")
                log.flush()
                try:
                    info = build(eng, load_pin(), log, lock)
                except Exception as e:  # every failure is recorded, so the hook backs off
                    log.write(f"setup failed: {e}\n")
                    log.flush()
                    prev = read_json(os.path.join(d, "setup-failed.json")) or {}
                    rec = {"at": time.time(), "attempts": int(prev.get("attempts") or 0) + 1, "error": str(e),
                           "log_tail": tail(log_path)}
                    write_json_atomic(os.path.join(d, "setup-failed.json"), rec)
                    return {"status": "failed", "dir": d, "error": str(e), "log": log_path}
            write_json_atomic(os.path.join(d, "engine.json"), info)
            try:
                os.unlink(os.path.join(d, "setup-failed.json"))
            except FileNotFoundError:
                pass
            return {"status": "installed", "dir": d}
        finally:
            os.close(in_use)
    finally:
        os.close(lock)


def last_used(d):
    last = os.path.join(d, "last-used")
    return os.path.getmtime(last) if os.path.exists(last) else os.path.getmtime(d)


def tree_bytes(path):
    """The bytes deleting a file, or the files under a directory, frees, counting only files without other hard links
    (a local git clone or a uv cache links its files: deleting them frees nothing). Symlinks are not followed."""
    if not os.path.isdir(path) or os.path.islink(path):
        files = [path]
    else:
        files = [os.path.join(d, f) for d, _, names in os.walk(path) for f in names]
    return sum(st.st_size for st in map(os.lstat, files) if st.st_nlink == 1)


def gc_engines(current_hash, now=None, days=GC_DAYS):
    """Remove engine/<hash>/ when the hash is not current, nobody holds it (in-use.lock exclusively, without
    blocking), no installer runs for it, and it has been unused for `days`. Returns (removed hashes, warnings, bytes
    freed). <hash>.lock stays: unlinking a lock file someone may be waiting on would let two installers in."""
    root, now = engine_root(), now or time.time()
    removed, warnings, freed = [], [], 0
    if not os.path.isdir(root):
        return removed, warnings, freed
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        # Only engine directories: the root may be a user-chosen directory holding other things.
        if name == current_hash or not ENGINE_NAME.fullmatch(name) or not os.path.isdir(d) or os.path.islink(d):
            continue
        try:
            if now - last_used(d) < days * 86400:
                continue
        except OSError:
            continue
        held = flock(os.path.join(d, "in-use.lock"), blocking=False)
        if held is None:
            continue
        try:
            lock = flock(os.path.join(root, name + ".lock"), blocking=False)
            if lock is None:
                continue
            try:
                # Used between the first check and the locks? (Every user writes last-used; the locks themselves
                # change the directory's mtime.)
                last = os.path.join(d, "last-used")
                if os.path.exists(last) and now - os.path.getmtime(last) < days * 86400:
                    continue
                size = tree_bytes(d)
                shutil.rmtree(d)
                removed.append(name)
                freed += size
            except OSError as e:
                warnings.append(f"could not remove engine {name}: {e}")
            finally:
                os.close(lock)
        finally:
            os.close(held)
    return removed, warnings, freed


def hook():
    """SessionStart: return at once, print nothing, never fail."""
    try:
        sys.stderr = open(os.devnull, "w")
        ensure_started(current())
    except BaseException:
        pass
    return 0


def main(argv):
    if not argv:
        return hook()
    if argv == ["install"]:
        install()
        return 0
    if argv == ["--wait"]:
        try:
            out = install(wait=True)
        except Exception as e:
            out = {"status": "failed", "error": f"{type(e).__name__}: {e}"}
        sys.stdout.write(json.dumps(out) + "\n")
        return 0 if out["status"] in ("complete", "installed") else 1
    sys.stdout.write(json.dumps({"error": "usage: copilot-delegate-setup [--wait]", "kind": "usage"}) + "\n")
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
