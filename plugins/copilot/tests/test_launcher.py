"""bin/copilot-delegate: picks a Python in the tested range, locates the plugin through $0 (also through a symlink),
and reports a clear JSON error when no Python fits."""
import json
import os
import re
import shutil
import subprocess
import sys

from helpers import Env

HERE = os.path.dirname(os.path.abspath(__file__))
LAUNCHER = os.path.realpath(os.path.join(HERE, "..", "bin", "copilot-delegate"))
LIB = os.path.realpath(os.path.join(HERE, "..", "lib", "copilot_delegate.py"))
# Stubs answer the launcher's version check with `fits` and record how they were run otherwise.
STUB = '#!/bin/sh\nif [ "$1" = -c ]; then exit {check}; fi\nprintf "%s\\n" "$0" "$@" > "{record}"\n'


class Launcher(Env):
    def stubs(self, **pythons):
        """A PATH holding only /bin and these stub interpreters: name -> whether its version is in range."""
        d = os.path.join(self.tmp, "stubs")
        os.makedirs(d, exist_ok=True)
        self.record = os.path.join(self.tmp, "ran")
        for name, fits in pythons.items():
            path = os.path.join(d, name.replace("_", "."))
            with open(path, "w") as f:
                f.write(STUB.format(check=0 if fits else 1, record=self.record))
            os.chmod(path, 0o755)
        return d + ":/bin"

    def launch(self, path, *argv, launcher=LAUNCHER):
        return subprocess.run([launcher, *argv], env=dict(os.environ, PATH=path), capture_output=True, text=True)

    def ran(self):
        with open(self.record) as f:
            return f.read().splitlines()

    def test_no_python_in_range(self):
        proc = self.launch(self.stubs(python3=False, python3_10=False), "status")
        self.assertEqual(proc.returncode, 1)
        out = json.loads(proc.stdout)
        self.assertEqual(out["kind"], "setup")
        self.assertIn("Python 3.11-3.15 is required", out["error"])
        self.assertFalse(os.path.exists(self.record))

    def test_no_python_at_all(self):
        proc = self.launch(self.stubs(), "status")
        self.assertEqual((proc.returncode, json.loads(proc.stdout)["kind"]), (1, "setup"))

    def test_newest_python_in_range_wins(self):
        proc = self.launch(self.stubs(python3_16=False, python3_15=False, python3_13=True, python3_12=True,
                                      python3=True), "status", "--x y")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ran = self.ran()
        self.assertEqual([ran[0], os.path.realpath(ran[1]), *ran[2:]],
                         [os.path.join(self.tmp, "stubs", "python3.13"), LIB, "status", "--x y"])

    def test_plain_python3_as_the_last_resort(self):
        self.launch(self.stubs(python3_15=False, python3=True), "gc")
        self.assertEqual((os.path.realpath(self.ran()[1]), self.ran()[2:]), (LIB, ["gc"]))

    def test_through_a_symlink(self):
        link_dir = os.path.join(self.tmp, "elsewhere")
        os.makedirs(link_dir)
        os.symlink(LAUNCHER, os.path.join(link_dir, "copilot-delegate"))
        rel = os.path.join(self.tmp, "rel")
        os.makedirs(rel)
        os.symlink("../elsewhere/copilot-delegate", os.path.join(rel, "cd"))
        for launcher in (os.path.join(link_dir, "copilot-delegate"), os.path.join(rel, "cd")):
            path = self.stubs(python3_12=True)
            if os.path.exists(self.record):
                os.unlink(self.record)
            proc = self.launch(path, "status", launcher=launcher)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(os.path.realpath(self.ran()[1]), LIB)

    def test_relative_symlink_run_without_a_slash(self):
        # sh NAME, with NAME a relative symlink in the cwd: $0 has no slash.
        link_dir = os.path.join(self.tmp, "elsewhere")
        os.makedirs(link_dir)
        shutil.copy(LAUNCHER, os.path.join(link_dir, "copilot-delegate"))
        os.symlink("elsewhere/copilot-delegate", os.path.join(self.tmp, "cd"))
        path = self.stubs(python3_12=True)
        proc = subprocess.run(["/bin/sh", "cd", "status"], cwd=self.tmp, env=dict(os.environ, PATH=path),
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.path.realpath(self.ran()[1]),
                         os.path.realpath(os.path.join(link_dir, "..", "lib", "copilot_delegate.py")))

    def test_version_bounds(self):
        with open(LAUNCHER) as f:
            check = re.search(r"-c '([^']+)'", f.read()).group(1)
        for version, fits in (((3, 10), False), ((3, 11), True), ((3, 15), True), ((3, 16), False)):
            prelude = f"import sys; sys.version_info = {version + (0, 'final', 0)!r}\n"
            proc = subprocess.run([sys.executable, "-I", "-c", prelude + check])
            self.assertEqual(proc.returncode == 0, fits, version)

    def test_real_python(self):
        path = os.path.dirname(sys.executable) + ":/usr/bin:/bin"
        proc = self.launch(path, "status")
        self.assertEqual((proc.returncode, json.loads(proc.stdout)), (0, {"runs": []}), proc.stderr)


if __name__ == "__main__":
    import unittest
    unittest.main()


class TfReadonly(Env):
    def test_validate_needs_an_initialised_directory(self):
        tf = os.path.realpath(os.path.join(HERE, "..", "bin", "tf-readonly"))
        # terraform on PATH would make a missed check visible as a run instead of the message
        stub = os.path.join(self.tmp, "terraform")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\necho ran >&2\nexit 0\n")
        os.chmod(stub, 0o755)
        p = subprocess.run([tf, "validate"], cwd=self.tmp, capture_output=True, text=True,
                           env={"PATH": f"{self.tmp}:/bin:/usr/bin"})
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(p.stderr.strip(),
                         "tf-readonly: not initialised: run terraform init first (tf-readonly cannot)")
        data = os.path.join(self.tmp, "tfdata")  # TF_DATA_DIR replaces .terraform
        os.mkdir(data)
        p = subprocess.run([tf, "validate"], cwd=self.tmp, capture_output=True, text=True,
                           env={"PATH": f"{self.tmp}:/bin:/usr/bin", "TF_DATA_DIR": data})
        self.assertEqual((p.returncode, p.stderr.strip()), (0, "ran"))
        os.mkdir(os.path.join(self.tmp, ".terraform"))
        p = subprocess.run([tf, "validate"], cwd=self.tmp, capture_output=True, text=True,
                           env={"PATH": f"{self.tmp}:/bin:/usr/bin", "TF_DATA_DIR": os.path.join(self.tmp, "none")})
        self.assertNotEqual(p.returncode, 0)
        p = subprocess.run([tf, "validate"], cwd=self.tmp, capture_output=True, text=True,
                           env={"PATH": f"{self.tmp}:/bin:/usr/bin"})
        self.assertEqual((p.returncode, p.stderr.strip()), (0, "ran"))
