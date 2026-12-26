//! The phone endpoint listens on the loopback address and nowhere else, and a port that is taken
//! does not keep the desk relay from running. With `IRIS_PHONE_IDLE_S`, a recording that arrives
//! while the recogniser is unloaded loads it during the upload.

mod common;

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::time::Duration;

use iris_scenarios::inputs::Inputs;
use iris_scenarios::phone::Endpoint;
use iris_scenarios::recorder::count_matching;
use iris_scenarios::relay::Relay;
use iris_scenarios::sandbox::{Sandbox, Setup};
use serde_json::json;

/// A listener unit that names a model.
const UNIT: &str = "[Service]\nExecStart=/bin/sh -c 'exec /x/iris-listen /m/kws /m/k.txt /m/ear'\n";
const TIMEOUT: Duration = Duration::from_secs(10);

fn sandbox(endpoint: &serde_json::Value) -> Sandbox {
    let setup = Setup {
        env: vec![("IRIS_PHONE_IDLE_S".to_string(), "600".to_string())],
        phone: Some(Endpoint::parse(endpoint).expect("a phone")),
        ..Setup::default()
    };
    Sandbox::new(&setup, &common::shim()).expect("a sandbox")
}

fn start(sandbox: &Sandbox) -> Relay {
    let (command, home) = (common::relay(), &sandbox.paths.home);
    Relay::start(
        &command,
        sandbox.env(),
        home,
        &sandbox.recorder,
        &sandbox.norm,
    )
    .expect("the relay starts")
}

#[test]
fn only_the_loopback_address_answers() {
    let sandbox = sandbox(&json!({}));
    let mut relay = start(&sandbox);
    let port = sandbox.phone_port;
    assert!(TcpStream::connect(("127.0.0.1", port)).is_ok());
    // another address of this machine: a wildcard listener would answer there
    assert!(TcpStream::connect(("127.0.0.2", port)).is_err());
    relay.stop().expect("a clean stop");
}

#[test]
fn a_port_that_is_taken_costs_only_the_phone() {
    let sandbox = sandbox(&json!({}));
    let _taken = TcpListener::bind(("127.0.0.1", sandbox.phone_port)).expect("the port");
    let mut relay = start(&sandbox);
    let inputs = Inputs::new(&sandbox.paths.spool, &sandbox.paths.data);
    let lamp = json!({"text": "lamp on", "origin": "wake"});
    inputs.drop_session(&lamp, None, true).expect("drop");
    let lit = |events: &[_]| count_matching(events, "cmd", "iris-lamp") == 1;
    assert!(sandbox.recorder.wait_for(Duration::from_secs(5), lit));
    let events = sandbox.recorder.events();
    assert_eq!(
        count_matching(&events, "journal", "phone endpoint cannot listen"),
        1
    );
    relay.stop().expect("a clean stop");
}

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
    let sandbox = sandbox(&endpoint);
    let (paths, port) = (&sandbox.paths, sandbox.phone_port);
    std::fs::write(paths.data.join("iris-listen.service"), UNIT).expect("the unit");
    let recorder = &sandbox.recorder;
    let mut relay = start(&sandbox);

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
