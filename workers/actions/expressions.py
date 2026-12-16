"""Stdlib-only evaluator for GitHub Actions expressions (`${{ ... }}`).

The control plane evaluates job conditions and matrices with the pinned upstream
`@actions/expressions` package; the supervisor cannot ship Node in its trust boundary, so this
module ports the same lexer, precedence, coercion and function rules. The differential corpus in
`backend/hosting/tests/test_actions_m5.py` holds the two implementations to identical results.

Values use plain Python types: None, bool, float, str, list and dict. Dictionary keys are matched
case-insensitively, as GitHub contexts are.
"""

import decimal
import json
import math
import re

MAX_EXPRESSION_LENGTH = 21000
MAX_PARSER_DEPTH = 50
MAX_RESULT_CHARS = 1024 * 1024
STATUS_FUNCTIONS = ("success", "failure", "cancelled", "always")


class ExpressionError(ValueError):
    """Raised when an expression cannot be parsed or evaluated."""


# --------------------------------------------------------------------------- coercion

_JS_DECIMAL = re.compile(r"^[+-]?(?:\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)$")
_JS_RADIX = re.compile(r"^0([xXoObB])([0-9a-fA-F]+)$")
_JS_WHITESPACE = " \t\n\r\v\f                 　﻿"


class _Filtered(list):
    """Result of a `*` filter; behaves as an array but flattens on further access."""


def js_number(text):
    """Return JavaScript `Number(text)` for a string."""
    s = text.strip(_JS_WHITESPACE)
    if s == "":
        return 0.0
    if s in ("Infinity", "+Infinity"):
        return math.inf
    if s == "-Infinity":
        return -math.inf
    m = _JS_RADIX.match(s)
    if m:
        base = {"x": 16, "o": 8, "b": 2}[m.group(1).lower()]
        try:
            return float(int(m.group(2), base))
        except ValueError:
            return math.nan
    if _JS_DECIMAL.match(s):
        try:
            return float(s)
        except (ValueError, OverflowError):
            return math.nan
    return math.nan


def _is_primitive(v):
    return v is None or isinstance(v, (bool, float, int, str))


def to_number(v):
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        return js_number(v)
    return math.nan


def _js_number_string(v):
    """Return JavaScript `Number.prototype.toString()` for a finite, non-zero float."""
    sign = "-" if v < 0 else ""
    digits_tuple, exponent = decimal.Decimal(repr(abs(v))).as_tuple()[1:]
    digits = "".join(map(str, digits_tuple)).rstrip("0") or "0"
    exponent += len("".join(map(str, digits_tuple))) - len(digits)
    k = len(digits)
    n = exponent + k
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * -n + digits
    e = n - 1
    mantissa = digits if k == 1 else digits[0] + "." + digits[1:]
    return f"{sign}{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"


def _format_number(v):
    # Mirrors NumberData.coerceString: `(+value.toFixed(15)).toString()`.
    if math.isnan(v):
        return "NaN"
    if math.isinf(v):
        return "Infinity" if v > 0 else "-Infinity"
    if v == 0:
        return "0"
    if abs(v) < 1e21:
        v = float(f"{v:.15f}")
        if v == 0:
            return "0"
    return _js_number_string(v)


def to_string(v):
    """Coerce a value to a string exactly like `ExpressionData.coerceString()`."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return _format_number(float(v))
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "Array"
    return "Object"


def truthy(v):
    if v is None:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return not (v == 0 or math.isnan(v))
    if isinstance(v, str):
        return len(v) > 0
    return True


def _upper(s):
    # Mirrors toUpperSpecial: the dotless i keeps its case.
    return "ı".join(part.upper() for part in s.split("ı"))


def _kind(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


def _coerce(lv, rv):
    lk, rk = _kind(lv), _kind(rv)
    if lk == rk:
        return lv, rv
    if lk == "number" and rk == "string":
        return lv, js_number(rv)
    if lk == "string" and rk == "number":
        return js_number(lv), rv
    if lk in ("null", "bool"):
        return _coerce(to_number(lv), rv)
    if rk in ("null", "bool"):
        return _coerce(lv, to_number(rv))
    return lv, rv


def equals(lhs, rhs):
    lv, rv = _coerce(lhs, rhs)
    lk, rk = _kind(lv), _kind(rv)
    if lk != rk:
        return False
    if lk == "null":
        return True
    if lk == "number":
        if math.isnan(lv) or math.isnan(rv):
            return False
        return float(lv) == float(rv)
    if lk == "string":
        return _upper(lv) == _upper(rv)
    if lk == "bool":
        return lv == rv
    return lv is rv


def _order(lhs, rhs):
    """Return -1, 0, 1 or None (incomparable) after GitHub coercion."""
    lv, rv = _coerce(lhs, rhs)
    lk, rk = _kind(lv), _kind(rv)
    if lk != rk:
        return None
    if lk == "number":
        if math.isnan(lv) or math.isnan(rv):
            return None
        return (lv > rv) - (lv < rv)
    if lk == "string":
        a, b = _upper(lv), _upper(rv)
        # JavaScript compares UTF-16 code units.
        a16, b16 = a.encode("utf-16-be"), b.encode("utf-16-be")
        return (a16 > b16) - (a16 < b16)
    if lk == "bool":
        return (lv and not rv) - (not lv and rv)
    return None


def lookup(obj, key):
    """Case-insensitive dictionary lookup returning (found, value); the first matching key wins."""
    lower = key.lower()
    for k, v in obj.items():
        if k.lower() == lower:
            return True, v
    return False, None


def normalize(value, _depth=0):
    """Return `value` as expression data: plain JSON types with case-duplicate keys dropped.

    Upstream builds case-insensitive dictionaries where the first key wins, so `toJSON` and `*`
    never see a later key that differs only in case.
    """
    if _depth > MAX_PARSER_DEPTH * 4:
        raise ExpressionError("context nesting is too deep")
    if isinstance(value, dict):
        out = {}
        seen = set()
        for k, v in value.items():
            folded = str(k).lower()
            if folded in seen:
                continue
            seen.add(folded)
            out[str(k)] = normalize(v, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [normalize(v, _depth + 1) for v in value]
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    return to_string(value)


# --------------------------------------------------------------------------- lexer

_BOUNDARY = set("([)],.!><=&|")


def _is_boundary(c):
    return c in _BOUNDARY or c.isspace()


def _legal_identifier(s):
    if not s or not (s[0].isascii() and (s[0].isalpha() or s[0] == "_")):
        return False
    return all(c.isascii() and (c.isalnum() or c in "_-") for c in s[1:])


def _lex(text):
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise ExpressionError("expression exceeds the maximum length")
    tokens = []
    i, n = 0, len(text)

    def prev():
        return tokens[-1][0] if tokens else "EOF"

    def number(start):
        j = start
        while j < n and (not _is_boundary(text[j]) or text[j] == "."):
            j += 1
        lexeme = text[start:j]
        value = js_number(lexeme)
        if math.isnan(value):
            raise ExpressionError(f"unexpected symbol {lexeme!r}")
        tokens.append(("NUMBER", value))
        return j

    def identifier(start):
        j = start
        while j < n and not _is_boundary(text[j]):
            j += 1
        lexeme = text[start:j]
        kind, value = "IDENT", lexeme
        if prev() != "DOT":
            if lexeme == "true":
                kind, value = "LITERAL", True
            elif lexeme == "false":
                kind, value = "LITERAL", False
            elif lexeme == "null":
                kind, value = "LITERAL", None
            elif lexeme == "NaN":
                kind, value = "NUMBER", math.nan
            elif lexeme == "Infinity":
                kind, value = "NUMBER", math.inf
        if not _legal_identifier(lexeme):
            raise ExpressionError(f"unexpected symbol {lexeme!r}")
        tokens.append((kind, value))
        return j

    while i < n:
        c = text[i]
        if c in "()[],*":
            tokens.append(({"(": "LPAREN", ")": "RPAREN", "[": "LBRACKET", "]": "RBRACKET", ",": "COMMA", "*": "STAR"}[c], c))
            i += 1
        elif c == ".":
            if prev() not in ("IDENT", "RBRACKET", "RPAREN", "STAR"):
                i = number(i)
            else:
                tokens.append(("DOT", c))
                i += 1
        elif c in "+-":
            i = number(i)
        elif c == "!":
            if text.startswith("!=", i):
                tokens.append(("OP", "!="))
                i += 2
            else:
                tokens.append(("BANG", c))
                i += 1
        elif c == "=" and text.startswith("==", i):
            tokens.append(("OP", "=="))
            i += 2
        elif c in "<>":
            if text.startswith("=", i + 1):
                tokens.append(("OP", c + "="))
                i += 2
            else:
                tokens.append(("OP", c))
                i += 1
        elif c == "&" and text.startswith("&&", i):
            tokens.append(("AND", "&&"))
            i += 2
        elif c == "|" and text.startswith("||", i):
            tokens.append(("OR", "||"))
            i += 2
        elif c in " \r\t\n":
            i += 1
        elif c == "'":
            j = i + 1
            while j < n and (text[j] != "'" or (j + 1 < n and text[j + 1] == "'")):
                j += 2 if text[j] == "'" else 1
            if j >= n:
                raise ExpressionError("unterminated string literal")
            tokens.append(("LITERAL", text[i + 1 : j].replace("''", "'")))
            i = j + 1
        elif "0" <= c <= "9":
            i = number(i)
        else:
            i = identifier(i)
    tokens.append(("EOF", ""))
    return tokens


# --------------------------------------------------------------------------- parser

class _Parser:
    def __init__(self, tokens, contexts, functions):
        self.tokens = tokens
        self.pos = 0
        self.depth = 0
        self.contexts = {c.lower() for c in contexts}
        self.functions = functions

    def peek(self):
        return self.tokens[self.pos]

    def take(self):
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def match(self, kind, value=None):
        tok = self.peek()
        if tok[0] == kind and (value is None or tok[1] == value):
            self.pos += 1
            return True
        return False

    def enter(self):
        self.depth += 1
        if self.depth > MAX_PARSER_DEPTH:
            raise ExpressionError("expression exceeds the maximum nesting depth")

    def leave(self):
        self.depth -= 1

    def parse(self):
        if self.peek()[0] == "EOF":
            raise ExpressionError("empty expression")
        node = self.expression()
        if self.peek()[0] != "EOF":
            raise ExpressionError(f"unexpected symbol {self.peek()[1]!r}")
        return node

    def expression(self):
        self.enter()
        try:
            return self.logical("OR", self.logical_and)
        finally:
            self.leave()

    def logical_and(self):
        return self.logical("AND", self.equality)

    def logical(self, kind, operand):
        node = operand()
        if self.peek()[0] == kind:
            self.enter()
            try:
                args = [node]
                while self.match(kind):
                    args.append(operand())
                node = ("logical", kind, args)
            finally:
                self.leave()
        return node

    def equality(self):
        node = self.comparison()
        while self.peek()[0] == "OP" and self.peek()[1] in ("==", "!="):
            op = self.take()[1]
            node = ("binary", op, node, self.comparison())
        return node

    def comparison(self):
        node = self.unary()
        while self.peek()[0] == "OP" and self.peek()[1] in ("<", "<=", ">", ">="):
            op = self.take()[1]
            node = ("binary", op, node, self.unary())
        return node

    def unary(self):
        if self.match("BANG"):
            self.enter()
            try:
                return ("not", self.unary())
            finally:
                self.leave()
        return self.index()

    def index(self):
        node = self.call()
        if node[0] not in ("group", "call", "context"):
            return node
        entered = 0
        try:
            while True:
                if self.match("LBRACKET"):
                    idx = ("star",) if self.match("STAR") else self.expression()
                    if not self.match("RBRACKET"):
                        raise ExpressionError("expected ']'")
                    self.enter()
                    entered += 1
                    node = ("index", node, idx)
                elif self.match("DOT"):
                    self.enter()
                    entered += 1
                    tok = self.peek()
                    if tok[0] == "IDENT":
                        self.take()
                        node = ("index", node, ("literal", tok[1]))
                    elif self.match("STAR"):
                        node = ("index", node, ("star",))
                    else:
                        raise ExpressionError(f"unexpected symbol {tok[1]!r}")
                else:
                    return node
        finally:
            for _ in range(entered):
                self.leave()

    def call(self):
        tok = self.peek()
        if tok[0] != "IDENT":
            return self.primary()
        self.take()
        name = tok[1]
        if not self.match("LPAREN"):
            if name.lower() not in self.contexts:
                raise ExpressionError(f"unrecognized named-value: {name!r}")
            return ("context", name)
        args = []
        while not self.match("RPAREN"):
            args.append(self.expression())
            if self.peek()[0] != "RPAREN" and not self.match("COMMA"):
                raise ExpressionError("expected ',' or ')'")
        lname = name.lower()
        spec = _FUNCTIONS.get(lname) or (
            (0, 0, None) if lname in self.functions else None
        )
        if spec is None:
            raise ExpressionError(f"unrecognized function: {name!r}")
        lo, hi, _ = spec
        if not (lo <= len(args) <= hi):
            raise ExpressionError(f"wrong number of arguments for {name}()")
        return ("call", lname, args)

    def primary(self):
        tok = self.take()
        if tok[0] in ("LITERAL", "NUMBER"):
            return ("literal", tok[1])
        if tok[0] == "LPAREN":
            node = self.expression()
            if not self.match("RPAREN"):
                raise ExpressionError("expected ')'")
            return ("group", node)
        raise ExpressionError(f"unexpected symbol {tok[1]!r}")


# --------------------------------------------------------------------------- functions

def _fn_contains(search, item):
    if _is_primitive(search):
        if _is_primitive(item):
            return to_string(item).lower() in to_string(search).lower()
        return False
    if isinstance(search, list):
        return any(equals(item, v) for v in search)
    return False


def _fn_starts(a, b):
    if not (_is_primitive(a) and _is_primitive(b)):
        return False
    return _upper(to_string(a)).startswith(_upper(to_string(b)))


def _fn_ends(a, b):
    if not (_is_primitive(a) and _is_primitive(b)):
        return False
    return _upper(to_string(a)).endswith(_upper(to_string(b)))


def _fn_format(fmt, *args):
    fs = to_string(fmt)
    out = []
    i = 0
    while i < len(fs):
        lb = fs.find("{", i)
        rb = fs.find("}", i)
        if lb >= 0 and (rb < 0 or rb > lb):
            if fs[lb + 1 : lb + 2] == "{":
                out.append(fs[i : lb + 1])
                i = lb + 2
                continue
            if rb > lb + 1:
                j = lb + 1
                while j < len(fs) and fs[j].isdigit() and fs[j].isascii():
                    j += 1
                if j > lb + 1:
                    idx = int(fs[lb + 1 : j])
                    if idx >= len(args):
                        raise ExpressionError("format string references more arguments than were supplied")
                    out.append(fs[i:lb])
                    out.append(to_string(args[idx]))
                    i = rb + 1
                    continue
            raise ExpressionError("format string is invalid")
        if rb >= 0:
            if fs[rb + 1 : rb + 2] == "}":
                out.append(fs[i : rb + 1])
                i = rb + 2
                continue
            raise ExpressionError("format string is invalid")
        out.append(fs[i:])
        break
    return "".join(out)


def _fn_join(value, sep=None):
    if _is_primitive(value):
        return to_string(value)
    if isinstance(value, list):
        separator = to_string(sep) if sep is not None and _is_primitive(sep) else ","
        return separator.join(to_string(v) for v in value)
    return ""


def _json_ready(v):
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        if math.isnan(v) or math.isinf(v):
            return None
        return int(v) if v == int(v) and abs(v) < 2**53 else v
    if isinstance(v, list):
        return [_json_ready(x) for x in v]
    return {k: _json_ready(x) for k, x in v.items()}


def _fn_tojson(value):
    return json.dumps(_json_ready(value), indent=2, ensure_ascii=False)


def _revive(pairs):
    out = {}
    seen = {}
    for k, v in pairs:
        if k in out:
            out[k] = v
            continue
        if k.lower() in seen:
            continue
        seen[k.lower()] = k
        out[k] = v
    return out


def _reject_constant(name):
    raise ValueError(name)


def _fn_fromjson(value):
    text = to_string(value)
    if text.strip() == "":
        raise ExpressionError("fromJSON: empty input")
    try:
        return json.loads(
            text,
            parse_int=float,
            parse_float=float,
            parse_constant=_reject_constant,
            object_pairs_hook=_revive,
        )
    except (ValueError, RecursionError) as exc:
        raise ExpressionError("fromJSON: input is not valid JSON") from exc


def _fn_case(*args):
    for i in range(0, len(args) - 1, 2):
        if not isinstance(args[i], bool):
            raise ExpressionError("case predicate must evaluate to a boolean value")
        if args[i]:
            return args[i + 1]
    return args[-1]


_FUNCTIONS = {
    "contains": (2, 2, _fn_contains),
    "startswith": (2, 2, _fn_starts),
    "endswith": (2, 2, _fn_ends),
    "format": (1, 255, _fn_format),
    "join": (1, 2, _fn_join),
    "tojson": (1, 1, _fn_tojson),
    "fromjson": (1, 1, _fn_fromjson),
    "case": (3, 1 << 30, _fn_case),
}


# --------------------------------------------------------------------------- evaluator

def _index(obj, idx):
    star = idx is _STAR
    if isinstance(obj, _Filtered):
        out = _Filtered()
        for item in obj:
            if isinstance(item, dict):
                if star:
                    out.extend(item.values())
                elif _is_primitive(idx):
                    found, v = lookup(item, to_string(idx))
                    if found:
                        out.append(v)
            elif isinstance(item, list):
                if star:
                    out.extend(item)
                else:
                    k = _int_index(idx)
                    if k is not None and k < len(item):
                        out.append(item[k])
        return out
    if isinstance(obj, list):
        if star:
            return _Filtered(obj)
        k = _int_index(idx)
        return obj[k] if k is not None and k < len(obj) else None
    if isinstance(obj, dict):
        if star:
            return _Filtered(obj.values())
        if _is_primitive(idx):
            found, v = lookup(obj, to_string(idx))
            return v if found else None
        return None
    return _Filtered() if star else None


_STAR = object()


def _int_index(idx):
    f = to_number(idx)
    if math.isnan(f) or math.isinf(f) or f < 0:
        return None
    return int(math.floor(f))


def _eval(node, contexts, functions):
    kind = node[0]
    if kind == "literal":
        return node[1]
    if kind == "group":
        return _eval(node[1], contexts, functions)
    if kind == "context":
        found, v = lookup(contexts, node[1])
        return v if found else None
    if kind == "not":
        return not truthy(_eval(node[1], contexts, functions))
    if kind == "logical":
        result = None
        for arg in node[2]:
            result = _eval(arg, contexts, functions)
            if (node[1] == "AND" and not truthy(result)) or (node[1] == "OR" and truthy(result)):
                break
        return result
    if kind == "binary":
        lv = _eval(node[2], contexts, functions)
        rv = _eval(node[3], contexts, functions)
        op = node[1]
        if op == "==":
            return equals(lv, rv)
        if op == "!=":
            return not equals(lv, rv)
        order = _order(lv, rv)
        if op == ">":
            return order == 1
        if op == "<":
            return order == -1
        if op == ">=":
            return equals(lv, rv) or order == 1
        return equals(lv, rv) or order == -1
    if kind == "index":
        idx = _STAR if node[2][0] == "star" else _eval(node[2], contexts, functions)
        return _index(_eval(node[1], contexts, functions), idx)
    if kind == "call":
        args = [_eval(a, contexts, functions) for a in node[2]]
        host = functions.get(node[1])
        if host is not None:
            return host(*args)
        result = _FUNCTIONS[node[1]][2](*args)
        if isinstance(result, str) and len(result) > MAX_RESULT_CHARS:
            raise ExpressionError("expression result exceeds the maximum size")
        return result
    raise ExpressionError(f"unsupported expression node {kind}")


class Contexts(dict):
    """Contexts already passed through `normalize`; evaluation reuses them without copying."""


def prepare_contexts(contexts):
    """Normalize a mapping of context name to value once, for repeated evaluation."""
    if isinstance(contexts, Contexts):
        return contexts
    return Contexts(normalize(dict(contexts)))


def evaluate(expr, contexts, functions=None):
    """Evaluate one expression body (without `${{ }}`) against `contexts`.

    `functions` maps lower-case host function names (such as the status functions) to zero-argument
    callables. Raises ExpressionError for syntax errors, unknown contexts or functions, and limits.
    """
    contexts = prepare_contexts(contexts)
    functions = {k.lower(): v for k, v in (functions or {}).items()}
    tree = _Parser(_lex(expr), contexts.keys(), functions).parse()
    result = _eval(tree, contexts, functions)
    return list(result) if isinstance(result, _Filtered) else result


def _template_spans(text):
    """Yield (start, end, body) for each `${{ ... }}` span, honoring quoted strings."""
    i = 0
    while True:
        start = text.find("${{", i)
        if start < 0:
            return
        j = start + 3
        in_str = False
        while j < len(text):
            c = text[j]
            if in_str:
                if c == "'":
                    if text[j + 1 : j + 2] == "'":
                        j += 2
                        continue
                    in_str = False
            elif c == "'":
                in_str = True
            elif text.startswith("}}", j):
                break
            j += 1
        if j >= len(text):
            raise ExpressionError("unterminated ${{ expression")
        yield start, j + 2, text[start + 3 : j]
        i = j + 2


def evaluate_template(text, contexts, functions=None):
    """Interpolate every `${{ }}` span. A string that is exactly one span keeps the value's type."""
    if not isinstance(text, str) or "${{" not in text:
        return text
    contexts = prepare_contexts(contexts)
    spans = list(_template_spans(text))
    if len(spans) == 1 and spans[0][0] == 0 and spans[0][1] == len(text):
        return evaluate(spans[0][2], contexts, functions)
    out = []
    pos = 0
    for start, end, body in spans:
        out.append(text[pos:start])
        out.append(to_string(evaluate(body, contexts, functions)))
        pos = end
    out.append(text[pos:])
    result = "".join(out)
    if len(result) > MAX_RESULT_CHARS:
        raise ExpressionError("expression result exceeds the maximum size")
    return result


def interpolate(text, contexts, functions=None):
    """Return `text` with every expression span replaced by its string form."""
    value = evaluate_template(text, contexts, functions)
    return value if isinstance(value, str) else to_string(value)


def condition_body(if_expr):
    """Return the expression body of an `if:` value, unwrapping one enclosing `${{ }}`."""
    if if_expr is None or (isinstance(if_expr, str) and not if_expr.strip()):
        return "success()"
    if isinstance(if_expr, bool):
        return "true" if if_expr else "false"
    raw = str(if_expr).strip()
    spans = list(_template_spans(raw)) if "${{" in raw else []
    if len(spans) == 1 and spans[0][0] == 0 and spans[0][1] == len(raw):
        raw = spans[0][2].strip()
    return raw


def _calls_status(node):
    if not isinstance(node, tuple):
        return False
    if node[0] == "call" and node[1] in STATUS_FUNCTIONS:
        return True
    return any(
        _calls_status(child) or (isinstance(child, list) and any(_calls_status(c) for c in child))
        for child in node[1:]
    )


def evaluate_condition(if_expr, contexts, functions):
    """Evaluate a step or job `if:` with GitHub's implicit `success() &&` rule.

    `functions` must provide the four status functions. A condition that calls none of them only
    runs when `success()` is also true.
    """
    contexts = prepare_contexts(contexts)
    functions = {k.lower(): v for k, v in (functions or {}).items()}
    tree = _Parser(_lex(condition_body(if_expr)), contexts.keys(), functions).parse()
    if not _calls_status(tree):
        if not truthy(functions["success"]()):
            return False
    result = _eval(tree, contexts, functions)
    return truthy(list(result) if isinstance(result, _Filtered) else result)


# --------------------------------------------------------------------------- secret references

class SecretAccessError(ExpressionError):
    """`secrets` is used other than as `secrets.NAME` or `secrets['NAME']`."""


class _AnyName:
    """Accepts every context and host function name, so a scan needs no context values."""

    def __contains__(self, name):
        return True


def _collect_secrets(node, names):
    kind = node[0]
    if kind == "context":
        if node[1].lower() == "secrets":
            raise SecretAccessError("the secrets context can only be read as secrets.NAME")
    elif kind == "index":
        target, idx = node[1], node[2]
        if target[0] == "context" and target[1].lower() == "secrets":
            if idx[0] != "literal" or not isinstance(idx[1], str):
                raise SecretAccessError("the secrets context can only be read as secrets.NAME")
            names.add(idx[1].upper())
            return
        _collect_secrets(target, names)
        if idx[0] != "star":
            _collect_secrets(idx, names)
    elif kind in ("group", "not"):
        _collect_secrets(node[1], names)
    elif kind in ("logical", "call"):
        for arg in node[2]:
            _collect_secrets(arg, names)
    elif kind == "binary":
        _collect_secrets(node[2], names)
        _collect_secrets(node[3], names)


def _expression_secrets(body, names):
    try:
        parser = _Parser(_lex(body), (), _AnyName())
        parser.contexts = _AnyName()
        tree = parser.parse()
    except SecretAccessError:
        raise
    except ExpressionError:
        # The step fails on this span when it evaluates it, so it can read no secret.
        return
    _collect_secrets(tree, names)


def secret_names(text):
    """Upper-cased secret names that the `${{ }}` spans of a template read.

    The job receives only the secrets named here, so any other use of `secrets` (the whole
    object, a computed index, `*`) raises SecretAccessError instead of evaluating to less than
    the author meant.
    """
    names = set()
    if not isinstance(text, str) or "${{" not in text:
        return names
    try:
        spans = list(_template_spans(text))
    except ExpressionError:
        return names
    for _start, _end, body in spans:
        _expression_secrets(body, names)
    return names


def condition_secret_names(if_expr):
    """Secret names an `if:` reads; the caller refuses any, since GitHub does not allow them."""
    names = set()
    try:
        body = condition_body(if_expr)
    except ExpressionError:
        return names
    _expression_secrets(body, names)
    return names
