//! The model request's time limit, applied as Python applies it: to each send and each read on
//! the socket, not to the whole answer. An answer that keeps arriving is never cut off.
//!
//! ureq's own limits cover a whole phase, so the transport is wrapped to replace them. The
//! traits are ureq's `unversioned` ones: a ureq upgrade may change them.

use std::time::Duration;

use ureq::unversioned::transport::{
    time, Buffers, ConnectionDetails, Connector, NextTimeout, Transport,
};

/// Chained after ureq's connector. `None` leaves ureq's limits as they are.
#[derive(Debug, Clone, Copy)]
pub struct PerOperation(pub Option<Duration>);

#[derive(Debug)]
pub struct Limited {
    inner: Box<dyn Transport>,
    limit: PerOperation,
}

impl PerOperation {
    fn of(self, mut timeout: NextTimeout) -> NextTimeout {
        if let Some(limit) = self.0 {
            timeout.after = time::Duration::Exact(limit);
        }
        timeout
    }
}

impl Connector<Box<dyn Transport>> for PerOperation {
    type Out = Limited;

    fn connect(
        &self,
        _details: &ConnectionDetails,
        chained: Option<Box<dyn Transport>>,
    ) -> Result<Option<Limited>, ureq::Error> {
        Ok(chained.map(|inner| Limited {
            inner,
            limit: *self,
        }))
    }
}

impl Transport for Limited {
    fn buffers(&mut self) -> &mut dyn Buffers {
        self.inner.buffers()
    }

    fn transmit_output(&mut self, amount: usize, timeout: NextTimeout) -> Result<(), ureq::Error> {
        self.inner.transmit_output(amount, self.limit.of(timeout))
    }

    fn await_input(&mut self, timeout: NextTimeout) -> Result<bool, ureq::Error> {
        self.inner.await_input(self.limit.of(timeout))
    }

    fn is_open(&mut self) -> bool {
        self.inner.is_open()
    }

    fn is_tls(&self) -> bool {
        self.inner.is_tls()
    }
}
