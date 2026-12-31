//! The OS seams. Each client implements these for its platform; `fakes`
//! implements them for tests on any OS.

use std::time::Duration;

use crate::plan::PlannedEvent;
use crate::privacy::{AxNode, CapturePlan, ProcessProbe, TargetBinding, WindowInfo};
use crate::protocol::{AxElement, DisplayInfo, Mode};

/// One encoded frame.
#[derive(Debug, Clone)]
pub struct Frame {
    pub jpeg: Vec<u8>,
    pub width: u32,
    pub height: u32,
    /// The process the pixels came from: Some(binding) for a Private-mode
    /// frame built only from that process's windows, None for full screen.
    pub owner: Option<TargetBinding>,
}

/// The app in front of a shared whole screen: where the keys go in Drive.
#[derive(Debug, Clone, PartialEq)]
pub struct Front {
    pub binding: TargetBinding,
    /// Shown to the model with the app's element table.
    pub name: String,
    /// Every shown top-level window, front to back, in global points; true
    /// for this app's own. A place under another app's window is no target.
    pub windows: Vec<([f64; 4], bool)>,
    /// A password manager (`privacy::is_password_manager`): its window is
    /// blacked out in the picture, and nothing of it is read or named.
    pub vault: bool,
}

pub trait Capture {
    /// Re-read the display layout before bounds are used for a frame
    /// (#748). Default: no-op for backends that already read live
    /// coordinates (X11) or cannot change (portal snapshots). The session
    /// calls this at the top of every capture cycle.
    fn refresh(&mut self) {}
    fn displays(&self) -> Vec<DisplayInfo>;
    /// `[x, y, w, h]` of a display in global points.
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]>;
    /// Top-level windows with their owning process (for Private mode).
    fn windows(&self) -> Vec<WindowInfo>;
    /// On-screen windows of password managers (`privacy::is_password_manager`),
    /// `[x, y, w, h]` in global points: `grab` blacks them out when the plan
    /// lists them. Default: none, for a backend that cannot list windows
    /// (the Wayland portal hands over finished frames).
    fn password_manager_windows(&self) -> Vec<[f64; 4]> {
        Vec::new()
    }
    /// Private mode: password manager windows when only `target_pid`'s own
    /// windows can cover its vaults. Default: same as `password_manager_windows`.
    fn password_manager_windows_for(&self, _target_pid: Option<u32>) -> Vec<[f64; 4]> {
        self.password_manager_windows()
    }
    /// Capture what `plan` allows: its region, masked to `plan.keep` when set,
    /// with `plan.hide` blacked out (`privacy::black_out`) before encoding.
    /// Windows: Windows.Graphics.Capture (per window in Private mode).
    /// Linux: X11 per-window capture, or the ScreenCast portal on Wayland.
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String>;
    /// The app in front, read now. Default: None, for a backend that cannot
    /// tell; a Drive session then sends no element table, so every click asks.
    fn front(&self) -> Option<Front> {
        None
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum AxAction {
    Press,
    Focus,
    Insert(String),
}

pub trait Accessibility {
    /// The bound target's accessibility tree, rects in pixels of the frame
    /// that shows `region` at `frame` size. Reads only that process.
    /// Windows: UI Automation. Linux: AT-SPI.
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String>;
    /// Act on an element without the pointer (invoke, focus, set value).
    /// Returns the `observed.via` value: ax-press, ax-focus, ax-insert, ax-value.
    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String>;
}

/// What a typed text line's read-back told (`observed.verified`, public #3454).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TypedCheck {
    /// A fresh read of the target control shows the typed text.
    Verified,
    /// The text went out, but nothing showed that it arrived; the reason is
    /// `observed.unverified` (a short code, never field or typed text).
    Unverified(&'static str),
}

pub trait Input {
    /// `input_backend` in session.create.
    fn name(&self) -> &'static str;
    /// The read-back of the text the last `post` typed: `None` when it typed
    /// none, when the target is a password field (never read), or when this
    /// backend does not read typed text back. Taken once per post.
    fn take_typed_check(&mut self) -> Option<TypedCheck> {
        None
    }
    /// Post events. Background mode delivers to `target` only (no pointer
    /// takeover); drive mode posts system input. Returns `observed.via`.
    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String>;
    /// Keys and buttons the agent holds down now (`plan::Held::names`). A
    /// backend that posts system input tracks them, leaves them out of its
    /// "user holds a modifier" check, and lets go of them in `release_all`.
    fn held(&self) -> Vec<String> {
        Vec::new()
    }
    /// Let go of everything the agent holds; returns what was released. The
    /// session calls it on Esc twice, user takeover, a failed post, `release
    /// all` and exit. A backend whose post fails part way through also
    /// releases before returning the error.
    fn release_all(&mut self) -> Result<Vec<String>, String> {
        Ok(Vec::new())
    }
    /// Let go as a stop does (Esc twice, takeover, a failed post, exit): a
    /// held mouse button first goes back to where it went down
    /// (`Held::let_go_events`), so the control it was dragged onto does not
    /// fire. Backends that hold a button override it.
    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_all()
    }
    /// Frame `seq` went out in full-screen Drive mode, where pointer input
    /// goes to whatever window is under the point. A backend that checks
    /// pointer lines against their frame (`check_frame`) remembers the
    /// windows and controls on screen now; it may forget frames before
    /// `oldest_kept`, which the session no longer maps.
    fn frame_sent(&mut self, _seq: u32, _oldest_kept: u32) {}
    /// Full-screen Drive mode, before a pointer line planned on frame `seq`
    /// is posted: `Err("stale_target")` when the window or control under one
    /// of its points is not the one that was there when `seq` went out, or
    /// when that is unknown. Nothing is posted then; the brain waits for a
    /// newer frame and plans again. Default: no check.
    fn check_frame(&mut self, _seq: u32, _events: &[PlannedEvent]) -> Result<(), String> {
        Ok(())
    }
}

/// Puts the brain's question to the user, in a Drive session on a desktop
/// someone looks at. Nothing the agent does may answer it: the session holds
/// its queue while a question is open.
pub trait Asker {
    /// Show `question`; without an answer after `wait` it closes itself (a no).
    fn ask(&mut self, question: &str, wait: Duration) -> Result<(), String>;
    /// The answer, once there is one. Closed, timed out or failed is a no.
    fn answer(&mut self) -> Option<bool>;
    /// Take the question off the screen.
    fn close(&mut self);
}

/// What `open "..."` opened.
#[derive(Debug, Clone, PartialEq)]
pub struct Opened {
    /// `observed.open`: "app" or "url".
    pub kind: &'static str,
    pub name: String,
}

/// Opens (or brings forward) an installed app, or a web link.
pub trait Opener {
    fn open(&mut self, target: &str) -> Result<Opened, String>;
}

/// Every OS seam a client needs, boxed so the session is OS-neutral.
pub struct Backends {
    pub capture: Box<dyn Capture>,
    pub ax: Box<dyn Accessibility>,
    pub input: Box<dyn Input>,
    pub probe: Box<dyn ProcessProbe>,
}
