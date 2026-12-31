"""Offline regression tests for the HACS default review fixes (#15502).

These invariants are structural — "no filesystem stat on the event loop" and
"no raw vendor URL in state attributes" — so they are asserted against the
handler source, the same pattern as the blank-calendar schema test.
Run: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INIT = ROOT / "custom_components/skylight/__init__.py"
IMAGE = ROOT / "custom_components/skylight/image.py"


def upload_handler_source() -> str:
    """The _handle_upload_media handler body, from its def to its registration."""
    src = INIT.read_text(encoding="utf-8")
    start = src.index("async def _handle_upload_media")
    end = src.index("SERVICE_UPLOAD_MEDIA", start)
    return src[start:end]


class LatestPhotoAttributesTests(unittest.TestCase):
    def test_thumbnail_url_is_not_published_in_attributes(self):
        # The raw Skylight URL of a private family photo must not appear in
        # state attributes: every HA user can read them and the recorder
        # stores them. The image entity serves the photo through HA's
        # authenticated proxy instead.
        self.assertNotIn('"thumbnail_url": attrs.get("thumbnail_url")', IMAGE.read_text(encoding="utf-8"))

    def test_thumbnail_url_removes_as_internal_image_source_only(self):
        # The URL itself stays legitimate as an internal fallback for the
        # entity's own proxied image location.
        self.assertIn('or attrs.get("thumbnail_url")', IMAGE.read_text(encoding="utf-8"))


def _handler_only(handler_src: str) -> str:
    """The handler's own lines: the slice starts at ``async def`` (column 0
    after slicing) and ends where the enclosing function resumes at indent 4."""
    lines = handler_src.splitlines(keepends=True)
    kept = [lines[0]]
    for line in lines[1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= 4:
            break
        kept.append(line)
    return "".join(kept)


_JOB_NAME = "_read_upload"
def read_upload_segment(handler_src: str) -> str:
    """The nested ``_read_upload`` function's own source, nothing else."""
    src = _handler_only(handler_src)
    handler = next(n for n in ast.parse(src).body if isinstance(n, ast.AsyncFunctionDef))
    fn = next(n for n in ast.walk(handler) if isinstance(n, ast.FunctionDef) and n.name == _JOB_NAME)
    return ast.get_source_segment(src, fn)


def handler_without_read_upload(handler_src: str) -> str:
    """The handler source with the nested job removed (the loop-side code)."""
    return handler_src.replace(read_upload_segment(handler_src), "")


# Filesystem calls that must live inside the executor job. The first group must
# appear in that order; any of the second group anywhere on the loop side is a
# violation (a size probe or an unbounded read sneaked next to the job).
_FS_ORDERED = ("is_allowed_path", "is_file", "open")
_FS_FORBIDDEN_OUTSIDE = ("stat", "lstat", "getsize", "read_bytes", "fstat", "read")


def placement_violations(handler_src: str) -> list[str]:
    """Every reason the upload handler's filesystem work is not pinned inside
    the executor job. Empty list = pinned.

    Walks the AST, so an alias (``ok = hass.config.is_allowed_path``) or a
    comment cannot slip past, and a direct ``_read_upload()`` call on the
    loop is caught even though the executor call is still present.
    """
    src = _handler_only(handler_src)
    tree = ast.parse(src)
    problems: list[str] = []

    jobs = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == _JOB_NAME]
    if len(jobs) != 1:
        return [f"expected exactly one {_JOB_NAME} function, found {len(jobs)}"]
    job = jobs[0]
    inside = {id(n) for n in ast.walk(job)}

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _FS_ORDERED + _FS_FORBIDDEN_OUTSIDE and id(node) not in inside:
            problems.append(f"{node.attr} outside the job (line {node.lineno})")

    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    for call in calls:
        if isinstance(call.func, ast.Name) and call.func.id == _JOB_NAME:
            problems.append(f"{_JOB_NAME} called directly on the loop (line {call.lineno})")
    handed = [
        c
        for c in calls
        if isinstance(c.func, ast.Attribute)
        and c.func.attr == "async_add_executor_job"
        and c.args
        and isinstance(c.args[0], ast.Name)
        and c.args[0].id == _JOB_NAME
    ]
    if len(handed) != 1:
        problems.append(f"{_JOB_NAME} is the argument of async_add_executor_job {len(handed)} times")
    elif not isinstance(ast.get_source_segment(src, handed[0]), str):
        problems.append("executor call not found in source")

    job_text = ast.get_source_segment(src, job)
    if job_text is None:
        problems.append("job source unavailable")
    else:
        order = [job_text.find(f"{name}(") for name in _FS_ORDERED]
        if -1 in order or order != sorted(order):
            problems.append(f"job must call allowlist, then is_file, then open (found {order})")
        if "read(MAX_UPLOAD_BYTES + 1)" not in job_text:
            problems.append("the read must be bounded: read(MAX_UPLOAD_BYTES + 1)")
        if "len(data) > MAX_UPLOAD_BYTES" not in job_text:
            problems.append("the bytes actually read must be checked against the cap")
        if "HomeAssistantError" in job_text:
            problems.append("the job raises a Home Assistant type instead of a plain exception")

    # The disallowed-path raise belongs to the job; its translation belongs
    # to a caller's except clause that wraps the executor call.
    raises_in_job = any(
        isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) and getattr(n.exc.func, "id", None) == "UploadPathNotAllowed"
        for n in ast.walk(job)
    )
    if not raises_in_job:
        problems.append("UploadPathNotAllowed is not raised inside the job")
    translated = [
        h
        for h in ast.walk(tree)
        if isinstance(h, ast.ExceptHandler) and getattr(h.type, "id", None) == "UploadPathNotAllowed"
        if any(isinstance(n, ast.Raise) and "HomeAssistantError" in ast.get_source_segment(src, n) for n in ast.walk(h))
    ]
    if len(translated) != 1:
        problems.append(f"UploadPathNotAllowed translated to HomeAssistantError {len(translated)} times")
    elif handed:
        # The translation must sit on the try that actually awaits the job,
        # so the exception cannot escape untranslated.
        tries = [t for t in ast.walk(tree) if isinstance(t, ast.Try) and any(id(c) in {id(x) for x in ast.walk(t)} for c in handed)]
        if not any(translated[0] in t.handlers for t in tries):
            problems.append("the translation's try does not wrap the executor call")

    return problems


class UploadMediaEventLoopTests(unittest.TestCase):
    def setUp(self):
        self.src = upload_handler_source()
        self.job = read_upload_segment(self.src)
        self.rest = handler_without_read_upload(self.src)

    def assert_placement_pinned(self, src: str) -> None:
        self.assertEqual(placement_violations(src), [])

    def test_allowlist_check_runs_in_the_executor_not_on_the_event_loop(self):
        # hass.config.is_allowed_path does blocking I/O itself (Path.exists
        # + resolve). It, the stat and the read must appear only inside
        # _read_upload, which runs in the executor — and nowhere else.
        self.assert_placement_pinned(self.src)

    def test_existence_check_runs_in_the_executor(self):
        # path.is_file() blocks; it must run inside the same executor job as
        # the read, never directly on the event loop.
        self.assertIn("async_add_executor_job(_read_upload)", self.src)
        self.assertIn("def _read_upload", self.src)

    def test_no_direct_event_loop_stat_remains(self):
        # The old on-loop pattern must be gone: stat now raises
        # FileNotFoundError inside the executor and is translated there.
        self.assertNotIn('raise HomeAssistantError(f"File not found: {path}")', self.src)
        self.assertIn('raise FileNotFoundError(f"File not found: {path}")', self.src)

    def test_read_errors_are_translated_too(self):
        # read_bytes() can raise PermissionError / OSError; those must surface
        # as HomeAssistantError, not a raw traceback. FileNotFoundError is an
        # OSError subclass, so its branch has to come first.
        self.assertLess(self.src.index("except FileNotFoundError"), self.src.index("except OSError"))
        self.assertIn("except OSError as err:", self.src)
        self.assertIn("raise HomeAssistantError(", self.src[self.src.index("except OSError") :])

    def test_rejection_text_names_the_real_allowed_locations(self):
        # On HA 2026.12 is_allowed_path admits /config/www and the media
        # folders by default — /config itself is NOT allowed, so the old
        # "drop the file into /config" advice was wrong.
        msg = self.src[self.src.index("except UploadPathNotAllowed") :]
        self.assertNotIn("drop the file into /config", msg)
        self.assertIn("allowlist_external_dirs", msg)
        self.assertIn("/config/www", msg)

    def test_the_size_cap_is_checked_inside_the_job_before_the_read(self):
        # The job must never slurp an oversized file: the size comes from the
        # open handle, the read is bounded at the cap, and the bytes actually
        # read are checked again — raising a plain exception translated outside.
        self.assert_placement_pinned(self.src)
        self.assertIn("raise UploadTooLarge(", self.job)
        self.assertNotIn("UploadTooLarge", self.rest.replace("except UploadTooLarge as err:", ""))
        self.assertLess(self.job.index("MAX_UPLOAD_BYTES"), self.job.index("handle.read("))
        self.assertIn("read(MAX_UPLOAD_BYTES + 1)", self.job)
        self.assertIn("math.ceil", self.rest)  # the reported size rounds up at the boundary
        translate_at = self.rest.index("except UploadTooLarge as err:")
        self.assertIn("raise HomeAssistantError(", self.rest[translate_at : translate_at + 400])

    def test_the_cap_is_fifty_mebibytes_and_documented(self):
        tree = ast.parse(INIT.read_text(encoding="utf-8"))
        cap = next(
            n for n in tree.body
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "MAX_UPLOAD_BYTES" for t in n.targets)
        )
        ns: dict = {}
        exec(compile(ast.Module(body=[cap], type_ignores=[]), str(INIT), "exec"), ns)  # noqa: S102
        self.assertEqual(ns["MAX_UPLOAD_BYTES"], 50 * 1024 * 1024)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("50 MB", readme)
        self.assertIn("uploads are limited to 50 MB.", readme)  # the troubleshooting row
        self.assertIn("up to 50 MB", (ROOT / "custom_components/skylight/services.yaml").read_text(encoding="utf-8"))

    def test_the_guard_rejects_every_loop_placement_of_the_checks(self):
        # Negative fixtures: the regressions this pins — the checks on the
        # event loop, in every position, through an alias, or with the job
        # called directly — must each be rejected by the same assertion the
        # positive test uses, so the guard is shown to be able to fail.
        head = "async def _handle_upload_media(call):\n        path = Path(call.data['file_path'])\n"
        tail = "\n    hass.services.async_register(\n"
        bare_job = (
            "        def _read_upload() -> bytes:\n"
            "            return path.read_bytes()\n\n"
        )
        full_job = (
            "        def _read_upload() -> bytes:\n"
            "            if not hass.config.is_allowed_path(str(path)):\n"
            "                raise UploadPathNotAllowed(str(path))\n"
            "            if not path.is_file():\n"
            "                raise FileNotFoundError(path)\n"
            "            with path.open(\"rb\") as handle:\n"
            "                size = os.fstat(handle.fileno()).st_size\n"
            "                if size > MAX_UPLOAD_BYTES:\n"
            "                    raise UploadTooLarge(size)\n"
            "                data = handle.read(MAX_UPLOAD_BYTES + 1)\n"
            "            if len(data) > MAX_UPLOAD_BYTES:\n"
            "                raise UploadTooLarge(len(data))\n"
            "            return data\n\n"
        )
        loop_checks = (
            "        if not hass.config.is_allowed_path(str(path)):\n"
            "            raise UploadPathNotAllowed(str(path))\n"
            "        if not path.is_file():\n"
            "            raise FileNotFoundError(path)\n"
        )
        executor_try = (
            "        try:\n"
            "            file_data = await hass.async_add_executor_job(_read_upload)\n"
            "        except UploadPathNotAllowed as err:\n"
            "            raise HomeAssistantError(str(err)) from err\n"
        )
        mutants = {
            "checks before a bare job": head + loop_checks + "\n" + bare_job + executor_try + tail,
            "checks after a bare job": head + bare_job + loop_checks + "\n" + executor_try + tail,
            "checks inside the try, before the executor call": head
            + bare_job
            + executor_try.replace(
                "        try:\n",
                "        try:\n" + "".join("    " + line if line.strip() else line for line in loop_checks.splitlines(keepends=True)),
            )
            + tail,
            "dummy check kept in the job, real one on the loop": head + loop_checks + "\n" + full_job.replace(
                "is_allowed_path(str(path))", "is_allowed_path(str(path)) and False"
            ) + executor_try + tail,
            "alias assigned on the loop": head
            + "        _allowed = hass.config.is_allowed_path\n"
            + "        if not _allowed(str(path)):\n"
            + "            raise UploadPathNotAllowed(str(path))\n\n"
            + (
                "        def _read_upload() -> bytes:\n"
                "            if not path.is_file():\n"
                "                raise FileNotFoundError(path)\n"
                "            with path.open(\"rb\") as handle:\n"
                "                size = os.fstat(handle.fileno()).st_size\n"
                "                if size > MAX_UPLOAD_BYTES:\n"
                "                    raise UploadTooLarge(size)\n"
                "                data = handle.read(MAX_UPLOAD_BYTES + 1)\n"
                "            if len(data) > MAX_UPLOAD_BYTES:\n"
                "                raise UploadTooLarge(len(data))\n"
                "            return data\n\n"
            )
            + executor_try
            + tail,
            "job also called directly on the loop": head + full_job + "        _read_upload()\n" + executor_try + tail,
            "redundant size probe on the loop": head
            + full_job
            + "        _sneaky = os.path.getsize(str(path))\n"
            + executor_try
            + tail,
            "unbounded read in the job": head
            + full_job.replace("data = handle.read(MAX_UPLOAD_BYTES + 1)", "data = handle.read()")
            + executor_try
            + tail,
            "size check on the loop after the job": head
            + full_job.replace(
                "                size = os.fstat(handle.fileno()).st_size\n"
                "                if size > MAX_UPLOAD_BYTES:\n"
                "                    raise UploadTooLarge(size)\n",
                "",
            )
            + "        if path.stat().st_size > MAX_UPLOAD_BYTES:\n"
            + "            raise UploadTooLarge(path.stat().st_size)\n"
            + executor_try
            + tail,
        }
        for label, mutant in mutants.items():
            with self.subTest(label):
                self.assertNotEqual(placement_violations(mutant), [], label)

    def test_the_guard_accepts_the_real_handler_and_an_equivalent_rewrite(self):
        # Positive control for the fixtures above: the real handler and a
        # semantically identical hand-written one both pass the same check.
        self.assert_placement_pinned(self.src)
        equivalent = (
            "async def _handle_upload_media(call):\n"
            "        path = Path(call.data['file_path'])\n\n"
            "        def _read_upload() -> bytes:\n"
            "            if not hass.config.is_allowed_path(str(path)):\n"
            "                raise UploadPathNotAllowed(str(path))\n"
            "            if not path.is_file():\n"
            "                raise FileNotFoundError(path)\n"
            "            with path.open(\"rb\") as handle:\n"
            "                size = os.fstat(handle.fileno()).st_size\n"
            "                if size > MAX_UPLOAD_BYTES:\n"
            "                    raise UploadTooLarge(size)\n"
            "                data = handle.read(MAX_UPLOAD_BYTES + 1)\n"
            "            if len(data) > MAX_UPLOAD_BYTES:\n"
            "                raise UploadTooLarge(len(data))\n"
            "            return data\n\n"
            "        try:\n"
            "            file_data = await hass.async_add_executor_job(_read_upload)\n"
            "        except FileNotFoundError as err:\n"
            "            raise HomeAssistantError(str(err)) from err\n"
            "        except UploadPathNotAllowed as err:\n"
            "            raise HomeAssistantError(str(err)) from err\n"
            "\n    hass.services.async_register(\n"
        )
        self.assert_placement_pinned(equivalent)


class UploadSigningOffloadTests(unittest.TestCase):
    """The HACS reviewer's follow-up on the merged submission: SHA-256 of the
    complete upload body is CPU-bound and must not run on the event loop."""

    def test_signing_runs_in_a_worker_thread(self):
        import importlib

        src = Path(importlib.import_module("skylight_api.client").__file__).read_text(encoding="utf-8")
        start = src.index("async def upload_media")
        nxt = src.find("async def ", start + 1)
        body = src[start : nxt if nxt != -1 else len(src)]
        self.assertNotIn("put_headers = _sigv4_sign(", body)
        i = body.index("await asyncio.to_thread(")
        self.assertIn("sigv4_sign", body[i : i + 80])


if __name__ == "__main__":
    unittest.main()
