# SPDX-License-Identifier: Apache-2.0
"""Content rules for the secret scan.

The never-commit path patterns cannot know about a secret that lives in an
ordinary file: an inline ``password: hunter2``, a pasted PEM block, a GitHub
token in a shell script. These rules look at content. The matched text itself
is never returned, only the label of the rule. The rules come from upstream
askb/ha-gitops (0.5.2).
"""

import re
from collections.abc import Iterable

INLINE = "inline credential"
_NAMES = (
    rb"(?:password|passwd|api[_-]?key|access[_-]?token|auth[_-]?token"
    rb"|client[_-]?secret|secret[_-]?key|private[_-]?key|bearer)"
)
# key: literal — skips HA `!secret name`, templates, env refs and
# placeholders. Only plain literals of 8+ chars trip it.
_KEY = rb"(?im)^\s*[\"']?" + _NAMES + rb"[\"']?\s*[:=]\s*"
_SKIP = (
    rb"[\"']?(?!!secret\b|\{\{|\$\{?[A-Z_]|<|change[_-]?me|your[_-]|example|redacted|xxx|\*\*\*)"
)
# 8+ characters, not bytes: a UTF-8 continuation byte does not count
_VALUE = rb"(?:[^\s\"'#\x80-\xbf][\x80-\xbf]*){8,}"
RULES: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("private key block", re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("GitHub token", re.compile(rb"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b")),
    ("GitHub fine-grained PAT", re.compile(rb"\bgithub_pat_[A-Za-z0-9_]{80,}\b")),
    ("AWS access key", re.compile(rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("Slack token", re.compile(rb"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("Google API key", re.compile(rb"\bAIza[0-9A-Za-z_-]{35}\b")),
    (
        "JWT / HA token",
        re.compile(rb"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (INLINE, re.compile(_KEY + _SKIP + _VALUE)),
)
# In source code a line such as ``password = entry.data[CONF_PASSWORD]`` or
# ``password: str | None`` is not a credential: only a quoted literal is. A
# literal that is itself a key name (``"password": "password"``) is a field
# name, not a value.
INLINE_CODE = re.compile(
    _KEY + rb"(?=[\"'])" + _SKIP + rb"(?!" + _NAMES + rb"[\"'])" + _VALUE + rb"[\"']"
)
CODE_SUFFIXES = (".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx")
CHUNK = 4 * 1024 * 1024
OVERLAP = 8192  # carried between chunks, so a match across the cut is seen


def inline_rule(path: str) -> re.Pattern[bytes] | None:
    """The inline ``key: value`` rule that fits a file, or None for no rule.

    The rule is a guess from the shape of a line, so it follows what the file
    is: UI label files (``translations/*.json``, ``strings.json``) are full of
    ``"password": "Password"`` and are not checked with it; source code needs
    a quoted literal. Key blocks and tokens are looked for in every file.
    """
    name = path.rsplit("/", 1)[-1].lower()
    parent = path.rsplit("/", 2)[-2].lower() if "/" in path else ""
    if name == "strings.json" or (parent == "translations" and name.endswith(".json")):
        return None
    if name.endswith(CODE_SUFFIXES):
        return INLINE_CODE
    return RULES[-1][1]


def scan(
    data: bytes, binary: bool | None = None, path: str = "", inline: bool = True
) -> str | None:
    """Label of the first rule the content trips, or None.

    Binary content skips only the inline `key: value` rule, which is
    meaningless there; key blocks and tokens are still looked for. So does
    ``inline=False``, for a file the user said holds no secret.
    """
    if binary is None:
        binary = b"\0" in data[:8000]
    for label, rx in RULES[:-1]:
        if rx.search(data):
            return label
    rule = None if binary or not inline else inline_rule(path)
    return INLINE if rule is not None and rule.search(data) else None


def scan_chunks(chunks: Iterable[bytes], path: str = "", inline: bool = True) -> str | None:
    """scan() over a stream, without holding a large file in memory."""
    tail = b""
    binary: bool | None = None
    found: str | None = None
    for chunk in chunks:  # always drained, the caller's stream must stay in sync
        if found:
            continue
        if binary is None:
            binary = b"\0" in chunk[:8000]
        buf = tail + chunk
        found = scan(buf, binary, path, inline)
        tail = buf[-OVERLAP:]
    return found
