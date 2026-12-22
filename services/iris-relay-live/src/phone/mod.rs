//! The endpoint for the phone and watch app: a small HTTP server on the loopback address, behind
//! `tailscale serve`. A request with a device token is a recording or a text; it is answered by
//! the relay's own commands, the fast tier or Hermes, over HTTP instead of the desk speaker. What
//! it does for a client is in `docs/voice/phone.md`; the `iris-phone` command that manages the
//! tokens belongs to the Python relay and serves both.
//!
//! No transcript, reply, recording or token is ever logged, and no recording is written to disk.

mod brain;
mod ear;
mod server;
mod tokens;
mod unit;
mod wav;

use std::net::{Ipv4Addr, TcpListener};
use std::sync::Arc;

use crate::clock::{log, spawn};
use crate::config::PhonePort;
use crate::relay::Relay;

/// The only address the endpoint listens on: no setting widens it.
const BIND: Ipv4Addr = Ipv4Addr::LOCALHOST;

/// Serve the endpoint for `relay` unless it is off. The desk relay runs on whatever happens here.
pub fn start(relay: &Arc<Relay>) {
    let config = &relay.shared.config.phone;
    let port = match config.port {
        PhonePort::At(port) => port,
        PhonePort::Off => return log("phone endpoint off"),
        PhonePort::Bad => {
            return log("phone endpoint off (IRIS_PHONE_PORT is not a port number)");
        }
    };
    let phone = Arc::new(server::Phone::new(Arc::clone(relay)));
    if !phone.ear.is_configured() {
        log("phone: no recogniser settings, speech to text is off (text requests work)");
    }
    let listener = match TcpListener::bind((BIND, port)) {
        Ok(listener) => listener,
        Err(e) => {
            return log(&format!(
                "phone endpoint cannot listen on {BIND}:{port}: {e}"
            ))
        }
    };
    log(&format!("phone endpoint on {BIND}:{port}"));
    if phone.tokens.any() {
        let phone = Arc::clone(&phone);
        spawn("phone ear", move || {
            if let Err(why) = phone.ear.warm() {
                log(&format!(
                    "phone: transcriber did not start, retrying on the first request: {why}"
                ));
            }
        });
    }
    spawn("phone", move || server::serve(&listener, &phone));
}
