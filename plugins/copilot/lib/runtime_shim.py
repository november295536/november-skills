"""Starts the pinned Copilot runtime for the SDK engine:
    <venv python> -I runtime_shim.py PID_FILE STDERR_LOG ENV_FILE RUNTIME [flags the SDK appends...]
It leaves the caller's session (so stopping the runtime's process group never reaches the caller), records its pid,
sends stderr to STDERR_LOG and then becomes the runtime: the pid stays the same. The runtime gets exactly ENV_FILE's
environment (the one the engine built) plus what the SDK adds; never what this Python added at start-up."""

import json
import os
import sys

# What the SDK adds to the environment it is given (sdk_engine.SDK_ADDED).
SDK_ADDED = ("COPILOT_HOME", "COPILOT_RUNTIME_PROCESS_FILE_LOGGING")


def main(argv):
    if len(argv) < 4:
        sys.stderr.write("usage: runtime_shim.py PID_FILE STDERR_LOG ENV_FILE RUNTIME [ARG...]\n")
        return 2
    pid_file, stderr_log, env_file, runtime = argv[:4]
    os.setsid()
    fd = os.open(stderr_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(fd, 2)
    os.close(fd)
    tmp = f"{pid_file}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        f.write(f"{os.getpid()}\n")
    os.replace(tmp, pid_file)
    try:
        with open(env_file) as f:
            env = json.load(f)
        if not (isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())):
            raise ValueError(f"{env_file} does not hold an environment")
        env.update({k: os.environ[k] for k in SDK_ADDED if k in os.environ})
        os.execve(runtime, [runtime, *argv[4:]], env)
    except (OSError, ValueError) as e:
        sys.stderr.write(f"runtime_shim: cannot start {runtime}: {e}\n")
        return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
