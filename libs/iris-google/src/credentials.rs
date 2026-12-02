//! The credentials of one account and one kind of token, as an [`Auth`] for the MCP client.
//!
//! The token is loaded (and its scopes checked) when the value is made. The access token is
//! renewed when less than two minutes of it are left, and again when a server answers 401; each
//! renewal checks the scopes the reply names, stores the new token with mode 0600, and keeps the
//! old refresh token when Google sends no new one. The OAuth client file is read only when a
//! renewal is needed.

use crate::config::Config;
use crate::error::Error;
use crate::http::Http;
use crate::mcp::Auth;
use crate::oauth;
use crate::scope::TokenKind;
use crate::secret::Secret;
use crate::store::{Account, ClientSecret, Token};
use crate::time::now_unix;

/// How many seconds before expiry the access token is renewed.
const REFRESH_MARGIN_SECONDS: u64 = 120;

/// An account's token of one kind, ready to use.
#[derive(Debug)]
pub struct Credentials {
    account: Account,
    kind: TokenKind,
    config: Config,
    token: Token,
    client: Option<ClientSecret>,
}

impl Credentials {
    /// Load the `kind` token of `account`. Refused when the file is missing, open to others,
    /// malformed, or carries scopes its kind may not hold.
    pub fn load(account: Account, kind: TokenKind, config: Config) -> Result<Credentials, Error> {
        let token = Token::load(&account, kind)?;
        Ok(Credentials {
            account,
            kind,
            config,
            token,
            client: None,
        })
    }

    /// The account.
    pub fn account(&self) -> &Account {
        &self.account
    }

    /// The token as loaded or last renewed (its secrets print as redacted).
    pub fn token(&self) -> &Token {
        &self.token
    }

    fn renew(&mut self) -> Result<(), Error> {
        if self.client.is_none() {
            self.client = Some(ClientSecret::load(&self.account)?);
        }
        let Some(client) = &self.client else {
            return Err(Error::Protocol("no OAuth client".to_owned()));
        };
        let http = Http::new(&self.config)?;
        let renewed = oauth::refresh(&self.token, self.kind, client, &http, &self.config)?;
        renewed.save(&self.account, self.kind)?;
        self.token = renewed;
        Ok(())
    }
}

impl Auth for Credentials {
    fn kind(&self) -> TokenKind {
        self.kind
    }

    fn scope(&self) -> &str {
        &self.token.scope
    }

    fn access_token(&mut self) -> Result<Secret, Error> {
        if !self.token.fresh_for(now_unix(), REFRESH_MARGIN_SECONDS) {
            self.renew()?;
        }
        Ok(self.token.access_token.clone())
    }

    fn refresh(&mut self) -> Result<(), Error> {
        self.renew()
    }
}
