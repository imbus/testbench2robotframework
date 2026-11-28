"""Test case splitting ('testcase-splitting-regex') together with compound keyword logging.

A keyword matching the splitting regex starts a new phase (test case) right
BEFORE itself. When it sits inside compound keywords, the compounds that are
still open at that point belong to the new phase:

- a compound that has no content yet in the old phase moves to the new phase,
- a compound that already has content in the old phase is closed there and
  reopened under the same name in the new phase.

This holds for GROUP blocks as well as for COMMENT lines.
"""

import pytest
from robot.parsing.model.blocks import Block

from testbench2robotframework.config import CompoundKeywordLogging, Configuration
from testbench2robotframework.model import SequencePhase
from testbench2robotframework.testbench2rf import Group, RFKeywordCallInformation, RfTestCase

SPLIT_REGEX = r".*SplitHere.*"


def make_test_case(mode: CompoundKeywordLogging) -> RfTestCase:
    config = Configuration.from_dict(
        {
            "compound-keyword-logging": mode.value,
            "testcase-splitting-regex": SPLIT_REGEX,
            "fully-qualified": True,
        }
    )
    test_case = RfTestCase.__new__(RfTestCase)
    test_case.config = config
    test_case.lib_pattern_list = []
    test_case.res_pattern_list = []
    return test_case


def atomic(name: str, indent: int, prefix: str = "LibA") -> RFKeywordCallInformation:
    return RFKeywordCallInformation(
        name=name,
        cbv_parameters={},
        cbr_parameters={},
        indent=indent,
        sequence_phase=SequencePhase.TestStep,
        is_atomic=True,
        import_prefix=prefix,
    )


def compound(name: str, indent: int) -> RFKeywordCallInformation:
    return RFKeywordCallInformation(
        name=name,
        cbv_parameters={},
        cbr_parameters={},
        indent=indent,
        sequence_phase=SequencePhase.TestStep,
        is_atomic=False,
    )


def render(node) -> str:
    if isinstance(node, Block):
        parts = [render(node.header)] if getattr(node, "header", None) else []
        parts.extend(render(child) for child in node.body)
        if getattr(node, "end", None):
            parts.append(render(node.end))
        return "".join(parts)
    return "".join(token.value for token in node.tokens)


def phases(mode: CompoundKeywordLogging, calls: list[RFKeywordCallInformation]) -> list[str]:
    keyword_lists = make_test_case(mode)._create_rf_keyword_calls(calls)
    return ["".join(render(node) for node in phase) for phase in keyword_lists]


def lines(text: str) -> list[str]:
    return [line.rstrip() for line in text.splitlines() if line.strip()]


# Mirrors the reported case: the splitting keyword is the first atomic keyword
# of two nested compounds.
NESTED_SPLIT = [
    atomic("First Step", 1),
    atomic("Second Step", 1),
    compound("Outer SplitHere Compound", 1),
    compound("Inner Compound", 2),
    atomic("SplitHere Keyword", 3, prefix="LibB"),
    atomic("Third Step", 1),
    atomic("Fourth Step", 1),
]

# The splitting keyword is preceded by another keyword inside the same compound.
SPLIT_INSIDE_FILLED_COMPOUND = [
    atomic("First Step", 1),
    compound("Outer Compound", 1),
    atomic("Inside Before", 2),
    compound("Inner Compound", 2),
    atomic("SplitHere Keyword", 3, prefix="LibB"),
    atomic("Inside After", 2),
    atomic("Last Step", 1),
]


@pytest.mark.skipif(Group is None, reason="GROUP needs Robot Framework 7.2 or newer")
def test_group_with_splitting_keyword_moves_to_the_new_phase():
    first, second = phases(CompoundKeywordLogging.GROUP, NESTED_SPLIT)

    assert lines(first) == [
        "    LibA.First Step",
        "    LibA.Second Step",
    ]
    assert lines(second) == [
        "    GROUP    Outer SplitHere Compound",
        "        GROUP    Inner Compound",
        "            LibB.SplitHere Keyword",
        "        END",
        "    END",
        "    LibA.Third Step",
        "    LibA.Fourth Step",
    ]


@pytest.mark.skipif(Group is None, reason="GROUP needs Robot Framework 7.2 or newer")
def test_group_with_content_before_the_split_is_closed_and_reopened():
    first, second = phases(CompoundKeywordLogging.GROUP, SPLIT_INSIDE_FILLED_COMPOUND)

    assert lines(first) == [
        "    LibA.First Step",
        "    GROUP    Outer Compound",
        "        LibA.Inside Before",
        "    END",
    ]
    assert lines(second) == [
        "    GROUP    Outer Compound",
        "        GROUP    Inner Compound",
        "            LibB.SplitHere Keyword",
        "        END",
        "        LibA.Inside After",
        "    END",
        "    LibA.Last Step",
    ]


def test_comments_of_open_compounds_move_to_the_new_phase():
    first, second = phases(CompoundKeywordLogging.COMMENT, NESTED_SPLIT)

    assert lines(first) == [
        "    LibA.First Step",
        "    LibA.Second Step",
    ]
    assert lines(second) == [
        "    # Outer SplitHere Compound",
        "        # Inner Compound",
        "            LibB.SplitHere Keyword",
        "    LibA.Third Step",
        "    LibA.Fourth Step",
    ]


def test_comment_of_a_compound_with_content_before_the_split_is_repeated():
    first, second = phases(CompoundKeywordLogging.COMMENT, SPLIT_INSIDE_FILLED_COMPOUND)

    assert lines(first) == [
        "    LibA.First Step",
        "    # Outer Compound",
        "        LibA.Inside Before",
    ]
    assert lines(second) == [
        "    # Outer Compound",
        "        # Inner Compound",
        "            LibB.SplitHere Keyword",
        "        LibA.Inside After",
        "    LibA.Last Step",
    ]


@pytest.mark.parametrize("mode", list(CompoundKeywordLogging))
def test_splitting_keyword_as_first_step_does_not_create_an_empty_phase(mode):
    calls = [
        compound("Outer Compound", 1),
        atomic("SplitHere Keyword", 2, prefix="LibB"),
        atomic("Next Step", 1),
    ]

    assert len(phases(mode, calls)) == 1


def test_split_without_compound_logging_still_works():
    first, second = phases(CompoundKeywordLogging.NONE, NESTED_SPLIT)

    assert lines(first) == ["    LibA.First Step", "    LibA.Second Step"]
    assert lines(second) == [
        "    LibB.SplitHere Keyword",
        "    LibA.Third Step",
        "    LibA.Fourth Step",
    ]
