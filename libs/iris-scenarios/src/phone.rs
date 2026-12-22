//! The phone endpoint of the relay under test: its settings, a stand-in for the recogniser, and
//! the client.
//!
//! A scenario with a `phone` key runs with the endpoint on a free port and two devices in the
//! token file, `phone` and `watch`. `{"hears": [...]}` scripts the recogniser: one line for each
//! recording, `TEXT <words>` or anything else, which is printed as it is; `EXIT` ends the process, `LAST <line>`
//! after that line. A model directory with `missing` in its name does not load.
//! With no line left it answers `TEXT`. The listener's unit is the data file [`UNIT`], so a
//! scenario writes it, and its drop-ins, under `files`.
//!
//! The step `phone` sends one request and records the answer on the lane `phone`:
//!
//! | key | is |
//! |---|---|
//! | `path` | the path, `/v1/ask` when not given |
//! | `method` | `POST` with a body, else `GET` |
//! | `as` | the device whose token it carries, `phone` when not given, `stranger` for a wrong one, `""` for none |
//! | `json`, `text`, `wav` | the body: a JSON value, a text, or a recording (`{"ms", "rate", "channels", "bits"}`) |
//! | `headers` | more headers; one of the client's own is replaced, or left out with `null` |
//! | `raw` | the whole request as a text instead |
//! | `aside` | do not wait for the answer |
//!
//! or is a client that means no request: `{"drip": "GET / HTTP/1.1\r\nX: "}` sends that and then a
//! byte now and then until it is cut off, and `{"crowd": 40}` opens so many connections, records how
//! many of them are closed at once, and leaves two seconds later.

use std::io::{ErrorKind, Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::path::Path;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Map, Value};

use crate::error::{with_context, Error, Result};
use crate::jv::{as_obj, opt_bool, opt_str, opt_u64, str_list, unknown_keys, Obj};
use crate::normalise::Normaliser;
use crate::recorder::Recorder;

/// The listener's unit in the data directory.
pub const UNIT: &str = "iris-listen.service";
/// The devices: name, token, and the hash the token file holds.
const DEVICES: [(&str, &str, &str); 2] = [
    (
        "phone",
        "sandbox-phone-token",
        "55382ced69d1cfa551cc17e209c2064c70c680fceb87e83eddf43a28de56cfe9",
    ),
    (
        "watch",
        "sandbox-watch-token",
        "1b14862d3934710c573881b53e359fb138aa0f3154bf3848a1c0e88f07909212",
    ),
];
/// How long the client waits for an answer.
const PATIENCE: Duration = Duration::from_secs(40);

/// The endpoint a scenario asks for.
#[derive(Clone, Debug)]
pub struct Endpoint {
    /// What the recogniser answers, one line for each recording.
    pub hears: Vec<String>,
    /// Leave the token file out.
    pub no_devices: bool,
}

impl Endpoint {
    /// Read the `phone` key.
    pub fn parse(value: &Value) -> Result<Endpoint> {
        let o = as_obj(value, "phone")?;
        unknown_keys(o, &["hears", "no_devices"], "phone")?;
        Ok(Endpoint {
            hears: str_list(o, "hears")?,
            no_devices: opt_bool(o, "no_devices")?.unwrap_or(false),
        })
    }

    /// Write the token file, and make `iris-listen` in `bin` the scripted recogniser. Each start
    /// and each recording is a call of the shim beside it, so both are recorded.
    pub fn install(&self, tokens: &Path, bin: &Path, root: &Path) -> Result<()> {
        if !self.no_devices {
            let lines = DEVICES.map(|(name, _, hash)| format!("{hash} {name}\n"));
            with_context(
                iris_core::atomic::write_private(tokens, lines.concat().as_bytes()),
                "writing the phone tokens",
            )?;
        }
        let (shim, script) = (bin.join("iris-listen"), root.join("hears"));
        let real = bin.join("iris-listen-call");
        let hears = self.hears.join("\n") + "\n";
        // the count of the recordings outlives the process, which a scenario may end
        let text = format!(
            "#!/bin/sh\n\
             '{call}' \"$@\" \"score=$HOTWORDS_SCORE\" \"hotwords=$HOTWORDS_FILE\" \"bpe=$BPE_VOCAB\" 2>/dev/null\n\
             case \"$2\" in *missing*) exit 1;; esac\n\
             echo READY\n\
             while read -r n; do\n\
             /usr/bin/head -c \"$n\" >/dev/null\n\
             '{call}' heard \"$n\" \"$2\" 2>/dev/null\n\
             echo x >>'{script}.n'\n\
             line=$(/usr/bin/sed -n \"$(/usr/bin/wc -l <'{script}.n')p\" '{script}')\n\
             [ \"$line\" = EXIT ] && exit 1\n\
             case \"$line\" in LAST*) echo \"${{line#LAST }}\"; exit 0;; esac\n\
             echo \"${{line:-TEXT}}\"\n\
             done\n",
            call = real.display(),
            script = script.display()
        );
        let steps = [
            std::fs::write(&script, hears),
            std::fs::rename(&shim, &real),
            iris_core::atomic::write_mode(&shim, text.as_bytes(), 0o755),
        ];
        for step in steps {
            with_context(step, "installing the scripted recogniser")?;
        }
        let nice = bin.join("nice");
        with_context(
            std::os::unix::fs::symlink("/usr/bin/nice", nice),
            "linking nice",
        )
    }
}

/// A port nobody listens on now. It lies below the ports the system gives to outgoing connections:
/// one of those would be taken by another sandbox's client before the relay listens on it.
pub fn free_port() -> Result<u16> {
    const FIRST: u32 = 20_000;
    const COUNT: u32 = 12_000;
    static NEXT: AtomicU32 = AtomicU32::new(0);
    for _ in 0..COUNT {
        // the test programs that run at the same time start at places of their own
        let at = std::process::id().wrapping_mul(97);
        let at = at.wrapping_add(NEXT.fetch_add(1, Ordering::SeqCst));
        let port = (FIRST + at % COUNT) as u16;
        if TcpListener::bind(("127.0.0.1", port)).is_ok() {
            return Ok(port);
        }
    }
    Err(Error::new("no free port for the phone endpoint"))
}

/// What a step sends.
#[derive(Clone, Debug)]
enum Client {
    /// One request.
    Request(Vec<u8>),
    /// The start of a request and then a byte now and then.
    Drip(Vec<u8>),
    /// So many connections that ask nothing.
    Crowd(usize),
}

/// One step of the client.
#[derive(Clone, Debug)]
pub struct Call {
    client: Client,
    /// Do not wait for the answer.
    aside: bool,
}

/// A WAV of silence, `ms` long.
fn recording(spec: &Value) -> Result<Vec<u8>> {
    let o = as_obj(spec, "wav")?;
    unknown_keys(o, &["ms", "rate", "channels", "bits"], "wav")?;
    let of = |key: &str, default: u64| opt_u64(o, key).map(|v| v.unwrap_or(default));
    let (rate, channels, bits) = (of("rate", 16_000)?, of("channels", 1)?, of("bits", 16)?);
    let frame = channels * bits / 8;
    let size = of("ms", 1000)? * rate / 1000 * frame;
    let mut wav = Vec::new();
    wav.extend(b"RIFF");
    wav.extend((size as u32 + 36).to_le_bytes());
    wav.extend(b"WAVEfmt \x10\0\0\0\x01\0");
    wav.extend((channels as u16).to_le_bytes());
    wav.extend((rate as u32).to_le_bytes());
    wav.extend(((rate * frame) as u32).to_le_bytes());
    wav.extend((frame as u16).to_le_bytes());
    wav.extend((bits as u16).to_le_bytes());
    wav.extend(b"data");
    wav.extend((size as u32).to_le_bytes());
    wav.resize(wav.len() + size as usize, 0);
    Ok(wav)
}

/// The body of a request and its content type, `""` for none.
fn body_of(o: &Obj) -> Result<(&'static str, Vec<u8>)> {
    if let Some(json) = o.get("json") {
        return Ok(("application/json", json.to_string().into_bytes()));
    }
    if let Some(wav) = o.get("wav") {
        return Ok(("audio/wav", recording(wav)?));
    }
    let text = opt_str(o, "text")?;
    Ok(text.map_or(("", Vec::new()), |t| ("text/plain", t.into_bytes())))
}

/// The client's own headers, and those of the step over them.
fn headers_of(o: &Obj, kind: &str, length: usize) -> Result<Obj> {
    let mut headers = Map::new();
    headers.insert("Host".into(), json!("sandbox"));
    if !kind.is_empty() {
        headers.insert("Content-Type".into(), json!(kind));
        headers.insert("Content-Length".into(), json!(length.to_string()));
    }
    let device = opt_str(o, "as")?.unwrap_or_else(|| "phone".to_string());
    if !device.is_empty() {
        let known = DEVICES.iter().find(|d| d.0 == device);
        let token = known.map_or("no-such-token", |d| d.1);
        headers.insert("Authorization".into(), json!(format!("Bearer {token}")));
    }
    if let Some(more) = o.get("headers") {
        headers.extend(as_obj(more, "headers")?.clone());
    }
    Ok(headers)
}

impl Call {
    /// Read a `phone` step.
    pub fn parse(value: &Value) -> Result<Call> {
        let o = as_obj(value, "phone")?;
        let known = [
            "path", "method", "as", "json", "text", "wav", "headers", "raw", "aside", "drip",
            "crowd",
        ];
        unknown_keys(o, &known, "phone")?;
        let aside = opt_bool(o, "aside")?.unwrap_or(false);
        Ok(Call {
            client: Self::client(o)?,
            aside,
        })
    }

    fn client(o: &Obj) -> Result<Client> {
        if let Some(raw) = opt_str(o, "raw")? {
            return Ok(Client::Request(raw.into_bytes()));
        }
        if let Some(start) = opt_str(o, "drip")? {
            return Ok(Client::Drip(start.into_bytes()));
        }
        if let Some(count) = opt_u64(o, "crowd")? {
            return Ok(Client::Crowd(count as usize));
        }
        let (kind, body) = body_of(o)?;
        let headers = headers_of(o, kind, body.len())?;
        let post = if kind.is_empty() { "GET" } else { "POST" };
        let method = opt_str(o, "method")?.unwrap_or_else(|| post.to_string());
        let path = opt_str(o, "path")?.unwrap_or_else(|| "/v1/ask".to_string());
        let mut head = format!("{method} {path} HTTP/1.1\r\n");
        for (name, value) in &headers {
            if let Some(value) = value.as_str() {
                head.push_str(&format!("{name}: {value}\r\n"));
            }
        }
        let mut bytes = (head + "\r\n").into_bytes();
        bytes.extend(body);
        Ok(Client::Request(bytes))
    }

    /// Send it to `port` and record the answer.
    pub fn send(&self, port: u16, recorder: &Arc<Recorder>, norm: &Normaliser) -> Result<()> {
        let (client, recorder, norm) = (self.client.clone(), Arc::clone(recorder), norm.clone());
        let ask = move || {
            let event = match client {
                Client::Request(bytes) => exchange(port, &bytes).map(|a| shown(&a, &norm)),
                Client::Drip(start) => drip(port, &start),
                Client::Crowd(count) => crowd(port, count, &recorder),
            };
            let event = event.unwrap_or_else(|e| json!({"failed": e.kind().to_string()}));
            recorder.push("phone", event);
        };
        if self.aside {
            std::thread::spawn(ask);
            return Ok(());
        }
        std::thread::spawn(ask)
            .join()
            .map_err(|_| Error::new("the phone client panicked"))
    }
}

/// The whole answer to `bytes`. An endpoint that answers early is still read.
fn exchange(port: u16, bytes: &[u8]) -> std::io::Result<Vec<u8>> {
    let mut stream = TcpStream::connect(("127.0.0.1", port))?;
    stream.set_read_timeout(Some(PATIENCE))?;
    stream.set_write_timeout(Some(PATIENCE))?;
    let sent = stream.write_all(bytes);
    if sent.is_ok() {
        stream.shutdown(Shutdown::Write)?;
    }
    let mut answer = Vec::new();
    stream.read_to_end(&mut answer)?;
    Ok(answer)
}

/// Send `start` and then a byte five times a second, until the endpoint hangs up.
fn drip(port: u16, start: &[u8]) -> std::io::Result<Value> {
    let mut stream = TcpStream::connect(("127.0.0.1", port))?;
    stream.set_read_timeout(Some(Duration::from_millis(200)))?;
    stream.write_all(start)?;
    for _ in 0..100 {
        match stream.read(&mut [0; 64]) {
            Ok(0) => return Ok(json!({"drip": "cut off"})),
            Err(e) if e.kind() == ErrorKind::ConnectionReset => {
                return Ok(json!({"drip": "cut off"}));
            }
            _ => {}
        }
        let _ = stream.write_all(b"a"); // the next read tells whether it is over
    }
    Ok(json!({"drip": "still open after 20 s"}))
}

/// Open `count` connections and record how many are closed at once; they are left two seconds
/// later, which is recorded too.
fn crowd(port: u16, count: usize, recorder: &Arc<Recorder>) -> std::io::Result<Value> {
    let mut open = Vec::new();
    for _ in 0..count {
        let mut stream = TcpStream::connect(("127.0.0.1", port))?;
        stream.set_read_timeout(Some(Duration::from_millis(5)))?;
        let _ = stream.write_all(b"G");
        open.push(stream);
    }
    std::thread::sleep(Duration::from_millis(300));
    let is_closed = |stream: &mut TcpStream| match stream.read(&mut [0; 8]) {
        Ok(n) => n == 0,
        Err(e) => e.kind() == ErrorKind::ConnectionReset,
    };
    let closed = open.iter_mut().map(is_closed).filter(|c| *c).count();
    let recorder = Arc::clone(recorder);
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(2));
        drop(open);
        std::thread::sleep(Duration::from_millis(200));
        recorder.push("phone", json!({"crowd": "left"}));
    });
    Ok(json!({"crowd": count, "closed": closed}))
}

/// The error code of a page the HTTP server itself answers a request with that it cannot read, `None`
/// for any other answer. Python's patch versions frame such a page differently, some without a
/// status line and headers, so only the code is recorded.
fn page_code(answer: &str) -> Option<u64> {
    let page = answer.starts_with("<!DOCTYPE") || answer.contains("Content-Type: text/html");
    let (_, code) = answer.split_once("Error code: ").filter(|_| page)?;
    let digits = code.bytes().take_while(u8::is_ascii_digit).count();
    code[..digits].parse().ok()
}

/// The status, the headers that are the same each time, and the body.
fn shown(answer: &[u8], norm: &Normaliser) -> Value {
    let text = String::from_utf8_lossy(answer);
    if let Some(code) = page_code(&text) {
        return json!({ "page": code });
    }
    let (head, body) = text.split_once("\r\n\r\n").unwrap_or((&text, ""));
    let mut lines = head.split("\r\n");
    let status = lines.next().unwrap_or("").to_string();
    let mut headers = Map::new();
    for (name, value) in lines.filter_map(|l| l.split_once(':')) {
        let name = name.to_ascii_lowercase();
        if !["date", "content-length"].contains(&name.as_str()) {
            headers.insert(name, json!(value.trim()));
        }
    }
    let mut event = json!({"status": status, "headers": headers});
    if let Ok(mut body) = serde_json::from_str::<Value>(body) {
        if body["ms"].is_u64() {
            body["ms"] = json!("<ms>");
        }
        let voice = body["audio"].as_str();
        if voice.is_some_and(|a| a.starts_with("UklGR")) {
            body["audio"] = json!("<wav>");
        }
        event["body"] = norm.deep_text(&body);
    } else if !body.is_empty() {
        event["body"] = json!("<not JSON>");
    }
    event
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_servers_own_page_is_its_code_however_it_is_framed() {
        let page = "<!DOCTYPE HTML>\n<html><p>Error code: 505</p><p>Message: no.</p></html>\n";
        let framed =
            format!("HTTP/1.0 505 no\r\nContent-Type: text/html;charset=utf-8\r\n\r\n{page}");
        let norm = Normaliser::new(Path::new("/sandbox"));
        for answer in [page, &framed] {
            assert_eq!(shown(answer.as_bytes(), &norm), json!({"page": 505}));
        }
        let ours = "HTTP/1.0 400 Bad Request\r\nContent-Type: application/json\r\n\r\n{\"error\": \"Error code: 7\"}";
        let shown = shown(ours.as_bytes(), &norm);
        assert_eq!(shown["status"], "HTTP/1.0 400 Bad Request");
        assert_eq!(shown["body"]["error"], "Error code: 7");
    }
}
