//! Background mode for raw lines (click X Y, type, press): window messages
//! posted to the bound target only, pure. The user's pointer never moves and
//! nothing goes to the foreground app: each message is posted to a window
//! the real backend has checked belongs to the target instance (the window
//! under the point for mouse messages, the target's focused window for keys).
//!
//! Element lines (press #N, type #N, focus #N) do not come here: they go
//! through UI Automation patterns ([`crate::uia`]), which is the preferred
//! path. Posted messages do not change the keyboard state, so shortcuts with
//! modifiers (ctrl+s) are refused here: they need drive mode.

use freefall_client_core::backend::TypedCheck;
use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;

use crate::keys::{self, Vk};
use crate::uia::control;

/// Longest field or document read back through UI Automation after background
/// typing (public #1155). Larger documents skip readback rather than copying megabytes
/// across COM or false-failing past the truncation point.
pub const MAX_READBACK_CHARS: usize = 65_536;
/// How long background typing waits for the target control's UIA text to
/// change after posting messages, and the poll step within that window. A
/// delivered line returns at its first change, so only a dropped one waits
/// all of it; long enough for a busy UI thread to work through its queue.
pub const READBACK_WAIT_MS: u64 = 1_000;
pub const READBACK_STEP_MS: u64 = 25;
/// After the control's thread answered, how much longer the text may take.
pub const READBACK_SETTLE_MS: u64 = 300;
/// How long `settle` waits for the control's thread to answer.
pub const SETTLE_TIMEOUT_MS: u32 = 2_000;

pub const WM_KEYDOWN: u32 = 0x0100;
pub const WM_KEYUP: u32 = 0x0101;
pub const WM_CHAR: u32 = 0x0102;
pub const EM_REPLACESEL: u32 = 0x00C2;
pub const WM_LBUTTONDOWN: u32 = 0x0201;
pub const WM_LBUTTONUP: u32 = 0x0202;
pub const WM_RBUTTONDOWN: u32 = 0x0204;
pub const WM_RBUTTONUP: u32 = 0x0205;
pub const WM_MBUTTONDOWN: u32 = 0x0207;
pub const WM_MBUTTONUP: u32 = 0x0208;
pub const WM_MOUSEWHEEL: u32 = 0x020A;
pub const WM_MOUSEHWHEEL: u32 = 0x020E;
pub const MK_LBUTTON: usize = 0x0001;
pub const MK_RBUTTON: usize = 0x0002;
pub const MK_MBUTTON: usize = 0x0010;

/// One message to post. Mouse messages carry the global point; the backend
/// finds the window under it, checks its owner and converts to client
/// coordinates (wheel messages keep screen coordinates, as Windows does).
#[derive(Debug, Clone, PartialEq)]
pub enum Msg {
    Mouse { msg: u32, x: f64, y: f64, wparam: usize },
    Wheel { msg: u32, x: f64, y: f64, delta: i16 },
    Key { msg: u32, vk: u16 },
    Char { unit: u16 },
    Sleep { ms: u64 },
}

fn button_msgs(b: Button) -> (u32, u32, usize) {
    match b {
        Button::Left => (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON),
        Button::Right => (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON),
        Button::Middle => (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON),
    }
}

const MODIFIER_NAMES: [&str; 15] = [
    "cmd",
    "win",
    "rightcmd",
    "rightwin",
    "shift",
    "rightshift",
    "control",
    "ctrl",
    "rightcontrol",
    "rightctrl",
    "option",
    "alt",
    "rightoption",
    "rightalt",
    "fn",
];

/// The messages for planned events. Mouse events need a point first (every
/// planned click starts with a move); modifier keys are refused.
pub fn messages(events: &[PlannedEvent]) -> Result<Vec<Msg>, String> {
    let mut out = Vec::new();
    let mut at: Option<(f64, f64)> = None;
    let mut buttons = 0usize;
    for e in events {
        match e {
            PlannedEvent::MouseMove { x, y } => at = Some((*x, *y)),
            PlannedEvent::MouseDown { button } | PlannedEvent::MouseUp { button } => {
                let (x, y) = at.ok_or("bad_command: no point for the click")?;
                let (down, up, mk) = button_msgs(*button);
                let msg = if matches!(e, PlannedEvent::MouseDown { .. }) {
                    buttons |= mk;
                    down
                } else {
                    buttons &= !mk;
                    up
                };
                out.push(Msg::Mouse {
                    msg,
                    x,
                    y,
                    wparam: buttons,
                });
            }
            PlannedEvent::Scroll { dx, dy } => {
                let (x, y) = at.ok_or("bad_command: no point for the scroll")?;
                // Same units and signs as drive mode's SendInput records (keys::records).
                let (Some(up), Some(left)) = (keys::wheel_units(*dy), keys::wheel_units(*dx)) else {
                    return Err("scroll distance exceeds the Windows wheel range".into());
                };
                // i16::MIN has no positive twin: refused like any distance out of range.
                let right = left
                    .checked_neg()
                    .ok_or("scroll distance exceeds the Windows wheel range")?;
                for (msg, delta) in [(WM_MOUSEWHEEL, up), (WM_MOUSEHWHEEL, right)] {
                    if delta != 0 {
                        out.push(Msg::Wheel { msg, x, y, delta });
                    }
                }
            }
            PlannedEvent::KeyDown { key } | PlannedEvent::KeyUp { key } => {
                if MODIFIER_NAMES.contains(&key.to_ascii_lowercase().as_str()) {
                    return Err("bad_command: shortcuts with modifiers need drive mode on Windows".into());
                }
                let vk = match keys::virtual_key(key)? {
                    Vk::Code(vk) => vk,
                    Vk::NeedsLayout(c) => {
                        // A punctuation key in background: its character, typed.
                        if matches!(e, PlannedEvent::KeyDown { .. }) {
                            out.extend(
                                keys::utf16_units(&c.to_string())
                                    .into_iter()
                                    .map(|unit| Msg::Char { unit }),
                            );
                        }
                        continue;
                    }
                };
                let msg = if matches!(e, PlannedEvent::KeyDown { .. }) {
                    WM_KEYDOWN
                } else {
                    WM_KEYUP
                };
                out.push(Msg::Key { msg, vk });
            }
            PlannedEvent::Unicode { text } => {
                for piece in keys::typed(text) {
                    match piece {
                        keys::Typed::Key(vk) => {
                            out.push(Msg::Key { msg: WM_KEYDOWN, vk });
                            out.push(Msg::Key { msg: WM_KEYUP, vk });
                        }
                        keys::Typed::Unit(unit) => out.push(Msg::Char { unit }),
                    }
                }
            }
            PlannedEvent::Sleep { ms } => out.push(Msg::Sleep { ms: *ms }),
        }
    }
    Ok(out)
}

/// lParam of a WM_KEYDOWN or WM_KEYUP: repeat count 1, the scan code, and
/// for key up the previous-state and transition bits.
pub fn key_lparam(msg: u32, scan: u32, extended: bool) -> isize {
    let mut l = 1u32 | ((scan & 0xFF) << 16);
    if extended {
        l |= 1 << 24;
    }
    if msg == WM_KEYUP {
        l |= (1 << 30) | (1 << 31);
    }
    l as i32 as isize
}

/// lParam with a point: x in the low word, y in the high word, both signed.
pub fn point_lparam(x: i32, y: i32) -> isize {
    (((y as u16 as u32) << 16) | (x as u16 as u32)) as i32 as isize
}

/// The target control's text before background typing (public #1155), read only when
/// UI Automation exposes a non-password text control.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FieldSnapshot {
    pub text: String,
    /// Selected text before typing when UIA TextPattern reports one selection
    /// range (`Some("")` = caret with no selection, `None` = unknown, as on
    /// ValuePattern-only controls).
    pub selection: Option<String>,
}

/// Control types whose text can be read back to verify background typing:
/// plain edits, editable combo boxes and documents (such as Windows 11 Notepad).
pub fn reads_back_control(control_type: i32) -> bool {
    matches!(control_type, control::EDIT | control::COMBO_BOX | control::DOCUMENT)
}

/// True when the planned batch contains any non-empty `Unicode` text typing.
pub fn has_unicode_text(events: &[PlannedEvent]) -> bool {
    events
        .iter()
        .any(|e| matches!(e, PlannedEvent::Unicode { text } if !text.is_empty()))
}

/// The literal text a background typing batch is expected to insert when
/// readback applies, or `None` to skip verification. Skips mixed pointer/key
/// batches (which can move focus or edit selection), control characters
/// (`\n`, `\r`, `\t`, etc. can submit a form or move focus), and strings past
/// `MAX_READBACK_CHARS`.
pub fn readback_target(events: &[PlannedEvent]) -> Option<String> {
    let mut expected = String::new();
    for e in events {
        match e {
            PlannedEvent::Unicode { text } => expected.push_str(text),
            PlannedEvent::Sleep { .. } => {}
            _ => return None,
        }
    }
    if expected.is_empty() || expected.chars().any(char::is_control) || expected.chars().count() > MAX_READBACK_CHARS {
        return None;
    }
    Some(expected)
}

pub fn normalize_newlines(s: &str) -> String {
    s.replace("\r\n", "\n").replace('\r', "\n")
}

/// Strip at most one trailing `\r` (RichEdit's end-of-document mark) and
/// normalize line endings for read-back comparison only. The text written to
/// a control is never modified by this helper.
fn readback_compare(s: &str) -> String {
    normalize_newlines(s.strip_suffix('\r').unwrap_or(s))
}

/// True when `after` is `before` with one occurrence of `selected` replaced
/// by `typed` (or `typed` inserted at one character boundary when `selected`
/// is empty). Steps only on UTF-8 character boundaries.
fn replaced_selection(before: &str, selected: &str, typed: &str, after: &str) -> bool {
    if after.len().checked_add(selected.len()) != before.len().checked_add(typed.len()) {
        return false;
    }
    let prefix = before
        .chars()
        .zip(after.chars())
        .take_while(|(a, b)| a == b)
        .map(|(a, _)| a.len_utf8())
        .sum::<usize>();
    let mut k = 0;
    loop {
        if before[k..].starts_with(selected)
            && after[k..].starts_with(typed)
            && before[k + selected.len()..] == after[k + typed.len()..]
        {
            return true;
        }
        if k == prefix {
            return false;
        }
        k += before[k..].chars().next().map_or(0, char::len_utf8);
    }
}

/// True when the batch is a `click` or `double` line: one move, then one or
/// more presses and releases of the same button with nothing in between. Only
/// these set the last clicked window, as the core sets `clicked` only for
/// them; a drag, a held button or a scroll leaves it as it was (public #1155
/// review: a drag or hold that went down on a password box must not make it
/// the key target).
pub fn is_click_batch(events: &[PlannedEvent]) -> bool {
    let [PlannedEvent::MouseMove { .. }, rest @ ..] = events else {
        return false;
    };
    let Some(PlannedEvent::MouseDown { button }) = rest.first() else {
        return false;
    };
    rest.len() % 2 == 0
        && rest.chunks(2).all(|pair| {
            matches!(pair, [PlannedEvent::MouseDown { button: d }, PlannedEvent::MouseUp { button: u }]
                if d == button && u == button)
        })
}

/// Whether the field still shows exactly what it showed before typing, which
/// a delivered line could also leave: the typed text replaced a selection of
/// the same text, or (selection unknown) the field already held it.
fn unchanged_is_plausible(before: &FieldSnapshot, expected: &str) -> bool {
    let expected = normalize_newlines(expected);
    match before.selection.as_deref() {
        Some(sel) => normalize_newlines(sel) == expected,
        None => normalize_newlines(&before.text).contains(&expected),
    }
}

/// `observed.unverified` codes: why a typed line that went out could not be
/// shown to have arrived (public #3454). Short codes, never field or typed text.
pub mod unverified {
    /// The control could not be read after typing (it went away, UIA failed).
    pub const READ_FAILED: &str = "read_failed";
    /// The control's UI thread did not answer, so its text could not settle.
    pub const UI_THREAD_BUSY: &str = "ui_thread_busy";
    /// The field already showed the typed text, so its unchanged text proves nothing.
    pub const UNCHANGED: &str = "unchanged";
    /// The text changed, but does not show what was typed (autocorrect, a length limit).
    pub const TEXT_DIFFERS: &str = "text_differs";
    /// The key target is no text control UIA can read (Edit, editable combo box, document).
    pub const NOT_A_TEXT_CONTROL: &str = "not_a_text_control";
    /// No UI Automation in this client, so nothing can be read back.
    pub const NO_UIA: &str = "no_uia";
    /// UIA names another process (or a restarted one) for the key target.
    pub const OTHER_PROCESS: &str = "other_process";
}

/// Why a read-back cannot start on a password field: it is never read, and
/// its line keeps no check (`observed` stays as before).
pub const PASSWORD: &str = "password";

/// Why the key target cannot be read back (`None`: it can): a password
/// field, or no text control UIA reads.
pub fn readback_refusal(control_type: i32, is_protected_field: bool) -> Option<&'static str> {
    if is_protected_field {
        Some(PASSWORD)
    } else if !reads_back_control(control_type) {
        Some(unverified::NOT_A_TEXT_CONTROL)
    } else {
        None
    }
}

/// The check of a typed line whose read-back could not start for `why`:
/// none for a password field (as before), unverified for anything else.
pub fn check_without_readback(why: &'static str) -> Option<TypedCheck> {
    (why != PASSWORD).then_some(TypedCheck::Unverified(why))
}

/// The error of a typed line whose control still shows its old text after
/// the wait and the settle (`verify_typed`): nothing arrived.
pub const NOT_DELIVERED: &str =
    "type_not_delivered: the target control's text did not change; look at a new screenshot before typing it again";

/// Whether a plain text line that posted and did not arrive (`NOT_DELIVERED`)
/// is written once more through a non-activating `EM_REPLACESEL` message on
/// that same control (public #3454). Windows 11 Notepad and some RichEdit
/// document controls behind another window take posted `WM_CHAR` messages and
/// show none of them; their text area is a document control. Only then: a
/// target in front takes posted characters, so text that did not arrive there
/// was refused; an edit control takes them in the background too, so its
/// unchanged text is the field refusing it (a length limit). The field is the
/// one the posted line went to, checked again before the write
/// (`replace_sel_refusal`).
pub fn replace_sel_fallback(target_in_front: bool, control_type: i32) -> bool {
    !target_in_front && control_type == control::DOCUMENT
}

/// What the real backend read about the key target right before writing to it
/// through `EM_REPLACESEL`. Each flag fails closed: the backend sets it to the
/// refusing value whenever it could not be read.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ReplaceSelField {
    /// UI Automation control type of the key target.
    pub control_type: i32,
    /// Win32 class (or real class) is `Edit` or `RichEdit*`, which handles
    /// `EM_REPLACESEL`.
    pub text_control: bool,
    /// `ES_PASSWORD`, or UI Automation `IsPassword` on it, inside it or on a
    /// same-process ancestor, or any of these could not be read.
    pub password: bool,
    /// `ES_READONLY`, or UI Automation ValuePattern `IsReadOnly`, or it could
    /// not be read.
    pub read_only: bool,
    /// The element belongs to the bound target instance (pid and start time).
    pub same_instance: bool,
}

/// Why an `EM_REPLACESEL` write did not start; the posted line's
/// `NOT_DELIVERED` then stands, as before.
pub mod replace_sel_refused {
    /// The control is read-only (by `ES_READONLY` or UI Automation).
    pub const READ_ONLY: &str = "read_only";
    /// The window class is not an `Edit` or `RichEdit*` control.
    pub const NOT_EDIT_CONTROL: &str = "not_edit_control";
}

/// Why the key target cannot be written through `EM_REPLACESEL` (`None`: it
/// can). A password field is never written this way, whatever else is true:
/// `PASSWORD` comes first, so no other check can let it through.
pub fn replace_sel_refusal(field: &ReplaceSelField) -> Option<&'static str> {
    if field.password {
        Some(PASSWORD)
    } else if !field.same_instance {
        Some(unverified::OTHER_PROCESS)
    } else if !reads_back_control(field.control_type) {
        Some(unverified::NOT_A_TEXT_CONTROL)
    } else if !field.text_control {
        Some(replace_sel_refused::NOT_EDIT_CONTROL)
    } else if field.read_only {
        Some(replace_sel_refused::READ_ONLY)
    } else {
        None
    }
}

/// Encode `text` verbatim as NUL-terminated UTF-16 for `EM_REPLACESEL`.
/// Refuses empty text, control characters (including NUL) and oversized text;
/// never modifies the text itself.
pub fn replace_sel_utf16(text: &str) -> Option<Vec<u16>> {
    if text.is_empty() || text.chars().any(char::is_control) || text.chars().count() > MAX_READBACK_CHARS {
        return None;
    }
    Some(text.encode_utf16().chain(Some(0)).collect())
}

/// The check of an `EM_REPLACESEL` write, from the same control read back
/// right after it. Only the read-back comparison drops one trailing `\r`
/// (RichEdit's end-of-document mark); the written text itself stays verbatim.
/// A read that failed: unverified. The text unchanged from before: nothing
/// arrived, so the line fails (typing it again cannot double it). Exact match
/// for inserting `text` (or replacing `before.selection`): verified. Anything
/// else (a length limit, a mask, autocorrect): unverified, as `verify_typed`
/// does, because part of it may be there and a "not delivered" would invite
/// typing it again. Messages never carry field or typed text.
pub fn replace_sel_check(before: &FieldSnapshot, text: &str, observed: Option<&str>) -> Result<TypedCheck, String> {
    let Some(observed) = observed else {
        return Ok(TypedCheck::Unverified(unverified::READ_FAILED));
    };
    let before_cmp = readback_compare(&before.text);
    let observed_cmp = readback_compare(observed);
    let typed = normalize_newlines(text);
    if observed_cmp == before_cmp {
        return Err(NOT_DELIVERED.into());
    }
    let exact = match before.selection.as_deref() {
        Some(sel) => {
            replaced_selection(&before_cmp, &normalize_newlines(sel), &typed, &observed_cmp)
                || (sel.ends_with('\r')
                    && replaced_selection(&before_cmp, &readback_compare(sel), &typed, &observed_cmp))
        }
        None => replaced_selection(&before_cmp, "", &typed, &observed_cmp),
    };
    if exact {
        Ok(TypedCheck::Verified)
    } else {
        Ok(TypedCheck::Unverified(unverified::TEXT_DIFFERS))
    }
}

/// Poll the target control's text after background typing (public #1155,
/// #3454). The line is verified once a fresh read shows the text changed and
/// holds what was typed. A change that does not hold it (autocomplete that
/// rewrote it, autocorrect, a length limit or a mask) is no drop, and a false
/// "not delivered" invites the model to type it again, so it is unverified.
/// A field whose unchanged text a delivery could also explain is unverified
/// at once.
///
/// Text unchanged for `READBACK_WAIT_MS` is what a dropped line (keys sent to
/// the outer frame) looks like, but also what a busy UI thread looks like, so
/// before failing `settle` waits for the control's thread to answer (a
/// message sent to it is handled once it pumps again, just ahead of the keys
/// still queued); the text then gets `READBACK_SETTLE_MS` more. A thread that
/// does not answer, or a read that fails (`read_after` yields `None`: the
/// control disappeared, or UIA cannot inspect it), cannot be checked: the
/// line is unverified, never verified. Only a read that worked and still
/// shows the old text is an error. Compares whole strings only, so no text is
/// ever sliced. Error messages never include field or typed text.
pub fn verify_typed(
    before: &FieldSnapshot,
    expected: &str,
    read_after: &mut dyn FnMut() -> Option<String>,
    settle: &mut dyn FnMut() -> bool,
    sleep: &mut dyn FnMut(u64),
) -> Result<TypedCheck, String> {
    if expected.is_empty() {
        return Ok(TypedCheck::Verified); // nothing was typed
    }
    if unchanged_is_plausible(before, expected) {
        return Ok(TypedCheck::Unverified(unverified::UNCHANGED));
    }
    let before_text = readback_compare(&before.text);
    let typed = normalize_newlines(expected);
    // Poll until the text shows `typed`, fails to read, or `limit` elapses.
    // Once the text has changed without yet holding `typed` (e.g. a multi-char
    // posted line still draining from the UI thread's queue), wait at most
    // `READBACK_SETTLE_MS` more for the rest of the characters to land before
    // concluding `TEXT_DIFFERS`.
    // Returns: None (read failed), Some(Some(true)) (verified),
    // Some(Some(false)) (changed but never matched `typed`), Some(None) (unchanged).
    let mut poll_within = |limit: u64| -> Option<Option<bool>> {
        let mut waited = 0u64;
        let mut changed_at: Option<u64> = None;
        loop {
            let after = readback_compare(&read_after()?);
            if after != before_text {
                if after.contains(typed.as_str()) {
                    return Some(Some(true));
                }
                let since = *changed_at.get_or_insert(waited);
                if waited.saturating_sub(since) >= READBACK_SETTLE_MS {
                    return Some(Some(false));
                }
            }
            if waited >= limit {
                return Some(changed_at.map(|_| false));
            }
            let cap = match changed_at {
                Some(since) => limit.min(since.saturating_add(READBACK_SETTLE_MS)),
                None => limit,
            };
            let step = READBACK_STEP_MS.min(cap - waited);
            sleep(step);
            waited += step;
        }
    };
    match poll_within(READBACK_WAIT_MS) {
        None => return Ok(TypedCheck::Unverified(unverified::READ_FAILED)),
        Some(Some(true)) => return Ok(TypedCheck::Verified),
        Some(Some(false)) => return Ok(TypedCheck::Unverified(unverified::TEXT_DIFFERS)),
        Some(None) => {}
    }
    if !settle() {
        return Ok(TypedCheck::Unverified(unverified::UI_THREAD_BUSY));
    }
    match poll_within(READBACK_SETTLE_MS) {
        None => Ok(TypedCheck::Unverified(unverified::READ_FAILED)),
        Some(Some(true)) => Ok(TypedCheck::Verified),
        Some(Some(false)) => Ok(TypedCheck::Unverified(unverified::TEXT_DIFFERS)),
        Some(None) => Err(NOT_DELIVERED.into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_click_is_down_and_up_at_the_planned_point() {
        let ev = [
            PlannedEvent::MouseMove { x: 120.5, y: 40.5 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        assert_eq!(
            messages(&ev).unwrap(),
            vec![
                Msg::Mouse {
                    msg: WM_LBUTTONDOWN,
                    x: 120.5,
                    y: 40.5,
                    wparam: MK_LBUTTON
                },
                Msg::Mouse {
                    msg: WM_LBUTTONUP,
                    x: 120.5,
                    y: 40.5,
                    wparam: 0
                },
            ]
        );
        assert!(
            messages(&[PlannedEvent::MouseDown { button: Button::Left }]).is_err(),
            "no point"
        );
    }

    #[test]
    fn text_is_chars_and_named_keys_are_key_messages() {
        let ev = [
            PlannedEvent::Unicode { text: "é😀".into() },
            PlannedEvent::KeyDown { key: "return".into() },
            PlannedEvent::KeyUp { key: "return".into() },
            PlannedEvent::KeyDown { key: ";".into() },
            PlannedEvent::KeyUp { key: ";".into() },
        ];
        let m = messages(&ev).unwrap();
        assert_eq!(m.len(), 3 + 2 + 1);
        assert_eq!(
            m[3],
            Msg::Key {
                msg: WM_KEYDOWN,
                vk: 0x0D
            }
        );
        assert_eq!(m[5], Msg::Char { unit: ';' as u16 });
        for alias in ["rightwin", "rightctrl", "rightalt"] {
            assert!(
                messages(&[PlannedEvent::KeyDown { key: alias.into() }]).is_err(),
                "{alias}"
            );
        }
    }

    #[test]
    fn modifier_shortcuts_are_refused_in_background() {
        let ev = [
            PlannedEvent::KeyDown { key: "control".into() },
            PlannedEvent::KeyDown { key: "s".into() },
        ];
        assert!(messages(&ev).unwrap_err().contains("drive mode"));
    }

    /// A modifier is a modifier under every name the brain accepts for it: a
    /// shortcut is refused in background, never typed as its symbol plus a key.
    #[test]
    fn a_modifier_by_another_name_is_still_refused_in_background() {
        use freefall_client_core::lines::parse;
        use freefall_client_core::plan::{Mapping, plan};

        let map = Mapping {
            region: [0.0, 0.0, 100.0, 100.0],
            frame: [100, 100],
        };
        for line in [
            "press ⌘+a",
            "press ⌃+a",
            "press ⌥+a",
            "press ⇧+a",
            "press command+a",
            "press meta+a",
            "press super+a",
            "press ctl+a",
            "press opt+a",
            "press rightctrl+a",
            "press rightalt+a",
            "press rightwin+a",
        ] {
            let events = plan(&parse(line).unwrap(), &map).unwrap();
            let refused = messages(&events).expect_err(line);
            assert!(refused.contains("modifiers need drive mode"), "{line}: {refused}");
        }
        // A plain key by another name is a key message, as under its own name.
        let events = plan(&parse("press pgdn").unwrap(), &map).unwrap();
        let key = |msg| Msg::Key { msg, vk: 0x22 };
        assert_eq!(messages(&events), Ok(vec![key(WM_KEYDOWN), key(WM_KEYUP)]));
        // A name the brain does not accept is still refused, never typed.
        for line in ["press nope", "press fn", "press pgdown"] {
            let events = plan(&parse(line).unwrap(), &map).unwrap();
            assert!(messages(&events).is_err(), "{line}");
        }
    }

    #[test]
    fn wheel_deltas_match_drive_mode() {
        let ev = [
            PlannedEvent::MouseMove { x: 1.0, y: 2.0 },
            PlannedEvent::Scroll { dx: -1, dy: -2 },
        ];
        // Lines, positive up and left: 2 lines down, 1 line right.
        assert_eq!(
            messages(&ev).unwrap(),
            vec![
                Msg::Wheel {
                    msg: WM_MOUSEWHEEL,
                    x: 1.0,
                    y: 2.0,
                    delta: -80
                },
                Msg::Wheel {
                    msg: WM_MOUSEHWHEEL,
                    x: 1.0,
                    y: 2.0,
                    delta: 40
                },
            ]
        );
        // The same numbers drive mode sends through SendInput.
        let drive = keys::records(&ev, [0, 0, 100, 100]).unwrap();
        assert_eq!(
            drive[1],
            keys::Record::Mouse {
                dx: 0,
                dy: 0,
                data: -80,
                flags: keys::MOUSEEVENTF_WHEEL
            }
        );
        assert_eq!(
            drive[2],
            keys::Record::Mouse {
                dx: 0,
                dy: 0,
                data: 40,
                flags: keys::MOUSEEVENTF_HWHEEL
            }
        );
    }

    #[test]
    fn lparams_pack_like_win32() {
        assert_eq!(point_lparam(10, 20), 0x0014_000A);
        assert_eq!(point_lparam(-1, 0), 0x0000_FFFF);
        assert_eq!(key_lparam(WM_KEYDOWN, 0x1C, false), 0x001C_0001);
        assert_eq!(key_lparam(WM_KEYUP, 0x1C, false) as u32, 0xC01C_0001);
    }

    #[test]
    fn unicode_newlines_and_tabs_emit_key_messages() {
        let got = messages(&[PlannedEvent::Unicode {
            text: "a\r\nb\tc".into(),
        }])
        .unwrap();
        let key = |msg, vk| Msg::Key { msg, vk };
        assert_eq!(
            got,
            vec![
                Msg::Char { unit: b'a' as u16 },
                key(WM_KEYDOWN, keys::VK_RETURN),
                key(WM_KEYUP, keys::VK_RETURN),
                Msg::Char { unit: b'b' as u16 },
                key(WM_KEYDOWN, keys::VK_TAB),
                key(WM_KEYUP, keys::VK_TAB),
                Msg::Char { unit: b'c' as u16 },
            ]
        );
    }

    #[test]
    fn readback_target_filters_pure_text_batches() {
        assert_eq!(
            readback_target(&[PlannedEvent::Unicode { text: "Hello".into() }]).as_deref(),
            Some("Hello")
        );
        assert_eq!(
            readback_target(&[
                PlannedEvent::Unicode { text: "ab".into() },
                PlannedEvent::Sleep { ms: 5 },
                PlannedEvent::Unicode { text: "cd".into() },
            ])
            .as_deref(),
            Some("abcd")
        );
        assert!(has_unicode_text(&[PlannedEvent::Unicode { text: "hi\n".into() }]));
        assert!(!has_unicode_text(&[PlannedEvent::KeyDown { key: "a".into() }]));
        assert_eq!(readback_target(&[PlannedEvent::Unicode { text: "hi\n".into() }]), None);
        assert_eq!(
            readback_target(&[
                PlannedEvent::MouseMove { x: 1.0, y: 2.0 },
                PlannedEvent::Unicode { text: "hi".into() },
            ]),
            None
        );
        assert_eq!(
            readback_target(&[PlannedEvent::Unicode {
                text: "x".repeat(MAX_READBACK_CHARS + 1),
            }]),
            None
        );
        assert!(reads_back_control(control::EDIT));
        assert!(reads_back_control(control::COMBO_BOX));
        assert!(reads_back_control(control::DOCUMENT));
        assert!(!reads_back_control(control::WINDOW));
    }

    fn snap(text: &str, sel: Option<&str>) -> FieldSnapshot {
        FieldSnapshot {
            text: text.into(),
            selection: sel.map(str::to_string),
        }
    }

    /// Runs `verify_typed` over a fixed sequence of reads (the last repeats),
    /// with a UI thread that answers `settle`.
    fn verify(before: &FieldSnapshot, expected: &str, reads: &[Option<&str>]) -> (Result<TypedCheck, String>, u64) {
        verify_settling(before, expected, reads, true)
    }

    fn verify_settling(
        before: &FieldSnapshot,
        expected: &str,
        reads: &[Option<&str>],
        answers: bool,
    ) -> (Result<TypedCheck, String>, u64) {
        let mut i = 0;
        let mut waited = 0;
        let r = verify_typed(
            before,
            expected,
            &mut || {
                let r = reads[i.min(reads.len() - 1)].map(str::to_string);
                i += 1;
                r
            },
            &mut || answers,
            &mut |ms| waited += ms,
        );
        (r, waited)
    }

    #[test]
    fn verify_typed_catches_silent_drops_without_leaking_text() {
        let (r, waited) = verify(&snap("", None), "secret-text", &[Some("")]);
        let err = r.unwrap_err();
        assert_eq!(waited, READBACK_WAIT_MS + READBACK_SETTLE_MS);
        assert!(err.starts_with("type_not_delivered: "), "{err}");
        assert!(!err.contains("secret-text"), "never leak typed text: {err}");
        // "\r" and "\n" are the same text: an unchanged field is still a drop.
        assert!(verify(&snap("a\r\nb", Some("")), "x", &[Some("a\nb")]).0.is_err());

        // Arrives on the second read: one step waited.
        let (r, waited) = verify(&snap("", None), "Hello", &[Some(""), Some("Hello")]);
        assert_eq!(r, Ok(TypedCheck::Verified));
        assert_eq!(waited, READBACK_STEP_MS);

        // A read that fails proves nothing: unverified, never a false failure.
        assert_eq!(
            verify(&snap("", None), "Hello", &[None]).0,
            Ok(TypedCheck::Unverified(unverified::READ_FAILED))
        );
    }

    /// Public #3454: Windows 11 Notepad's RichEditD2DPT is a document read
    /// through TextPattern (the selection is known); classic Notepad's Edit
    /// is read through ValuePattern (it is not).
    #[test]
    fn store_and_classic_notepad_controls_are_verified_only_when_the_text_shows() {
        assert!(reads_back_control(control::DOCUMENT) && reads_back_control(control::EDIT));
        assert_eq!(readback_refusal(control::DOCUMENT, false), None);
        assert_eq!(readback_refusal(control::EDIT, false), None);
        for before in [snap("beta", Some("")), snap("", None)] {
            let after = format!("banana{}", before.text);
            assert_eq!(verify(&before, "banana", &[Some(&after)]).0, Ok(TypedCheck::Verified));
            let (r, _) = verify(&before, "banana", &[Some(before.text.as_str())]);
            assert!(r.unwrap_err().starts_with("type_not_delivered: "));
        }
    }

    /// Public #3454: no readable control (the frame, a pane, a browser's
    /// window) or no UI Automation leaves the line unverified, never verified;
    /// a password field is never read and keeps no check, as before.
    #[test]
    fn no_readable_control_is_unverified_and_a_password_field_keeps_no_check() {
        assert_eq!(
            readback_refusal(control::WINDOW, false),
            Some(unverified::NOT_A_TEXT_CONTROL)
        );
        assert_eq!(readback_refusal(control::EDIT, true), Some(PASSWORD));
        assert_eq!(readback_refusal(control::WINDOW, true), Some(PASSWORD));
        for why in [
            unverified::NOT_A_TEXT_CONTROL,
            unverified::NO_UIA,
            unverified::OTHER_PROCESS,
            unverified::READ_FAILED,
        ] {
            assert_eq!(check_without_readback(why), Some(TypedCheck::Unverified(why)));
        }
        assert_eq!(check_without_readback(PASSWORD), None);
    }

    /// Review of public #1155: text that arrived but differs from what was
    /// typed (autocomplete, autocorrect, a length limit) or arrived late on a
    /// busy UI thread is delivered; reporting it as not delivered invites the
    /// model to type it again.
    #[test]
    fn verify_typed_accepts_changed_text_and_slow_threads() {
        // Autocomplete appends a suggestion: the typed text shows.
        assert_eq!(
            verify(&snap("", Some("")), "new y", &[Some("new york")]).0,
            Ok(TypedCheck::Verified)
        );
        // A posted multi-char line still draining from the UI thread's queue
        // is verified once the remaining characters land.
        let (r, waited) = verify(
            &snap("", Some("")),
            "hello store notepad",
            &[Some("hel"), Some("hello store "), Some("hello store notepad")],
        );
        assert_eq!(r, Ok(TypedCheck::Verified));
        assert_eq!(waited, 2 * READBACK_STEP_MS);
        // Autocorrect rewrites the typed word: it arrived, but does not show as typed.
        let differs = Ok(TypedCheck::Unverified(unverified::TEXT_DIFFERS));
        assert_eq!(verify(&snap("I ", Some("")), "teh", &[Some("I the")]).0, differs);
        // EM_LIMITTEXT kept only part of it.
        assert_eq!(verify(&snap("", Some("")), "123456", &[Some("123")]).0, differs);
        // A busy UI thread shows the text after 600 ms, inside the wait.
        let mut reads = vec![Some(""); 24];
        reads.push(Some("Hello"));
        let (r, waited) = verify(&snap("", None), "Hello", &reads);
        assert_eq!(r, Ok(TypedCheck::Verified));
        assert_eq!(waited, 24 * READBACK_STEP_MS);
        // Typing over a selection of the same text leaves the field as it was:
        // no failure, and no proof either.
        let unchanged = Ok(TypedCheck::Unverified(unverified::UNCHANGED));
        assert_eq!(verify(&snap("abc", Some("abc")), "abc", &[Some("abc")]).0, unchanged);
        // Selection unknown (ValuePattern only) and the field already held it.
        assert_eq!(verify(&snap("banana", None), "nan", &[Some("banana")]).0, unchanged);
        assert_eq!(
            verify(&snap("abc", None), "x", &[Some("abc")]).1,
            READBACK_WAIT_MS + READBACK_SETTLE_MS
        );
    }

    /// Review: a UI thread busy for longer than the wait still had the keys
    /// queued; reporting a drop then invites typing the text twice.
    #[test]
    fn verify_typed_waits_for_a_busy_ui_thread_before_failing() {
        // The thread answers after the wait, and the text arrives just after.
        let polls = (READBACK_WAIT_MS / READBACK_STEP_MS) as usize + 1;
        let mut reads = vec![Some(""); polls + 2];
        reads.push(Some("Hello"));
        let (r, waited) = verify(&snap("", None), "Hello", &reads);
        assert_eq!(r, Ok(TypedCheck::Verified));
        assert_eq!(waited, READBACK_WAIT_MS + 2 * READBACK_STEP_MS);
        // A thread that does not answer cannot be checked: unverified, no false failure.
        let (r, waited) = verify_settling(&snap("", None), "Hello", &[Some("")], false);
        assert_eq!(r, Ok(TypedCheck::Unverified(unverified::UI_THREAD_BUSY)));
        assert_eq!(waited, READBACK_WAIT_MS);
        // The control vanishing during the settle wait: a read that fails.
        let mut reads = vec![Some(""); polls + 1];
        reads.push(None);
        assert_eq!(
            verify(&snap("", None), "Hello", &reads).0,
            Ok(TypedCheck::Unverified(unverified::READ_FAILED))
        );
    }

    /// Review of public #1155: the old check sliced at byte offsets that could
    /// fall inside a multi-byte character and panicked the client.
    #[test]
    fn verify_typed_never_panics_on_non_ascii_text() {
        // "für test" with "test" selected, type "best".
        assert_eq!(
            verify(&snap("für test", Some("test")), "best", &[Some("für best")]).0,
            Ok(TypedCheck::Verified)
        );
        assert!(
            verify(&snap("für test", Some("test")), "best", &[Some("für test")])
                .0
                .is_err()
        );
        let samples = ["", "ü", "für", "日本語", "a😀b", "é\r\nü", "𝔘𝔫𝔦", "ab"];
        for before in samples {
            for after in samples {
                for typed in ["ü", "😀", "x", "日本", "\u{301}"] {
                    for sel in [None, Some(""), Some("ü"), Some(before)] {
                        let _ = verify(&snap(before, sel), typed, &[Some(after)]);
                    }
                }
            }
        }
    }

    #[test]
    fn only_click_and_double_batches_count_as_clicks() {
        use freefall_client_core::lines::Line;
        use freefall_client_core::plan::{self, Mapping};
        let map = Mapping {
            region: [0.0, 0.0, 100.0, 100.0],
            frame: [100, 100],
        };
        let planned = |line: Line| plan::plan(&line, &map).unwrap();
        assert!(is_click_batch(&planned(Line::Click {
            x: 5,
            y: 5,
            button: Button::Left,
            count: 1,
        })));
        assert!(is_click_batch(&planned(Line::Click {
            x: 5,
            y: 5,
            button: Button::Right,
            count: 3,
        })));
        assert!(is_click_batch(&planned(Line::Double { x: 5, y: 5 })));
        // A drag, a held button, a release and a scroll are not clicks.
        assert!(!is_click_batch(&planned(Line::Drag {
            x1: 1,
            y1: 1,
            x2: 9,
            y2: 9,
        })));
        assert!(!is_click_batch(&planned(Line::Hold {
            key: "mouse_left".into()
        })));
        assert!(!is_click_batch(&planned(Line::Release {
            key: "mouse_left".into()
        })));
        assert!(!is_click_batch(&planned(Line::Scroll {
            x: 5,
            y: 5,
            dx: 0,
            dy: 3,
        })));
        assert!(!is_click_batch(&planned(Line::Move { x: 5, y: 5 })));
        // Mixed buttons or a move between down and up are not a click.
        let l = Button::Left;
        let r = Button::Right;
        assert!(!is_click_batch(&[
            PlannedEvent::MouseMove { x: 1.0, y: 1.0 },
            PlannedEvent::MouseDown { button: l },
            PlannedEvent::MouseUp { button: r },
        ]));
        assert!(!is_click_batch(&[
            PlannedEvent::MouseMove { x: 1.0, y: 1.0 },
            PlannedEvent::MouseDown { button: l },
        ]));
        assert!(!is_click_batch(&[]));
    }

    // public #3454: Windows 11 Notepad and some RichEdit document controls
    // behind another window drop posted WM_CHAR messages.
    #[test]
    fn text_that_did_not_reach_a_document_behind_uses_replace_sel_fallback() {
        assert!(replace_sel_fallback(false, control::DOCUMENT));
        // In front, posted characters arrive: text that did not was refused.
        assert!(!replace_sel_fallback(true, control::DOCUMENT));
        // An edit takes posted characters in the background: unchanged text
        // is the field refusing it, and stays an error.
        assert!(!replace_sel_fallback(false, control::EDIT));
        assert!(!replace_sel_fallback(false, control::COMBO_BOX));
        assert!(!replace_sel_fallback(false, control::BUTTON));
    }

    #[test]
    fn the_fallback_starts_only_from_the_not_delivered_error() {
        let before = FieldSnapshot {
            text: "old".into(),
            selection: Some(String::new()),
        };
        let e = verify_typed(&before, "banana", &mut || Some("old".into()), &mut || true, &mut |_| {}).unwrap_err();
        assert_eq!(e, NOT_DELIVERED);
        let e = replace_sel_check(&before, "banana", Some("old")).unwrap_err();
        assert_eq!(
            e, NOT_DELIVERED,
            "a write that left the text as it was fails the same way"
        );
    }

    fn notepad_field() -> ReplaceSelField {
        ReplaceSelField {
            control_type: control::DOCUMENT,
            text_control: true,
            password: false,
            read_only: false,
            same_instance: true,
        }
    }

    #[test]
    fn a_text_field_of_the_target_can_be_written() {
        assert_eq!(replace_sel_refusal(&notepad_field()), None);
        let edit = ReplaceSelField {
            control_type: control::EDIT,
            ..notepad_field()
        };
        assert_eq!(replace_sel_refusal(&edit), None);
    }

    #[test]
    fn a_password_field_is_never_written_through_replace_sel() {
        let password = ReplaceSelField {
            password: true,
            ..notepad_field()
        };
        assert_eq!(replace_sel_refusal(&password), Some(PASSWORD));
        // No other fact can let a password field through.
        for control_type in [control::EDIT, control::DOCUMENT, control::COMBO_BOX, control::BUTTON] {
            for text_control in [false, true] {
                for read_only in [false, true] {
                    for same_instance in [false, true] {
                        let f = ReplaceSelField {
                            control_type,
                            text_control,
                            password: true,
                            read_only,
                            same_instance,
                        };
                        assert_eq!(replace_sel_refusal(&f), Some(PASSWORD), "{f:?}");
                    }
                }
            }
        }
    }

    #[test]
    fn other_processes_read_only_fields_and_non_edit_controls_are_refused() {
        let other = ReplaceSelField {
            same_instance: false,
            ..notepad_field()
        };
        assert_eq!(replace_sel_refusal(&other), Some(unverified::OTHER_PROCESS));
        let button = ReplaceSelField {
            control_type: control::BUTTON,
            ..notepad_field()
        };
        assert_eq!(replace_sel_refusal(&button), Some(unverified::NOT_A_TEXT_CONTROL));
        let non_edit = ReplaceSelField {
            text_control: false,
            ..notepad_field()
        };
        assert_eq!(
            replace_sel_refusal(&non_edit),
            Some(replace_sel_refused::NOT_EDIT_CONTROL)
        );
        let read_only = ReplaceSelField {
            read_only: true,
            ..notepad_field()
        };
        assert_eq!(replace_sel_refusal(&read_only), Some(replace_sel_refused::READ_ONLY));
    }

    #[test]
    fn replace_sel_utf16_encodes_verbatim_and_rejects_control_or_huge_text() {
        assert_eq!(
            replace_sel_utf16("café😀").unwrap(),
            "café😀".encode_utf16().chain(Some(0)).collect::<Vec<u16>>()
        );
        assert_eq!(replace_sel_utf16(""), None);
        assert_eq!(replace_sel_utf16("a\0b"), None);
        assert_eq!(replace_sel_utf16("a\rb"), None);
        let huge = "x".repeat(MAX_READBACK_CHARS + 1);
        assert_eq!(replace_sel_utf16(&huge), None);
        let full = "x".repeat(MAX_READBACK_CHARS);
        assert!(replace_sel_utf16(&full).is_some());
    }

    #[test]
    fn a_replace_sel_write_drops_only_one_trailing_cr_on_readback_compare() {
        // RichEdit ValuePattern returns "\r" when empty and "<text>\r" after write.
        assert_eq!(
            replace_sel_check(&snap("\r", None), "banana", Some("banana\r")),
            Ok(TypedCheck::Verified)
        );
        assert_eq!(
            replace_sel_check(&snap("", Some("")), "banana", Some("banana\r")),
            Ok(TypedCheck::Verified)
        );
        // Only ONE trailing \r is dropped in the compare: two trailing \r stay different.
        assert_eq!(
            replace_sel_check(&snap("", Some("")), "banana", Some("banana\r\r")),
            Ok(TypedCheck::Unverified(unverified::TEXT_DIFFERS))
        );
        // Existing text with caret at end, start, middle, or selection replaced.
        assert_eq!(
            replace_sel_check(&snap("I like \r", Some("")), "banana", Some("I like banana\r")),
            Ok(TypedCheck::Verified)
        );
        assert_eq!(
            replace_sel_check(&snap("world", Some("")), "hello ", Some("hello world\r")),
            Ok(TypedCheck::Verified)
        );
        assert_eq!(
            replace_sel_check(&snap("hello world", Some("world")), "there", Some("hello there\r")),
            Ok(TypedCheck::Verified)
        );
        // Non-ASCII UTF-8 insertion never panics.
        assert_eq!(
            replace_sel_check(&snap("für test", Some("")), "ü😀", Some("für ü😀test\r")),
            Ok(TypedCheck::Verified)
        );
        // Line endings may come back as the control stores them.
        assert_eq!(
            replace_sel_check(&snap("a\r\n", Some("")), "b", Some("a\nb\r")),
            Ok(TypedCheck::Verified)
        );
        // Nothing arrived (including empty "" vs "\r"): fails without leaking text.
        let e = replace_sel_check(&snap("\r", None), "banana", Some("\r")).unwrap_err();
        assert_eq!(e, NOT_DELIVERED);
        let e = replace_sel_check(&snap("I like ", Some("")), "banana", Some("I like \r")).unwrap_err();
        assert!(e.starts_with("type_not_delivered: "), "{e}");
        assert!(
            !e.contains("banana") && !e.contains("like"),
            "no field or typed text: {e}"
        );
        // Truncated (e.g. length limit): unverified, not retried.
        assert_eq!(
            replace_sel_check(&snap("", Some("")), "banana", Some("ban\r")),
            Ok(TypedCheck::Unverified(unverified::TEXT_DIFFERS))
        );
        // The read after failed: unverified, never verified.
        assert_eq!(
            replace_sel_check(&snap("", Some("")), "banana", None),
            Ok(TypedCheck::Unverified(unverified::READ_FAILED))
        );
    }
}
