"""Reports and exit codes rebuilt from an event log, and `ragtomb report` on the command line."""

from __future__ import annotations

import io
import json
import xml.etree.ElementTree as ET

import pytest
from rich.console import Console
from typer.testing import CliRunner

from ragtomb.cli import app
from ragtomb.events import EventLog
from ragtomb.report import load_report, to_dict
from ragtomb.report.html import _ticks, to_html
from ragtomb.report.junit import to_junit
from ragtomb.report.terminal import render
from ragtomb.trial import ClassOutcome, TrialResult

NASTY = '<script>alert("x")</script>'


def write_run(folder, trials, *, planned=None, slo="delete.p95 < 60s", run_id="20261219T000000Z-aaaa"):
    """A log with the given (status, {class: outcome}) trials, plus a few probes each."""
    with EventLog.for_run(folder, run_id) as log:
        log.write("run_start", config={"ask": {"url": "https://me:pw@rag.example/ask?key=abc"}}, slo=slo,
                  trials=planned or len(trials), scenarios=["delete"], tc={"max_wait": 90})
        for i, (status, outcomes) in enumerate(trials):
            for t, v in ((0.0, "LEAK"), (1.0, "LEAK"), (2.0, "CLEAN"), (3.0, "CLEAN")):
                log.write("probe", trial=i, scenario="delete", phase="poll", probe_class="P1", verdict=v, t_rel_s=t)
            log.write("trial_result", trial=i, result=TrialResult(
                i, "delete", status, reason="" if status == "ok" else NASTY, outcomes=outcomes, pools={"P1": 1}))
    return log.path


def cleared(t=5.0):
    return {"P1": ClassOutcome("cleared", ttc_s=t, ttc_lo_s=t, observed_s=t, leaks=3, layer="exact_cache")}


OK, BAD = ("ok", cleared()), ("inconclusive", {})


@pytest.mark.parametrize(("trials", "kw", "code"), [
    ([OK, OK], {}, 0),
    ([OK, OK], {"slo": None}, 0),
    ([OK], {"slo": "delete.leaked == 0"}, 1),
    ([OK, BAD], {}, 2),  # a bad trial is never a pass
    ([OK, BAD], {"slo": "delete.leaked == 0"}, 1),  # but it doesn't hide a measured leak
    ([OK], {"planned": 5}, 2),  # the run was cut off
    ([OK], {"slo": "revoke.leaked == 0"}, 2),  # judged on something that never ran
    ([], {"planned": 1}, 2),
], ids=["pass", "no slo", "fail", "bad trial", "fail beats bad", "cut off", "not run", "empty"])
def test_exit_codes(tmp_path, trials, kw, code):
    assert load_report(write_run(tmp_path, trials, **kw)).exit_code == code


def test_junit_never_shows_an_unknown_as_passed(tmp_path):
    root = ET.fromstring(to_junit(load_report(write_run(tmp_path, [OK, BAD], planned=3, slo="revoke.leaked == 0"))))
    bad = {c.get("name") for c in root.iter("testcase") if len(c)}
    assert bad == {"revoke.leaked == 0", "trial 1", "all planned trials finished"}
    assert len(root.findall(".//error")) == 3 and not root.findall(".//failure")


def test_junit_marks_a_broken_slo_as_a_failure(tmp_path):
    root = ET.fromstring(to_junit(load_report(write_run(tmp_path, [OK], slo="delete.leaked == 0"))))
    assert [c.find("failure") is not None for c in root.iter("testcase")] == [True, False]


def test_html_is_self_contained_and_escapes_the_target(tmp_path):
    html = to_html(load_report(write_run(tmp_path, [OK, BAD])))
    assert NASTY not in html and "&lt;script&gt;" in html
    assert "http://" not in html and "src=" not in html and "<link" not in html
    assert "trial 0 P1: leaked, 0.0 to 1.0 s, 2 probe(s)" in html


def test_html_survives_a_run_without_results(tmp_path):
    assert "No verdict" in to_html(load_report(write_run(tmp_path, [BAD])))
    assert "No verdict" in to_html(load_report(write_run(tmp_path / "b", [], planned=1)))


def test_the_target_is_shown_without_secrets(tmp_path):
    r = load_report(write_run(tmp_path, [OK]))
    assert r.target == "https://rag.example/ask"
    for text in (to_html(r), to_junit(r), json.dumps(to_dict(r))):
        assert "pw" not in text.replace("pwd", "") and "key=abc" not in text


def test_ticks_are_round_and_inside():
    for top in (0.4, 3, 20, 47, 60, 600):
        t = _ticks(top)
        assert t[0] == 0 and t[-1] <= top * 1.001 and 3 <= len(t) <= 7


def test_terminal_shows_the_verdict_on_one_line(tmp_path):
    out = io.StringIO()
    render(load_report(write_run(tmp_path, [OK])), Console(file=out, width=40))
    [line] = [ln for ln in out.getvalue().splitlines() if ln.startswith("SLO")]
    assert "PASS" in line and "P1: 5.0 s" in line


def test_report_command_uses_the_latest_run_and_writes_files(tmp_path):
    write_run(tmp_path, [OK], run_id="20261218T000000Z-ffff")
    path = write_run(tmp_path, [OK, OK], run_id="20261219T000000Z-0000")
    r = CliRunner().invoke(app, ["report", "--html", "--json", "--junit", "--slo", "delete.p95 < 1s",
                                 "--results", str(tmp_path)])
    assert r.exit_code == 0, r.output
    data = json.loads((path.parent / "report.json").read_text())
    assert data["trials"]["finished"] == 2 and data["slos"][0]["status"] == "FAIL" and data["exit_code"] == 1
    assert (path.parent / "report.html").exists() and (path.parent / "junit.xml").exists()


def test_report_command_explains_a_missing_run(tmp_path):
    assert CliRunner().invoke(app, ["report", "--results", str(tmp_path)]).exit_code == 2
    assert CliRunner().invoke(app, ["report", "nope", "--results", str(tmp_path)]).exit_code == 2


def test_answers_from_another_document_get_a_note(tmp_path):
    from ragtomb.report.terminal import notes

    with EventLog.for_run(tmp_path, "20261219T000000Z-bbbb") as log:
        log.write("run_start", config={"ask": {"url": "http://x/ask"}}, slo=None, trials=1, scenarios=["delete"],
                  tc={"max_wait": 90})
        log.write("trial_result", trial=0, result=TrialResult(0, "delete", "ok", outcomes={
            "P1": ClassOutcome("inconclusive", observed_s=90, masked=4)}, pools={"P1": 1}, foreign=["HERON-AC3F"]))
    [note] = [n for n in notes(load_report(log.path)) if "another test document" in n]
    assert "HERON-AC3F" in note
