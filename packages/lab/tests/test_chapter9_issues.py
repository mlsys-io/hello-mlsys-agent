"""Regression tests for the conclude reason (#24) and the workbench report (#25)."""
from mlab.core import reporting


def test_body_ignores_headings():
    assert reporting._body("## Hypothesis\n\n\n## What result would prove me wrong\n\n") == ""
    assert reporting._body("## Hypothesis\n\nSmaller models win\n") == "Smaller models win"
