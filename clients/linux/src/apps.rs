//! Installed apps by name, for `open "..."` in drive mode: the desktop
//! entries (`applications/*.desktop`) the app menu reads, in the same order
//! as `gtk-launch`, which starts them.

use std::collections::HashSet;
use std::path::PathBuf;

#[derive(Debug, Clone, PartialEq)]
pub struct App {
    /// The file name without `.desktop`: what `gtk-launch` takes.
    pub id: String,
    pub name: String,
    /// What its windows may go by, lowercase: the id, the name, the program
    /// and the declared window class.
    pub goes_by: Vec<String>,
}

/// Programs that start others: their name says nothing about the app.
const LAUNCHERS: [&str; 9] = [
    "sh",
    "bash",
    "env",
    "python3",
    "exo-open",
    "xdg-open",
    "gtk-launch",
    "flatpak",
    "snap",
];

/// `applications` folders, first wins, from the environment as the desktop
/// specification says.
pub fn folders(env: &dyn Fn(&str) -> Option<String>) -> Vec<PathBuf> {
    let set = |k: &str| env(k).filter(|v| !v.is_empty());
    let home = set("XDG_DATA_HOME").or_else(|| set("HOME").map(|h| format!("{h}/.local/share")));
    let dirs = set("XDG_DATA_DIRS").unwrap_or_else(|| "/usr/local/share:/usr/share".into());
    home.into_iter()
        .chain(dirs.split(':').filter(|d| !d.is_empty()).map(String::from))
        .map(|d| PathBuf::from(d).join("applications"))
        .collect()
}

/// Every app the menu of `desktop` (`XDG_CURRENT_DESKTOP`) would show. An
/// entry in an earlier folder replaces one of the same id, also to hide it.
pub fn installed(folders: &[PathBuf], desktop: &str) -> Vec<App> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for folder in folders {
        let mut files: Vec<PathBuf> = std::fs::read_dir(folder)
            .map(|d| d.flatten().map(|f| f.path()).collect())
            .unwrap_or_default();
        files.sort();
        for path in files {
            let name = path.file_name().unwrap_or_default().to_string_lossy();
            let Some(id) = name.strip_suffix(".desktop") else {
                continue;
            };
            if !seen.insert(id.to_string()) {
                continue;
            }
            if let Ok(text) = std::fs::read_to_string(&path)
                && let Some(app) = entry(id, &text, desktop)
            {
                out.push(app);
            }
        }
    }
    out
}

fn entry(id: &str, text: &str, desktop: &str) -> Option<App> {
    let mut inside = false;
    let mut fields = std::collections::HashMap::new();
    for line in text.lines().map(str::trim) {
        if line.starts_with('[') {
            inside = line == "[Desktop Entry]";
        } else if inside && let Some((k, v)) = line.split_once('=') {
            fields.entry(k.trim()).or_insert(v.trim());
        }
    }
    let field = |k: &str| fields.get(k).copied().filter(|v| !v.is_empty());
    let yes = |k: &str| field(k) == Some("true");
    let lists = |k: &str| {
        field(k).map(|v| {
            v.split(';')
                .any(|d| !d.is_empty() && desktop.split(':').any(|have| have == d))
        })
    };
    if field("Type") != Some("Application") || yes("Hidden") || yes("NoDisplay") {
        return None;
    }
    if lists("OnlyShowIn") == Some(false) || lists("NotShowIn") == Some(true) {
        return None;
    }
    let name = field("Name")?;
    let mut goes_by = vec![id.to_lowercase(), name.to_lowercase()];
    goes_by.extend(field("StartupWMClass").map(str::to_lowercase));
    goes_by.extend(program(field("Exec").unwrap_or_default()));
    goes_by.dedup();
    Some(App {
        id: id.into(),
        name: name.into(),
        goes_by,
    })
}

/// The program an `Exec` line runs, past `env` and `NAME=value` words.
fn program(exec: &str) -> Option<String> {
    exec.split_whitespace()
        .map(|w| w.trim_matches('"'))
        .filter(|w| !w.contains('='))
        .map(|w| w.rsplit('/').next().unwrap_or(w).to_lowercase())
        .find(|w| w != "env")
        .filter(|w| !w.is_empty() && !LAUNCHERS.contains(&w.as_str()))
}

/// The one app `wanted` names: its name, or its id or program, else the only
/// app with those words in its name. The error is the wire's
/// `open_not_found`, with the closest name when there is one.
pub fn find<'a>(wanted: &str, apps: &'a [App]) -> Result<&'a App, String> {
    let w = wanted.trim().to_lowercase();
    if w.is_empty() {
        return Err("open_not_found".into());
    }
    let last = |id: &str| id.rsplit('.').next().unwrap_or(id).to_lowercase();
    let exact = |hit: &dyn Fn(&App) -> bool| apps.iter().find(|a| hit(a));
    if let Some(app) = exact(&|a| a.name.to_lowercase() == w)
        .or_else(|| exact(&|a| last(&a.id) == w))
        .or_else(|| exact(&|a| a.goes_by.contains(&w)))
    {
        return Ok(app);
    }
    let words: Vec<&str> = w.split_whitespace().collect();
    let close: Vec<&App> = apps
        .iter()
        .filter(|a| {
            let name = a.name.to_lowercase();
            words.iter().all(|w| name.split_whitespace().any(|n| n == *w))
        })
        .collect();
    match close.as_slice() {
        [one] => Ok(one),
        [first, ..] => Err(format!("open_not_found: did_you_mean={}", first.name)),
        [] => Err("open_not_found".into()),
    }
}

/// A web link `open` may hand to the browser. Nothing else is one: a file,
/// `javascript:` or an app's own scheme stays closed.
pub fn is_web_link(target: &str) -> bool {
    let t = target.trim();
    let rest = t.strip_prefix("https://").or_else(|| t.strip_prefix("http://"));
    rest.is_some_and(|r| !r.is_empty() && !t.chars().any(|c| c.is_whitespace() || c.is_control()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn app(id: &str, body: &str) -> Option<App> {
        entry(id, &format!("[Desktop Entry]\nType=Application\n{body}"), "XFCE")
    }

    #[test]
    fn entries_the_menu_hides_are_not_listed() {
        assert!(app("a", "Name=A\nExec=a").is_some());
        for hidden in [
            "NoDisplay=true",
            "Hidden=true",
            "OnlyShowIn=GNOME;Unity;",
            "NotShowIn=XFCE;",
        ] {
            assert!(app("a", &format!("Name=A\n{hidden}")).is_none(), "{hidden}");
        }
        assert!(app("a", "Name=A\nOnlyShowIn=GNOME;XFCE;").is_some());
        assert!(entry("a", "[Desktop Entry]\nType=Link\nName=A", "XFCE").is_none());
        // Only the entry's own group counts: an action's name is not the app's.
        let ff = app(
            "firefox_firefox",
            "Name=Firefox\nExec=env X=1 /snap/bin/firefox %u\nStartupWMClass=Navigator\n[Desktop Action w]\nName=New Window",
        )
        .unwrap();
        assert_eq!(ff.name, "Firefox");
        assert_eq!(ff.goes_by, ["firefox_firefox", "firefox", "navigator", "firefox"]);
        // A launcher's own name is not the app's: `sh` would match any script.
        assert_eq!(program("sh -c 'x'"), None);
        assert_eq!(program("exo-open --launch WebBrowser %u"), None);
    }

    #[test]
    fn an_app_is_found_by_name_id_or_program_and_never_guessed_between_two() {
        let apps = [
            app("org.xfce.terminal", "Name=Xfce Terminal\nExec=xfce4-terminal").unwrap(),
            app("thunar", "Name=Thunar File Manager\nExec=thunar %U").unwrap(),
            app("printers", "Name=Printer Settings\nExec=scp").unwrap(),
            app("mouse", "Name=Mouse Settings\nExec=m").unwrap(),
        ];
        let id = |w: &str| find(w, &apps).map(|a| a.id.as_str());
        for w in ["xfce terminal", "Terminal", "xfce4-terminal"] {
            assert_eq!(id(w), Ok("org.xfce.terminal"), "{w}");
        }
        assert_eq!(id("File Manager"), Ok("thunar"));
        assert_eq!(
            id("settings"),
            Err("open_not_found: did_you_mean=Printer Settings".into())
        );
        assert_eq!(id("Photoshop"), Err("open_not_found".into()));
        assert_eq!(id(" "), Err("open_not_found".into()));
    }

    #[test]
    fn an_earlier_folder_replaces_an_entry_and_can_hide_it() {
        let d = std::env::temp_dir().join(format!("freefall-apps-{}", std::process::id()));
        let (first, second) = (d.join("own/applications"), d.join("sys/applications"));
        std::fs::create_dir_all(&first).unwrap();
        std::fs::create_dir_all(&second).unwrap();
        let put = |dir: &PathBuf, id: &str, body: &str| {
            std::fs::write(
                dir.join(format!("{id}.desktop")),
                format!("[Desktop Entry]\nType=Application\n{body}"),
            )
            .unwrap();
        };
        put(&second, "firefox", "Name=Firefox\nExec=firefox");
        put(&second, "chromium", "Name=Chromium\nExec=chromium");
        put(&first, "firefox", "Name=Firefox\nExec=/own/firefox-agent");
        put(&first, "chromium", "Name=Chromium\nHidden=true");
        let env = |k: &str| match k {
            "XDG_DATA_HOME" => Some(d.join("home").to_string_lossy().into_owned()),
            "XDG_DATA_DIRS" => Some(format!("{}:{}", d.join("own").display(), d.join("sys").display())),
            _ => None,
        };
        let apps = installed(&folders(&env), "XFCE");
        assert_eq!(apps.len(), 1, "{apps:?}");
        assert!(apps[0].goes_by.contains(&"firefox-agent".to_string()));
        assert_eq!(
            folders(&|k| (k == "HOME").then(|| "/h".into()))[0],
            PathBuf::from("/h/.local/share/applications")
        );
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn only_web_links_go_to_the_browser() {
        assert!(is_web_link("https://example.com/a?b=c") && is_web_link("http://localhost:8000"));
        for no in [
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://",
            "https://a b",
            "mailto:user@example.com",
            "-new",
        ] {
            assert!(!is_web_link(no), "{no}");
        }
    }
}
