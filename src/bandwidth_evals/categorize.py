"""Sort a review comment or issue into the agent that owns it.

Keyword rules for now (category_confidence="keyword"). Once Bedrock is available, `judge.categorize` can
replace this, and a person spot-checks a sample either way (eval-design.md source A, step 4).
"""

from __future__ import annotations

import re

# Checked in order; the first agent with a matching pattern wins.
RULES: list[tuple[str, re.Pattern]] = [
    ("security", re.compile(
        r"\b(auth\w*|permission|secret|token|password|credential|api[_ ]?key|inject\w*|sql\b|xss|csrf|"
        r"sanitiz\w*|escap\w*|deserializ\w*|pickle|eval\(|vulnerab\w*|exploit|unsafe|encrypt\w*)", re.I)),
    ("blast-radius", re.compile(
        r"\b(caller|callers|call sites?|break\w*|backward[s -]?compat\w*|downstream|other places|still (use|call)s?|"
        r"signature|contract|api change|consumers?|regression|depends on|dependents?)\b", re.I)),
    ("tests", re.compile(
        r"\b(tests?|testing|unit test|coverage|assert\w*|test case|spec|mock\w*|fixture)\b", re.I)),
    ("infra", re.compile(
        r"\b(performance|perf|slow|n\+1|latency|memory|cache|caching|loop|quadratic|o\(n|timeout|retr(y|ies)|"
        r"paginat\w*|cost|expensive|throughput|batch|terraform|lambda|dynamo\w*|s3)\b", re.I)),
    ("conventions", re.compile(
        r"\b(naming|rename|convention|style|consisten\w*|typo|docstring|comment|lint\w*|format\w*|"
        r"import order|readab\w*|nit)\b", re.I)),
]


def categorize(text: str) -> str:
    for agent, pattern in RULES:
        if pattern.search(text):
            return agent
    return "general"
