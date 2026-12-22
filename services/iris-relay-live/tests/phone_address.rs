//! The phone endpoint listens on the loopback address and nowhere else, and a port that is taken
//! does not keep the desk relay from running.

mod common;

use std::net::{TcpListener, TcpStream};
use std::time::Duration;

use iris_scenarios::inputs::Inputs;
use iris_scenarios::phone::Endpoint;
use iris_scenarios::recorder::count_matching;
use iris_scenarios::relay::Relay;
use iris_scenarios::sandbox::{Sandbox, Setup};
use serde_json::json;

fn sandbox() -> Sandbox {
    let setup = Setup {
        phone: Some(Endpoint::parse(&json!({})).expect("a phone")),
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
    let sandbox = sandbox();
    let mut relay = start(&sandbox);
    let port = sandbox.phone_port;
    assert!(TcpStream::connect(("127.0.0.1", port)).is_ok());
    // another address of this machine: a wildcard listener would answer there
    assert!(TcpStream::connect(("127.0.0.2", port)).is_err());
    relay.stop().expect("a clean stop");
}

#[test]
fn a_port_that_is_taken_costs_only_the_phone() {
    let sandbox = sandbox();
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
