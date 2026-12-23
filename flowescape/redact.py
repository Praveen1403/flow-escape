"""Take secrets and parameter defaults out of a flow before anything is written.

Each one becomes a named setting that the person fills in. Shared by both targets.
Finding secrets is guesswork: README.md, Limits, says what can get past it.
"""

import base64
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import quote, quote_plus

from flowescape.steps import Flow

_KEY = re.compile(r"passw(or)?d|passphrase|(?<![a-z])pass(?![a-z])|(?-i:(?<=[a-z])Pass(?![a-z]))|pwd|secret|api[-_ ]?key"
                  r"|access[-_ ]?key|account[-_ ]?key|shared[-_ ]?(access[-_ ]?)?key|sas[-_ ]?(key|token|url)"
                  r"|private[-_ ]?key|(subscription|functions)[-_ ]key|authorization|credential|connection[-_ ]?string"
                  r"|cookie$|^(sig|signature|pat|pfx|auth)$|token$", re.I)
# The same names inside text. Every repeat after one has a limit, so that a long text cannot take quadratic time.
_WORD = (r"(?i:passw(?:or)?d|passphrase|(?<![a-z])pass(?![a-z])|pwd|secret|token"
         r"|(?:api|access|account|shared|private|subscription|functions|sas)[-_ ]?key)")
_CHAR = r"(?:[^&;,\s'\"@<>]|@(?!\{))"  # of a value without quotes; "@{" starts an expression
_PLAIN = r"(?:[^&;,\s'\"@{}()\[\]<>]|@(?!\{))"
_VALUES = [re.compile(p) for p in (
    r"(?<![\w-])eyJ[\w-]{8,}\.[\w-]+\.?[\w-]*",
    r"(?i:bearer|basic)\s{1,9}([\w+/.~=-]{8,})",
    rf"{_WORD}[\w-]{{0,20}}[\"']\s{{0,9}}[:=]\s{{0,9}}\"((?:[^\"\\]|\\.)+)\"",  # "password": "..."
    rf"{_WORD}[\w-]{{0,20}}[\"']\s{{0,9}}[:=]\s{{0,9}}'((?:[^'\\]|\\.)+)'",
    rf"{_WORD}[\w-]{{0,20}}\\{{1,9}}[\"']\s{{0,9}}[:=]\s{{0,9}}\\{{1,9}}[\"']([^\"\\]+)",  # the same in escaped JSON
    rf"\"(?i:key|name)\"\s{{0,9}}:\s{{0,9}}\"[^\"]{{0,60}}{_WORD}[^\"]{{0,60}}\"\s{{0,9}},\s{{0,9}}\"(?i:value)\"\s{{0,9}}:\s{{0,9}}\"((?:[^\"\\]|\\.)+)\"",
    rf"{_WORD}[\w-]{{0,20}}\s?=\s?(?!=)[\"']?({_CHAR}{{3,}})",  # password=...
    rf"{_WORD}[\"']{{0,2}}\s{{0,9}}:\s{{0,9}}((?={_PLAIN}*\d){_PLAIN}{{4,}}|{_PLAIN}{{8,}})",  # password: ...
    r"[?&](?i:key|sig|code)=([^&\s'\"@]{8,})",
    r"(?im:^(?:set-)?cookie:[ \t]?(.+)$)",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"(?:AKIA|ASIA)[A-Z0-9]{16}", r"gh[pousr]_\w{20,}", r"github_pat_\w{20,}", r"xox[abprs]-[\w-]{10,}",
    r"sk-[\w-]{16,}", r"AIza[\w-]{30,}", r"(?<=hooks\.slack\.com/services/)[\w/]+", r"(?<=://)[^\s/:@'{}]+:[^\s/'{}]+(?=@)",
)]
_TAG = re.compile(r"<([\w:.-]++)[^<>]*+>([^<]*[^<\s][^<]*)")  # <password>...
_LONG = re.compile(r"[A-Za-z0-9+/_~.!-]{24,}={0,2}")
_LITERAL = re.compile(r"'((?:[^']|'')*)'")
_NEAR = 200  # how far to look around a literal in an expression
# A literal after one of these is a name to look up, not a value.
_LOOKUP = re.compile(r"((parameters|variables|outputs|body|items|result|actions)\(|\[)\s*$", re.I)
_REFERENCE = r"(?:\[|variables\(|parameters\()\s*'((?:[^']|'')*)'\s*[\])]"
_COMPARED_BEFORE = re.compile(_REFERENCE + r"[\s)]*,\s*$", re.I)
_COMPARED_AFTER = re.compile(r"\s*,[^,]*" + _REFERENCE, re.I)
_ENDS_WITH_REFERENCE = re.compile(_REFERENCE + r"[\s)}]*$", re.I)
_IN_BASE64 = re.compile(r"base64\(\s*(concat\([^)]*)?$", re.I)
_SCHEME = re.compile(r"(?i)^(bearer|basic|sharedaccesssignature)\s+")
_CLASSES = (str.islower, str.isupper, str.isdigit)
OPERATORS = {"equals", "greater", "greaterorequals", "less", "lessorequals", "contains", "startswith", "endswith"}
# Words of the flow language itself. The engine reads some of them as they stand, and hiding them protects nothing.
_WORDS = OPERATORS | set("""string number integer float boolean array object null true false none and or not
    succeeded failed skipped timedout cancelled second minute hour day week month get post put delete patch head options
    raw basic activedirectoryoauth default fixed exponential http request response type name value properties required
    items enum title description variables content schema select where from inputs expression foreach method headers
    queries authentication retrypolicy interval count timeout timestamp until runstatus runerror message code statuscode
    username password secret authority tenant audience clientid minimuminterval maximuminterval authorization accept
    content-type application/json text/plain""".split())
MAX_RANDOM = 400  # longer random text is a file, such as an icon in base64
MIN_DEFAULT = 6  # shorter defaults ("1", "Inbox") match ordinary text
MIN_REPEAT = 8  # a secret found once is looked for everywhere, unless it is shorter than this


def _looks_random(text: str) -> bool:
    """Random text switches between lower case, upper case and digits far more than names or addresses do."""
    kinds = [next((i for i, test in enumerate(_CLASSES) if test(c)), 3) for c in text]
    switches = sum(a != b for a, b in zip(kinds, kinds[1:]) if 3 not in (a, b))
    return {0, 1, 2} <= set(kinds) and switches >= len(text) * 0.3


def _leaves(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from _leaves(child)
    elif isinstance(value, list):
        for child in value:
            yield from _leaves(child)
    elif isinstance(value, str):
        yield value


def _default(spec):
    return spec.get("defaultValue") if isinstance(spec, dict) else None


def default_texts(flow: Flow) -> list[str]:
    """Every parameter default that is long enough to recognise elsewhere. Never print these."""
    return [t for spec in flow.parameters.values() for t in _leaves(_default(spec))
            if len(t) >= MIN_DEFAULT and t.lower() not in _WORDS]


def _finders(default: str) -> list[tuple[str, re.Pattern]]:
    """(a quick check in folded case, a pattern) for each way a default can be written."""
    # A plain word in another letter case is ordinary text, an address or an id is not.
    plain = re.fullmatch(r"[^\W\d_]+( [^\W\d_]+)*", default)
    encoded = {quote(default, safe=""), quote(default), quote_plus(default), json.dumps(default)[1:-1],
               base64.b64encode(default.encode("utf-8", "replace")).decode().rstrip("=")} - {default}
    return [(default.casefold(), re.compile(re.escape(default), 0 if plain else re.I)),
            *((text.casefold(), re.compile(re.escape(text))) for text in sorted(encoded))]


@dataclass
class Setting:
    key: str  # name of the environment variable
    type: str
    secret: bool
    empty_allowed: bool
    origin: str | None = None  # None: it stands for a parameter. Else why the text was replaced, never the text
    places: dict[str, None] = field(default_factory=dict)  # where it was replaced


@dataclass
class Redactor:
    flow: Flow
    defaults: Iterable[str] = field(default=(), repr=False)  # of the other flows
    found: Iterable[str] = field(default=(), repr=False)  # secrets an earlier pass over the same flow found
    settings: dict[str, Setting] = field(default_factory=dict)  # parameter name -> setting
    _known: dict[tuple, str] = field(default_factory=dict, repr=False)  # (type, value) -> parameter name
    _find: list = field(default_factory=list, repr=False)  # (quick check, pattern, what it is, is it secret)
    _aliases: dict[str, str] = field(default_factory=dict, repr=False)  # parameter name -> name to write
    _numbers: dict[str, int] = field(default_factory=dict, repr=False)
    _keys: set[str] = field(default_factory=set, repr=False)
    _repeated: dict[str, None] = field(default_factory=dict, repr=False)  # texts to look for everywhere

    def __post_init__(self):
        self.names = {step.name for step in self.flow.steps}
        self._repeated.update(dict.fromkeys(self.found))
        own = {}
        for name, spec in self.flow.parameters.items():
            if name in ("$connections", "$authentication"):
                continue  # filled in by the service, only connector actions use them
            default, type_ = _default(spec), str(spec.get("type") or "String") if isinstance(spec, dict) else "String"
            self.settings[name] = Setting(self._free_key(name), type_, "secure" in type_.lower() or bool(_KEY.search(name)), default == "")
            for text in _leaves(default):
                own.setdefault(text, name)
        texts = dict.fromkeys([*default_texts(self.flow), *self.defaults])
        # Real names look like "Site - https://contoso.example (new_Site)", with the default inside.
        for name in list(self.settings):
            if any(text in name for text in texts):
                self._aliases[name] = self._free_name("parameter")
                self.settings[name].key = self._free_key(self._aliases[name])
        for text in texts:
            name = own.get(text)
            what = f"held the default of parameter {self.shown(name)}" if name else "held a parameter default of another flow"
            self._find += [(*finder, what, name is None or self.settings[name].secret) for finder in _finders(text)]

    def shown(self, name: str) -> str:
        """The parameter name as written to the output."""
        return self._aliases.get(name, name)

    def _free_name(self, prefix: str) -> str:
        while True:
            self._numbers[prefix] = self._numbers.get(prefix, 0) + 1
            name = f"{prefix}_{self._numbers[prefix]}"
            if name not in self.settings and name not in self.flow.parameters:
                return name

    def _free_key(self, name: str) -> str:
        base = key = "FLOW_" + (re.sub(r"\W+", "_", name, flags=re.A).strip("_") or "setting")
        number = 1
        while key in self._keys:
            number += 1
            key = f"{base}_{number}"
        self._keys.add(key)
        return key

    def _setting(self, value: str, where: str, type_: str = "String", origin: str | None = None, secret: bool = True) -> str:
        """The parameter name that stands for this text. Never one of the flow's own parameters: a condition that
        compares a parameter with this text would then compare the parameter with itself."""
        name = self._known.get((type_, value))
        if name is None:
            name = self._known[type_, value] = self._free_name("value" if origin else "secret")
            self.settings[name] = Setting(self._free_key(name), type_, secret, False, origin or "looked like a secret")
            if len(value) >= MIN_REPEAT:
                self._repeated.setdefault(value)
        self.settings[name].places[where] = None
        return name

    def _matches(self, text: str):
        """(start, end, what it is, is it secret) for each parameter default in the text."""
        folded = text.casefold()
        for quick, pattern, what, secret in self._find:
            if quick in folded:
                yield from ((*m.span(), what, secret) for m in pattern.finditer(text))

    def repeated(self) -> list[str]:
        """The secrets found so far, to look for from the start in a second pass. Never print these."""
        return list(self._repeated)

    def in_names(self) -> bool:
        """Is a default part of a name that is written as it is?"""
        flow = self.flow
        cases = [case for step in flow.steps for case in step.settings.get("cases") or ()]
        return any(True for name in [flow.name, flow.file, *self.names, *flow.triggers, *cases] for _ in self._matches(name))

    def _split(self, text: str, where: str, sensitive: bool = False) -> list[tuple[str, bool]]:
        """Literal text as (text or parameter name, is parameter) pieces."""
        spans = [[start, end, what, secret] for start, end, what, secret in self._matches(text)]
        for value in self._repeated:
            at = text.find(value)
            while at >= 0:
                spans.append([at, at + len(value), None, True])
                at = text.find(value, at + len(value))
        found = []
        if sensitive and text.strip():
            scheme = _SCHEME.match(text)
            found.append((scheme.end() if scheme else 0, len(text)))
        for pattern in _VALUES:
            found += [m.span(1 if pattern.groups else 0) for m in pattern.finditer(text)]
        found += [m.span(2) for m in _TAG.finditer(text) if _KEY.search(m[1])]
        found += [m.span() for m in _LONG.finditer(text) if len(m.group()) <= MAX_RANDOM and _looks_random(m.group())]
        spans += [[start, end, None, True] for start, end in found if start < end and text[start:end].strip().lower() not in _WORDS]
        # Overlapping finds become one, so no part of a secret is left standing next to a setting.
        merged = []  # [start, end, finds]
        for span in sorted(spans, key=lambda s: s[:2]):
            if merged and span[0] < merged[-1][1]:
                merged[-1][1] = max(span[1], merged[-1][1])
                merged[-1][2].append(span)
            else:
                merged.append([*span[:2], [span]])
        pieces, at = [], 0
        for start, end, finds in merged:
            what = next((f[2] for f in finds if f[2] and f[:2] == [start, end]), None)
            name = self._setting(text[start:end], where, origin=what, secret=any(f[3] for f in finds))
            pieces += [(text[at:start], False), (name, True)]
            at = end
        pieces.append((text[at:], False))
        return [p for p in pieces if p[0]]

    def _expression(self, text: str, where: str, sensitive: bool = False) -> str:
        """Expression source: only text inside '...' can hold a value."""
        def literal(match):
            value = match.group(1).replace("''", "'")
            before, after = text[max(0, match.start() - _NEAR):match.start()], text[match.end():match.end() + _NEAR]
            is_name = bool(_LOOKUP.search(before))
            if value in self.settings or value in self.names:
                if sensitive and value in self.settings:
                    self.settings[value].secret = True  # a parameter used as a password, whatever its name
                return _quote(self.shown(value)) if is_name else match.group(0)
            hide = not is_name and len(value) >= 4 and (sensitive or _with_a_secret(before, after) or _signs_in(before, value, after))
            pieces = self._split(value, where, hide)
            if not any(is_setting for _, is_setting in pieces):
                return match.group(0)
            parts = [self._call(p) if is_setting else _quote(p) for p, is_setting in pieces]
            return parts[0] if len(parts) == 1 else f"concat({','.join(parts)})"
        return _LITERAL.sub(literal, text)

    def _call(self, name: str) -> str:
        return f"parameters({_quote(self.shown(name))})"

    @staticmethod
    def is_sensitive(name: str) -> bool:
        return bool(_KEY.search(name))

    def text(self, text: str, where: str, sensitive: bool = False) -> str:
        if text.startswith("@") and not text.startswith(("@@", "@{")):
            return self._expression(text, where, sensitive)
        parts = []
        for part, is_expression in _regions(text):
            if is_expression:
                parts.append((self._expression(part, where, sensitive), False))
            else:
                parts += self._split(part, where, sensitive)
        if len(parts) == 1 and parts[0][1]:
            return "@" + self._call(parts[0][0])
        return "".join(f"@{{{self._call(p)}}}" if is_name else p for p, is_name in parts)

    def clean(self, value, where: str, sensitive: bool = False, by_name: bool = True):
        """A copy of value with every secret and parameter default replaced by a setting.

        sensitive hides every text inside. by_name does so for what is under a name such as "password"."""
        if isinstance(value, str):
            return self.text(value, where, sensitive)
        if isinstance(value, list):
            return [self.clean(item, where, sensitive, by_name) for item in value]
        if isinstance(value, dict):
            cleaned = {}
            # {"name": "apiKey", "value": "..."}, as in Initialize variable, or {"Key": ..., "Value": ...}
            labels = {k.lower(): v for k, v in value.items() if isinstance(v, str)}
            labelled = labels.get("type") == "Raw" or any(_KEY.search(labels.get(k, "")) for k in ("name", "key"))
            for key, item in value.items():
                key_ = self.text(key, where)
                hide = by_name and (_KEY.search(key) or (labelled and key.lower() == "value") or (
                    key.lower() in OPERATORS and isinstance(item, list) and any(map(_reads_a_secret, item))))
                cleaned[key_] = self.clean(item, f"{where} > {key_}", sensitive or bool(hide), by_name)
            return cleaned
        if sensitive and type(value) in (int, float):
            return "@" + self._call(self._setting(str(value), where, type(value).__name__))
        return value


def _with_a_secret(before: str, after: str) -> bool:
    """Is a literal between these compared with something like body('X')?['password']?"""
    return any(m and _KEY.search(m[1]) for m in (_COMPARED_BEFORE.search(before), _COMPARED_AFTER.match(after)))


def _signs_in(before: str, value: str, after: str) -> bool:
    """Is a literal between these part of base64('user:password')?"""
    found = _IN_BASE64.search(before)
    if not found:
        return False
    return ":" in f"{found[1]}{value}{after.split(')')[0]}" if found[1] else bool(re.fullmatch(r"[^\s:]+:\S+", value))


def _reads_a_secret(value) -> bool:
    found = _ENDS_WITH_REFERENCE.search(value[-_NEAR:]) if isinstance(value, str) and value.startswith("@") else None
    return bool(found and _KEY.search(found[1]))


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _regions(text: str):
    """Split a template into literal text and @{...} expressions, as runtime/expressions.js reads it."""
    at = start = 0
    while at < len(text):
        if text.startswith("@@{", at):
            at += 3
        elif text.startswith("@{", at):
            if at > start:
                yield text[start:at], False
            start, quoted = at, False
            while at < len(text) and (quoted or text[at] != "}"):
                quoted ^= text[at] == "'"
                at += 1
            at += 1
            yield text[start:at], True
            start = at
        else:
            at += 1
    if start < len(text):
        yield text[start:], False
