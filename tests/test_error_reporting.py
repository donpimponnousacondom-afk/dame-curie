import asyncio
import logging
import os
import stat

import pytest

import error_reporting as reporting
from error_reporting import (
    IncidentLoggingHandler,
    IncidentStorageError,
    IncidentStore,
    capture_incident,
    configure_incident_store,
    incident_context,
)
from error_reporting import register_secrets


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch):
    monkeypatch.setattr(reporting, "_store", None)
    monkeypatch.setattr(reporting, "_secrets", ())


def test_history_lock_and_replacements_stay_private(tmp_path):
    path = tmp_path / "history.json"
    store = IncidentStore(path)
    old_umask = os.umask(0)
    try:
        store.record("synthetic", "first")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        path.chmod(0o644)
        store.record("synthetic", "second")
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.with_name(path.name + ".lock").stat().st_mode) == 0o600
    assert list(tmp_path.glob(".*.tmp")) == []


@pytest.mark.parametrize("body", [b"", b"not-json", b"null", b"{}", b"\xff", b'{"version":1,"incidents":[{}]}'])
def test_malformed_history_is_preserved_and_reported(tmp_path, body, capsys):
    path = tmp_path / "history.json"
    path.write_bytes(body)
    store = configure_incident_store(path)
    with pytest.raises(IncidentStorageError, match="malformed"):
        store.get(0)
    with pytest.raises(IncidentStorageError, match="malformed"):
        store.record("synthetic", "new error")
    assert capture_incident("synthetic", "caught error") is None
    assert "malformed" in store.last_error
    assert path.read_bytes() == body
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("target", ["history", "lock"])
def test_symlink_targets_are_not_followed(tmp_path, target):
    path = tmp_path / "history.json"
    other = tmp_path / "other-synthetic.txt"
    other.write_text("untouched")
    link = path if target == "history" else path.with_name(path.name + ".lock")
    link.symlink_to(other)
    store = IncidentStore(path)
    with pytest.raises(IncidentStorageError):
        store.record("synthetic", "must not follow")
    assert other.read_text() == "untouched"
    assert link.is_symlink()


def test_logging_global_capture_deduplicates_provider_and_outer_logger(tmp_path):
    store = configure_incident_store(tmp_path / "history.json")
    handler = IncidentLoggingHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    logger = logging.Logger("synthetic.outer", logging.DEBUG)
    logger.parent = root
    logger.addHandler(handler)
    try:
        logger.warning("not captured")
        with incident_context(source="foreground", channel="channel-one"):
            try:
                raise RuntimeError("full upstream explanation")
            except RuntimeError as exception:
                first = capture_incident("provider", "caught provider", exception=exception, details="full body\n" * 10000 + "BODY-END")
                logger.exception("outer logger failure")
        logger.error("distinct no-exception error")
        logger.error("distinct no-exception error")
    finally:
        root.removeHandler(handler)
        logger.removeHandler(handler)
        handler.close()
    assert store.get(2).incident_id == first
    assert store.get(3) is None
    report = store.get(2).format_report()
    assert "ERROR synthetic.outer outer logger failure" in report
    assert "RuntimeError: full upstream explanation" in report
    assert "BODY-END" in report
    assert "Source: foreground" in report
    assert store.get(0).incident_id != store.get(1).incident_id
    assert handler.last_error is None


def test_normal_cancellation_is_not_an_incident_and_still_propagates(tmp_path):
    store = configure_incident_store(tmp_path / "history.json")
    logger = logging.Logger("synthetic.cancel", logging.DEBUG)
    logger.addHandler(IncidentLoggingHandler())

    async def interrupted():
        try:
            raise asyncio.CancelledError("synthetic user interrupt")
        except asyncio.CancelledError as exception:
            logger.warning("memory write cancelled")
            logger.warning("cancelled with exc_info", exc_info=True)
            logger.error("cancelled error log", extra={"incident_exception": exception})
            assert capture_incident("boundary", "cancelled", exception=exception) is None
            raise

    with pytest.raises(asyncio.CancelledError, match="synthetic user interrupt"):
        asyncio.run(interrupted())
    assert store.get(0) is None
    assert store.last_error is None


def test_cleanup_exception_group_with_cancellation_is_not_suppressed(tmp_path):
    store = configure_incident_store(tmp_path / "history.json")
    exception = BaseExceptionGroup("cleanup group", [asyncio.CancelledError("cancelled"), RuntimeError("cleanup failed")])
    assert capture_incident("cleanup", "group failure", exception=exception)
    report = store.get(0).format_report()
    assert "CancelledError: cancelled" in report and "RuntimeError: cleanup failed" in report


def test_capture_and_logging_failures_are_nonrecursive_and_silent(tmp_path, monkeypatch, capsys):
    store = configure_incident_store(tmp_path / "history.json")
    handler = IncidentLoggingHandler()
    logger = logging.Logger("synthetic.storage-failure", logging.ERROR)
    logger.addHandler(handler)
    attempts = []

    def fail_record(*args, **kwargs):
        attempts.append(args)
        logger.error("nested storage failure")
        raise RuntimeError("synthetic-sensitive-storage-payload")

    def forbidden_handle_error(*args):
        pytest.fail("logging.handleError must not print the failed record")

    monkeypatch.setattr(store, "record", fail_record)
    monkeypatch.setattr(handler, "handleError", forbidden_handle_error)
    logger.error("outer error")
    assert len(attempts) == 1
    assert "RuntimeError" in handler.last_error
    assert "synthetic-sensitive-storage-payload" not in handler.last_error
    assert capture_incident("boundary", "caught failure") is None
    assert len(attempts) == 2
    assert "synthetic-sensitive-storage-payload" not in store.last_error
    assert capsys.readouterr() == ("", "")


def test_known_secrets_redact_every_capture_field_and_disk(tmp_path):
    secret = "synthetic-configured-credential"
    register_secrets([secret, "", secret + "-longer"])
    store = IncidentStore(tmp_path / "history.json")
    try:
        raise RuntimeError(f"provider rejected {secret}")
    except RuntimeError as exception:
        exception.incident_details = f"provider diagnostic {secret}-longer END"
        store.record(secret, f"summary {secret}", exception=exception, details=f"body {secret}", context={secret: secret})
    report = store.get(0).format_report()
    assert secret not in report
    assert "[REDACTED]-longer" not in report
    assert "[REDACTED]" in report
    assert secret not in store.path.read_text()
    assert "END" in report
