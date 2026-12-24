//! A recording that arrives while the recogniser is unloaded loads it during the upload: the
//! recogniser is started when the headers are in, before the last byte of the recording is.

mod common;

use std::io::{Read, Write};
use std::net::TcpStream;
use std::time::Duration;

use iris_scenarios::phone::Endpoint;
use iris_scenarios::recorder::count_matching;
use iris_scenarios::relay::Relay;
use iris_scenarios::sandbox::{Sandbox, Setup};
use serde_json::json;

const UNIT: &str = "[Service]\nExecStart=/bin/sh -c 'exec /x/iris-listen /m/kws /m/k.txt /m/ear'\n";
const TIMEOUT: Duration = Duration::from_secs(10);

/// The head of a request that sends `length` bytes of audio with the token `token`.
fn head(token: &str, length: usize) -> String {
    format!(
        "POST /v1/ask?audio=0 HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\n\
         Content-Type: audio/wav\r\nContent-Length: {length}\r\n\r\n"
    )
}

#[test]
fn the_recogniser_loads_while_the_recording_uploads() {
    let endpoint = json!({"hears": ["TEXT what day is it"], "no_devices": true});
    let setup = Setup {
        phone: Some(Endpoint::parse(&endpoint).expect("a phone")),
        ..Setup::default()
    };
    let sandbox = Sandbox::new(&setup, &common::shim()).expect("a sandbox");
    let (paths, port) = (&sandbox.paths, sandbox.phone_port);
    std::fs::write(paths.data.join("iris-listen.service"), UNIT).expect("the unit");
    let (command, recorder) = (common::relay(), &sandbox.recorder);
    let relay = Relay::start(
        &command,
        sandbox.env(),
        &paths.home,
        recorder,
        &sandbox.norm,
    );
    let mut relay = relay.expect("the relay starts");

    // with no device at the start nothing is loaded; the device comes later
    let hash = ring::digest::digest(&ring::digest::SHA256, b"a-token");
    let hash: String = hash.as_ref().iter().map(|b| format!("{b:02x}")).collect();
    let tokens = paths.home.join(".config/iris/phone-tokens");
    std::fs::create_dir_all(tokens.parent().expect("a folder")).expect("the folder");
    std::fs::write(&tokens, format!("{hash} phone\n")).expect("the tokens");

    let started = |events: &[_]| count_matching(events, "cmd", "--transcribe") == 1;
    let connect = || {
        let stream = TcpStream::connect(("127.0.0.1", port)).expect("the endpoint");
        stream.set_read_timeout(Some(TIMEOUT)).expect("a timeout");
        stream
    };
    let mut answer = String::new();
    let mut stranger = connect();
    stranger
        .write_all(head("no-token", 0).as_bytes())
        .expect("sent");
    stranger.read_to_string(&mut answer).expect("an answer");
    assert!(answer.starts_with("HTTP/1.0 401"), "{answer}");
    assert!(!started(&recorder.events()), "a stranger loaded it");

    let wav = wav(&[0; 3200]);
    let mut client = connect();
    client
        .write_all(head("a-token", wav.len()).as_bytes())
        .expect("sent");
    client.write_all(&wav[..100]).expect("sent");
    assert!(
        recorder.wait_for(TIMEOUT, started),
        "nothing loads during the upload"
    );
    client.write_all(&wav[100..]).expect("sent");
    answer.clear();
    client.read_to_string(&mut answer).expect("an answer");
    assert!(answer.starts_with("HTTP/1.0 200"), "{answer}");
    assert!(answer.contains("what day is it"), "{answer}");
    assert!(started(&recorder.events()), "it was started more than once");
    relay.stop().expect("a clean stop");
}

/// `pcm` as a 16 kHz mono 16-bit WAV.
fn wav(pcm: &[u8]) -> Vec<u8> {
    let long = |n: usize| (n as u32).to_le_bytes();
    let mut out = b"RIFF".to_vec();
    out.extend(long(36 + pcm.len()));
    out.extend(b"WAVEfmt \x10\0\0\0\x01\0\x01\0");
    out.extend(long(16_000));
    out.extend(long(32_000));
    out.extend(b"\x02\0\x10\0data");
    out.extend(long(pcm.len()));
    out.extend(pcm);
    out
}
