"""Regressions for skill-creator eval-viewer HTML embedding and run sorting."""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2] / "skills/public/skill-creator"
VIEWER_DIR = SKILL_ROOT / "eval-viewer"
SCRIPT_PATH = VIEWER_DIR / "generate_review.py"
TEMPLATE_PATH = VIEWER_DIR / "viewer.html"


@pytest.fixture
def review_module():
    spec = importlib.util.spec_from_file_location("skill_creator_generate_review", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def _write_run(
    workspace: Path,
    rel_dir: str,
    *,
    metadata: dict | None = None,
    outputs: dict[str, str] | None = None,
) -> Path:
    run_dir = workspace / rel_dir
    outputs_dir = run_dir / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    if metadata is not None:
        (run_dir / "eval_metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    for filename, content in (outputs or {"result.txt": "ok"}).items():
        (outputs_dir / filename).write_text(content, encoding="utf-8")
    return run_dir


def _extract_embedded_data(html: str) -> tuple[str, dict]:
    match = re.search(r"const EMBEDDED_DATA = (\{.*?\});", html, flags=re.DOTALL)
    assert match is not None, "EMBEDDED_DATA assignment not found in generated HTML"
    raw_json = match.group(1)
    return raw_json, json.loads(raw_json)


def test_generate_html_escapes_script_breakout_sequences(review_module, tmp_path):
    html_payload = "<html><body><script>console.log('hi')</script><img src=x onerror=alert(1)><!-- comment -->&amp;\u2028\u2029</SCRIPT></body></html>"
    _write_run(
        tmp_path,
        "eval-1",
        metadata={"eval_id": 1, "prompt": "Check </script><svg onload=alert(1)> handling"},
        outputs={"report.html": html_payload},
    )
    runs = review_module.find_runs(tmp_path)
    previous = {
        "eval-1": {
            "feedback": "Looks good </script><!-- note -->",
            "outputs": [{"name": "old.html", "type": "text", "content": "</script><b>old</b>"}],
        }
    }
    benchmark = {"notes": ["Watch out for </script> tags"]}
    skill_name = "demo</script><script>alert(1)</script>"

    html = review_module.generate_html(runs, skill_name, previous=previous, benchmark=benchmark)
    template = TEMPLATE_PATH.read_text(encoding="utf-8")

    # Embedded data must never introduce extra closing script tags into the page.
    assert html.lower().count("</script>") == template.lower().count("</script>")

    raw_json, parsed = _extract_embedded_data(html)
    assert "</script" not in raw_json.lower()
    assert "<" not in raw_json
    assert ">" not in raw_json
    assert "<!--" not in raw_json

    # Escaping must be lossless once parsed back by JS/JSON.
    assert parsed["skill_name"] == skill_name
    assert parsed["runs"][0]["prompt"] == "Check </script><svg onload=alert(1)> handling"
    assert parsed["runs"][0]["outputs"][0]["content"] == html_payload
    assert parsed["previous_feedback"]["eval-1"] == "Looks good </script><!-- note -->"
    assert parsed["previous_outputs"]["eval-1"][0]["content"] == "</script><b>old</b>"
    assert parsed["benchmark"] == benchmark


def test_find_runs_sorts_mixed_numeric_string_and_missing_eval_ids(review_module, tmp_path):
    _write_run(tmp_path, "eval-10", metadata={"eval_id": 10, "prompt": "p10"})
    _write_run(tmp_path, "eval-2", metadata={"eval_id": 2, "prompt": "p2"})
    _write_run(tmp_path, "eval-none-b")
    _write_run(tmp_path, "eval-none-a", metadata={"eval_id": None, "prompt": "pnull"})
    _write_run(tmp_path, "eval-str", metadata={"eval_id": "custom-1", "prompt": "pstr"})

    runs = review_module.find_runs(tmp_path)

    assert [run["id"] for run in runs] == [
        "eval-2",
        "eval-10",
        "eval-str",
        "eval-none-a",
        "eval-none-b",
    ]


def test_find_runs_handles_zero_bool_and_none_eval_ids(review_module, tmp_path):
    _write_run(tmp_path, "run-none")
    _write_run(tmp_path, "run-one", metadata={"eval_id": 1, "prompt": "p1"})
    _write_run(tmp_path, "run-zero", metadata={"eval_id": 0, "prompt": "p0"})
    _write_run(tmp_path, "run-bool", metadata={"eval_id": True, "prompt": "pbool"})

    runs = review_module.find_runs(tmp_path)

    assert [run["id"] for run in runs] == [
        "run-zero",
        "run-one",
        "run-bool",
        "run-none",
    ]


def test_static_cli_generates_safe_html_for_mixed_runs(tmp_path):
    workspace = tmp_path / "workspace"
    _write_run(
        workspace,
        "eval-1",
        metadata={"eval_id": 1, "prompt": "Generate page"},
        outputs={"index.html": "<script>alert('xss')</script>"},
    )
    _write_run(workspace, "ad-hoc-run", outputs={"notes.txt": "plain"})
    out_html = tmp_path / "review.html"

    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), str(workspace), "--static", str(out_html)],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    html = out_html.read_text(encoding="utf-8")
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    assert html.lower().count("</script>") == template.lower().count("</script>")
    _, parsed = _extract_embedded_data(html)
    assert [run["id"] for run in parsed["runs"]] == ["eval-1", "ad-hoc-run"]
    assert parsed["runs"][0]["outputs"][0]["content"] == "<script>alert('xss')</script>"
