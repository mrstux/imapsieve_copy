"""Run only through tests/run.sh with disposable tmpfs mounts."""
import http.server
import os
from pathlib import Path
import shutil
import socketserver
import subprocess
import threading
import unittest

SPOOL = Path("/var/vmail/imapsieve_copy")
SOCKET = Path("/var/lib/rspamd/rspamd.sock")
WORKER = "/repo/scan_reported_mails.sh"
COPY = "/repo/imapsieve_copy"
MESSAGE = b"From: sender@example.invalid\r\nSubject: private fixture\r\n\r\nSynthetic\x00body\r\n"
OK = (200, b'{"success":true}')
FUZZY = (200, b'{"success":true,"hashes":["' + b'a' * 128 + b'"]}')
FAIL = (503, b'{"error":"offline"}')
DUP = (208, b'{"error":"<test@example.invalid> has been already learned as ham, ignore it"}')


class Controller(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        message = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.calls.append((self.path, self.headers.get("Flag"), message))
        response = self.server.responses.pop(0)
        if response is None:
            return  # Connection lost before any reply.
        if response == "pause":
            self.server.paused.set()
            self.server.resume.wait(15)
            return
        status, body = response
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Worker(unittest.TestCase):
    def setUp(self):
        self.assertFalse(SPOOL.exists())
        server = socketserver.UnixStreamServer(str(SOCKET), Controller)
        SOCKET.chmod(0o666)
        server.responses = []
        server.calls = []
        server.paused = threading.Event()
        server.resume = threading.Event()
        self.server = server
        self.addCleanup(SOCKET.unlink)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.resume.set)
        self.addCleanup(shutil.rmtree, SPOOL, True)

    def queue(self, kind, data=MESSAGE):
        subprocess.run([COPY, "test@example.invalid", kind], input=data, check=True,
                       user="vmail", group="vmail", extra_groups=[])

    def scan(self, responses, expected, *args):
        self.server.responses = responses.copy()
        self.server.calls.clear()
        result = subprocess.run([WORKER, *args], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertEqual(self.server.responses, [])
        self.assertNotIn("private fixture", result.stdout + result.stderr)
        self.assertNotIn("test@example.invalid", result.stdout + result.stderr)
        return result.stdout

    def samples(self):
        return sorted(p.read_bytes() for p in SPOOL.rglob("*.eml") if p.is_file())

    def test_flags_and_limit(self):
        self.queue("spam")
        self.queue("ham")
        for kind, remove, add in [("spam", "13", "11"), ("ham", "11", "13")]:
            output = self.scan([FUZZY, OK, FUZZY], 0, "--limit", "1")
            self.assertIn(kind + "=1", output)
            self.assertEqual(self.server.calls, [
                ("/fuzzydel", remove, MESSAGE), ("/learn" + kind, None, MESSAGE),
                ("/fuzzyadd", add, MESSAGE)])
        self.assertEqual(self.samples(), [])
        self.assertEqual(self.scan([], 0), "")

    def test_failed_attempt_consumes_limit(self):
        self.queue("spam")
        self.queue("ham")
        self.scan([], 2, "--limit", "0")
        self.scan([FAIL], 1, "--limit", "1")
        self.assertEqual(self.samples(), [MESSAGE, MESSAGE])
        self.assertTrue(list((SPOOL / "ham").glob("*.eml")))
        self.scan([FUZZY, OK, FUZZY] * 2, 0)
        self.assertEqual(self.samples(), [])

    def test_partial_acceptance_and_duplicate_retry(self):
        self.queue("ham")
        for responses in ([FAIL], [None], [FUZZY, FAIL], [DUP, FAIL]):
            output = self.scan(responses, 1)
            self.assertIn("spam=0 ham=0 already-learned=0 retained=1", output)
            self.assertEqual(self.samples(), [MESSAGE])
        self.assertIn("spam=0 ham=0 already-learned=1 retained=0", self.scan([FUZZY], 0))
        self.assertEqual(self.server.calls, [("/fuzzyadd", "13", MESSAGE)])
        self.assertEqual(self.samples(), [])

    def test_ambiguous_or_wrong_class(self):
        self.queue("spam")
        for response in [OK, (200, b'{"success":true,"hashes":[]}'), DUP]:
            self.scan([response], 1)
        self.scan([FUZZY, DUP], 1)
        for response in [(200, b""), (200, b'{"success":false}'), (500, OK[1]),
                         (200, OK[1] + b'{"error":"failed"}'), (200, b'{"error":"bad","success":true}'),
                         (208, b'{"error":"already learned"}'), (404, DUP[1])]:
            self.scan([response], 1)
            self.assertEqual(self.samples(), [MESSAGE])
        self.scan([OK, FAIL], 1)
        self.assertEqual(self.samples(), [MESSAGE])
        self.assertIn("spam=1", self.scan([FUZZY], 0))
        self.assertEqual(self.samples(), [])

    def test_legacy_collision_and_unrelated_files(self):
        self.queue("spam")
        incoming = next((SPOOL / "spam").glob("*.eml"))
        work = SPOOL / "processing/spam"
        work.mkdir(parents=True)
        for directory in (work.parent, work):
            shutil.chown(directory, "vmail", "vmail")
        legacy = work / "same name.eml"
        incoming.rename(incoming.with_name(legacy.name))
        legacy.write_bytes(b"legacy")
        (work / "keep").touch()
        self.scan([FAIL, FUZZY, OK, FUZZY], 1)
        self.assertEqual(self.samples(), [b"legacy"])
        self.scan([FUZZY, OK, FUZZY], 0)
        self.assertTrue((work / "keep").exists())

    def test_kill_and_contention(self):
        self.queue("ham")
        self.queue("ham")
        self.server.responses = [FUZZY, "pause"]
        with subprocess.Popen([WORKER]) as worker:
            try:
                self.assertTrue(self.server.paused.wait(10))
                self.scan([], 1)
                self.assertEqual(self.server.calls, [])
            finally:
                worker.kill()
                self.server.resume.set()
        self.assertEqual(self.samples(), [MESSAGE, MESSAGE])
        # curl inherits the lock until its outstanding request finishes.
        subprocess.run(["flock", "-x", WORKER, "true"], timeout=10, check=True)
        self.scan([OK, FUZZY, FUZZY, OK, FUZZY], 0)
        self.assertEqual(self.server.calls[0][0], "/learnham")
        self.assertEqual(self.samples(), [])

    def test_unpublished_copy(self):
        with subprocess.Popen([COPY, "test@example.invalid", "spam"], stdin=subprocess.PIPE) as writer:
            try:
                writer.stdin.write(b"x" * 131072)
                writer.stdin.flush()
                self.assertTrue(list((SPOOL / "spam").glob(".copy.*")))
                self.scan([], 0)
            finally:
                writer.stdin.close()
        self.assertEqual(writer.returncode, 0)
        self.assertEqual(self.samples(), [b"x" * 131072])


if __name__ == "__main__":
    if (os.getenv("COMPOSE_PROJECT_NAME") != "synthetic" or SPOOL.exists() or SOCKET.exists()
            or not all(os.path.ismount(p) for p in (SPOOL.parent, SOCKET.parent))):
        raise SystemExit("Use tests/run.sh in a disposable container")
    unittest.main()
