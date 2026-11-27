"""Frontmatter of memory files: a small YAML subset, enough for what agent-kit writes and reads.

Supported: `key: value` (strings, numbers, true/false), nested maps by indentation (any width), lists of
scalars (`- item`), lists of maps (`- key: value` followed by more indented keys), inline JSON for any value
that starts with `[` or `{`, `# comments` (whole lines, or after a value outside quotes), and \r\n line ends.
"""
import json
import re

FRONT = re.compile(r'---\n(.*?)\n---\n?', re.S)


def scalar(v):
    v = v.strip()
    if not v:
        return ''
    if v[0] in '[{':
        try:
            return json.loads(v)
        except ValueError:
            return v
    if len(v) >= 2 and v[0] == v[-1] == '"':
        try:
            return json.loads(v)
        except ValueError:
            return v[1:-1]
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1]
    if v in ('true', 'false'):
        return v == 'true'
    if re.fullmatch(r'-?\d+', v):
        return int(v)
    return v


def strip_comment(line):
    """Drop a ` # comment` that is outside quotes and brackets."""
    quote, depth = '', 0
    for i, ch in enumerate(line):
        if quote:
            if ch == '\\':
                continue
            if ch == quote:
                quote = ''
        elif ch in '"\'':
            quote = ch
        elif ch in '[{':
            depth += 1
        elif ch in ']}':
            depth -= 1
        elif ch == '#' and depth <= 0 and (i == 0 or line[i - 1] in ' \t'):
            return line[:i].rstrip()
    return line


def _lines(text):
    out = []
    for raw in text.splitlines():
        raw = strip_comment(raw.replace('\t', '    ').rstrip())
        if not raw.strip():
            continue
        out.append((len(raw) - len(raw.lstrip(' ')), raw.strip()))
    return out


def _block(lines, i, indent):
    """Parse lines[i:] at this indent into a dict or list; returns (value, next index)."""
    if i < len(lines) and lines[i][1].startswith('- '):
        items = []
        while i < len(lines) and lines[i][0] == indent and lines[i][1].startswith('- '):
            body = lines[i][1][2:]
            m = re.match(r'([A-Za-z_][\w-]*):(?:\s+(.*))?$', body)
            if m and not body.startswith(('"', "'", '[', '{')):
                item = {}
                key, val = m.group(1), m.group(2)
                i += 1
                if val is None or val == '':
                    if i < len(lines) and lines[i][0] > indent + 2:
                        item[key], i = _block(lines, i, lines[i][0])
                    else:
                        item[key] = ''
                else:
                    item[key] = scalar(val)
                if i < len(lines) and lines[i][0] > indent and not lines[i][1].startswith('- '):
                    rest, i = _block(lines, i, lines[i][0])
                    item.update(rest)
                items.append(item)
            else:
                items.append(scalar(body))
                i += 1
        return items, i
    d = {}
    while i < len(lines) and lines[i][0] == indent:
        m = re.match(r'([A-Za-z_][\w-]*):(?:\s+(.*))?$', lines[i][1])
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2)
        i += 1
        if val is None or val == '':
            if i < len(lines) and lines[i][0] > indent:
                d[key], i = _block(lines, i, lines[i][0])
            else:
                d[key] = ''
        else:
            d[key] = scalar(val)
    return d, i


def parse(text):
    """Returns (frontmatter dict or None, body)."""
    text = text.replace('\r\n', '\n')
    m = FRONT.match(text)
    if not m:
        return None, text
    lines = _lines(m.group(1))
    data, _ = _block(lines, 0, lines[0][0] if lines else 0)
    return (data if isinstance(data, dict) else {}), text[m.end():]


def dump(data, indent=0):
    out = []
    pad = ' ' * indent
    for k, v in data.items():
        if isinstance(v, dict):
            out.append(f'{pad}{k}:')
            out.append(dump(v, indent + 2))
        elif isinstance(v, list):
            out.append(f'{pad}{k}: {json.dumps(v, ensure_ascii=False)}')
        elif isinstance(v, bool):
            out.append(f'{pad}{k}: {"true" if v else "false"}')
        else:
            s = str(v)
            quoted = json.dumps(s, ensure_ascii=False) if (': ' in s or ' #' in s or '\n' in s or s[:1] in '[{"#\'-'
                                                           or s != s.strip()) else s
            out.append(f'{pad}{k}: {quoted}')
    return '\n'.join(x for x in out if x)


def flat(data):
    """The flat view memory checks use: top-level keys plus metadata.* lifted up (metadata.type -> type)."""
    out = dict(data or {})
    meta = out.get('metadata')
    if isinstance(meta, dict):
        for k, v in meta.items():
            out.setdefault(k, v)
    return out
