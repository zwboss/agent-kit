"""Path globs shared by shell checks and policy matching."""
import fnmatch
import glob
import re
from functools import lru_cache


def has_magic(pattern):
    return glob.has_magic(pattern)


def escape(path):
    return glob.escape(path)


@lru_cache(maxsize=256)
def _literal_bad_ranges(pattern):
    """Quote a malformed bracket expression while keeping the rest of the pattern active."""
    parts, i = [], 0
    while i < len(pattern):
        start = pattern.find('[', i)
        if start < 0:
            break
        parts.append(pattern[i:start])
        first = start + 1
        if pattern[first:first + 1] == '!':
            first += 1
        closing = first + (pattern[first:first + 1] == ']')
        end = pattern.find(']', closing)
        if end < 0:
            i = start
            break
        chars = pattern[first:end]
        j = 0
        while j + 2 < len(chars):
            if chars[j + 1] == '-':
                if chars[j] > chars[j + 2]:
                    break
                j += 3
            else:
                j += 1
        bracket = pattern[start:end + 1]
        parts.append(escape(bracket) if j + 2 < len(chars) else bracket)
        i = end + 1
    return ''.join(parts) + pattern[i:]


def matches(path, pattern, *, case_sensitive=False):
    try:
        match = fnmatch.fnmatchcase if case_sensitive else fnmatch.fnmatch
        return match(path, _literal_bad_ranges(pattern))
    except (re.error, TypeError):
        return False


def expand(pattern, *, literal_bad_ranges=True):
    """Get all filesystem matches, yielding no partial results if the pattern fails."""
    try:
        normalized = _literal_bad_ranges(pattern)
        if literal_bad_ranges or normalized == pattern:
            return glob.glob(normalized)
    except (re.error, TypeError, ValueError):
        pass
    return []
