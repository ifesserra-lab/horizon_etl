"""The flow logs the extraction summary and shouts when an OCR engine is down."""

from unittest.mock import MagicMock

import pytest

import src.flows.sigpesq.project_files as flow_module


def stats(**failures):
    base = {
        "files": 3,
        "extracted": 3,
        "outcomes": {"placeholder": 0},
        "by_source": {"ocria-nano": 3},
        "ocr_failures": {
            "paid_ocr_rate_limited": 0,
            "paid_ocr_error": 0,
            "local_ocr_unavailable": 0,
        },
    }
    base["ocr_failures"].update(failures)
    return base


@pytest.fixture
def run_flow(monkeypatch):
    def run(extraction):
        log = MagicMock()
        adapter = MagicMock()
        adapter.count_documents.return_value = 3
        monkeypatch.setattr(flow_module, "get_run_logger", lambda: log)
        monkeypatch.setattr(
            flow_module, "SigPesqProjectFilesAdapter", lambda **kw: adapter
        )
        monkeypatch.setattr(
            flow_module, "extract_project_json_task", lambda a, f, limit: extraction
        )
        result = flow_module.extract_project_files_flow.fn(skip_download=True)
        return log, result

    return run


def lines(mock):
    return [c.args[0] for c in mock.call_args_list]


def test_summary_logged_at_info(run_flow):
    log, result = run_flow(stats())
    info = lines(log.info)
    assert any(line.startswith("Extraction outcomes:") for line in info)
    assert any(line.startswith("Text sources:") for line in info)
    assert any(line.startswith("OCR failures:") for line in info)
    assert log.error.call_count == 0
    assert result["extraction"]["extracted"] == 3
    assert result["documents_available"] == 3


def test_error_when_paid_ocr_failing_even_if_nothing_lost(run_flow):
    log, _ = run_flow(stats(paid_ocr_rate_limited=1))
    errors = lines(log.error)
    assert len(errors) == 1 and "Paid OCR is failing" in errors[0]


def test_error_when_paid_ocr_errors(run_flow):
    log, _ = run_flow(stats(paid_ocr_error=2))
    assert any("Paid OCR is failing" in line for line in lines(log.error))


def test_error_when_local_unavailable(run_flow):
    log, _ = run_flow(stats(local_ocr_unavailable=4))
    assert any("Local OCR is unavailable" in line for line in lines(log.error))


def test_no_extraction_stats_no_crash(run_flow):
    log, result = run_flow(None)
    assert log.error.call_count == 0
