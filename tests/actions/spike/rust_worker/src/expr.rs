//! GitHub Actions expression evaluator, context value model, and TemplateToken decoder.
//!
//! Supports the full expression grammar used in step conditions, workflow inputs, action
//! metadata defaults/outputs, and composite steps: literals, case-insensitive context
//! dereferencing (including hyphenated keys like `inputs.key-suffix`), indexing, wildcards,
//! unary `!`, comparisons, `&&`/`||`, status functions (`success`, `failure`, `cancelled`,
//! `always`), and built-in functions (`format`, `contains`, `startsWith`, `endsWith`, `join`,
//! `toJSON`, `fromJSON`).

#![forbid(unsafe_code)]

use serde_json::Value as JsonValue;
use std::collections::BTreeMap;

#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    Number(f64),
    String(String),
    Array(Vec<Value>),
    /// Insertion-independent map; lookups are case-insensitive per GitHub Actions rules.
    Object(Vec<(String, Value)>),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JobStatus {
    Running,
    Failed,
    Cancelled,
}

#[derive(Debug, Clone)]
pub struct EvalContext {
    pub roots: BTreeMap<String, Value>,
    pub job_status: JobStatus,
}

impl EvalContext {
    pub fn new(job_status: JobStatus) -> Self {
        Self {
            roots: BTreeMap::new(),
            job_status,
        }
    }

    pub fn set(&mut self, name: &str, value: Value) {
        self.roots.insert(name.to_ascii_lowercase(), value);
    }

    pub fn get(&self, name: &str) -> Value {
        self.roots
            .get(&name.to_ascii_lowercase())
            .cloned()
            .unwrap_or(Value::Null)
    }
}

impl Value {
    pub fn object_from_pairs<I: IntoIterator<Item = (String, Value)>>(pairs: I) -> Self {
        let mut out: Vec<(String, Value)> = Vec::new();
        for (k, v) in pairs {
            if let Some(existing) = out.iter_mut().find(|(ek, _)| ek.eq_ignore_ascii_case(&k)) {
                existing.1 = v;
            } else {
                out.push((k, v));
            }
        }
        Value::Object(out)
    }

    pub fn get_field(&self, key: &str) -> Value {
        match self {
            Value::Object(entries) => entries
                .iter()
                .find(|(k, _)| k.eq_ignore_ascii_case(key))
                .map(|(_, v)| v.clone())
                .unwrap_or(Value::Null),
            _ => Value::Null,
        }
    }

    pub fn is_truthy(&self) -> bool {
        match self {
            Value::Null => false,
            Value::Bool(b) => *b,
            Value::Number(n) => *n != 0.0 && !n.is_nan(),
            Value::String(s) => !s.is_empty(),
            Value::Array(_) | Value::Object(_) => true,
        }
    }

    pub fn to_coerced_string(&self) -> String {
        match self {
            Value::Null => String::new(),
            Value::Bool(true) => "true".to_string(),
            Value::Bool(false) => "false".to_string(),
            Value::Number(n) => {
                if n.is_nan() {
                    "NaN".to_string()
                } else if n.is_infinite() {
                    if n.is_sign_positive() {
                        "Infinity".to_string()
                    } else {
                        "-Infinity".to_string()
                    }
                } else if n.fract() == 0.0 && n.abs() < (i64::MAX as f64) {
                    format!("{}", *n as i64)
                } else {
                    format!("{n}")
                }
            }
            Value::String(s) => s.clone(),
            Value::Array(_) => "Array".to_string(),
            Value::Object(_) => "Object".to_string(),
        }
    }

    pub fn to_coerced_number(&self) -> f64 {
        match self {
            Value::Null => 0.0,
            Value::Bool(true) => 1.0,
            Value::Bool(false) => 0.0,
            Value::Number(n) => *n,
            Value::String(s) => {
                let t = s.trim();
                if t.is_empty() {
                    0.0
                } else if let Some(hex) = t.strip_prefix("0x").or_else(|| t.strip_prefix("0X")) {
                    i64::from_str_radix(hex, 16)
                        .map(|v| v as f64)
                        .unwrap_or(f64::NAN)
                } else {
                    t.parse::<f64>().unwrap_or(f64::NAN)
                }
            }
            Value::Array(_) | Value::Object(_) => f64::NAN,
        }
    }

    pub fn to_json(&self) -> JsonValue {
        match self {
            Value::Null => JsonValue::Null,
            Value::Bool(b) => JsonValue::Bool(*b),
            Value::Number(n) => serde_json::Number::from_f64(*n)
                .map(JsonValue::Number)
                .unwrap_or(JsonValue::Null),
            Value::String(s) => JsonValue::String(s.clone()),
            Value::Array(items) => JsonValue::Array(items.iter().map(Value::to_json).collect()),
            Value::Object(entries) => {
                let mut map = serde_json::Map::new();
                for (k, v) in entries {
                    map.insert(k.clone(), v.to_json());
                }
                JsonValue::Object(map)
            }
        }
    }

    pub fn from_json(j: &JsonValue) -> Self {
        match j {
            JsonValue::Null => Value::Null,
            JsonValue::Bool(b) => Value::Bool(*b),
            JsonValue::Number(n) => Value::Number(n.as_f64().unwrap_or(0.0)),
            JsonValue::String(s) => Value::String(s.clone()),
            JsonValue::Array(arr) => Value::Array(arr.iter().map(Value::from_json).collect()),
            JsonValue::Object(obj) => Value::Object(
                obj.iter()
                    .map(|(k, v)| (k.clone(), Value::from_json(v)))
                    .collect(),
            ),
        }
    }

    /// Decode GitHub's `PipelineContextData` wire JSON (`{t:1,a:[...]}` / `{t:2,d:[{k,v}]}`).
    pub fn from_context_data(j: &JsonValue) -> Self {
        match j {
            JsonValue::Null => Value::Null,
            JsonValue::Bool(b) => Value::Bool(*b),
            JsonValue::Number(n) => Value::Number(n.as_f64().unwrap_or(0.0)),
            JsonValue::String(s) => Value::String(s.clone()),
            JsonValue::Array(arr) => {
                Value::Array(arr.iter().map(Value::from_context_data).collect())
            }
            JsonValue::Object(map) => {
                if let Some(t) = map.get("t").and_then(JsonValue::as_i64) {
                    match t {
                        0 => map
                            .get("s")
                            .and_then(JsonValue::as_str)
                            .map(|s| Value::String(s.to_string()))
                            .unwrap_or(Value::Null),
                        1 => {
                            let items = map
                                .get("a")
                                .and_then(JsonValue::as_array)
                                .map(|a| a.iter().map(Value::from_context_data).collect())
                                .unwrap_or_default();
                            Value::Array(items)
                        }
                        2 => {
                            let mut pairs = Vec::new();
                            if let Some(d) = map.get("d").and_then(JsonValue::as_array) {
                                for item in d {
                                    if let Some(k) = item.get("k").and_then(JsonValue::as_str) {
                                        let v = item
                                            .get("v")
                                            .map(Value::from_context_data)
                                            .unwrap_or(Value::Null);
                                        pairs.push((k.to_string(), v));
                                    }
                                }
                            }
                            Value::Object(pairs)
                        }
                        3 => map
                            .get("b")
                            .and_then(JsonValue::as_bool)
                            .map(Value::Bool)
                            .unwrap_or(Value::Bool(false)),
                        4 => map
                            .get("n")
                            .and_then(JsonValue::as_f64)
                            .map(Value::Number)
                            .unwrap_or(Value::Number(0.0)),
                        _ => Value::Null,
                    }
                } else {
                    Value::from_json(j)
                }
            }
        }
    }
}

/// Evaluate a serialized `TemplateToken` JSON value (from `@actions/workflow-parser` / `runner-job.mjs`).
pub fn eval_template_token(token: &JsonValue, ctx: &EvalContext) -> Result<Value, String> {
    match token {
        JsonValue::Null => Ok(Value::Null),
        JsonValue::Bool(b) => Ok(Value::Bool(*b)),
        JsonValue::Number(n) => Ok(Value::Number(n.as_f64().unwrap_or(0.0))),
        JsonValue::String(s) => Ok(Value::String(s.clone())),
        JsonValue::Array(arr) => {
            let mut out = Vec::with_capacity(arr.len());
            for item in arr {
                out.push(eval_template_token(item, ctx)?);
            }
            Ok(Value::Array(out))
        }
        JsonValue::Object(map) => {
            if let Some(t) = map.get("type").and_then(JsonValue::as_i64) {
                match t {
                    0 => Ok(Value::String(
                        map.get("lit")
                            .and_then(JsonValue::as_str)
                            .unwrap_or("")
                            .to_string(),
                    )),
                    1 => {
                        let mut out = Vec::new();
                        if let Some(seq) = map.get("seq").and_then(JsonValue::as_array) {
                            for item in seq {
                                out.push(eval_template_token(item, ctx)?);
                            }
                        }
                        Ok(Value::Array(out))
                    }
                    2 => {
                        let mut out = Vec::new();
                        if let Some(entries) = map.get("map").and_then(JsonValue::as_array) {
                            for entry in entries {
                                let k_tok = entry.get("Key").or_else(|| entry.get("key"));
                                let v_tok = entry.get("Value").or_else(|| entry.get("value"));
                                if let Some(kt) = k_tok {
                                    let k = eval_template_token(kt, ctx)?.to_coerced_string();
                                    let v = match v_tok {
                                        Some(vt) => eval_template_token(vt, ctx)?,
                                        None => Value::Null,
                                    };
                                    out.push((k, v));
                                }
                            }
                        }
                        Ok(Value::Object(out))
                    }
                    3 => {
                        let expr = map
                            .get("expr")
                            .and_then(JsonValue::as_str)
                            .ok_or_else(|| "type 3 template token missing expr".to_string())?;
                        eval_expr(expr, ctx)
                    }
                    5 => Ok(Value::Bool(
                        map.get("bool").and_then(JsonValue::as_bool).unwrap_or(false),
                    )),
                    6 => Ok(Value::Number(
                        map.get("num").and_then(JsonValue::as_f64).unwrap_or(0.0),
                    )),
                    7 => Ok(Value::Null),
                    other => Err(format!("unsupported TemplateToken type: {other}")),
                }
            } else {
                let mut out = Vec::new();
                for (k, v) in map {
                    out.push((k.clone(), eval_template_token(v, ctx)?));
                }
                Ok(Value::Object(out))
            }
        }
    }
}

/// Evaluate `${{ ... }}` interpolations inside a string (used for `action.yml` defaults, outputs,
/// composite step fields, and `if` strings).
pub fn eval_template_str(input: &str, ctx: &EvalContext) -> Result<String, String> {
    if !input.contains("${{") {
        return Ok(input.to_string());
    }
    let mut out = String::with_capacity(input.len());
    let mut rest = input;
    while let Some(start) = rest.find("${{") {
        out.push_str(&rest[..start]);
        let after = &rest[start + 3..];
        let end = find_expr_end(after)
            .ok_or_else(|| format!("unclosed '${{{{' expression in: {input}"))?;
        let expr_str = after[..end].trim();
        let val = eval_expr(expr_str, ctx)?;
        out.push_str(&val.to_coerced_string());
        rest = &after[end + 2..];
    }
    out.push_str(rest);
    Ok(out)
}

/// Evaluate a condition string (may be bare like `success()` or wrapped in `${{ ... }}`).
pub fn eval_condition(raw: &str, ctx: &EvalContext) -> Result<bool, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Ok(ctx.job_status == JobStatus::Running);
    }
    let expr = if let Some(inner) = trimmed.strip_prefix("${{").and_then(|s| s.strip_suffix("}}")) {
        inner.trim()
    } else {
        trimmed
    };
    Ok(eval_expr(expr, ctx)?.is_truthy())
}

fn find_expr_end(s: &str) -> Option<usize> {
    let bytes = s.as_bytes();
    let mut i = 0;
    let mut in_string = false;
    while i < bytes.len() {
        if in_string {
            if bytes[i] == b'\'' {
                if i + 1 < bytes.len() && bytes[i + 1] == b'\'' {
                    i += 2;
                    continue;
                }
                in_string = false;
            }
            i += 1;
        } else {
            if bytes[i] == b'\'' {
                in_string = true;
                i += 1;
            } else if bytes[i] == b'}' && i + 1 < bytes.len() && bytes[i + 1] == b'}' {
                return Some(i);
            } else {
                i += 1;
            }
        }
    }
    None
}

// ---- Lexer & recursive-descent expression parser ----------------------------

#[derive(Debug, Clone, PartialEq)]
enum Tok {
    Ident(String),
    Str(String),
    Num(f64),
    LParen,
    RParen,
    LBracket,
    RBracket,
    Dot,
    Comma,
    Star,
    Bang,
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
    And,
    Or,
    Eof,
}

fn tokenize(input: &str) -> Result<Vec<Tok>, String> {
    let chars: Vec<char> = input.chars().collect();
    let mut i = 0;
    let mut out = Vec::new();
    while i < chars.len() {
        let c = chars[i];
        if c.is_whitespace() {
            i += 1;
            continue;
        }
        match c {
            '(' => {
                out.push(Tok::LParen);
                i += 1;
            }
            ')' => {
                out.push(Tok::RParen);
                i += 1;
            }
            '[' => {
                out.push(Tok::LBracket);
                i += 1;
            }
            ']' => {
                out.push(Tok::RBracket);
                i += 1;
            }
            '.' => {
                out.push(Tok::Dot);
                i += 1;
            }
            ',' => {
                out.push(Tok::Comma);
                i += 1;
            }
            '*' => {
                out.push(Tok::Star);
                i += 1;
            }
            '!' => {
                if i + 1 < chars.len() && chars[i + 1] == '=' {
                    out.push(Tok::Ne);
                    i += 2;
                } else {
                    out.push(Tok::Bang);
                    i += 1;
                }
            }
            '=' if i + 1 < chars.len() && chars[i + 1] == '=' => {
                out.push(Tok::Eq);
                i += 2;
            }
            '<' => {
                if i + 1 < chars.len() && chars[i + 1] == '=' {
                    out.push(Tok::Le);
                    i += 2;
                } else {
                    out.push(Tok::Lt);
                    i += 1;
                }
            }
            '>' => {
                if i + 1 < chars.len() && chars[i + 1] == '=' {
                    out.push(Tok::Ge);
                    i += 2;
                } else {
                    out.push(Tok::Gt);
                    i += 1;
                }
            }
            '&' if i + 1 < chars.len() && chars[i + 1] == '&' => {
                out.push(Tok::And);
                i += 2;
            }
            '|' if i + 1 < chars.len() && chars[i + 1] == '|' => {
                out.push(Tok::Or);
                i += 2;
            }
            '\'' => {
                i += 1;
                let mut s = String::new();
                let mut closed = false;
                while i < chars.len() {
                    if chars[i] == '\'' {
                        if i + 1 < chars.len() && chars[i + 1] == '\'' {
                            s.push('\'');
                            i += 2;
                        } else {
                            i += 1;
                            closed = true;
                            break;
                        }
                    } else {
                        s.push(chars[i]);
                        i += 1;
                    }
                }
                if !closed {
                    return Err(format!("unterminated string literal in expression: {input}"));
                }
                out.push(Tok::Str(s));
            }
            '-' | '0'..='9' => {
                let start = i;
                if chars[i] == '-' {
                    i += 1;
                }
                if i + 1 < chars.len()
                    && chars[i] == '0'
                    && (chars[i + 1] == 'x' || chars[i + 1] == 'X')
                {
                    i += 2;
                    while i < chars.len() && chars[i].is_ascii_hexdigit() {
                        i += 1;
                    }
                    let slice: String = chars[start..i].iter().collect();
                    let neg = slice.starts_with('-');
                    let hex = slice.trim_start_matches('-').trim_start_matches("0x").trim_start_matches("0X");
                    let val = i64::from_str_radix(hex, 16)
                        .map_err(|_| format!("invalid hex literal: {slice}"))?;
                    out.push(Tok::Num(if neg { -(val as f64) } else { val as f64 }));
                } else {
                    while i < chars.len() && chars[i].is_ascii_digit() {
                        i += 1;
                    }
                    if i < chars.len() && chars[i] == '.' && i + 1 < chars.len() && chars[i + 1].is_ascii_digit() {
                        i += 1;
                        while i < chars.len() && chars[i].is_ascii_digit() {
                            i += 1;
                        }
                    }
                    if i < chars.len() && (chars[i] == 'e' || chars[i] == 'E') {
                        i += 1;
                        if i < chars.len() && (chars[i] == '+' || chars[i] == '-') {
                            i += 1;
                        }
                        while i < chars.len() && chars[i].is_ascii_digit() {
                            i += 1;
                        }
                    }
                    let slice: String = chars[start..i].iter().collect();
                    let val = slice
                        .parse::<f64>()
                        .map_err(|_| format!("invalid numeric literal: {slice}"))?;
                    out.push(Tok::Num(val));
                }
            }
            c if c.is_ascii_alphabetic() || c == '_' => {
                let start = i;
                i += 1;
                while i < chars.len()
                    && (chars[i].is_ascii_alphanumeric() || chars[i] == '_' || chars[i] == '-')
                {
                    i += 1;
                }
                out.push(Tok::Ident(chars[start..i].iter().collect()));
            }
            other => {
                return Err(format!("unexpected character '{other}' in expression: {input}"));
            }
        }
    }
    out.push(Tok::Eof);
    Ok(out)
}

struct Parser<'a> {
    tokens: Vec<Tok>,
    pos: usize,
    ctx: &'a EvalContext,
}

pub fn eval_expr(input: &str, ctx: &EvalContext) -> Result<Value, String> {
    let tokens = tokenize(input)?;
    let mut parser = Parser {
        tokens,
        pos: 0,
        ctx,
    };
    let val = parser.parse_or()?;
    if parser.peek() != &Tok::Eof {
        return Err(format!(
            "unexpected trailing token {:?} in expression: {input}",
            parser.peek()
        ));
    }
    Ok(val)
}

impl<'a> Parser<'a> {
    fn peek(&self) -> &Tok {
        self.tokens.get(self.pos).unwrap_or(&Tok::Eof)
    }

    fn next(&mut self) -> Tok {
        let tok = self.peek().clone();
        if self.pos < self.tokens.len() {
            self.pos += 1;
        }
        tok
    }

    fn expect(&mut self, want: Tok) -> Result<(), String> {
        let got = self.next();
        if got == want {
            Ok(())
        } else {
            Err(format!("expected {want:?}, got {got:?}"))
        }
    }

    fn parse_or(&mut self) -> Result<Value, String> {
        let mut left = self.parse_and()?;
        while self.peek() == &Tok::Or {
            self.next();
            let right = self.parse_and()?;
            if !left.is_truthy() {
                left = right;
            }
        }
        Ok(left)
    }

    fn parse_and(&mut self) -> Result<Value, String> {
        let mut left = self.parse_equality()?;
        while self.peek() == &Tok::And {
            self.next();
            let right = self.parse_equality()?;
            if left.is_truthy() {
                left = right;
            }
        }
        Ok(left)
    }

    fn parse_equality(&mut self) -> Result<Value, String> {
        let mut left = self.parse_relational()?;
        loop {
            match self.peek() {
                Tok::Eq => {
                    self.next();
                    let right = self.parse_relational()?;
                    left = Value::Bool(loose_eq(&left, &right));
                }
                Tok::Ne => {
                    self.next();
                    let right = self.parse_relational()?;
                    left = Value::Bool(!loose_eq(&left, &right));
                }
                _ => break,
            }
        }
        Ok(left)
    }

    fn parse_relational(&mut self) -> Result<Value, String> {
        let mut left = self.parse_unary()?;
        loop {
            let op = match self.peek() {
                Tok::Lt => '<',
                Tok::Le => 'L',
                Tok::Gt => '>',
                Tok::Ge => 'G',
                _ => break,
            };
            self.next();
            let right = self.parse_unary()?;
            let ord = loose_cmp(&left, &right);
            let res = match (op, ord) {
                ('<', Some(std::cmp::Ordering::Less)) => true,
                ('L', Some(std::cmp::Ordering::Less | std::cmp::Ordering::Equal)) => true,
                ('>', Some(std::cmp::Ordering::Greater)) => true,
                ('G', Some(std::cmp::Ordering::Greater | std::cmp::Ordering::Equal)) => true,
                _ => false,
            };
            left = Value::Bool(res);
        }
        Ok(left)
    }

    fn parse_unary(&mut self) -> Result<Value, String> {
        if self.peek() == &Tok::Bang {
            self.next();
            let v = self.parse_unary()?;
            return Ok(Value::Bool(!v.is_truthy()));
        }
        self.parse_postfix()
    }

    fn parse_postfix(&mut self) -> Result<Value, String> {
        let mut val = self.parse_primary()?;
        loop {
            match self.peek() {
                Tok::Dot => {
                    self.next();
                    match self.next() {
                        Tok::Ident(field) => {
                            val = val.get_field(&field);
                        }
                        Tok::Star => {
                            val = wildcard_deref(&val);
                        }
                        other => return Err(format!("expected property name after '.', got {other:?}")),
                    }
                }
                Tok::LBracket => {
                    self.next();
                    let idx = self.parse_or()?;
                    self.expect(Tok::RBracket)?;
                    val = index_value(&val, &idx);
                }
                _ => break,
            }
        }
        Ok(val)
    }

    fn parse_primary(&mut self) -> Result<Value, String> {
        match self.next() {
            Tok::Str(s) => Ok(Value::String(s)),
            Tok::Num(n) => Ok(Value::Number(n)),
            Tok::LParen => {
                let v = self.parse_or()?;
                self.expect(Tok::RParen)?;
                Ok(v)
            }
            Tok::Ident(name) => {
                if self.peek() == &Tok::LParen {
                    self.next();
                    let mut args = Vec::new();
                    if self.peek() != &Tok::RParen {
                        loop {
                            args.push(self.parse_or()?);
                            if self.peek() == &Tok::Comma {
                                self.next();
                            } else {
                                break;
                            }
                        }
                    }
                    self.expect(Tok::RParen)?;
                    self.call_function(&name, args)
                } else {
                    match name.to_ascii_lowercase().as_str() {
                        "null" => Ok(Value::Null),
                        "true" => Ok(Value::Bool(true)),
                        "false" => Ok(Value::Bool(false)),
                        _ => Ok(self.ctx.get(&name)),
                    }
                }
            }
            other => Err(format!("unexpected token in expression: {other:?}")),
        }
    }

    fn call_function(&self, name: &str, args: Vec<Value>) -> Result<Value, String> {
        match name.to_ascii_lowercase().as_str() {
            "success" => Ok(Value::Bool(self.ctx.job_status == JobStatus::Running)),
            "failure" => Ok(Value::Bool(self.ctx.job_status == JobStatus::Failed)),
            "cancelled" => Ok(Value::Bool(self.ctx.job_status == JobStatus::Cancelled)),
            "always" => Ok(Value::Bool(true)),
            "contains" => {
                if args.len() != 2 {
                    return Err("contains() requires 2 arguments".into());
                }
                match &args[0] {
                    Value::Array(items) => Ok(Value::Bool(
                        items.iter().any(|item| loose_eq(item, &args[1])),
                    )),
                    _ => {
                        let hay = args[0].to_coerced_string().to_ascii_lowercase();
                        let needle = args[1].to_coerced_string().to_ascii_lowercase();
                        Ok(Value::Bool(hay.contains(&needle)))
                    }
                }
            }
            "startswith" => {
                if args.len() != 2 {
                    return Err("startsWith() requires 2 arguments".into());
                }
                let a = args[0].to_coerced_string().to_ascii_lowercase();
                let b = args[1].to_coerced_string().to_ascii_lowercase();
                Ok(Value::Bool(a.starts_with(&b)))
            }
            "endswith" => {
                if args.len() != 2 {
                    return Err("endsWith() requires 2 arguments".into());
                }
                let a = args[0].to_coerced_string().to_ascii_lowercase();
                let b = args[1].to_coerced_string().to_ascii_lowercase();
                Ok(Value::Bool(a.ends_with(&b)))
            }
            "format" => {
                if args.is_empty() {
                    return Err("format() requires at least 1 argument".into());
                }
                let fmt = args[0].to_coerced_string();
                let formatted = eval_format(&fmt, &args[1..])?;
                Ok(Value::String(formatted))
            }
            "join" => {
                if args.is_empty() || args.len() > 2 {
                    return Err("join() requires 1 or 2 arguments".into());
                }
                let sep = args
                    .get(1)
                    .map(Value::to_coerced_string)
                    .unwrap_or_else(|| ",".to_string());
                match &args[0] {
                    Value::Array(items) => Ok(Value::String(
                        items
                            .iter()
                            .map(Value::to_coerced_string)
                            .collect::<Vec<_>>()
                            .join(&sep),
                    )),
                    other => Ok(Value::String(other.to_coerced_string())),
                }
            }
            "tojson" => {
                if args.len() != 1 {
                    return Err("toJSON() requires 1 argument".into());
                }
                let s = serde_json::to_string_pretty(&args[0].to_json())
                    .map_err(|e| format!("toJSON failed: {e}"))?;
                Ok(Value::String(s))
            }
            "fromjson" => {
                if args.len() != 1 {
                    return Err("fromJSON() requires 1 argument".into());
                }
                let raw = args[0].to_coerced_string();
                let parsed: JsonValue =
                    serde_json::from_str(&raw).map_err(|e| format!("fromJSON failed: {e}"))?;
                Ok(Value::from_json(&parsed))
            }
            other => Err(format!("unsupported expression function: {other}")),
        }
    }
}

fn eval_format(fmt: &str, args: &[Value]) -> Result<String, String> {
    let chars: Vec<char> = fmt.chars().collect();
    let mut out = String::with_capacity(fmt.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '{' {
            if i + 1 < chars.len() && chars[i + 1] == '{' {
                out.push('{');
                i += 2;
                continue;
            }
            i += 1;
            let start = i;
            while i < chars.len() && chars[i] != '}' {
                i += 1;
            }
            if i >= chars.len() {
                return Err(format!("unclosed '{{' in format string: {fmt}"));
            }
            let idx_str: String = chars[start..i].iter().collect();
            let idx: usize = idx_str
                .parse()
                .map_err(|_| format!("invalid format index '{idx_str}'"))?;
            let val = args
                .get(idx)
                .ok_or_else(|| format!("format index {idx} out of range"))?;
            out.push_str(&val.to_coerced_string());
            i += 1;
        } else if chars[i] == '}' && i + 1 < chars.len() && chars[i + 1] == '}' {
            out.push('}');
            i += 2;
        } else {
            out.push(chars[i]);
            i += 1;
        }
    }
    Ok(out)
}

fn wildcard_deref(val: &Value) -> Value {
    match val {
        Value::Array(items) => Value::Array(items.clone()),
        Value::Object(entries) => Value::Array(entries.iter().map(|(_, v)| v.clone()).collect()),
        _ => Value::Array(Vec::new()),
    }
}

fn index_value(val: &Value, idx: &Value) -> Value {
    match val {
        Value::Object(_) => val.get_field(&idx.to_coerced_string()),
        Value::Array(items) => {
            let n = idx.to_coerced_number();
            if n.is_finite() && n >= 0.0 && n.fract() == 0.0 {
                items.get(n as usize).cloned().unwrap_or(Value::Null)
            } else {
                Value::Null
            }
        }
        _ => Value::Null,
    }
}

fn loose_eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Null, Value::Null) => true,
        (Value::Bool(x), Value::Bool(y)) => x == y,
        (Value::Number(x), Value::Number(y)) => x == y,
        (Value::String(x), Value::String(y)) => x.eq_ignore_ascii_case(y),
        (Value::Array(_), Value::Array(_)) | (Value::Object(_), Value::Object(_)) => false,
        (Value::Array(_), _) | (_, Value::Array(_)) | (Value::Object(_), _) | (_, Value::Object(_)) => false,
        _ => a.to_coerced_number() == b.to_coerced_number(),
    }
}

fn loose_cmp(a: &Value, b: &Value) -> Option<std::cmp::Ordering> {
    match (a, b) {
        (Value::String(x), Value::String(y)) => {
            Some(x.to_ascii_lowercase().cmp(&y.to_ascii_lowercase()))
        }
        (Value::Array(_), _) | (_, Value::Array(_)) | (Value::Object(_), _) | (_, Value::Object(_)) => None,
        _ => a.to_coerced_number().partial_cmp(&b.to_coerced_number()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn evaluates_status_and_logical_expressions() {
        let ctx_ok = EvalContext::new(JobStatus::Running);
        assert!(eval_condition("success()", &ctx_ok).unwrap());
        assert!(!eval_condition("success() && (false)", &ctx_ok).unwrap());
        assert!(!eval_condition("cancelled()", &ctx_ok).unwrap());
        assert!(eval_condition("always()", &ctx_ok).unwrap());

        let ctx_fail = EvalContext::new(JobStatus::Failed);
        assert!(!eval_condition("success()", &ctx_fail).unwrap());
        assert!(eval_condition("failure()", &ctx_fail).unwrap());
        assert!(eval_condition("always()", &ctx_fail).unwrap());

        let ctx_cancel = EvalContext::new(JobStatus::Cancelled);
        assert!(eval_condition("${{ cancelled() }}", &ctx_cancel).unwrap());
        assert!(!eval_condition("success()", &ctx_cancel).unwrap());
        assert!(eval_condition("always()", &ctx_cancel).unwrap());
    }

    #[test]
    fn evaluates_format_and_hyphenated_context_paths() {
        let mut ctx = EvalContext::new(JobStatus::Running);
        ctx.set(
            "inputs",
            Value::object_from_pairs([
                ("key-suffix".into(), Value::String("run-1".into())),
                ("foreign-run-backend-id".into(), Value::String("abc".into())),
            ]),
        );
        let got = eval_expr("format('m0-cache-probe-{0}', inputs.key-suffix)", &ctx).unwrap();
        assert_eq!(got, Value::String("m0-cache-probe-run-1".into()));

        let interp = eval_template_str("prefix-${{ inputs.foreign-run-backend-id }}", &ctx).unwrap();
        assert_eq!(interp, "prefix-abc");
    }

    #[test]
    fn evaluates_template_tokens_and_from_json() {
        let mut ctx = EvalContext::new(JobStatus::Running);
        ctx.set(
            "steps",
            Value::object_from_pairs([(
                "digest".into(),
                Value::object_from_pairs([(
                    "outputs".into(),
                    Value::object_from_pairs([("sha256".into(), Value::String("deadbeef".into()))]),
                )]),
            )]),
        );
        let tok = serde_json::json!({"type": 3, "expr": "steps.digest.outputs.sha256"});
        assert_eq!(
            eval_template_token(&tok, &ctx).unwrap(),
            Value::String("deadbeef".into())
        );

        let arr = eval_expr("fromJSON('[\"red\",\"green\"]')[1]", &ctx).unwrap();
        assert_eq!(arr, Value::String("green".into()));
    }
}
