"""Secrets out of text kept on disk. SECRET is a token format nobody writes by accident (memory refuses an
entry that has one); scrub() also masks what only looks like a secret from its surroundings (a password
after its name, credentials in a URL, a bearer header, a long random string). Better masked once too often
than written down once."""
import re

SECRET = re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----|[\s\S]*)'
    r'|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b'
    r'|\bsk-[A-Za-z0-9_-]{20,}\b|\bxox[abprs]-[A-Za-z0-9-]{10,}\b|\bAIza[0-9A-Za-z_-]{30,}\b'
    r'|\bglpat-[A-Za-z0-9_-]{20,}\b|\bnpm_[A-Za-z0-9]{30,}\b|\bpypi-[A-Za-z0-9_-]{30,}\b'
    r'|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+')
NAME = r'[\w-]*(?:api[_-]?key|token|secret|passw(?:or)?d|passwd|pwd|cookie|credential|private[_-]?key|access[_-]?key)[\w-]*'
AROUND = [
    re.compile(r'(?i)\b(' + NAME + r'["\']?)(\s*[:=]\s*)(["\']?)(?!\[redacted)[^\s"\'&,;]{4,}'),  # password=..., "token": "..."
    re.compile(r'(?i)(--?' + NAME + r')(\s+)()(?!-|\[redacted)\S{4,}'),             # --token xyz
    re.compile(r'(?i)\b(bearer|basic)(\s+)()[A-Za-z0-9._~+/=-]{12,}'),               # Authorization: Bearer ...
    re.compile(r'(密码|口令|密钥|令牌)(\s*(?:[:：=是为]\s*)?)()[^\s，。,;；]{4,}'),
]
URL_AUTH = re.compile(r'(\b[a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@', re.I)
RANDOM = re.compile(r'(?<![\w/+=-])(?=[\w+=-]*[a-z])(?=[\w+=-]*[A-Z])(?=[\w+=-]*\d)[A-Za-z0-9_+=-]{40,}(?![\w/+=-])')
MASK = '[redacted]'


def has_secret(text):
    return bool(SECRET.search(text or ''))


def scrub(text):
    """(text with secrets masked, how many were masked)."""
    if not text:
        return text or '', 0
    n = 0
    text, k = SECRET.subn(MASK, text)
    n += k
    text, k = URL_AUTH.subn(lambda m: m.group(1) + MASK + '@', text)
    n += k
    for p in AROUND:
        text, k = p.subn(lambda m: m.group(1) + m.group(2) + m.group(3) + MASK, text)
        n += k
    text, k = RANDOM.subn(MASK, text)
    return text, n + k


def clean(text, limit):
    """Scrubbed and cut to `limit` characters."""
    return scrub(text)[0][:limit]
