//! The AT-SPI bus over zbus (Linux only): the registry's applications, the
//! pid behind each connection, and per-object Accessible, Component, Text,
//! Action and EditableText calls. The walk rules live in `atspi`.
//!
//! Never run on real Linux by its author: cross-checked from macOS; the Xvfb
//! end-to-end test exercises it against at-spi2-core and a GTK app.

use std::future::{Future, poll_fn};
use std::pin::Pin;
use std::task::Poll;
use std::time::Duration;

use serde::Serialize;
use serde::de::DeserializeOwned;
use zbus::Message;
use zbus::blocking::Connection;
use zbus::zvariant::{DynamicType, OwnedObjectPath, OwnedValue, Type, Value};

use crate::atspi::{NodeInfo, ObjRef, Source, press_action_index};

const REGISTRY: &str = "org.a11y.atspi.Registry";
const ROOT: &str = "/org/a11y/atspi/accessible/root";
const ACCESSIBLE: &str = "org.a11y.atspi.Accessible";
const APPLICATION: &str = "org.a11y.atspi.Application";
const COMPONENT: &str = "org.a11y.atspi.Component";
const TEXT: &str = "org.a11y.atspi.Text";
const EDITABLE: &str = "org.a11y.atspi.EditableText";
const ACTION: &str = "org.a11y.atspi.Action";
/// ATSPI_COORD_TYPE_SCREEN.
const COORD_SCREEN: u32 = 0;
/// A busy application must not stall the client.
const CALL_TIMEOUT: Duration = Duration::from_millis(1500);

/// The brain tells the model to click there instead (RECOVERY_HINTS); any
/// `bad_command` in drive mode ends the task.
const NO_PRESS: &str = "no_press_action: the element has no press action";

fn e<E: std::fmt::Display>(err: E) -> String {
    format!("at-spi: {err}")
}

type Reply = Result<Message, String>;
type Call<'a> = Pin<Box<dyn Future<Output = Reply> + 'a>>;

/// The replies to calls that are all out at the same time, in their order. An
/// app answers one call per turn of its main loop, about 1 ms each: a tree
/// read call by call was over a second old when it was done.
fn all(mut calls: Vec<Call>) -> Vec<Reply> {
    let mut replies: Vec<Option<Reply>> = calls.iter().map(|_| None).collect();
    zbus::block_on(poll_fn(|cx| {
        let mut waiting = false;
        for (call, reply) in calls.iter_mut().zip(&mut replies).filter(|(_, r)| r.is_none()) {
            match call.as_mut().poll(cx) {
                Poll::Ready(r) => *reply = Some(r),
                Poll::Pending => waiting = true,
            }
        }
        if waiting { Poll::Pending } else { Poll::Ready(()) }
    }));
    replies.into_iter().flatten().collect()
}

fn read<R: DeserializeOwned + Type>(reply: Reply) -> Result<R, String> {
    reply?.body().deserialize::<R>().map_err(e)
}

/// The length AT-SPI's EditableText.InsertText counts for `text`. The spec
/// says UTF-8 bytes and GTK follows that. Qt's bridge passes the length to
/// QString instead, so it counts UTF-16 code units and a byte length can
/// read past the end of the string (inserting NULs or crashing the app).
fn insert_length(text: &str, toolkit_name: impl FnOnce() -> Result<String, String>) -> Result<i32, String> {
    // Only ASCII has the same UTF-8 and UTF-16 length. Otherwise a failed
    // lookup must stop the insert before we risk sending Qt a byte count.
    let count = if text.is_ascii() {
        text.len()
    } else {
        const UNKNOWN: &str = "bad_command: unknown toolkit for non-ASCII text";
        let name = toolkit_name().map_err(|err| format!("{UNKNOWN} ({err})"))?;
        let name = name.trim();
        if name.is_empty() || name.eq_ignore_ascii_case("unknown") {
            return Err(UNKNOWN.into());
        }
        if name.eq_ignore_ascii_case("qt") {
            text.encode_utf16().count()
        } else {
            text.len()
        }
    };
    i32::try_from(count).map_err(|_| "bad_command: text too long".into())
}

pub struct DbusSource {
    conn: Connection,
}

impl DbusSource {
    /// Connect to the accessibility bus (its address comes from the session
    /// bus), turning toolkit accessibility on for apps that wait for it.
    /// Called only for Private mode (an element table of the bound target);
    /// full-screen sessions never connect, so they never switch it on.
    pub fn connect() -> Result<DbusSource, String> {
        let session = Connection::session().map_err(e)?;
        // org.a11y.Status.IsEnabled = true: GTK4 and Qt only expose their
        // trees once an assistive technology is announced. Best effort.
        let _ = session.call_method(
            Some("org.a11y.Bus"),
            "/org/a11y/bus",
            Some("org.freedesktop.DBus.Properties"),
            "Set",
            &("org.a11y.Status", "IsEnabled", Value::from(true)),
        );
        let address: String = session
            .call_method(
                Some("org.a11y.Bus"),
                "/org/a11y/bus",
                Some("org.a11y.Bus"),
                "GetAddress",
                &(),
            )
            .map_err(e)?
            .body()
            .deserialize()
            .map_err(e)?;
        let conn = zbus::blocking::connection::Builder::address(address.as_str())
            .map_err(e)?
            .method_timeout(CALL_TIMEOUT)
            .build()
            .map_err(e)?;
        Ok(DbusSource { conn })
    }

    fn call<B, R>(&self, dest: &str, path: &str, iface: &str, method: &str, body: &B) -> Result<R, String>
    where
        B: Serialize + DynamicType,
        R: DeserializeOwned + Type,
    {
        self.conn
            .call_method(Some(dest), path, Some(iface), method, body)
            .map_err(e)?
            .body()
            .deserialize::<R>()
            .map_err(e)
    }

    /// One of the calls for `all`.
    fn ask<'a, B>(&'a self, o: &'a ObjRef, iface: &'a str, method: &'a str, body: B) -> Call<'a>
    where
        B: Serialize + DynamicType + 'a,
    {
        Box::pin(async move {
            self.conn
                .inner()
                .call_method(Some(o.bus.as_str()), o.path.as_str(), Some(iface), method, &body)
                .await
                .map_err(e)
        })
    }

    fn prop<T>(&self, dest: &str, path: &str, iface: &str, name: &str) -> Result<T, String>
    where
        T: TryFrom<OwnedValue>,
        T::Error: std::fmt::Display,
    {
        let v: OwnedValue = self.call(dest, path, "org.freedesktop.DBus.Properties", "Get", &(iface, name))?;
        T::try_from(v).map_err(e)
    }

    /// Application names for `--private`, with each application's pid.
    pub fn app_names(&mut self) -> Vec<(u32, String)> {
        let mut out = Vec::new();
        for app in self.apps().unwrap_or_default() {
            if let (Some(pid), Some(name)) = (
                self.pid(&app.bus),
                self.prop::<String>(&app.bus, &app.path, ACCESSIBLE, "Name").ok(),
            ) {
                out.push((pid, name));
            }
        }
        out
    }
}

impl Source for DbusSource {
    fn apps(&mut self) -> Result<Vec<ObjRef>, String> {
        let kids: Vec<(String, OwnedObjectPath)> = self.call(REGISTRY, ROOT, ACCESSIBLE, "GetChildren", &())?;
        Ok(kids
            .into_iter()
            .map(|(bus, path)| ObjRef {
                bus,
                path: path.as_str().to_string(),
            })
            .collect())
    }

    fn pid(&mut self, bus: &str) -> Option<u32> {
        self.call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            &(bus,),
        )
        .ok()
    }

    fn info(&mut self, o: &ObjRef) -> Result<NodeInfo, String> {
        self.infos(std::slice::from_ref(o)).remove(0)
    }

    fn infos(&mut self, objs: &[ObjRef]) -> Vec<Result<NodeInfo, String>> {
        let prop = |o, name| self.ask(o, "org.freedesktop.DBus.Properties", "Get", (ACCESSIBLE, name));
        let calls = objs.iter().flat_map(|o| {
            [
                self.ask(o, ACCESSIBLE, "GetInterfaces", ()),
                self.ask(o, ACCESSIBLE, "GetRole", ()),
                self.ask(o, ACCESSIBLE, "GetRoleName", ()),
                self.ask(o, ACCESSIBLE, "GetState", ()),
                prop(o, "Name"),
                prop(o, "Description"),
            ]
        });
        let mut replies = all(calls.collect()).into_iter();
        let mut next = || replies.next().unwrap_or_else(|| Err("at-spi: no reply".into()));
        let text = |reply| {
            read::<OwnedValue>(reply)
                .and_then(|v| String::try_from(v).map_err(e))
                .unwrap_or_default()
        };
        let mut infos: Vec<Result<NodeInfo, String>> = Vec::with_capacity(objs.len());
        for _ in objs {
            let (interfaces, role, role_name, states) = (next(), next(), next(), next());
            let (name, description) = (text(next()), text(next()));
            infos.push((|| {
                Ok(NodeInfo {
                    interfaces: read(interfaces)?,
                    role: read(role)?,
                    role_name: read(role_name)?,
                    states: read(states)?,
                    name,
                    description,
                    extents: None,
                })
            })());
        }
        // The frame, only of those that say they have one.
        let framed: Vec<usize> = (0..objs.len())
            .filter(|i| {
                infos[*i]
                    .as_ref()
                    .is_ok_and(|n| n.interfaces.iter().any(|f| f == COMPONENT))
            })
            .collect();
        let calls = framed
            .iter()
            .map(|i| self.ask(&objs[*i], COMPONENT, "GetExtents", (COORD_SCREEN,)));
        for (i, reply) in framed.iter().zip(all(calls.collect())) {
            if let (Ok(info), Ok((x, y, w, h))) = (&mut infos[*i], read(reply)) {
                info.extents = Some([x, y, w, h]);
            }
        }
        infos
    }

    fn children(&mut self, o: &ObjRef) -> Result<Vec<ObjRef>, String> {
        self.children_of(std::slice::from_ref(o)).remove(0)
    }

    fn children_of(&mut self, objs: &[ObjRef]) -> Vec<Result<Vec<ObjRef>, String>> {
        all(objs
            .iter()
            .map(|o| self.ask(o, ACCESSIBLE, "GetChildren", ()))
            .collect())
        .into_iter()
        .map(|reply| {
            Ok(read::<Vec<(String, OwnedObjectPath)>>(reply)?
                .into_iter()
                .map(|(bus, path)| ObjRef {
                    bus,
                    path: path.as_str().to_string(),
                })
                .collect())
        })
        .collect()
    }

    fn text(&mut self, o: &ObjRef, max: i32) -> Option<String> {
        self.texts(std::slice::from_ref(o), max).remove(0)
    }

    fn texts(&mut self, objs: &[ObjRef], max: i32) -> Vec<Option<String>> {
        all(objs.iter().map(|o| self.ask(o, TEXT, "GetText", (0i32, max))).collect())
            .into_iter()
            .map(|reply| read(reply).ok())
            .collect()
    }

    fn do_action(&mut self, o: &ObjRef, preferred: &[&str]) -> Result<(), String> {
        // The count and one name at a time, never GetActions: Ubuntu 22.04's
        // at-spi2-atk aborts the application on it (press_action_index).
        let count: i32 = self.prop(&o.bus, &o.path, ACTION, "NActions")?;
        if count <= 0 {
            return Err(NO_PRESS.into());
        }
        // GetName(i) is the untranslated name `preferred` holds (#1142);
        // GetLocalizedName(i), in the desktop's language, only when it fails.
        let untranslated = |i: i32| -> Option<String> { self.call(&o.bus, &o.path, ACTION, "GetName", &(i,)).ok() };
        let localized =
            |i: i32| -> Option<String> { self.call(&o.bus, &o.path, ACTION, "GetLocalizedName", &(i,)).ok() };
        // Only a known press-like action: the first action of an unknown
        // element could do anything (delete, expand, open a menu).
        let index = press_action_index(count as usize, untranslated, localized, preferred).ok_or(NO_PRESS)?;
        let ok: bool = self.call(&o.bus, &o.path, ACTION, "DoAction", &(index,))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the action was refused".into())
        }
    }

    fn grab_focus(&mut self, o: &ObjRef) -> Result<(), String> {
        let ok: bool = self.call(&o.bus, &o.path, COMPONENT, "GrabFocus", &())?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: focus was refused".into())
        }
    }

    fn insert_text(&mut self, o: &ObjRef, text: &str) -> Result<(), String> {
        let caret: i32 = self.prop(&o.bus, &o.path, TEXT, "CaretOffset").unwrap_or(-1);
        let position = if caret >= 0 {
            caret
        } else {
            self.prop(&o.bus, &o.path, TEXT, "CharacterCount").unwrap_or(0)
        };
        let length = insert_length(text, || self.prop(&o.bus, ROOT, APPLICATION, "ToolkitName"))?;
        let ok: bool = self.call(&o.bus, &o.path, EDITABLE, "InsertText", &(position, text, length))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the field refused the text".into())
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn insert_length_uses_bytes_except_for_qt_utf16_units() {
        let length = |name: &str, text| insert_length(text, || Ok(name.to_owned()));
        // GTK and toolkits following the AT-SPI spec count UTF-8 bytes.
        assert_eq!(length("gtk", "Ada"), Ok(3));
        assert_eq!(length("gtk", "café"), Ok(5));
        assert_eq!(length("gtk", " 李明🙂"), Ok(11));
        // Qt's bridge counts UTF-16 code units (QString length).
        assert_eq!(length("Qt", "Ada"), Ok(3));
        assert_eq!(length("Qt", "café"), Ok(4));
        assert_eq!(length("Qt", " 李明🙂"), Ok(5));
        assert_eq!(length(" qt ", "🙂"), Ok(2));
    }

    #[test]
    fn unknown_toolkit_only_allows_unambiguous_lengths() {
        assert_eq!(insert_length("Ada", || panic!("ASCII queried ToolkitName")), Ok(3));
        for text in ["café", " 李明🙂"] {
            let failed = || Err("at-spi: no ToolkitName".to_owned());
            assert_eq!(
                insert_length(text, failed),
                Err("bad_command: unknown toolkit for non-ASCII text (at-spi: no ToolkitName)".into())
            );
            for name in ["", " ", "unknown", "Unknown"] {
                assert!(insert_length(text, || Ok(name.to_owned())).is_err());
            }
        }
    }
}
