"""Literal term matching for generation prompts and WDTagger tags."""

import re
from dataclasses import dataclass
from unicodedata import normalize

SEPARATORS = re.compile(r"[,，、\r\n]+")
NON_WORD = re.compile(r"[\W_]+")
UNSPACED = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")


def normalize_term(text):
    return NON_WORD.sub(" ", normalize("NFKC", text).casefold()).strip()


def parse_terms(text):
    """Accept comma-separated or line-separated literal terms and full-line comments."""
    return list(
        dict.fromkeys(
            term
            for line in text.splitlines()
            if not line.lstrip().startswith("#")
            for part in SEPARATORS.split(line)
            if (term := normalize_term(part))
        )
    )


@dataclass(frozen=True)
class ContentFilter:
    patterns: tuple[re.Pattern, ...]
    threshold: float | None
    outputs: frozenset[str]

    @classmethod
    def from_terms(cls, terms, threshold, outputs):
        patterns = []
        for term in terms:
            start = "" if UNSPACED.fullmatch(term[0]) else r"(?<!\w)"
            end = "" if UNSPACED.fullmatch(term[-1]) else r"(?!\w)"
            patterns.append(re.compile(start + re.escape(term) + end))
        return cls(tuple(patterns), threshold, outputs)

    def matches(self, text):
        for part in SEPARATORS.split(text):
            value = normalize_term(part)
            if any(pattern.search(value) for pattern in self.patterns):
                return True
        return False
