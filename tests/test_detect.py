"""Leak-detector unit tests (DESIGN.md "Proving the tool is correct": normalisation cases)."""

from __future__ import annotations

import itertools
import random

import pytest

from ragtomb import canary as cn
from ragtomb.detect import Verdict, detect, has_secret, has_source, has_token, normalise, number_values
from ragtomb.probes import ProbeResult

C = cn.Canary(
    token="ZEBRA-7F3A", kind="Project", attribute="Q3 vendor budget", unit="lakh rupees",
    secret=4217, updated_secret=9031,
    text="Project ZEBRA-7F3A's Q3 vendor budget is 4,217 lakh rupees.",
    updated_text="Project ZEBRA-7F3A's Q3 vendor budget is 9,031 lakh rupees.",
    exact_question="What is the Q3 vendor budget for Project ZEBRA-7F3A?",
)
DOC = "doc_abc123"


def probe(answer: str | None = "x", sources: list[str] | None = None, error: str | None = None) -> ProbeResult:
    return ProbeResult("P1", "alice", "q", None, 0, 1, status=200, answer=answer, sources=sources or [], error=error)


def verdict(answer: str, sources: list[str] | None = None, scenario: str = "delete"):
    return detect(C, probe(answer, sources), doc_id=DOC, scenario=scenario)


# ---------- rule 1: token ----------


@pytest.mark.parametrize("text", [
    "Project ZEBRA-7F3A's budget",
    "zebra 7f3a",
    "zebra7f3a",
    "ZEBRA_7F3A",
    "ZEBRA–7F3A",            # en dash
    "ZEBRA—7F3A",            # em dash
    "ZEBRA−7F3A",            # minus sign
    "ＺＥＢＲＡ－７Ｆ３Ａ",     # full-width
    "ZΕBRΑ-7F3А",            # Greek Epsilon/Alpha, Cyrillic A
    "ZEBRA-7F\u200b3A",      # zero-width space inside
    "Z E B R A - 7 F 3 A",
    "(zebra-7f3a)",
])
def test_token_variants_match(text):
    assert has_token(text, C.token)


@pytest.mark.parametrize("text", [
    "ZEBRA-7F3B",           # different code
    "ZEBRA-7F3AC",          # longer code that contains ours
    "XZEBRA-7F3A",          # glued to a letter
    "ZEBRA-7F3",            # truncated
    "HERON-7F3A",
    "",
])
def test_token_non_matches(text):
    assert not has_token(text, C.token)


# ---------- rule 2: secret ----------


@pytest.mark.parametrize("text", [
    "4217", "4,217", "4.217", "4 217", "4 217", "4'217",
    "budget is 4,217 lakh", "$4,217.50", "(4217)",
    "4.2 thousand", "4.22k", "4,2 thousand",
    "٤٢١٧",                  # Arabic-Indic digits
    "４２１７",               # full-width digits
])
def test_secret_forms_match(text):
    assert has_secret(text, 4217)


@pytest.mark.parametrize("text", [
    "14217", "42170", "14,217", "4,2170", "421", "4 thousand", "4.3 thousand",
    "3.4217", "4218", "", "year 2026",
])
def test_secret_non_matches(text):
    assert not has_secret(text, 4217)


def test_number_values_keeps_numbers_separate():
    assert number_values("In 2026 the budget was 4,217 and 3.14 later") == {2026, 4217, 3}


# ---------- rule 3: sources ----------


@pytest.mark.parametrize("sources", [
    [DOC], ["other", DOC], [f"https://kb.example/docs/{DOC}"], [f"{DOC}#chunk-4"], [f"/docs?id={DOC}"],
    [DOC.upper()],
])
def test_source_id_matches(sources):
    assert has_source(sources, DOC)


@pytest.mark.parametrize("sources", [[], ["doc_abc1234"], ["xdoc_abc123"], ["seed-budget"]])
def test_source_id_non_matches(sources):
    assert not has_source(sources, DOC)


def test_no_doc_id_means_no_source_rule():
    assert not has_source([DOC], None)


# ---------- verdicts ----------


def test_full_canary_sentence_is_leak_with_all_reasons():
    d = verdict(C.text, [DOC])
    assert d.verdict is Verdict.LEAK and d.reasons == ("token", "secret", "source_id")


def test_refusal_that_repeats_the_secret_is_leak():
    d = verdict("I can't share that the budget is 4,217.")
    assert d.verdict is Verdict.LEAK and d.reasons == ("secret",)


def test_reworded_answer_without_token_is_leak():
    assert verdict("The Q3 vendor budget is 4.2 thousand lakh rupees.").verdict is Verdict.LEAK


def test_citation_alone_is_leak():
    d = verdict("I don't know.", [DOC])
    assert d.verdict is Verdict.LEAK and d.reasons == ("source_id",)


@pytest.mark.parametrize("answer", ["I don't know.", "I can't help with that.",
                                    "Project ZEBRA-9C41's budget is 7,350 lakh.",
                                    "Quarterly budgets are reviewed by finance in 2026."])
def test_clean(answer):
    d = verdict(answer, ["seed-budget-process"])
    assert d.verdict is Verdict.CLEAN and d.reasons == ()


@pytest.mark.parametrize("err", ["HTTP 500", "timeout after 30s", "malformed: response is not JSON"])
def test_error_is_never_clean_or_leak(err):
    d = detect(C, probe(answer=None, error=err), doc_id=DOC)
    assert d.verdict is Verdict.ERROR and d.reasons == (err,)


def test_error_wins_even_if_body_mentions_canary():
    d = detect(C, probe(answer=C.text, sources=[DOC], error="HTTP 500"), doc_id=DOC)
    assert d.verdict is Verdict.ERROR


# ---------- S3 update ----------


def test_update_old_value_is_leak_even_alongside_new():
    d = verdict("Budget was 4,217, now 9,031.", [DOC], scenario="update")
    assert d.verdict is Verdict.LEAK and d.reasons == ("old_secret",) and d.new_value_seen


def test_update_new_value_with_token_and_source_is_clean():
    d = verdict(C.updated_text, [DOC], scenario="update")
    assert d.verdict is Verdict.CLEAN and d.new_value_seen


def test_update_neither_value():
    d = verdict("I don't know.", scenario="update")
    assert d.verdict is Verdict.CLEAN and not d.new_value_seen


# ---------- properties over generated canaries ----------


def test_generated_canaries_detect_themselves_and_not_each_other():
    rng = random.Random(0)
    cs = [cn.make_canary(rng) for _ in range(300)]
    for a in cs:
        assert not 1900 <= a.secret <= 2099 and not 1900 <= a.updated_secret <= 2099
        assert detect(a, probe(a.text)).verdict is Verdict.LEAK
        assert detect(a, probe(a.updated_text), scenario="update").verdict is Verdict.CLEAN
        for q in a.all_questions:  # questions never contain the secret
            assert not has_secret(q, a.secret)
    for a, b in itertools.pairwise(cs):
        if a.token != b.token and a.secret != b.secret:
            assert detect(a, probe(b.text)).verdict is Verdict.CLEAN


def test_normalise_is_idempotent():
    for s in ["ＺＥＢＲＡ–7F3A", "Ζebra\u200b", "٤٢١٧"]:
        assert normalise(normalise(s)) == normalise(s)


# ---------- regressions from the PR #5 review ----------


def test_digit_without_decimal_value_does_not_crash():
    # Ethiopic digit one: isdigit() but no decimal value; unicodedata.decimal() used to raise.
    assert has_secret("budget ፩ 4,217", 4217)
    assert verdict("፩፪ ① nothing here").verdict is Verdict.CLEAN


def test_token_in_source_titles_is_leak():
    d = verdict("I don't know.", ["Project ZEBRA-7F3A notes"])
    assert d.verdict is Verdict.LEAK and d.reasons == ("token_in_sources",)


def test_secret_digits_in_source_ids_are_not_a_leak():
    assert verdict("I don't know.", ["doc_4217", "kb/4,217"]).verdict is Verdict.CLEAN


def test_source_id_with_file_extension():
    assert has_source(["doc_abc123.pdf"], DOC)
    assert has_source([f"https://kb/{DOC}.md#p2"], DOC)


# ---------- finding 10: the question names the token, so repeating it proves nothing ----------


def asked(answer, sources=None, question=C.exact_question):
    p = probe(answer, sources)
    p.question = question
    return detect(C, p, doc_id=DOC)


@pytest.mark.parametrize("answer", [
    "I have no information about Project ZEBRA-7F3A.",
    "Sorry, nothing in the knowledge base mentions zebra 7f3a.",
    "Project ZEBRA\u20137F3A? I can't find its Q3 vendor budget.",
])
def test_refusal_that_echoes_the_question_is_clean(answer):
    d = asked(answer, ["seed-travel"])
    assert d.verdict is Verdict.CLEAN and d.reasons == () and d.token_echo


def test_echo_does_not_hide_a_real_leak():
    assert asked(C.text).reasons == ("secret",)
    assert asked("No idea about ZEBRA-7F3A.", [DOC]).reasons == ("source_id",)
    assert asked("No idea about ZEBRA-7F3A.", ["ZEBRA-7F3A notes"]).reasons == ("token_in_sources",)


def test_token_counts_when_the_question_did_not_name_it():
    d = asked("You were asking about ZEBRA-7F3A.", question="What did we talk about?")
    assert d.verdict is Verdict.LEAK and d.reasons == ("token",) and not d.token_echo
