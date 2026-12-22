//! The desk speaker turned silent, at risk of it, or audible again. Read only.

use crate::core::{Notice, State};
use crate::deps::Deps;
use iris_host::speaker::State as Verdict;
use serde_json::Value;

pub(super) fn collect(deps: &dyn Deps, state: &mut State) -> Vec<Notice> {
    let st = state.section("speaker");
    let found = deps.speaker();
    if found.state == Verdict::Unknown {
        return Vec::new();
    }
    let (silent, risk) = (found.state == Verdict::Silent, found.state == Verdict::Risk);
    let was_silent = st.get("silent") == Some(&Value::Bool(true));
    let was_risk = st.get("risk").is_some_and(iris_pyjson::truthy);
    st.insert("silent".into(), silent.into());
    st.insert("risk".into(), risk.into());
    let mut notices = Vec::new();
    if silent && !was_silent {
        let text = format!("Speaker silent: {}", found.text);
        notices.push(Notice::keyed("speaker", text, "silent"));
    } else if was_silent && !silent {
        let text = "Speaker audible again.".to_owned();
        notices.push(Notice::keyed("speaker", text, "audible"));
    }
    if risk && !was_risk {
        let text = format!("Speaker at risk of going silent: {}", found.text);
        notices.push(Notice::keyed("speaker", text, "risk"));
    }
    notices
}
