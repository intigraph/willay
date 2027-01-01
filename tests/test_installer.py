"""Actual embedded installer controls; no package installs or network calls."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).parents[1] / "install.sh"
PAYLOAD = SOURCE.read_text().split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
INSTALLER = {"__name__": "installer_fixture"}
exec(compile(PAYLOAD, str(SOURCE), "exec"), INSTALLER)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="willay-installer-control-")
        self.addCleanup(self.temporary.cleanup)
        self.prefix = Path(self.temporary.name) / "release"
        self.wheel = "willay-0.1.0-py3-none-any.whl"
        self.data = b"fixture wheel; never executed"
        base = "https://github.com/intigraph/willay/releases/download/v0.1.0/"
        self.release = {
            "tag_name": "v0.1.0",
            "assets": [
                {"name": name, "browser_download_url": base + name}
                for name in ("SHA256SUMS", self.wheel)
            ],
        }
        self.calls = []

    def download(self, url, _limit, _token=""):
        if "api.github.com" in url:
            return json.dumps(self.release).encode()
        if url.endswith("SHA256SUMS"):
            return (hashlib.sha256(self.data).hexdigest() + "  " + self.wheel).encode()
        return self.data

    def child(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "willay 0.1.0\n", "")
        return subprocess.CompletedProcess(command, 0)

    def invoke(self, *args, child=None):
        with (
            patch.dict(INSTALLER, download=self.download),
            patch("shutil.which", return_value="/fixture/uv"),
            patch("subprocess.run", side_effect=child or self.child),
            patch.dict(os.environ, {"VERSION": "0.1.0", "SECRET_CONTROL": "not-forwarded"}),
        ):
            INSTALLER["install"](["--prefix", str(self.prefix), *args])

    def invoke_default(self, *args, home=None):
        def install_child(command, **kwargs):
            if command[1:3] == ["tool", "install"]:
                binary = Path(kwargs["env"]["UV_TOOL_BIN_DIR"]) / "willay"
                binary.parent.mkdir(parents=True)
                binary.write_text("fixture command")
            return self.child(command, **kwargs)

        with (
            patch.dict(INSTALLER, download=self.download),
            patch("shutil.which", return_value="/fixture/uv"),
            patch("subprocess.run", side_effect=install_child),
            patch.dict(
                os.environ,
                {"VERSION": "0.1.0", "PREFIX": "", "HOME": str(home or self.temporary.name)},
            ),
        ):
            INSTALLER["install"](list(args))

    def test_default_install_exposes_command_without_profile_changes(self):
        root = Path(self.temporary.name)
        real_home = root / "physical-home"
        real_home.mkdir()
        home = root / "aliased-home"
        home.symlink_to(real_home, target_is_directory=True)
        self.invoke_default(home=home)
        binary = home / ".local/bin/willay"
        self.assertTrue(binary.is_symlink())
        self.assertEqual(
            binary.resolve(), (home / ".local/share/willay/v0.1.0/bin/willay").resolve()
        )
        self.assertEqual(binary.read_text(), "fixture command")
        self.assertFalse((home / ".profile").exists())

    def test_default_install_preserves_existing_command(self):
        binary = Path(self.temporary.name) / ".local/bin/willay"
        binary.parent.mkdir(parents=True)
        binary.write_text("previous owner")
        with self.assertRaisesRegex(ValueError, "command already exists"):
            self.invoke_default()
        self.assertEqual(binary.read_text(), "previous owner")
        self.assertEqual(self.calls, [])
        self.assertFalse((Path(self.temporary.name) / ".local/share/willay/v0.1.0").exists())

    def test_default_install_preserves_dangling_command_symlink(self):
        binary = Path(self.temporary.name) / ".local/bin/willay"
        binary.parent.mkdir(parents=True)
        target = Path(self.temporary.name) / "other-owner"
        binary.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "command already exists"):
            self.invoke_default()
        self.assertTrue(binary.is_symlink())
        self.assertEqual(binary.readlink(), target)
        self.assertEqual(self.calls, [])

    def test_default_dry_run_leaves_no_command_or_destination(self):
        self.invoke_default("--dry-run")
        self.assertFalse((Path(self.temporary.name) / ".local").exists())
        self.assertEqual(self.calls, [])

    def test_install_and_refuse_overwrite(self):
        self.invoke()
        self.assertTrue(self.prefix.is_dir())
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("SECRET_CONTROL", self.calls[0][1]["env"])
        self.assertEqual(self.calls[0][1]["env"]["UV_PYTHON_DOWNLOADS"], "never")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.invoke()
        self.assertTrue(self.prefix.is_dir())

    def test_dry_run_writes_nothing(self):
        self.invoke("--dry-run")
        self.assertFalse(self.prefix.exists())
        self.assertEqual(self.calls, [])

    def test_corrupt_payload_refuses_before_destination(self):
        original = self.download
        self.download = lambda url, limit, token="": (
            b"corrupt" if url.endswith(".whl") else original(url, limit, token)
        )
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.invoke()
        self.assertFalse(self.prefix.exists())

    def test_foreign_asset_refused(self):
        self.release["assets"][1]["browser_download_url"] = "https://example.test/wheel"
        with self.assertRaisesRegex(ValueError, "noncanonical"):
            self.invoke()
        self.assertFalse(self.prefix.exists())

    def test_wrong_version_and_prerelease_refused(self):
        self.release["tag_name"] = "v0.2.0"
        with self.assertRaisesRegex(ValueError, "requested stable"):
            self.invoke()
        self.release["tag_name"] = "v0.1.0"
        self.release["prerelease"] = True
        with self.assertRaisesRegex(ValueError, "requested stable"):
            self.invoke()

    def test_failed_child_cleanup(self):
        def failed(command, **_kwargs):
            raise subprocess.CalledProcessError(2, command)

        with self.assertRaises(subprocess.CalledProcessError):
            self.invoke(child=failed)
        self.assertFalse(self.prefix.exists())

    def test_wrong_installed_version_cleanup(self):
        def wrong(command, **kwargs):
            if command[-1] == "--version":
                return subprocess.CompletedProcess(command, 0, "willay 9.9.9\n", "")
            return self.child(command, **kwargs)

        with self.assertRaisesRegex(ValueError, "does not match"):
            self.invoke(child=wrong)
        self.assertFalse(self.prefix.exists())


# Replaces HTTP inside the real `sh install.sh` child: logs each URL and credential, serves
# fixtures. FAKE_API_ERROR fails every metadata request; FAKE_RATE_LIMIT only anonymous ones.
FAKE_HTTP = """
import io, json, os, urllib.error, urllib.request

def fake(request, timeout=None):
    if isinstance(request, str):
        request = urllib.request.Request(request)
    url = request.full_url
    credential = request.get_header("Authorization", "")
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(url + chr(10))
    with open(os.environ["FAKE_LOG"] + ".credentials", "a") as log:
        log.write(credential + chr(10))
    if url.startswith("https://api.github.com/"):
        if os.environ.get("FAKE_API_ERROR"):
            status, reason = os.environ["FAKE_API_ERROR"].split(" ", 1)
            raise urllib.error.HTTPError(url, int(status), reason, None, None)
        if os.environ.get("FAKE_RATE_LIMIT") and credential != "Bearer fixture-token":
            raise urllib.error.HTTPError(url, 403, "rate limit exceeded", None, None)
    with open(os.environ["FAKE_RESPONSES"]) as source:
        responses = json.load(source)
    if url not in responses:
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
    return io.BytesIO(responses[url].encode())

urllib.request.urlopen = fake
"""

# uv and the installed command both record any fixture token that reaches them.
FAKE_UV = """#!/bin/sh
mkdir -p "$UV_TOOL_BIN_DIR"
env | grep fixture-token >>"$HOME/leaked"
cat >"$UV_TOOL_BIN_DIR/willay" <<'END'
#!/bin/sh
env | grep fixture-token >>"$HOME/leaked"
echo willay 0.1.0
END
chmod +x "$UV_TOOL_BIN_DIR/willay"
"""

API = "https://api.github.com/repos/intigraph/willay/releases/"
DOWNLOADS = "https://github.com/intigraph/willay/releases/download/v0.1.0/"
WHEEL = "willay-0.1.0-py3-none-any.whl"


class ScriptCase(unittest.TestCase):
    """Fake HTTP, uv and home directory for the real script."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="willay-installer-forge-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.log = self.root / "urls.log"
        self.log.touch()
        for directory in ("home", "bin", "fake"):
            (self.root / directory).mkdir()
        (self.root / "fake/sitecustomize.py").write_text(FAKE_HTTP)
        (self.root / "bin/uv").write_text(FAKE_UV)
        (self.root / "bin/uv").chmod(0o755)
        (self.root / "bin/python3").symlink_to(sys.executable)
        release = json.dumps(
            {
                "tag_name": "v0.1.0",
                "assets": [
                    {"name": name, "browser_download_url": DOWNLOADS + name}
                    for name in ("SHA256SUMS", WHEEL)
                ],
            }
        )
        wheel = "fixture wheel; never executed"
        self.responses = {
            API + "latest": release,
            API + "tags/v0.1.0": release,
            DOWNLOADS + "SHA256SUMS": hashlib.sha256(wheel.encode()).hexdigest() + "  " + WHEEL,
            DOWNLOADS + WHEEL: wheel,
        }

    def credentials(self):
        return Path(str(self.log) + ".credentials").read_text().splitlines()

    def run_script(self, command=("sh", str(SOURCE)), **environment):
        responses = self.root / "responses.json"
        responses.write_text(json.dumps(self.responses))
        result = subprocess.run(
            command,
            cwd=SOURCE.parent,
            env={
                "HOME": str(self.home),
                "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "PYTHONPATH": str(self.root / "fake"),
                "FAKE_LOG": str(self.log),
                "FAKE_RESPONSES": str(responses),
                **environment,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        return result, self.log.read_text().splitlines()


class ForgeTests(ScriptCase):
    """Run the whole script with fake HTTP and uv; compare literal URLs and exit codes."""

    def test_default_forge_requests_the_same_urls(self):
        for version, lookup in (("", "latest"), ("0.1.0", "tags/v0.1.0")):
            for forge in ({}, {"WILLAY_FORGE": ""}, {"WILLAY_FORGE": "github"}):
                with self.subTest(version=version, forge=forge):
                    self.log.write_text("")
                    prefix = self.root / f"prefix-{lookup.replace('/', '-')}-{forge}"
                    result, urls = self.run_script(VERSION=version, PREFIX=str(prefix), **forge)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        urls, [API + lookup, DOWNLOADS + "SHA256SUMS", DOWNLOADS + WHEEL]
                    )
                    self.assertTrue((prefix / "bin/willay").is_file())

    def test_unsupported_forge_refused_without_a_request(self):
        for forge in ("gitlab", "forgejo", "GitHub", "https://example.test"):
            with self.subTest(forge=forge):
                result, urls = self.run_script(WILLAY_FORGE=forge)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(urls, [])
                self.assertEqual(
                    result.stderr,
                    f"Willay install refused: unsupported release forge: {forge!r}; "
                    "supported: github\n",
                )
                self.assertEqual(list(self.home.iterdir()), [])

    def test_failed_lookup_still_fails(self):
        self.responses.clear()
        result, urls = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(urls, [API + "latest"])
        self.assertEqual(result.stderr, "Willay install refused: HTTP Error 404: Not Found\n")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_token_authenticates_only_the_metadata_request(self):
        prefix = self.root / "release"
        result, urls = self.run_script(
            VERSION="0.1.0",
            PREFIX=str(prefix),
            WILLAY_GITHUB_TOKEN="fixture-token",
            FAKE_RATE_LIMIT="1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(urls, [API + "tags/v0.1.0", DOWNLOADS + "SHA256SUMS", DOWNLOADS + WHEEL])
        self.assertEqual(self.credentials(), ["Bearer fixture-token", "", ""])
        self.assertEqual((self.home / "leaked").read_text(), "")
        self.assertNotIn("fixture-token", result.stdout + result.stderr)

    def test_without_the_opt_in_requests_stay_anonymous(self):
        for environment in ({}, {"WILLAY_GITHUB_TOKEN": ""}):
            with self.subTest(environment=environment):
                Path(str(self.log) + ".credentials").write_text("")
                result, _ = self.run_script(
                    PREFIX=str(self.root / f"anonymous-{len(environment)}"),
                    GITHUB_TOKEN="fixture-token",
                    GH_TOKEN="fixture-token",
                    **environment,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.credentials(), ["", "", ""])

    def test_api_errors_stay_fatal_after_one_request(self):
        for error in (
            "401 Unauthorized",
            "403 Forbidden",
            "403 rate limit exceeded",
            "404 Not Found",
            "429 Too Many Requests",
            "500 Internal Server Error",
        ):
            for token in ("", "fixture-token"):
                with self.subTest(error=error, token=token):
                    self.log.write_text("")
                    result, urls = self.run_script(WILLAY_GITHUB_TOKEN=token, FAKE_API_ERROR=error)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(urls, [API + "latest"])
                    status, reason = error.split(" ", 1)
                    self.assertEqual(
                        result.stderr,
                        f"Willay install refused: HTTP Error {status}: {reason}\n",
                    )
                    self.assertEqual(list(self.home.iterdir()), [])

    def test_malformed_token_refused_without_a_request_or_echo(self):
        for token in ("fixture\ntoken", "fixture token", "fixture-token\n", "fixture-tokén"):
            with self.subTest(token=token):
                result, urls = self.run_script(WILLAY_GITHUB_TOKEN=token)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(urls, [])
                self.assertEqual(
                    result.stderr, "Willay install refused: WILLAY_GITHUB_TOKEN is malformed\n"
                )

    def test_redirect_drops_the_token(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(302 if self.path == "/first" else 200)
                if self.path == "/first":
                    self.send_header("Location", "/second")
                self.end_headers()
                if self.path != "/first":
                    self.wfile.write(b"payload")

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with patch.dict(os.environ, {"no_proxy": "127.0.0.1"}):
            data = INSTALLER["download"](
                f"http://127.0.0.1:{server.server_port}/first", 100, "fixture-token"
            )
        self.assertEqual(data, b"payload")
        self.assertEqual(seen, [("/first", "Bearer fixture-token"), ("/second", None)])

    def test_installer_takes_every_url_from_the_selected_forge(self):
        class Example:
            def release(self, version):
                return {"tag_name": "v" + version}

            def assets(self, release):
                return {name: self.asset_url("v0.1.0", name) for name in ("SHA256SUMS", WHEEL)}

            def asset_url(self, tag, name):
                return f"https://forge.example.test/{tag}/{name}"

        requested = []

        def download(url, _limit, _token=""):
            requested.append(url)
            # A valid checksum line leads to the wheel; its wrong payload stops the install.
            return f"{'0' * 64}  {WHEEL}".encode()

        with (
            patch.dict(INSTALLER["FORGES"], {"example": Example()}),
            patch.dict(INSTALLER, download=download),
            patch("shutil.which", return_value="/fixture/uv"),
            patch.dict(os.environ, {"VERSION": "0.1.0", "WILLAY_FORGE": "example"}),
            self.assertRaisesRegex(ValueError, "wheel checksum mismatch"),
        ):
            INSTALLER["install"](["--prefix", str(self.root / "example")])
        base = "https://forge.example.test/v0.1.0/"
        self.assertEqual(requested, [base + "SHA256SUMS", base + WHEEL])


class WorkflowTests(ScriptCase):
    """Run the workflow's own release steps with fake HTTP and uv."""

    PRIVATE = "Published release private install and retained-destination refusal"
    DEFAULT = "Default command discovery without shell-profile changes"

    def step(self, name):
        text = (SOURCE.parent / ".github/workflows/install.yml").read_text()
        step = text.split(f"      - name: {name}\n", 1)[1].split("\n      - ", 1)[0]
        return textwrap.dedent(step.split("        run: |\n", 1)[1])

    def run_step(self, name, token="fixture-token", script=None, **environment):
        temporary = self.root / "runner"
        temporary.mkdir(exist_ok=True)
        return self.run_script(
            ["bash", "-e", "-o", "pipefail", "-c", script or self.step(name)],
            RUNNER_TEMP=str(temporary),
            WILLAY_GITHUB_TOKEN=token,
            **environment,
        )

    def test_release_steps_pass_while_anonymous_requests_are_limited(self):
        for name, home in ((self.PRIVATE, self.home), (self.DEFAULT, "runner/willay-default-home")):
            with self.subTest(step=name):
                result, _ = self.run_step(name, FAKE_RATE_LIMIT="1")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("fixture-token", result.stdout + result.stderr)
                self.assertEqual((self.root / home / "leaked").read_text(), "")

    def test_release_steps_fail_on_api_errors(self):
        for name in (self.PRIVATE, self.DEFAULT):
            for error in ("401 Unauthorized", "403 Forbidden", "404 Not Found", "500 Oops"):
                with self.subTest(step=name, error=error):
                    result, urls = self.run_step(name, FAKE_API_ERROR=error)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(urls[-1], API + "tags/v0.1.0")

    def test_failed_lookup_is_not_taken_for_the_retained_destination_refusal(self):
        script = self.step(self.PRIVATE)
        marker = "if run_installer"
        self.assertEqual(script.count(marker), 1)
        script = script.replace(marker, "export FAKE_API_ERROR='500 Oops'\n" + marker)
        result, _ = self.run_step(self.PRIVATE, script=script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HTTP Error 500: Oops", result.stderr)

    def test_token_permissions_stay_read_only(self):
        text = (SOURCE.parent / ".github/workflows/install.yml").read_text()
        self.assertEqual(text.count("permissions:"), 1)
        self.assertIn("\npermissions:\n  contents: read\n\n", text)
        self.assertNotIn("secrets.", text)
        self.assertEqual(text.count("github.token"), 2)
        for name in (self.PRIVATE, self.DEFAULT):
            step = text.split(f"- name: {name}\n", 1)[1].split("\n      - ", 1)[0]
            self.assertIn("WILLAY_GITHUB_TOKEN: ${{ github.token }}\n", step)


if __name__ == "__main__":
    unittest.main()
