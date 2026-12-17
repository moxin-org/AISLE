//! Minimal zero-dependency JSON parser for pure-Rust Relax JIT skills.

#[derive(Clone, Debug)]
pub enum Json {
    Null,
    Bool(bool),
    Num(f64),
    Str(String),
    Arr(Vec<Json>),
    Obj(Vec<(String, Json)>),
}

impl Json {
    pub fn get(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Obj(entries) => entries.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    pub fn idx(&self, i: usize) -> Option<&Json> {
        match self {
            Json::Arr(items) => items.get(i),
            _ => None,
        }
    }

    pub fn as_f64(&self) -> Option<f64> {
        match self {
            Json::Num(v) => Some(*v),
            _ => None,
        }
    }

    pub fn as_bool(&self) -> Option<bool> {
        match self {
            Json::Bool(b) => Some(*b),
            _ => None,
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            Json::Str(s) => Some(s.as_str()),
            _ => None,
        }
    }

    pub fn as_arr(&self) -> Option<&[Json]> {
        match self {
            Json::Arr(a) => Some(a.as_slice()),
            _ => None,
        }
    }

    pub fn as_obj(&self) -> Option<&[(String, Json)]> {
        match self {
            Json::Obj(o) => Some(o.as_slice()),
            _ => None,
        }
    }

    pub fn is_null(&self) -> bool {
        matches!(self, Json::Null)
    }

    pub fn parse(input: &str) -> Result<Json, String> {
        let mut p = Parser {
            b: input.as_bytes(),
            pos: 0,
        };
        let v = p.parse_val()?;
        Ok(v)
    }
}

struct Parser<'a> {
    b: &'a [u8],
    pos: usize,
}

impl<'a> Parser<'a> {
    fn skip_ws(&mut self) {
        while self.pos < self.b.len() && matches!(self.b[self.pos], b' ' | b'\t' | b'\r' | b'\n') {
            self.pos += 1;
        }
    }

    fn peek(&mut self) -> Option<u8> {
        self.skip_ws();
        self.b.get(self.pos).copied()
    }

    fn parse_val(&mut self) -> Result<Json, String> {
        match self.peek() {
            Some(b'n') => {
                self.pos += 4;
                Ok(Json::Null)
            }
            Some(b't') => {
                self.pos += 4;
                Ok(Json::Bool(true))
            }
            Some(b'f') => {
                self.pos += 5;
                Ok(Json::Bool(false))
            }
            Some(b'"') => self.parse_str().map(Json::Str),
            Some(b'[') => self.parse_arr(),
            Some(b'{') => self.parse_obj(),
            Some(c) if c == b'-' || c.is_ascii_digit() => self.parse_num(),
            other => Err(format!("Unexpected token {:?} at {}", other, self.pos)),
        }
    }

    fn parse_str(&mut self) -> Result<String, String> {
        self.skip_ws();
        if self.b.get(self.pos) != Some(&b'"') {
            return Err("expected '\"'".to_owned());
        }
        self.pos += 1;
        let mut out = String::new();
        while self.pos < self.b.len() {
            let c = self.b[self.pos];
            self.pos += 1;
            if c == b'"' {
                return Ok(out);
            }
            if c == b'\\' && self.pos < self.b.len() {
                let esc = self.b[self.pos];
                self.pos += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' if self.pos + 4 <= self.b.len() => {
                        let hex =
                            std::str::from_utf8(&self.b[self.pos..self.pos + 4]).unwrap_or("003f");
                        self.pos += 4;
                        let code = u32::from_str_radix(hex, 16).unwrap_or(0x3f);
                        out.push(char::from_u32(code).unwrap_or('?'));
                    }
                    _ => out.push(esc as char),
                }
            } else {
                out.push(c as char);
            }
        }
        Err("unterminated string".to_owned())
    }

    fn parse_num(&mut self) -> Result<Json, String> {
        self.skip_ws();
        let start = self.pos;
        while self.pos < self.b.len()
            && matches!(
                self.b[self.pos],
                b'-' | b'+' | b'.' | b'e' | b'E' | b'0'..=b'9'
            )
        {
            self.pos += 1;
        }
        let s = std::str::from_utf8(&self.b[start..self.pos]).map_err(|e| e.to_string())?;
        let n = s
            .parse::<f64>()
            .map_err(|e| format!("bad number '{s}': {e}"))?;
        Ok(Json::Num(n))
    }

    fn parse_arr(&mut self) -> Result<Json, String> {
        self.pos += 1; // '['
        let mut items = Vec::new();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok(Json::Arr(items));
        }
        loop {
            items.push(self.parse_val()?);
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    return Ok(Json::Arr(items));
                }
                other => return Err(format!("expected ',' or ']', got {:?}", other)),
            }
        }
    }

    fn parse_obj(&mut self) -> Result<Json, String> {
        self.pos += 1; // '{'
        let mut entries = Vec::new();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Ok(Json::Obj(entries));
        }
        loop {
            let k = self.parse_str()?;
            if self.peek() != Some(b':') {
                return Err("expected ':'".to_owned());
            }
            self.pos += 1;
            let v = self.parse_val()?;
            entries.push((k, v));
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    return Ok(Json::Obj(entries));
                }
                other => return Err(format!("expected ',' or '}}', got {:?}", other)),
            }
        }
    }
}

/// Encodes a string as a JSON literal, so caller text cannot add fields or requests.
pub fn quote(text: &str) -> String {
    let mut s = String::from("\"");
    for c in text.chars() {
        match c {
            '"' => s.push_str("\\\""),
            '\\' => s.push_str("\\\\"),
            c if c.is_control() => s.push_str(&format!("\\u{:04x}", c as u32)),
            c => s.push(c),
        }
    }
    s.push('"');
    s
}

pub fn json_kv_pairs(pairs: &[(&str, f64)]) -> String {
    let mut s = String::from("{");
    for (i, (k, v)) in pairs.iter().enumerate() {
        if i > 0 {
            s.push(',');
        }
        s.push('"');
        s.push_str(k);
        s.push_str("\":");
        s.push_str(&format!("{:.6}", v));
    }
    s.push('}');
    s
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_nested_arena_reply() {
        let j =
            Json::parse(r#"{"ok":true,"odometry":{"x_m":0.125,"yaw_deg":-12.5},"arr":[1,2.5]}"#)
                .unwrap();
        assert_eq!(j.get("ok").and_then(|v| v.as_bool()), Some(true));
        assert!(
            (j.get("odometry")
                .unwrap()
                .get("x_m")
                .unwrap()
                .as_f64()
                .unwrap()
                - 0.125)
                .abs()
                < 1e-9
        );
        assert_eq!(j.get("arr").unwrap().idx(1).unwrap().as_f64(), Some(2.5));
    }
}
