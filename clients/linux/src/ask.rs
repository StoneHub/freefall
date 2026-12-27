//! The brain's questions on the desktop: one `zenity` window per question,
//! with No as the default button. Only a click on Yes is a yes; closing it,
//! Escape, no answer in time or a failure is a no. The session holds the
//! agent's keys and clicks while it is open, so only the user can answer it.

use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use freefall_client_core::backend::Asker;

/// Longest question shown, in characters.
const MAX_QUESTION: usize = 600;

pub struct ZenityAsker {
    program: PathBuf,
    open: Option<Child>,
}

impl ZenityAsker {
    pub fn new(program: impl Into<PathBuf>) -> Self {
        ZenityAsker {
            program: program.into(),
            open: None,
        }
    }

    /// The installed `zenity`, checked before a run starts: without it every
    /// question would be a no nobody saw.
    pub fn installed() -> Result<Self, String> {
        let asker = ZenityAsker::new("zenity");
        Command::new(&asker.program)
            .arg("--version")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map_err(|err| format!("drive mode shows its questions with zenity, which did not start: {err}"))?;
        Ok(asker)
    }
}

/// The window's arguments. The text is one argument and never read as markup:
/// it can quote what an app shows.
fn arguments(question: &str, wait: Duration) -> Vec<String> {
    let mut text: String = question
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(MAX_QUESTION)
        .collect();
    if question.chars().count() > MAX_QUESTION {
        text.push('…');
    }
    vec![
        "--question".into(),
        "--title=Freefall asks".into(),
        "--no-markup".into(),
        "--default-cancel".into(),
        "--ok-label=Yes, do it".into(),
        "--cancel-label=No".into(),
        "--width=460".into(),
        format!("--timeout={}", wait.as_secs().max(1)),
        format!("--text=Freefall wants to do this and needs your yes:\n\n{text}"),
    ]
}

impl Asker for ZenityAsker {
    fn ask(&mut self, question: &str, wait: Duration) -> Result<(), String> {
        self.close();
        let child = Command::new(&self.program)
            .args(arguments(question, wait))
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|err| format!("{}: {err}", self.program.display()))?;
        self.open = Some(child);
        Ok(())
    }

    fn answer(&mut self) -> Option<bool> {
        let Some(child) = self.open.as_mut() else {
            return Some(false);
        };
        let yes = match child.try_wait() {
            Ok(None) => return None,
            Ok(Some(status)) => status.success(),
            Err(_) => false,
        };
        self.close();
        Some(yes)
    }

    fn close(&mut self) {
        if let Some(mut child) = self.open.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

impl Drop for ZenityAsker {
    fn drop(&mut self) {
        self.close();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_question_is_one_plain_argument_and_no_is_the_default() {
        let args = arguments("type \"<b>hi</b>\"\n--ok-label=No", Duration::from_secs(58));
        assert!(args.contains(&"--no-markup".to_string()) && args.contains(&"--default-cancel".to_string()));
        assert!(args.contains(&"--timeout=58".to_string()));
        let text = args.last().unwrap();
        assert!(text.ends_with("type \"<b>hi</b>\" --ok-label=No"), "{text}");
        let long = arguments(&"x".repeat(5000), Duration::ZERO);
        assert!(long.last().unwrap().chars().count() < 700 && long.contains(&"--timeout=1".to_string()));
    }

    #[cfg(unix)]
    #[test]
    fn only_a_yes_is_a_yes_and_closing_ends_the_window() {
        use std::os::unix::fs::PermissionsExt;
        let d = std::env::temp_dir().join(format!("freefall-ask-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        let program = |name: &str, body: &str| {
            let p = d.join(name);
            std::fs::write(&p, format!("#!/bin/sh\n{body}\n")).unwrap();
            std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o755)).unwrap();
            p
        };
        let answer = |p: PathBuf| {
            let mut a = ZenityAsker::new(p);
            a.ask("click Send", Duration::from_secs(5)).unwrap();
            for _ in 0..500 {
                if let Some(yes) = a.answer() {
                    return yes;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            panic!("no answer");
        };
        assert!(answer(program("yes", "exit 0")));
        // No or closed (1), out of time (5), killed or crashed.
        for (i, code) in ["exit 1", "exit 5", "kill -9 $$"].iter().enumerate() {
            assert!(!answer(program(&format!("no{i}"), code)), "{code}");
        }
        let mut a = ZenityAsker::new(program("open", "exec sleep 30"));
        a.ask("click Send", Duration::from_secs(5)).unwrap();
        assert_eq!(a.answer(), None, "still open");
        a.close();
        assert_eq!(a.answer(), Some(false));
        assert!(
            ZenityAsker::new(d.join("missing"))
                .ask("x", Duration::from_secs(1))
                .is_err()
        );
        std::fs::remove_dir_all(&d).unwrap();
    }
}
