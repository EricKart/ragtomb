"""JUnit XML, which most CI systems show as test results.

One case per SLO and one per trial. A broken SLO is a <failure>. Anything unknown (an undecided SLO, a bad or
missing trial) is an <error>, so CI never shows it as passed.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from . import Report


def to_junit(r: Report) -> str:
    root = ET.Element("testsuites", name=f"ragtomb {r.run_id}")

    def suite(name: str, cases: list[tuple[str, str, str]]) -> None:
        kinds = [kind for _, kind, _ in cases]
        el = ET.SubElement(root, "testsuite", name=name, tests=str(len(cases)),
                           failures=str(kinds.count("failure")), errors=str(kinds.count("error")))
        for case, kind, text in cases:
            c = ET.SubElement(el, "testcase", classname=f"ragtomb.{name}", name=case)
            if kind:
                ET.SubElement(c, kind, message=text)

    kind = {"PASS": "", "FAIL": "failure", "UNDECIDED": "error"}
    if r.slos:
        suite("slo", [(s.slo.text, kind[s.status], s.detail) for s in r.slos])
    for scenario in dict.fromkeys(t.scenario for t in r.results):
        suite(scenario, [(f"trial {t.trial}", "" if t.status == "ok" else "error", f"{t.status}: {t.reason}")
                         for t in r.results if t.scenario == scenario])
    if r.missing or not r.results:
        suite("run", [("all planned trials finished", "error", f"{len(r.results)} of {r.planned} finished")])
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"
