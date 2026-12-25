//! `_bridge`: puts the Claude and Antigravity subscriptions into /model. maki talks to it like to any provider with the OpenAI
//! format, only on 127.0.0.1 and with a password made for this start. `claude` and `agy` do the work, with their own tools in the
//! chat's folder and their own session, so only what is new is sent. Each chat keeps its `claude` open, because starting one with
//! its MCP servers takes seconds; `agy` is started for every message.
//! It ends when nominal does.

use crate::ask::{argument, argument_in, near, one_line};
use crate::cli::{self, Job, Kind};
use crate::{Result, sys};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError, mpsc};
use std::time::{Duration, Instant};

const MAX_TRANSCRIPT: usize = 200_000;
const MAX_BODY: usize = 512 * 1024 * 1024;
/// How many programs stay open for the next message, and how long
const MAX_OPEN: usize = 3;
const MAX_IDLE: Duration = Duration::from_secs(60 * 60);
/// One started while the user types is closed again if no message comes
const MAX_SPARE: Duration = Duration::from_secs(10 * 60);
/// The plugin wakes the chat with this when claude said something by itself, because a background command ended
const NEWS: &str = "A command in the background has ended.";
/// maki leaves this in the chat after Esc
const CANCELLED: &str = "[Cancelled by user]";

/// Starts it for the maki that is about to run. Returns the subscriptions it offers.
pub fn attach(maki: &mut Command) -> Vec<&'static str> {
    let kinds: Vec<Kind> = [Kind::Claude, Kind::Gemini].into_iter().filter(|k| k.installed()).collect();
    if kinds.is_empty() {
        return Vec::new();
    }
    let password = format!("{:016x}{:016x}", cli::random(), cli::random());
    let Ok(me) = std::env::current_exe() else { return Vec::new() };
    let mut cmd = Command::new(me);
    cmd.arg("_bridge").env("NOMINAL_BRIDGE_KEY", &password);
    cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null());
    sys::no_window(&mut cmd);
    // Ctrl+C in the terminal is for maki
    #[cfg(unix)]
    std::os::unix::process::CommandExt::process_group(&mut cmd, 0);
    let Ok(mut child) = cmd.spawn() else { return Vec::new() };
    let mut line = String::new();
    if let Some(out) = child.stdout.take() {
        let _ = BufReader::new(out).read_line(&mut line);
    }
    let Ok(port) = line.trim().parse::<u16>() else { return Vec::new() };
    // On Windows it runs until this pipe closes, which is when we end. Elsewhere it watches who its parent is.
    std::mem::forget(child.stdin.take());
    maki.env("NOMINAL_BRIDGE", format!("http://127.0.0.1:{port}")).env("NOMINAL_BRIDGE_KEY", password);
    kinds.into_iter().map(Kind::slug).collect()
}

pub fn run() -> Result<u8> {
    let password = std::env::var("NOMINAL_BRIDGE_KEY").map_err(|_| "_bridge is only for nominal itself")?;
    let listener = TcpListener::bind(("127.0.0.1", 0)).map_err(|e| e.to_string())?;
    write_models();
    #[cfg(unix)]
    let parent = std::os::unix::process::parent_id();
    println!("{}", listener.local_addr().map_err(|e| e.to_string())?.port());
    #[cfg(windows)]
    {
        // With this process, everything it started ends too
        sys::ends_with_us(&mut Command::new(""));
        std::thread::spawn(|| {
            let _ = std::io::stdin().read_to_end(&mut Vec::new());
            std::process::exit(0);
        });
    }
    #[cfg(unix)]
    std::thread::spawn(move || {
        while std::os::unix::process::parent_id() == parent {
            std::thread::sleep(Duration::from_secs(1));
        }
        std::process::exit(0);
    });
    if Kind::Gemini.installed() {
        std::thread::spawn(|| {
            cli::agy_models(true);
            write_models();
        });
    }
    std::thread::spawn(clean_up);
    std::thread::spawn(|| {
        loop {
            std::thread::sleep(Duration::from_secs(1));
            listen();
            close_idle();
        }
    });
    let port = listener.local_addr().map_err(|e| e.to_string())?.port();
    std::thread::spawn(move || {
        // The plugin leaves this file when somebody starts to type
        let file = dir().join(format!("warm-{port}.json"));
        loop {
            std::thread::sleep(Duration::from_millis(100));
            if let Ok(t) = std::fs::read(&file) {
                let _ = std::fs::remove_file(&file);
                if let Ok(v) = serde_json::from_slice(&t) {
                    warm(&v);
                }
            }
        }
    });
    for stream in listener.incoming().flatten() {
        sys::keep_to_ourselves(&stream);
        let password = password.clone();
        std::thread::spawn(move || {
            let Ok(end) = stream.try_clone() else { return };
            sys::keep_to_ourselves(&end);
            let _ = serve(stream, &password);
            let _ = end.shutdown(std::net::Shutdown::Write);
        });
    }
    Ok(0)
}

fn dir() -> PathBuf {
    let d = sys::nominal_dir().unwrap_or_default().join("bridge");
    let _ = std::fs::create_dir_all(&d);
    d
}

/// Which chat belongs to which session is worth keeping for a while, long prompts and pictures only for the run
fn clean_up() {
    for f in std::fs::read_dir(dir()).into_iter().flatten().flatten() {
        let days = f.metadata().and_then(|m| m.modified()).ok().and_then(|t| t.elapsed().ok()).map_or(0, |a| a.as_secs() / 86400);
        let name = f.file_name().to_string_lossy().into_owned();
        if days >= 60
            || (days >= 2
                && (name.starts_with("prompt-") || name.starts_with("image-") || name.starts_with("old-") || name.starts_with("warm-")))
        {
            let _ = std::fs::remove_file(f.path());
        }
    }
}

fn answer(s: &mut TcpStream, status: &str, body: &Value) -> std::io::Result<()> {
    let body = body.to_string();
    write!(s, "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len())
}

fn serve(mut stream: TcpStream, password: &str) -> std::io::Result<()> {
    stream.set_nodelay(true)?;
    let second = stream.try_clone()?;
    sys::keep_to_ourselves(&second);
    let mut reader = BufReader::new(second);
    let mut line = String::new();
    reader.by_ref().take(8192).read_line(&mut line)?;
    let mut parts = line.split_whitespace();
    let (method, path) = (parts.next().unwrap_or("").to_owned(), parts.next().unwrap_or("").to_owned());
    let mut headers = HashMap::new();
    loop {
        let mut h = String::new();
        if reader.by_ref().take(65536).read_line(&mut h)? == 0 || h.trim().is_empty() || headers.len() > 200 {
            break;
        }
        if let Some((k, v)) = h.split_once(':') {
            headers.insert(k.trim().to_lowercase(), v.trim().to_owned());
        }
    }
    let error = |m: &str| json!({"error": {"message": m}});
    if headers.get("authorization").map(String::as_str) != Some(&format!("Bearer {password}")) {
        return answer(&mut stream, "401 Unauthorized", &error("wrong password"));
    }
    let Some((kind, what)) = path.strip_prefix('/').and_then(|p| p.split_once("/v1/")).and_then(|(k, w)| Some((Kind::parse(k)?, w))) else {
        return answer(&mut stream, "404 Not Found", &error("not found"));
    };
    match (method.as_str(), what) {
        ("POST", "chat/completions") => {
            let length = headers.get("content-length").and_then(|l| l.parse().ok()).unwrap_or(0usize);
            if length > MAX_BODY {
                return answer(&mut stream, "413 Payload Too Large", &error("too large"));
            }
            let mut body = vec![0; length];
            reader.read_exact(&mut body)?;
            match serde_json::from_slice(&body) {
                Ok(b) => chat(&mut stream, kind, &b, headers.get("x-nominal-session").map_or("", String::as_str)),
                Err(e) => answer(&mut stream, "400 Bad Request", &error(&e.to_string())),
            }
        }
        _ => answer(&mut stream, "404 Not Found", &error("not found")),
    }
}

/// For the plugin, which maki doesn't let read anything from 127.0.0.1 itself
fn write_models() {
    let claude: Vec<Value> = cli::CLAUDE_MODELS.iter().map(|m| json!({"id": m, "efforts": cli::EFFORTS})).collect();
    let agy: Vec<Value> = cli::agy_models(false).iter().map(|(m, e)| json!({"id": m, "efforts": e})).collect();
    let all = json!({Kind::Claude.slug(): claude, Kind::Gemini.slug(): agy});
    let _ = crate::install::write(&dir().join("models.json"), all.to_string().as_bytes());
}

/// Text of a message; pictures become files the agent can look at
fn text(m: &Value) -> String {
    let c = &m["content"];
    if let Some(t) = c.as_str() {
        return t.into();
    }
    let part = |p: &Value| {
        if let Some(url) = p["image_url"]["url"].as_str() {
            return picture(url).map_or("[picture]".into(), |f| format!("[Picture, look at this file: {}]", f.display()));
        }
        p["text"].as_str().unwrap_or("").to_owned()
    };
    c.as_array().into_iter().flatten().map(part).filter(|t| !t.is_empty()).collect::<Vec<_>>().join("\n")
}

fn picture(url: &str) -> Option<PathBuf> {
    let (head, data) = url.strip_prefix("data:image/")?.split_once(";base64,")?;
    let bytes = base64(data)?;
    let mut h = DefaultHasher::new();
    bytes.hash(&mut h);
    let ext: String = head.chars().filter(char::is_ascii_alphanumeric).take(5).collect();
    let file = dir().join(format!("image-{:x}.{ext}", h.finish()));
    if !file.exists() {
        std::fs::write(&file, bytes).ok()?;
    }
    Some(file)
}

fn base64(s: &str) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(s.len() / 4 * 3);
    let (mut bits, mut n) = (0u32, 0);
    for b in s.bytes().filter(|b| *b != b'=' && !b.is_ascii_whitespace()) {
        let v = match b {
            b'A'..=b'Z' => b - b'A',
            b'a'..=b'z' => b - b'a' + 26,
            b'0'..=b'9' => b - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => return None,
        };
        bits = bits << 6 | v as u32;
        n += 6;
        if n >= 8 {
            n -= 8;
            out.push((bits >> n) as u8);
        }
    }
    Some(out)
}

/// What another model said and did, for one that wasn't there
fn transcript(messages: &[&Value]) -> String {
    let mut parts = Vec::new();
    for m in messages {
        let t = text(m);
        match m["role"].as_str() {
            Some("user") => parts.push(format!("## User\n{t}")),
            Some("assistant") => {
                let mut s = format!("## Assistant\n{t}");
                for c in m["tool_calls"].as_array().into_iter().flatten() {
                    let f = &c["function"];
                    s += &format!(
                        "\n[used {}: {}]",
                        f["name"].as_str().unwrap_or("tool"),
                        one_line(f["arguments"].as_str().unwrap_or(""), 1500)
                    );
                }
                parts.push(s);
            }
            Some("tool") => parts.push(format!("[result: {}]", t.chars().take(3000).collect::<String>())),
            _ => {}
        }
    }
    let all = parts.join("\n\n");
    let mut from = all.len().saturating_sub(MAX_TRANSCRIPT);
    while !all.is_char_boundary(from) {
        from += 1;
    }
    if from > 0 { format!("[The beginning is left out.]\n{}", &all[from..]) } else { all }
}

fn digest(messages: &[&Value]) -> String {
    let mut h = DefaultHasher::new();
    for m in messages {
        m["role"].as_str().hash(&mut h);
        let c = &m["content"];
        if let Some(t) = c.as_str() {
            t.hash(&mut h);
        }
        for p in c.as_array().into_iter().flatten() {
            p["text"].as_str().hash(&mut h);
        }
    }
    format!("{:x}", h.finish())
}

/// The session to go on with, if this chat has one that saw the beginning of `messages`, and what to send
fn plan(state: &Value, messages: &[&Value], cwd: &str) -> (Option<String>, String) {
    let n = state["count"].as_u64().unwrap_or(0) as usize;
    let known = n > 0 && n <= messages.len() && state["cwd"] == cwd && state["digest"] == digest(&messages[..n]).as_str();
    if let (true, Some(session)) = (known, state["session"].as_str()) {
        let mut rest = &messages[n..];
        // Its own answer, or how far it got
        if (state["answered"] == true || state["stopped"] == true)
            && rest.first().is_some_and(|m| m["role"] == "assistant" && m["tool_calls"].is_null())
        {
            rest = &rest[1..];
        }
        let rest: Vec<&Value> = rest.iter().copied().filter(|m| text(m).trim() != CANCELLED).collect();
        let prompt = if rest.is_empty() {
            "Continue where you stopped.".into()
        } else if rest.iter().all(|m| m["role"] == "user") {
            rest.iter().map(|m| text(m)).collect::<Vec<_>>().join("\n\n")
        } else {
            format!(
                "Meanwhile another model went on with this conversation. Here is what you missed, ending with the message to answer now:\n\n{}",
                transcript(&rest)
            )
        };
        return (Some(session.into()), prompt);
    }
    let prompt = if messages.iter().all(|m| m["role"] == "user") {
        messages.iter().map(|m| text(m)).collect::<Vec<_>>().join("\n\n")
    } else {
        format!(
            "Another model had the conversation below with the user in this folder. You take over: answer the last message.\n\n{}",
            transcript(messages)
        )
    };
    (None, prompt)
}

/// maki tells about plan mode in the messages, the last word counts
fn planning(messages: &[&Value]) -> bool {
    let last = |what: &str| messages.iter().rposition(|m| text(m).contains(what));
    match (last("Plan mode ACTIVE"), last("Plan mode ended.")) {
        (Some(on), Some(off)) => on > off,
        (on, _) => on.is_some(),
    }
}

/// How to give work to the other providers, and the user's own instructions. `helper` is the model the user assigned
/// with # in /model, empty when there is none.
fn system(kind: Kind, helper: &str) -> String {
    let mut s = system_text(kind);
    if !helper.is_empty() {
        s += &helper_sentence(kind, helper);
    }
    s
}

/// What the program is told about the assigned model: Claude's own subagents when it can have that model itself,
/// a worker of its own otherwise
fn helper_sentence(kind: Kind, helper: &str) -> String {
    let me = std::env::current_exe().unwrap_or_default().to_string_lossy().replace('\\', "/");
    if kind == Kind::Claude
        && let Some(id) = helper.strip_prefix("claude-sub/")
    {
        // The Agent tool takes the short name: claude-haiku-5-5 -> haiku
        let alias = id.strip_prefix("claude-").unwrap_or(id).split('-').next().unwrap_or(id);
        format!(
            " The user has chosen {helper} for simple work: hand long or broad reading (many files, long logs or \
             documents, summaries) and several independent searches at once to your own subagents with model \
             \"{alias}\" — always name it, a subagent otherwise runs on the model of this chat. What you can do in \
             a few calls, and what needs judgement, stays with you."
        )
    } else {
        format!(
            " The user has chosen {helper} for simple work: hand long or broad reading (many files, long logs or \
             documents, summaries) and several independent searches at once to it, with \"{me}\" agent run \
             --read-only --model {helper}. What you can do in a few calls, and what needs judgement, stays with you."
        )
    }
}

fn system_text(kind: Kind) -> String {
    let me = std::env::current_exe().unwrap_or_default().to_string_lossy().replace('\\', "/");
    let mut s = format!(
        "You run inside nominal, a terminal chat: the user sees your text as Markdown. You can give work to agents of other providers \
         on the user's own subscriptions, in the shell: \"{me}\" agent run --agent claude|gemini|mistral [--model <model>] \
         [--read-only] [--name <short name>] \"<the whole task>\". It waits for the agent and prints its report. Run each as a background \
         command of its own. At most 4 at the same time, your own subagents included, unless the user asks for more: then as many as \
         they ask for, there is no technical limit. The user sees all of them live. The agents see nothing of this conversation. \"{me}\" agent models \
         lists the models. Use them when the user asks for another model, an agent or a worker, or for a second opinion."
    );
    if kind == Kind::Claude {
        s += " Run commands that take long (servers, watchers, big builds, downloads) in the background: you stay open between the \
              messages, so they go on, and you hear when one ends. The user can move a running command there with Ctrl+B.";
    }
    // AGENTS.md is only for DeepSeek V4.1 Flash, which never comes through here (instructions_for() in commands.lua)
    let file = if kind == Kind::Claude { "CLAUDE.md" } else { "OTHER.md" };
    let own = sys::nominal_dir().and_then(|d| std::fs::read_to_string(d.join(file)).map_err(|e| e.to_string())).unwrap_or_default();
    if !own.trim().is_empty() {
        s += &format!(" The user's standing instructions: {}", one_line(&own, 8000));
    }
    s
}

struct Out<'a> {
    stream: &'a mut TcpStream,
    model: String,
    wrote: bool,
}

impl Out<'_> {
    fn send(&mut self, v: &Value) -> std::io::Result<()> {
        write!(self.stream, "data: {v}\n\n")
    }
    fn end(&mut self, usage: &Value) -> std::io::Result<()> {
        self.delta(json!({}), Some("stop"))?;
        self.send(&json!({"choices": [], "usage": usage}))?;
        write!(self.stream, "data: [DONE]\n\n")
    }
    fn delta(&mut self, delta: Value, finish: Option<&str>) -> std::io::Result<()> {
        let v = json!({"id": "nominal", "object": "chat.completion.chunk", "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]});
        self.send(&v)
    }
    fn text(&mut self, t: &str) -> std::io::Result<()> {
        self.wrote |= !t.is_empty();
        self.delta(json!({"content": t}), None)
    }
}

/// What a chat has used and what it does right now, in a file for the plugin that shows it
#[derive(Default)]
struct Spent {
    chat: String,
    /// The folder of the chat
    cwd: String,
    /// What the step going on has read
    input: u64,
    /// What this answer wrote, over all its steps
    written: u64,
    /// Messages of subagents already counted: each comes once per block
    counted: HashSet<String>,
    calls: usize,
    /// What each tool was started with, and the tool behind each background command
    commands: HashMap<String, String>,
    tasks: HashMap<String, String>,
    /// Its list of what is to do: id, text, state
    todo: Vec<Todo>,
    /// For maki
    usage: Value,
    pace: Pace,
}

/// One entry of claude's task list
#[derive(Clone, Debug, PartialEq)]
struct Todo {
    /// The number claude gives it, and until that is known the id of the call
    id: String,
    text: String,
    state: String,
}

/// Tools that only keep the task list. It is shown as a list, so they get no line in the chat.
fn keeps_list(tool: &str) -> bool {
    matches!(tool, "TodoWrite" | "TaskCreate" | "TaskUpdate" | "TaskList" | "TaskGet")
}

/// What a call does to the list. True if it changed.
fn list_call(list: &mut Vec<Todo>, call: &str, name: &str, input: &Value) -> bool {
    let text = |v: &Value| one_line(v.as_str().unwrap_or(""), 160);
    match name {
        "TodoWrite" => {
            let all = input["todos"].as_array().into_iter().flatten();
            *list = all.map(|t| Todo { id: String::new(), text: text(&t["content"]), state: text(&t["status"]) }).collect();
        }
        "TaskCreate" => {
            // A list that is done makes room for a new one
            if list.iter().all(|t| t.state == "completed") {
                list.clear();
            }
            list.push(Todo { id: call.into(), text: text(&input["subject"]), state: "pending".into() });
        }
        "TaskUpdate" => {
            let id = input["taskId"].as_str().map_or_else(|| input["taskId"].to_string(), str::to_owned);
            let Some(at) = list.iter().position(|t| t.id == id) else { return false };
            if input["status"] == "deleted" {
                list.remove(at);
                return true;
            }
            if input["status"].is_string() {
                list[at].state = text(&input["status"]);
            }
            if input["subject"].is_string() {
                list[at].text = text(&input["subject"]);
            }
        }
        _ => return false,
    }
    true
}

/// The result of a TaskCreate tells the number: "Task #3 created successfully: ..."
fn list_number(list: &mut [Todo], call: &str, content: &Value, extra: &Value) {
    let Some(t) = list.iter_mut().find(|t| t.id == call) else { return };
    let said = content.as_str().or(content[0]["text"].as_str()).unwrap_or("");
    let number: String = said.split('#').nth(1).unwrap_or("").chars().take_while(char::is_ascii_digit).collect();
    let id = extra["task"]["id"].as_str().map_or(number, str::to_owned);
    if !id.is_empty() {
        t.id = id;
    }
}

/// How fast the answer comes
#[derive(Default)]
struct Pace {
    /// When the model was asked: the message was sent, or its tools were done
    asked: Option<Instant>,
    /// When this step began to come, and how many characters since
    began: Option<Instant>,
    chars: usize,
    told: Option<Instant>,
    phase: &'static str,
    /// Tokens and seconds of the steps that are done
    tokens: u64,
    seconds: f64,
    first: Option<u64>,
    rate: Option<f64>,
    /// The end of what it thinks. Some models only tell how much that is.
    thought: String,
    thinking: u64,
    call: Call,
}

/// A tool call that is still being written: a long file takes many seconds, and nobody should have to guess what goes on
#[derive(Default)]
struct Call {
    id: String,
    name: String,
    /// The beginning of its input, until the file is known
    json: String,
    file: Option<String>,
    lines: usize,
    /// The chat hasn't been told yet
    new: bool,
}

/// The file in the unfinished input of a tool, once its name is there completely
fn file_in(json: &str) -> Option<String> {
    let at = ["\"file_path\"", "\"notebook_path\""].iter().find_map(|k| json.find(k).map(|i| i + k.len()))?;
    let rest = json[at..].trim_start().strip_prefix(':')?.trim_start();
    let mut escaped = false;
    let end = rest.char_indices().skip(1).find(|(_, c)| {
        let end = *c == '"' && !escaped;
        escaped = *c == '\\' && !escaped;
        end
    })?;
    serde_json::from_str(&rest[..=end.0]).ok()
}

impl Pace {
    /// Something of the answer arrived. True if the plugin should hear about it now.
    fn heard(&mut self, phase: &'static str, chars: usize) -> bool {
        let now = Instant::now();
        self.began.get_or_insert(now);
        if self.first.is_none() {
            self.first = self.asked.map(|a| a.elapsed().as_millis() as u64);
        }
        self.chars += chars;
        let new = std::mem::replace(&mut self.phase, phase) != phase;
        if !new && self.told.is_some_and(|t| t.elapsed() < Duration::from_millis(120)) {
            return false;
        }
        self.told = Some(now);
        // About four characters are one token; the real number comes at the end of the step
        let s = self.began.map_or(0.0, |b| b.elapsed().as_secs_f64());
        if s > 0.5 && self.chars > 40 {
            self.rate = Some(self.chars as f64 / 4.0 / s);
        }
        true
    }

    /// The step is over and wrote this much
    fn step(&mut self, tokens: u64) {
        let s = self.began.take().map_or(0.0, |b| b.elapsed().as_secs_f64());
        self.chars = 0;
        self.thought.clear();
        self.thinking = 0;
        // What came in one piece says nothing about the speed
        if s > 0.2 && tokens > 10 {
            self.tokens += tokens;
            self.seconds += s;
            self.rate = Some(self.tokens as f64 / self.seconds);
        }
    }

    fn show(&self) -> Value {
        // From the beginning of a sentence, if there is one near
        let thought = self.thought.trim();
        let from = thought.trim_end_matches(['.', '\n']).rfind(['\n', '.']).map_or(0, |i| i + 1);
        let (doing, lines) = match self.phase {
            "thinking" if thought.is_empty() && self.thinking > 0 => (format!("{} tokens", self.thinking), 0),
            "thinking" => (one_line(&thought[from..], 160), 0),
            "preparing" => (format!("{} {}", self.call.name, self.call.file.as_deref().unwrap_or("")).trim().to_owned(), self.call.lines),
            _ => (String::new(), 0),
        };
        json!({"phase": self.phase, "doing": doing, "lines": lines, "first": self.first, "rate": self.rate.map(f64::round),
            "writing": self.chars / 4, "measured": self.seconds > 0.0})
    }
}

fn now_ms() -> u64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_millis() as u64)
}

impl Spent {
    fn new(chat: &str) -> Spent {
        Spent { chat: chat.into(), usage: json!({}), ..Default::default() }
    }

    fn change(&self, f: impl FnOnce(&mut Value)) {
        static ALL: Mutex<Option<HashMap<String, Value>>> = Mutex::new(None);
        if self.chat.is_empty() {
            return;
        }
        let file = dir().join(format!("spent-{}.json", self.chat));
        let mut all = lock(&ALL);
        let v = all.get_or_insert_default().entry(self.chat.clone()).or_insert_with(|| {
            let old: Value = std::fs::read(&file).ok().and_then(|t| serde_json::from_slice(&t).ok()).unwrap_or_default();
            json!({"read": old["read"].as_u64().unwrap_or(0), "written": old["written"].as_u64().unwrap_or(0),
                "started": 0, "steps": [], "changed": [], "running": {}, "background": [], "ended": {}, "workers": {}, "news": 0})
        });
        f(v);
        let _ = crate::install::write(&file, v.to_string().as_bytes());
    }

    fn begin(&mut self) {
        self.written = 0;
        self.counted.clear();
        self.pace = Pace { asked: Some(Instant::now()), phase: "waiting", ..Default::default() };
        let pace = self.pace.show();
        // What is still open goes on, a list that is done has been seen
        if self.todo.iter().all(|t| t.state == "completed") {
            self.todo.clear();
        }
        self.tell_todo();
        self.change(|v| {
            v["pace"] = pace;
            v["started"] = now_ms().into();
            v["steps"] = json!([]);
            v["changed"] = json!([]);
            v["running"] = json!({});
            v["steer"] = 0.into();
            // Only those in the background live longer than the answer that started them
            if let Some(w) = v["workers"].as_object_mut() {
                w.retain(|_, w| (w["background"] == true || w["live"] == true) && w["ended"].is_null());
            }
        });
    }

    fn set(&self, key: &str, value: Value) {
        self.change(|v| v[key] = value);
    }

    fn tell_todo(&self) {
        self.set("todo", self.todo.iter().map(|t| json!({"text": t.text, "state": t.state})).collect());
    }

    fn step(&mut self, read: u64, written: u64, cached: u64, main: bool) {
        if main {
            self.written += written;
            // How full the context is: the last step read all steps before it. maki counts only the prompt for that.
            self.usage = json!({"prompt_tokens": read + written, "completion_tokens": self.written,
                "prompt_tokens_details": {"cached_tokens": cached}});
        }
        self.change(|v| {
            v["read"] = (v["read"].as_u64().unwrap_or(0) + read).into();
            v["written"] = (v["written"].as_u64().unwrap_or(0) + written).into();
            if main {
                v["context"] = (read + written).into();
            }
        });
    }

    /// id: one tool, or all that run
    fn finish(&self, id: Option<&str>, size: usize, failed: bool) {
        self.change(|v| {
            let ids: Vec<String> = v["running"].as_object().into_iter().flatten().map(|(k, _)| k.clone()).collect();
            for k in ids.into_iter().filter(|k| id.is_none_or(|i| i == k)) {
                let Some(t) = v["running"].as_object_mut().and_then(|r| r.remove(&k)) else { continue };
                let ms = now_ms().saturating_sub(t["at"].as_u64().unwrap_or(0));
                if let Some(steps) = v["steps"].as_array_mut().filter(|s| s.len() < 300) {
                    steps.push(json!({"id": k, "name": t["name"], "what": t["what"], "ms": ms, "tokens": size / 4, "failed": failed}));
                }
            }
        });
    }

    /// A file claude has edited, with what was in it before: for /undo and /diff
    fn edited(&self, r: &Value) {
        let (Some(path), true) = (r["filePath"].as_str(), r["structuredPatch"].is_array()) else { return };
        self.change(|v| {
            let Some(all) = v["changed"].as_array_mut().filter(|a| !a.iter().any(|f| f["path"] == path)) else { return };
            let mut f = json!({"path": path});
            if let Some(old) = r["originalFile"].as_str() {
                // claude tells it with plain line ends
                let windows = !old.contains('\r') && std::fs::read(path).is_ok_and(|b| b.windows(2).any(|w| w == b"\r\n"));
                let old = if windows { old.replace('\n', "\r\n") } else { old.to_owned() };
                let copy = dir().join(format!("old-{:016x}", cli::random()));
                if std::fs::write(&copy, old).is_ok() {
                    f["copy"] = copy.to_string_lossy().into();
                }
            } else if r["type"] == "create" {
                f["missing"] = true.into();
            }
            all.push(f);
        });
    }

    fn pace(&mut self, e: &Value) {
        let content = |t: &str| e["message"]["content"].as_array().is_some_and(|c| c.iter().any(|c| c["type"] == t));
        let written = |u: &Value| u["output_tokens"].as_u64().unwrap_or(0);
        let tell = match e["type"].as_str() {
            Some("stream_event") => {
                let (event, d) = (&e["event"], &e["event"]["delta"]);
                if event["type"] == "message_delta" {
                    self.pace.step(written(&event["usage"]));
                    true
                } else if event["content_block"]["type"] == "tool_use" {
                    let text = |k: &str| event["content_block"][k].as_str().unwrap_or("").to_owned();
                    self.pace.call = Call { id: text("id"), name: text("name"), ..Default::default() };
                    self.pace.heard("preparing", 0)
                } else if event["content_block"]["type"] == "thinking" {
                    self.pace.thought.clear();
                    self.pace.heard("thinking", 0)
                } else if let Some(t) = d["text"].as_str() {
                    self.pace.heard("writing", t.len())
                } else if let Some(t) = d["thinking"].as_str() {
                    let all = &mut self.pace.thought;
                    all.push_str(t);
                    if all.len() > 2000 {
                        let from = (all.len() - 600..).find(|i| all.is_char_boundary(*i)).unwrap_or(0);
                        all.drain(..from);
                    }
                    self.pace.heard("thinking", t.len())
                } else if let Some(t) = d["partial_json"].as_str() {
                    let call = &mut self.pace.call;
                    call.lines += t.matches("\\n").count();
                    if call.file.is_none() && call.json.len() < 4000 {
                        call.json.push_str(t);
                        call.file = file_in(&call.json).map(|f| near(&f, &self.cwd));
                        call.new = call.file.is_some();
                    }
                    self.pace.heard("preparing", t.len())
                } else if event["type"] == "message_start" {
                    self.pace.heard("thinking", 0)
                } else {
                    false
                }
            }
            Some("system") if e["subtype"] == "thinking_tokens" => {
                self.pace.thinking = e["estimated_tokens"].as_u64().unwrap_or(0);
                self.pace.heard("thinking", e["estimated_tokens_delta"].as_u64().unwrap_or(0) as usize * 4)
            }
            Some("assistant") if content("tool_use") => {
                self.pace.phase = "tool";
                true
            }
            // agy tells the tokens here, claude has told them before
            Some("assistant") if self.pace.began.is_some() && self.pace.chars > 0 && e["event"].is_null() => {
                let n = written(&e["message"]["usage"]);
                // claude sends every block as a message of its own, with a number from the start of the step
                if n > 0 && e["message"]["id"].is_null() {
                    self.pace.step(n);
                }
                n > 0
            }
            Some("user") if content("tool_result") => {
                self.pace.phase = "waiting";
                true
            }
            _ => false,
        };
        if tell {
            self.set("pace", self.pace.show());
        }
    }

    /// A subagent of claude itself, from its call on
    fn worker(&self, id: &str, input: &Value) {
        let text = |k: &str| input[k].as_str().unwrap_or("");
        let w = json!({"id": id, "name": text("description"), "task": text("prompt"), "kind": text("subagent_type"), "model": input["model"], "effort": input["effort"],
            "background": input["run_in_background"] == true, "status": "running", "started": now_ms(), "tools": 0, "step": "starting"});
        self.change(|v| v["workers"][id] = w);
    }

    /// claude tells about every subagent when it starts and ends, also about those that another one started, that go on after
    /// a message, or that it starts when nobody asked it anything
    fn worker_task(&self, e: &Value) {
        let Some(id) = e["tool_use_id"].as_str().or(e["task_id"].as_str()) else { return };
        self.change(|v| {
            let w = &mut v["workers"][id];
            match e["subtype"].as_str() {
                Some("task_started") => {
                    if !w.is_object() {
                        *w = json!({"id": id, "name": e["description"], "task": e["prompt"].as_str().unwrap_or(""), "started": now_ms(), "tools": 0,
                            "step": "starting"});
                    }
                    w["status"] = "running".into();
                    w["live"] = true.into();
                    w["ended"] = Value::Null;
                }
                Some("task_progress") if w.is_object() && e["description"].is_string() => w["step"] = e["description"].clone(),
                _ => {}
            }
            // Asking for one that isn't there has made an empty one
            if let Some(all) = v["workers"].as_object_mut() {
                all.retain(|_, w| w.is_object());
            }
        });
    }

    /// Which model and effort it really works with
    fn worker_runs_on(&self, id: &str, e: &Value) {
        let Some((task, _)) = self.tasks.iter().find(|(_, i)| *i == id) else { return };
        let Some(on) = cli::claude_runs_on(e["session_id"].as_str().unwrap_or(""), Some(task)) else { return };
        self.change(|v| {
            if let Some(w) = v["workers"].as_object_mut().and_then(|all| all.get_mut(id)) {
                w["runs_on"] = on;
            }
        });
    }

    /// The answer was stopped, or the program has ended (all): nobody will tell about them any more
    fn stop_workers(&self, all: bool) {
        self.change(|v| {
            for w in v["workers"].as_object_mut().into_iter().flat_map(|w| w.values_mut()) {
                if w["ended"].is_null() && (all || w["background"] != true) {
                    w["status"] = "stopped".into();
                    w["ended"] = now_ms().into();
                }
            }
        });
    }

    fn worker_step(&self, e: &Value) {
        let (Some(id), m) = (e["parent_tool_use_id"].as_str(), &e["message"]) else { return };
        let n = |k: &str| m["usage"][k].as_u64().unwrap_or(0);
        let context = n("input_tokens") + n("cache_creation_input_tokens") + n("cache_read_input_tokens") + n("output_tokens");
        self.change(|v| {
            let Some(w) = v["workers"].as_object_mut().and_then(|all| all.get_mut(id)) else { return };
            if context > 0 {
                w["context"] = context.into();
            }
            if m["model"].is_string() {
                w["model"] = m["model"].clone();
            }
            for c in m["content"].as_array().into_iter().flatten() {
                if c["type"] == "tool_use" {
                    w["tools"] = (w["tools"].as_u64().unwrap_or(0) + 1).into();
                    w["step"] = format!("▸ {} {}", c["name"].as_str().unwrap_or("tool"), argument(&c["input"])).into();
                } else if let Some(t) = c["text"].as_str().filter(|t| !t.trim().is_empty()) {
                    w["report"] = t.trim().into();
                    w["step"] = one_line(t, 160).into();
                } else {
                    continue;
                }
                let step = w["step"].clone();
                match w["steps"].as_array_mut() {
                    Some(all) => {
                        if all.len() >= 60 {
                            all.remove(0);
                        }
                        all.push(step);
                    }
                    None => w["steps"] = json!([step]),
                }
            }
        });
    }

    /// The answer to its call: its report, or only that it runs in the background now
    fn worker_result(&self, e: &Value) {
        let results: Vec<&Value> =
            e["message"]["content"].as_array().into_iter().flatten().filter(|c| c["type"] == "tool_result").collect();
        if results.is_empty() {
            return;
        }
        let later = e["tool_use_result"]["isAsync"] == true || e["tool_use_result"]["status"] == "async_launched";
        self.change(|v| {
            for c in results {
                let id = c["tool_use_id"].as_str().unwrap_or("");
                let Some(w) = v["workers"].as_object_mut().and_then(|all| all.get_mut(id)) else { continue };
                if later {
                    w["background"] = true.into();
                    continue;
                }
                w["status"] = if c["is_error"] == true { "error" } else { "done" }.into();
                w["ended"] = now_ms().into();
                let parts = c["content"].as_array().into_iter().flatten().filter_map(|p| p["text"].as_str());
                let text = c["content"].as_str().map_or_else(|| parts.collect::<Vec<_>>().join("\n\n"), str::to_owned);
                if !text.trim().is_empty() {
                    w[if c["is_error"] == true { "error" } else { "report" }] = text.trim().into();
                }
            }
        });
    }

    fn note(&mut self, kind: Kind, e: &Value) {
        let n = |u: &Value, k: &str| u[k].as_u64().unwrap_or(0);
        let read = |u: &Value| n(u, "input_tokens") + n(u, "cache_creation_input_tokens") + n(u, "cache_read_input_tokens");
        let main = !e["parent_tool_use_id"].is_string();
        let running = self.calls > 0;
        if main {
            self.pace(e);
        } else if e["type"] == "assistant" {
            self.worker_step(e);
            self.worker_runs_on(e["parent_tool_use_id"].as_str().unwrap_or(""), e);
        }
        match e["type"].as_str() {
            // How much a step wrote is only known at its end
            Some("stream_event") if main && e["event"]["type"] == "message_delta" => {
                let u = &e["event"]["usage"];
                let all = if read(u) > 0 { read(u) } else { self.input };
                self.step(all, n(u, "output_tokens"), n(u, "cache_read_input_tokens"), true);
            }
            // agy doesn't tell when a tool is done, but then it goes on
            Some("stream_event") if kind == Kind::Gemini && running => {
                self.calls = 0;
                self.finish(None, 0, false);
            }
            Some("assistant") => {
                let u = &e["message"]["usage"];
                let id = e["message"]["id"].as_str().unwrap_or("");
                if main && kind == Kind::Claude {
                    self.input = read(u);
                } else if read(u) > 0 && (main || self.counted.insert(id.into())) {
                    self.step(read(u), n(u, "output_tokens"), n(u, "cache_read_input_tokens"), main);
                }
                for c in e["message"]["content"].as_array().into_iter().flatten().filter(|c| c["type"] == "tool_use") {
                    if kind == Kind::Gemini && running {
                        self.finish(None, 0, false);
                    }
                    self.calls += 1;
                    let id = c["id"].as_str().map_or_else(|| format!("call-{}", self.calls), str::to_owned);
                    let what = one_line(&argument_in(&c["input"], &self.cwd), 200);
                    if matches!(c["name"].as_str(), Some("Task" | "Agent")) {
                        self.worker(&id, &c["input"]);
                    }
                    if !main {
                        continue; // a step of a worker, which its own line shows
                    }
                    let name = c["name"].as_str().unwrap_or("");
                    if keeps_list(name) {
                        if list_call(&mut self.todo, &id, name, &c["input"]) {
                            self.tell_todo();
                        }
                        continue;
                    }
                    self.commands.insert(id.clone(), what.clone());
                    self.change(|v| v["running"][id] = json!({"name": c["name"], "what": what, "at": now_ms()}));
                }
            }
            Some("user") => {
                self.worker_result(e);
                for c in e["message"]["content"].as_array().into_iter().flatten().filter(|c| c["type"] == "tool_result") {
                    self.worker_runs_on(c["tool_use_id"].as_str().unwrap_or(""), e);
                }
                self.edited(&e["tool_use_result"]);
                for c in e["message"]["content"].as_array().into_iter().flatten().filter(|c| c["type"] == "tool_result") {
                    list_number(&mut self.todo, c["tool_use_id"].as_str().unwrap_or(""), &c["content"], &e["tool_use_result"]);
                    let size = c["content"].as_str().map_or_else(
                        || c["content"].as_array().into_iter().flatten().filter_map(|p| p["text"].as_str()).map(str::len).sum(),
                        str::len,
                    );
                    self.finish(c["tool_use_id"].as_str(), size, c["is_error"] == true);
                }
            }
            Some("system") if e["subtype"] == "task_progress" => {
                self.worker_task(e);
                self.worker_runs_on(e["tool_use_id"].as_str().unwrap_or(""), e);
            }
            Some("system") if e["subtype"] == "task_started" => {
                if e["task_type"] == "local_agent" {
                    self.worker_task(e);
                }
                if let (Some(task), Some(id)) = (e["task_id"].as_str(), e["tool_use_id"].as_str()) {
                    self.tasks.insert(task.into(), id.into());
                }
            }
            Some("system") if e["subtype"] == "task_notification" => {
                if let Some(id) = e["tool_use_id"].as_str().or(e["task_id"].as_str()) {
                    self.worker_runs_on(id, e);
                    self.change(|v| {
                        v["ended"][id] = e["status"].clone();
                        let w = &mut v["workers"][id];
                        if w.is_object() {
                            w["status"] = if e["status"] == "completed" { "done".into() } else { e["status"].clone() };
                            w["ended"] = now_ms().into();
                        } else if let Some(all) = v["workers"].as_object_mut() {
                            all.remove(id);
                        }
                    });
                }
            }
            Some("system") if e["subtype"] == "background_tasks_changed" => {
                let one = |t: &Value| {
                    let id = t["task_id"].as_str().and_then(|t| self.tasks.get(t));
                    json!({"name": t["description"], "at": t["start_time"], "id": id, "what": id.and_then(|i| self.commands.get(i))})
                };
                let all: Value = e["tasks"].as_array().into_iter().flatten().map(one).collect();
                self.set("background", all);
            }
            _ => {}
        }
    }
}

/// A running claude or agy
struct Program {
    child: Child,
    stdin: Option<ChildStdin>,
    lines: mpsc::Receiver<Value>,
    errors: std::thread::JoinHandle<String>,
    /// What it was started with: another model or folder needs another one
    look: String,
    session: Value,
    used: Instant,
    spent: Spent,
    /// What it said while nobody listened
    news: Vec<String>,
    /// How many commands it runs in the background
    background: usize,
    /// It works by itself right now
    own: bool,
    /// Messages sent while it works, that it hasn't taken yet
    steering: Vec<String>,
}

impl Program {
    fn start(mut cmd: Command, input: String, look: String, open: bool, chat: &str) -> std::io::Result<Program> {
        #[cfg(unix)]
        sys::ends_with_us(&mut cmd);
        // The workers it starts are shown in this chat
        if !chat.is_empty() {
            cmd.env("NOMINAL_CHAT", chat);
        }
        let cwd = cmd.get_current_dir().map_or_else(String::new, |d| d.to_string_lossy().into_owned());
        let mut child = spawn(cmd)?;
        sys::watch(&child);
        let mut stdin = child.stdin.take();
        if open {
            stdin.as_mut().map_or(Ok(()), |s| s.write_all(input.as_bytes()))?;
        } else if let Some(mut s) = stdin.take() {
            std::thread::spawn(move || s.write_all(input.as_bytes()));
        }
        let (send, lines) = mpsc::channel();
        let mut errors = child.stderr.take();
        let errors = std::thread::spawn(move || {
            let mut b = Vec::new();
            let _ = errors.as_mut().map(|e| e.read_to_end(&mut b));
            String::from_utf8_lossy(&b).trim().to_owned()
        });
        if let Some(o) = child.stdout.take() {
            std::thread::spawn(move || {
                for line in BufReader::new(o).split(b'\n').map_while(std::result::Result::ok) {
                    if serde_json::from_slice::<Value>(&line).is_ok_and(|v| send.send(v).is_err()) {
                        break;
                    }
                }
            });
        }
        Ok(Program {
            child,
            stdin,
            lines,
            errors,
            look,
            session: Value::Null,
            used: Instant::now(),
            spent: Spent { cwd, ..Spent::new(chat) },
            news: Vec::new(),
            background: 0,
            own: false,
            steering: Vec::new(),
        })
    }

    /// Everything it says goes through here
    fn note(&mut self, e: &Value) {
        self.spent.note(Kind::Claude, e);
        if e["subtype"] == "background_tasks_changed" {
            self.background = e["tasks"].as_array().map_or(0, Vec::len);
        }
    }

    /// Said by itself, not as an answer
    fn hear(&mut self, e: &Value) {
        self.note(e);
        // From the first word on, so that the chat waits for the end of it and nobody closes it
        let own = matches!(e["type"].as_str(), Some("assistant" | "stream_event")) && !e["parent_tool_use_id"].is_string();
        if e["type"] == "result" {
            self.works(false);
        } else if own {
            self.works(true);
        }
        if e["type"] == "assistant" && !e["parent_tool_use_id"].is_string() {
            let parts = e["message"]["content"].as_array().into_iter().flatten().filter_map(|c| c["text"].as_str());
            self.news.extend(parts.filter(|t| !t.trim().is_empty()).map(str::to_owned));
        } else if e["type"] == "result" && !self.news.is_empty() {
            self.spent.set("news", 1.into());
        }
    }

    /// Does it work although nobody asked, because workers or a command in the background are done?
    fn works(&mut self, own: bool) {
        if self.own != own {
            self.own = own;
            self.spent.set("own", u8::from(own).into());
        }
    }

    fn write(&mut self, line: &str) -> bool {
        self.stdin.as_mut().is_some_and(|s| s.write_all(line.as_bytes()).is_ok())
    }

    /// Ends the answer but not the program. False if it doesn't listen.
    fn interrupt(&mut self) -> bool {
        let stop = json!({"type": "control_request", "request_id": "stop", "request": {"subtype": "interrupt"}});
        let until = Instant::now() + Duration::from_secs(5);
        self.write(&format!("{stop}\n"))
            && loop {
                match self.lines.recv_timeout(until.saturating_duration_since(Instant::now())) {
                    Ok(e) if e["type"] == "result" => break true,
                    Ok(e) => self.note(&e),
                    Err(_) => break false,
                }
            }
    }

    /// Lets it end by itself first, so that its MCP servers end too
    fn close(mut self) {
        self.works(false);
        self.spent.set("background", json!([]));
        self.spent.stop_workers(true);
        drop(self.stdin.take());
        for _ in 0..50 {
            if !matches!(self.child.try_wait(), Ok(None)) {
                return;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        cli::kill(&mut self.child);
        let _ = self.child.wait();
    }
}

/// Linux ends a program together with the thread that started it, so one thread that never ends starts them all
fn spawn(cmd: Command) -> std::io::Result<Child> {
    type Order = (Command, mpsc::Sender<std::io::Result<Child>>);
    static STARTER: OnceLock<Mutex<mpsc::Sender<Order>>> = OnceLock::new();
    let starter = STARTER.get_or_init(|| {
        let (send, orders) = mpsc::channel::<Order>();
        std::thread::spawn(move || {
            for (mut cmd, answer) in orders {
                let _ = answer.send(cmd.spawn());
            }
        });
        Mutex::new(send)
    });
    let (send, answer) = mpsc::channel();
    let gone = || std::io::Error::other("the bridge is ending");
    lock(starter).send((cmd, send)).map_err(|_| gone())?;
    answer.recv().map_err(|_| gone())?
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The open program of each chat. The lock of a chat is held for its whole turn.
type Seat = Arc<Mutex<Option<Program>>>;
static OPEN: Mutex<Option<HashMap<String, Seat>>> = Mutex::new(None);

fn seat(chat: &str) -> Seat {
    lock(&OPEN).get_or_insert_default().entry(chat.to_owned()).or_default().clone()
}

/// One claude that was started while the user typed: it has loaded its settings and MCP servers when the message comes
struct Spare {
    program: Program,
    chat: String,
    resume: Option<String>,
}
static SPARE: Mutex<Option<Spare>> = Mutex::new(None);

fn close_spare(s: Option<Spare>) {
    if let Some(s) = s {
        std::thread::spawn(|| s.program.close());
    }
}

fn chat_name(session: &str) -> String {
    session.chars().filter(|c| c.is_ascii_alphanumeric() || *c == '-').take(80).collect()
}

/// The session claude had in this chat and folder, and the seat it may still sit in
fn known_session(name: &str, cwd: &str) -> Option<(String, Seat)> {
    let start = format!("{}-{name}-", Kind::Claude.program());
    std::fs::read_dir(dir())
        .ok()?
        .flatten()
        .filter(|f| f.file_name().to_string_lossy().strip_prefix(&start).is_some_and(|r| !r.trim_end_matches(".json").contains('-')))
        .filter_map(|f| {
            let v: Value = serde_json::from_slice(&std::fs::read(f.path()).ok()?).ok()?;
            let session = v["session"].as_str().filter(|_| v["cwd"] == cwd)?.to_owned();
            Some((f.metadata().ok()?.modified().ok()?, session, f.path()))
        })
        .max_by_key(|(t, ..)| *t)
        .map(|(_, session, path)| (session, seat(&path.display().to_string())))
}

/// Starts the claude for the next message of a chat, unless it is there already
fn warm(v: &Value) {
    let text = |k: &str| v[k].as_str().unwrap_or("");
    let (name, cwd) = (chat_name(text("chat")), text("cwd"));
    if name.is_empty() || !Path::new(cwd).is_dir() {
        return;
    }
    let system = system(Kind::Claude, text("helper"));
    let known = known_session(&name, cwd);
    let job = Job {
        model: text("model"),
        effort: v["effort"].as_str().filter(|e| cli::EFFORTS.contains(e)),
        system: &system,
        resume: known.as_ref().map(|(s, _)| s.as_str()),
        cwd: Some(Path::new(cwd)),
        read_only: v["plan"] == true,
        partial: true,
        open: true,
        ..Default::default()
    };
    let look = look(&job);
    if let Some((_, seat)) = &known {
        // Held: it answers right now
        let Ok(mut held) = seat.try_lock() else { return };
        if held.as_ref().is_some_and(|p| p.look == look || p.background > 0 || p.own || !p.news.is_empty()) {
            return;
        }
        if let Some(old) = held.take() {
            old.close(); // before another one goes on in its session
        }
    }
    let mut spare = lock(&SPARE);
    if spare.as_ref().is_some_and(|s| s.program.look == look && s.resume.as_deref() == job.resume) {
        return;
    }
    close_spare(spare.take());
    *spare = cli::command(Kind::Claude, &job)
        .ok()
        .and_then(|(c, _)| Program::start(c, String::new(), look, true, &name).ok())
        .map(|program| Spare { program, chat: name, resume: job.resume.map(str::to_owned) });
}

/// What a claude was started with
fn look(job: &Job) -> String {
    format!("{:?}", (job.model, job.effort, job.system, job.cwd, job.read_only))
}

/// Takes in what the open ones say between two answers
fn listen() {
    let seats: Vec<Seat> = lock(&OPEN).get_or_insert_default().values().cloned().collect();
    for seat in seats {
        let Ok(mut held) = seat.try_lock() else { continue };
        let Some(p) = held.as_mut() else { continue };
        let ended = loop {
            match p.lines.try_recv() {
                Ok(e) => {
                    p.hear(&e);
                    p.used = Instant::now();
                }
                Err(e) => break e == mpsc::TryRecvError::Disconnected,
            }
        };
        if ended && p.own && !p.news.is_empty() {
            // It ended in the middle of it: what it said until then still counts
            p.spent.set("news", 1.into());
            p.works(false);
        }
        if ended
            && p.news.is_empty()
            && let Some(p) = held.take()
        {
            p.close();
        }
    }
}

/// Closes what waited too long, and the oldest if there are too many
fn close_idle() {
    if let Ok(mut s) = SPARE.try_lock()
        && s.as_ref().is_some_and(|s| s.program.used.elapsed() > MAX_SPARE)
    {
        close_spare(s.take());
    }
    let mut idle: Vec<(Duration, Program)> = Vec::new();
    {
        let mut open = lock(&OPEN);
        let seats = open.get_or_insert_default();
        let mut ages: Vec<(Duration, String)> = seats
            .iter()
            .filter_map(|(k, s)| {
                let held = s.try_lock().ok()?;
                let p = held.as_ref().filter(|p| p.background == 0 && !p.own && p.news.is_empty())?;
                Some((p.used.elapsed(), k.clone()))
            })
            .collect();
        ages.sort();
        for (i, (age, k)) in ages.into_iter().enumerate() {
            if i >= MAX_OPEN || age > MAX_IDLE {
                let program = seats.get(&k).and_then(|s| s.try_lock().ok()?.take());
                idle.extend(program.map(|p| (age, p)));
            }
        }
        // A seat somebody is about to use has a second owner
        seats.retain(|_, s| Arc::strong_count(s) > 1 || s.try_lock().map_or(true, |p| p.is_some()));
    }
    for (_, p) in idle {
        std::thread::spawn(|| p.close());
    }
}

fn chat(stream: &mut TcpStream, kind: Kind, body: &Value, session: &str) -> std::io::Result<()> {
    let messages: Vec<&Value> =
        body["messages"].as_array().into_iter().flatten().filter(|m| m["role"] != "system" && m["role"] != "developer").collect();
    let model = body["model"].as_str().unwrap_or("").to_owned();
    // Without tools it is not the chat itself: a summary or a title
    let plain = body["tools"].as_array().is_none_or(Vec::is_empty);
    let cwd = body["nominal_cwd"].as_str().unwrap_or("").to_owned();
    // The model the user assigned with # in /model, for simple work
    let helper = body["nominal_helper"].as_str().unwrap_or("").to_owned();
    // Subagents of the chat can come with the same name, but not with the same beginning
    let start = messages.first().map_or_else(String::new, |m| digest(&[m]));
    let name = chat_name(session);
    let file = (!plain && !name.is_empty()).then(|| dir().join(format!("{}-{name}-{start}.json", kind.program())));
    let open = kind == Kind::Claude && file.is_some();
    let seat = seat(&file.as_ref().map_or_else(String::new, |f| f.display().to_string()));
    let mut unused = None;
    let mut held = open.then(|| lock(&seat));
    let program: &mut Option<Program> = held.as_deref_mut().unwrap_or(&mut unused);
    let mut state: Value =
        file.as_ref().and_then(|f| std::fs::read(f).ok()).and_then(|t| serde_json::from_slice(&t).ok()).unwrap_or(json!({}));
    let (resume, prompt) = plan(&state, &messages, &cwd);
    let prompt = if plain {
        let system = body["messages"].as_array().into_iter().flatten().filter(|m| m["role"] == "system").map(text).collect::<Vec<_>>();
        format!("{}\n\n{prompt}", system.join("\n\n"))
    } else {
        prompt
    };
    let system = if plain { String::new() } else { system(kind, &helper) };
    let job = Job {
        model: &model,
        effort: body["reasoning_effort"].as_str().filter(|e| *e != "none"),
        prompt: &prompt,
        system: &system,
        resume: resume.as_deref().filter(|_| !plain),
        cwd: Some(Path::new(&cwd)).filter(|d| d.is_dir()),
        read_only: planning(&messages),
        partial: true,
        plain,
        open,
        ..Default::default()
    };
    let look = look(&job);
    write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n")?;
    let mut out = Out { stream, model: model.clone(), wrote: false };
    let fail = |out: &mut Out, e: &str| out.send(&json!({"error": {"message": format!("{}: {e}", kind.label()), "code": 400}}));

    state = json!({"count": messages.len(), "digest": digest(&messages), "cwd": cwd, "answered": false});
    let save = |state: &Value| {
        if let (Some(f), true) = (&file, state["session"].is_string()) {
            let _ = crate::install::write(f, state.to_string().as_bytes());
        }
    };
    // Only told that there is news: no need to ask claude
    let mut news = program.as_mut().map(|p| std::mem::take(&mut p.news)).unwrap_or_default();
    if prompt.trim().starts_with(NEWS)
        && prompt.trim().len() < NEWS.len() + 20
        && let Some(p) = program.as_mut().filter(|p| p.session.is_string() && p.session.as_str() == job.resume)
    {
        state["session"] = p.session.clone();
        state["answered"] = true.into();
        save(&state);
        p.spent.set("news", 0.into());
        let text = if news.is_empty() { "Nothing new.".into() } else { news.join("\n\n") };
        out.text(&text)?;
        return out.end(&p.spent.usage);
    }
    // The open one, if it is still the right one and alive
    let fits = program.as_ref().is_some_and(|p| p.look == look && p.session.is_string() && p.session.as_str() == job.resume);
    if !fits && let Some(old) = program.take() {
        old.close(); // before another one goes on in its session
    }
    if open && program.is_none() {
        let mut spare = lock(&SPARE);
        if let Some(s) = spare.take_if(|s| s.chat == name) {
            if s.program.look == look && s.resume.as_deref() == job.resume {
                *program = Some(Program { spent: Spent { cwd: cwd.clone(), ..Spent::new(&name) }, ..s.program });
            } else {
                close_spare(Some(s));
            }
        }
    }
    let mut reused = program.as_mut().is_some_and(|p| p.write(&cli::message(&prompt)));
    if reused {
        state["session"] = json!(job.resume);
        save(&state);
    }
    let (r, mut p) = loop {
        let mut p = match program.take().filter(|_| reused) {
            Some(p) => p,
            None => match cli::command(kind, &job)
                .and_then(|(c, i)| Program::start(c, i, look.clone(), open, if plain { "" } else { &name }).map_err(|e| e.to_string()))
            {
                Ok(p) => p,
                Err(e) => return fail(&mut out, &e),
            },
        };
        p.news.append(&mut news);
        if !plain {
            p.spent.begin();
        }
        let r = follow(&mut out, kind, &mut p, &mut state, &save, open);
        p.spent.finish(None, 0, false);
        if std::mem::take(&mut reused) && !out.wrote && matches!(r, Ok(None)) {
            news = std::mem::take(&mut p.news);
            continue; // it had ended in the meantime: once more with a new one
        }
        break (r, p);
    };
    let ended = match r {
        Ok(r) => r,
        Err(e) => {
            // maki hung up: the user stopped it
            state["stopped"] = true.into();
            save(&state);
            // One that still has a message would go on with that, unasked
            if open && p.steering.is_empty() && p.interrupt() {
                p.spent.stop_workers(false);
                (p.session, p.used) = (state["session"].clone(), Instant::now());
                *program = Some(p);
            } else {
                cli::kill(&mut p.child);
                let _ = p.child.wait();
                p.works(false);
                p.spent.set("background", json!([]));
                p.spent.stop_workers(true);
            }
            return Err(e);
        }
    };
    let (mut failed, usage) = (String::new(), p.spent.usage.clone());
    if open && ended.is_some() && p.steering.is_empty() {
        (p.session, p.used) = (state["session"].clone(), Instant::now());
        *program = Some(p);
    } else {
        drop(p.stdin.take());
        let code = p.child.wait().ok().and_then(|s| s.code());
        if ended.is_none() {
            let e = p.errors.join().unwrap_or_default();
            failed = if e.is_empty() { format!("ended with code {code:?} and no answer") } else { one_line(&e, 600) };
        }
    }
    let r = match ended {
        Some(Ok(())) => {
            state["answered"] = true.into();
            save(&state);
            out.end(&usage)
        }
        Some(Err(e)) => fail(&mut out, &e),
        None => {
            // A session that is gone would fail every time
            if let Some(f) = file.filter(|_| resume.is_some()) {
                let _ = std::fs::remove_file(f);
            }
            fail(&mut out, &failed)
        }
    };
    drop(held);
    drop(seat);
    close_idle();
    r
}

/// A tool in the answer whose result is still to come
struct Named {
    id: String,
    name: String,
    /// How it is called when its result can't stand behind it
    what: String,
    /// What the shell was asked to do
    command: Option<String>,
    at: Instant,
    /// Of the file it writes
    lines: usize,
}

/// Lines of a program's output as a block of Markdown. Nothing in them can end the block or move the cursor.
fn block(kind: &str, lines: &[&str]) -> String {
    let clean = |l: &&str| {
        let mut out = String::new();
        let mut chars = l.chars();
        while let Some(c) = chars.next() {
            if c == '\x1b' {
                // Colours: up to the letter that ends them
                if chars.next() == Some('[') {
                    chars.by_ref().find(|c| c.is_ascii_alphabetic());
                }
            } else if c == '\t' {
                out += "    ";
            } else if !c.is_control() {
                out.push(c);
            }
        }
        let cut = out.char_indices().nth(150).map(|(i, _)| i);
        cut.map_or(out.clone(), |i| format!("{}…", &out[..i])).replace("```", "'''")
    };
    format!("\n\n```{kind}\n{}\n```", lines.iter().map(clean).collect::<Vec<_>>().join("\n"))
}

const DIFF: usize = 16;

/// What came out of a tool: a few words for its line, and a block below it if there is something worth seeing.
/// A diff has line numbers from the head of each hunk, and the colours of the file's language.
fn printed(result: &Value) -> String {
    let parts = result.as_array().into_iter().flatten().filter_map(|p| p["text"].as_str()).collect::<Vec<_>>().join("\n");
    result.as_str().map_or(parts, str::to_owned)
}

fn outcome(tool: &Named, result: &Value, extra: &Value, failed: bool) -> (String, String) {
    let text = printed(result);
    let all: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
    let end = |n: usize| &all[all.len().saturating_sub(n)..];
    if failed {
        return (String::new(), if all.is_empty() { String::new() } else { block("output", end(8)) });
    }
    let count = |n: usize| if n == 1 { "1 line".to_owned() } else { format!("{n} lines") };
    let changed: Vec<&str> = extra["structuredPatch"]
        .as_array()
        .into_iter()
        .flatten()
        .flat_map(|h| h["lines"].as_array().into_iter().flatten())
        .filter_map(Value::as_str)
        .collect();
    match tool.name.as_str() {
        "Edit" | "MultiEdit" | "Write" if !changed.is_empty() => {
            let n = |c: char| changed.iter().filter(|l| l.starts_with(c)).count();
            let mut show: Vec<String> = Vec::new();
            let mut left = DIFF;
            for h in extra["structuredPatch"].as_array().into_iter().flatten() {
                if left == 0 {
                    break;
                }
                show.push(format!("@@ -{} +{} @@", h["oldStart"].as_u64().unwrap_or(1), h["newStart"].as_u64().unwrap_or(1)));
                let lines = h["lines"].as_array().into_iter().flatten().filter_map(Value::as_str);
                show.extend(lines.take(left).map(str::to_owned));
                left = DIFF.saturating_sub(show.iter().filter(|l| !l.starts_with("@@")).count());
            }
            let more = changed.len().saturating_sub(DIFF);
            if more > 0 {
                show.push(format!("⋯ {} more, /diff shows all", count(more)));
            }
            let ending = Path::new(tool.what.trim_matches('`')).extension().and_then(|e| e.to_str());
            let ending = ending.filter(|e| e.chars().all(char::is_alphanumeric)).unwrap_or("");
            let show: Vec<&str> = show.iter().map(String::as_str).collect();
            (format!("+{} -{}", n('+'), n('-')), block(&format!("diff:{ending}"), &show))
        }
        "Write" if tool.lines > 0 => (count(tool.lines), String::new()),
        // The end says how it went
        "Bash" | "PowerShell" if !all.is_empty() => (if all.len() > 3 { count(all.len()) } else { String::new() }, block("output", end(3))),
        "Read" | "Grep" | "Glob" if !all.is_empty() => (count(all.len()), String::new()),
        _ => (String::new(), String::new()),
    }
}

type Ended = Option<std::result::Result<(), String>>;

/// What the user has sent since the last look: the plugin leaves a file for each message
fn steered(dir: &Path) -> Vec<(PathBuf, String)> {
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir).into_iter().flatten().flatten().map(|f| f.path()).collect();
    files.retain(|f| f.extension().is_some_and(|e| e == "txt"));
    files.sort();
    files.into_iter().filter_map(|f| std::fs::read_to_string(&f).ok().map(|t| (f, t))).collect()
}

/// Passes the run on as it happens. An error means that nobody listens any more.
/// open: the program goes on after the answer, and may have said something since the last one.
fn follow(out: &mut Out, kind: Kind, p: &mut Program, state: &mut Value, save: &dyn Fn(&Value), open: bool) -> std::io::Result<Ended> {
    let mut ours = !open;
    let (mut reader, mut ended) = (cli::Reader::default(), None);
    // The plugin leaves this file for Ctrl+B
    let move_it = dir().join(format!("background-{}", p.spent.chat));
    let _ = std::fs::remove_file(&move_it);
    // and one in this folder for each message to pass on while claude works. It takes them after the tool that runs, or if
    // there is none right after its answer. That is a second answer then, which belongs to this one.
    let steer = dir().join(format!("steer-{}", p.spent.chat));
    let mut looked = Instant::now();
    let mut over: Option<Instant> = None;
    let mut quiet = Instant::now();
    // Tools the answer named and that still run. The last one named gets its result behind it, others on a line of their own.
    let mut named: Vec<Named> = Vec::new();
    let mut last = String::new();
    let mut gap = false; // a new block of text starts its own paragraph
    let mut listed = false; // the last thing written is the line of a tool: the next one goes right below it
    let cwd = p.spent.cwd.clone();
    out.delta(json!({"role": "assistant", "content": ""}), None)?;
    loop {
        if open && ours && looked.elapsed() >= Duration::from_millis(100) {
            looked = Instant::now();
            for (file, text) in steered(&steer) {
                if p.write(&cli::message(&text)) && std::fs::remove_file(file).is_ok() {
                    p.steering.push(text);
                    p.spent.set("steer", p.steering.len().into());
                }
            }
            if std::fs::remove_file(&move_it).is_ok() {
                let ask = json!({"type": "control_request", "request_id": "background", "request": {"subtype": "background_tasks"}});
                p.write(&format!("{ask}\n"));
            }
        }
        let e = match p.lines.recv_timeout(Duration::from_millis(100)) {
            Ok(e) => e,
            Err(mpsc::RecvTimeoutError::Timeout) => {
                if over.is_some_and(|t| t.elapsed() > Duration::from_secs(15)) {
                    return Ok(ended); // it doesn't take the message any more
                }
                if quiet.elapsed() >= Duration::from_secs(2) {
                    quiet = Instant::now();
                    out.stream.write_all(b": still working\n\n")?; // also finds out whether maki is still there
                }
                continue;
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => return Ok(ended),
        };
        if !ours {
            // It repeats our message when it gets to it. It does the same with its own about background commands.
            ours = e["type"] == "user" && e["isReplay"] == true && e["origin"]["kind"] != "task-notification";
            if ours {
                p.works(false);
                p.spent.set("news", 0.into());
                if !p.news.is_empty() {
                    out.text(&std::mem::take(&mut p.news).join("\n\n"))?;
                    gap = true;
                }
            } else {
                p.hear(&e);
            }
            if e["session_id"].is_string() && state["session"] != e["session_id"] {
                state["session"] = e["session_id"].clone();
                save(state);
            }
            continue;
        }
        if kind == Kind::Claude {
            p.note(&e);
        }
        for e in reader.read(kind, e) {
            if kind == Kind::Gemini {
                p.spent.note(kind, &e);
            }
            if let Some(s) = e["session_id"].as_str().filter(|s| state["session"] != **s) {
                state["session"] = s.into();
                save(state);
            }
            let inner = e["parent_tool_use_id"].is_string();
            match e["type"].as_str() {
                Some("stream_event") if !inner => {
                    let d = &e["event"]["delta"];
                    // A file is named as soon as it is known, not only when all of it is written
                    if std::mem::take(&mut p.spent.pace.call.new) {
                        let call = &p.spent.pace.call;
                        let file = call.file.as_deref().unwrap_or("").replace('`', "'");
                        out.text(&format!(
                            "{}▸ {} `{file}`",
                            if listed {
                                "\n"
                            } else if out.wrote {
                                "\n\n"
                            } else {
                                ""
                            },
                            call.name
                        ))?;
                        last = call.id.clone();
                        named.push(Named {
                            id: call.id.clone(),
                            name: call.name.clone(),
                            command: None,
                            what: format!("`{file}`"),
                            at: Instant::now(),
                            lines: 0,
                        });
                        (gap, listed) = (true, true);
                    }
                    if let Some(t) = d["text"].as_str().filter(|t| !t.is_empty()) {
                        if std::mem::take(&mut gap) && out.wrote {
                            out.text("\n\n")?;
                        }
                        out.text(t)?;
                        last.clear();
                        listed = false;
                    } else if let Some(t) = d["thinking"].as_str().filter(|_| !out.wrote) {
                        // maki puts all of it above the answer. What it thinks later is shown above the input instead.
                        out.delta(json!({"reasoning_content": t}), None)?;
                    }
                }
                // What a worker does is shown in its own line, not in the chat
                Some("assistant") if !inner => {
                    for c in e["message"]["content"].as_array().into_iter().flatten().filter(|c| c["type"] == "tool_use") {
                        let (name, arg) = (c["name"].as_str().unwrap_or("tool"), argument_in(&c["input"], &cwd).replace('`', "'"));
                        if keeps_list(name) {
                            continue;
                        }
                        let lines = c["input"]["content"].as_str().map_or(0, |t| t.lines().count());
                        // Named already, while it was written. Its time starts now.
                        if let Some(n) = named.iter_mut().find(|n| c["id"] == *n.id) {
                            (n.at, n.lines) = (Instant::now(), lines);
                            continue;
                        }
                        let line = if arg.is_empty() { format!("▸ {name}") } else { format!("▸ {name} `{arg}`") };
                        out.text(&format!(
                            "{}{line}",
                            if listed {
                                "\n"
                            } else if out.wrote {
                                "\n\n"
                            } else {
                                ""
                            }
                        ))?;
                        listed = true;
                        if let Some(id) = c["id"].as_str() {
                            last = id.into();
                            let what = if arg.is_empty() { name.into() } else { format!("`{}`", one_line(&arg, 60)) };
                            let command = c["input"]["command"].as_str().map(str::to_owned);
                            named.push(Named { id: id.into(), name: name.into(), what, command, at: Instant::now(), lines });
                        }
                    }
                    gap = true;
                }
                Some("user") if e["isReplay"] == true && !inner && !p.steering.is_empty() && e["origin"]["kind"] != "task-notification" => {
                    // It takes a message now, or several at once
                    let taken = text(&e["message"]);
                    let n = p.steering.iter().take_while(|t| taken.contains(t.trim())).count().max(1);
                    let texts: Vec<String> = p.steering.drain(..n).collect();
                    p.spent.set("steer", p.steering.len().into());
                    let quote = texts.join("\n\n").trim().replace('\n', "\n> ");
                    out.text(&format!("{}> **you** {quote}", if out.wrote { "\n\n" } else { "" }))?;
                    last.clear();
                    (gap, listed, over, ended) = (true, false, None, None);
                }
                Some("user") => {
                    for c in e["message"]["content"].as_array().into_iter().flatten().filter(|c| c["type"] == "tool_result") {
                        let Some(i) = named.iter().position(|n| c["tool_use_id"] == *n.id) else { continue };
                        let tool = named.remove(i);
                        let (mut how, mut below) = (String::from("↗ goes on in the background"), String::new());
                        if !e["tool_use_result"]["backgroundTaskId"].is_string() {
                            let (s, failed) = (tool.at.elapsed().as_secs_f64(), c["is_error"] == true);
                            if let Some(command) = &tool.command {
                                crate::project::learn(Path::new(&cwd), command, !failed, s, &printed(&c["content"]));
                            }
                            let (note, block) = outcome(&tool, &c["content"], &e["tool_use_result"], failed);
                            let mark = if failed { "✗ failed" } else { "✓" };
                            how = if s < 60.0 {
                                format!("{mark} {s:.1}s")
                            } else {
                                format!("{mark} {}m {:02}s", s as u64 / 60, s as u64 % 60)
                            };
                            if !note.is_empty() {
                                how += &format!("  {note}");
                            }
                            below = block;
                        }
                        let before = if last == tool.id {
                            String::new()
                        } else {
                            last.clear();
                            format!("{}{}", if listed { "\n" } else { "\n\n" }, tool.what)
                        };
                        out.text(&format!("{before}  {how}{below}"))?;
                        (gap, listed) = (true, below.is_empty());
                    }
                }
                Some("rate_limit_event") => {
                    let _ =
                        crate::install::write(&dir().join("limits.json"), e["rate_limit_info"]["unifiedWindows"].to_string().as_bytes());
                }
                Some("result") => {
                    let t = e["result"].as_str().unwrap_or("").trim().to_owned();
                    if e["is_error"] == true {
                        ended = Some(Err(if t.is_empty() { e["subtype"].as_str().unwrap_or("error").into() } else { t }));
                    } else {
                        if !out.wrote {
                            out.text(&t)?;
                        }
                        ended = Some(Ok(()));
                    }
                    if open && p.steering.is_empty() {
                        return Ok(ended);
                    }
                    over = Some(Instant::now());
                }
                _ => {}
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn m(role: &str, text: &str) -> Value {
        json!({"role": role, "content": text})
    }

    #[test]
    fn sends_only_what_is_new() {
        let all = [m("user", "one"), m("assistant", "1"), m("user", "two"), m("assistant", "2"), m("user", "three")];
        let v: Vec<&Value> = all.iter().collect();
        assert_eq!(plan(&json!({}), &v[..1], "/a"), (None, "one".into()));
        let state = json!({"session": "s", "count": 1, "digest": digest(&v[..1]), "cwd": "/a", "answered": true});
        assert_eq!(plan(&state, &v[..3], "/a"), (Some("s".into()), "two".into()));
        let (s, p) = plan(&state, &v, "/a");
        assert!(s.is_some() && p.contains("another model") && p.contains("two") && p.contains("three") && !p.contains("one"));
        // Another folder or a changed history: a new session that is told everything
        for (s, p) in [plan(&state, &v, "/b"), plan(&state, &v[1..], "/a")] {
            assert!(s.is_none() && p.contains("You take over") && p.contains("three"));
        }
    }

    #[test]
    fn finds_the_file_early() {
        assert_eq!(file_in(r#"{"file_path": "C:\\a\\b.rs", "content": "x"#), Some("C:\\a\\b.rs".into()));
        assert_eq!(file_in(r#"{"file_path": "C:\\a\\b"#), None);
        assert_eq!(file_in(r#"{"file_path""#), None);
        assert_eq!(file_in(r#"{"command": "ls""#), None);
    }

    #[test]
    fn system_names_the_assigned_model_only_when_there_is_one() {
        // Without an assignment the text is exactly the old one
        assert_eq!(system(Kind::Claude, ""), system_text(Kind::Claude));
        assert_eq!(system(Kind::Gemini, ""), system_text(Kind::Gemini));

        // A model of the Claude subscription itself: Claude's own subagents with the alias, no second process
        let s = system(Kind::Claude, "claude-sub/claude-haiku-5-5");
        assert!(s.contains("simple work") && s.contains("model \"haiku\"") && s.contains("a few calls"), "{s}");
        assert!(!s.contains("agent run --read-only --model claude-sub/"), "{s}");
        assert!(system(Kind::Claude, "claude-sub/claude-fable-5-2").contains("model \"fable\""));

        // Any other model, also in a Gemini chat: a worker through agent run, with the whole spec
        for (kind, helper) in [
            (Kind::Claude, "mistral-vibe/mistral-5-nano"),
            (Kind::Claude, "antigravity/gemini-4-hydrogen"),
            (Kind::Claude, "local/qwen3-8b"),
            (Kind::Gemini, "claude-sub/claude-haiku-5-5"),
            (Kind::Gemini, "antigravity/gemini-4-hydrogen"),
        ] {
            let s = system(kind, helper);
            assert!(s.contains(&format!("agent run --read-only --model {helper}")) && s.contains("a few calls"), "{kind:?} {helper}: {s}");
        }
    }

    #[test]
    fn shows_what_came_out() {
        let tool =
            |name: &str| Named { id: "1".into(), name: name.into(), what: String::new(), at: Instant::now(), lines: 3, command: None };
        let patch = json!({"structuredPatch": [{"oldStart": 7, "newStart": 9, "lines": [" a", "-b", "+c", "+```"]}]});
        let mut edit = tool("Edit");
        edit.what = "`src/a.rs`".into();
        let shown = "\n\n```diff:rs\n@@ -7 +9 @@\n a\n-b\n+c\n+'''\n```";
        assert_eq!(outcome(&edit, &json!("ok"), &patch, false), ("+2 -1".into(), shown.into()));
        let long: Vec<String> = (0..40).map(|n| format!("+{n}")).collect();
        let (note, below) = outcome(&edit, &json!("ok"), &json!({"structuredPatch": [{"lines": long}, {"lines": ["-x"]}]}), false);
        assert!(note == "+40 -1" && below.contains("⋯ 25 lines more") && !below.contains("-x"), "{below}");
        assert_eq!(outcome(&tool("Write"), &json!("ok"), &json!({}), false).0, "3 lines");
        let (note, below) = outcome(&tool("Bash"), &json!("1\n2\n\n3\n\u{1b}[31m4\u{1b}[0m"), &json!({}), false);
        assert_eq!((note.as_str(), below.as_str()), ("4 lines", "\n\n```output\n2\n3\n4\n```"));
        assert!(outcome(&tool("Read"), &json!([{"type": "text", "text": "no such file"}]), &json!({}), true).1.contains("no such file"));
    }

    #[test]
    fn follows_the_task_list() {
        let mut list = Vec::new();
        let state = |list: &[Todo]| list.iter().map(|t| format!("{}:{}", t.text, t.state)).collect::<Vec<_>>().join(" ");
        assert!(list_call(&mut list, "c1", "TaskCreate", &json!({"subject": "one"})));
        assert!(list_call(&mut list, "c2", "TaskCreate", &json!({"subject": "two"})));
        list_number(&mut list, "c1", &json!("Task #1 created successfully: one"), &json!({}));
        list_number(&mut list, "c2", &json!([{"type": "text", "text": "ok"}]), &json!({"task": {"id": "2"}}));
        assert!(list_call(&mut list, "c3", "TaskUpdate", &json!({"taskId": "1", "status": "completed"})));
        assert!(list_call(&mut list, "c4", "TaskUpdate", &json!({"taskId": "2", "status": "in_progress"})));
        assert_eq!(state(&list), "one:completed two:in_progress");
        assert!(!list_call(&mut list, "c5", "TaskUpdate", &json!({"taskId": "9", "status": "completed"})));
        list_call(&mut list, "c6", "TaskUpdate", &json!({"taskId": "2", "status": "completed"}));
        list_call(&mut list, "c7", "TaskCreate", &json!({"subject": "new"}));
        assert_eq!(state(&list), "new:pending");
        list_call(&mut list, "c8", "TodoWrite", &json!({"todos": [{"content": "a", "status": "pending"}]}));
        assert_eq!(state(&list), "a:pending");
    }

    #[test]
    fn plan_mode() {
        let (on, off) = (m("user", "CRITICAL: Plan mode ACTIVE."), m("user", "Plan mode ended. You may edit files again."));
        assert!(planning(&[&on]) && !planning(&[&on, &off]) && planning(&[&off, &on]) && !planning(&[]));
    }

    #[test]
    fn decodes_pictures() {
        assert_eq!(base64("aGVsbG8=").unwrap(), b"hello");
        assert_eq!(base64("a*"), None);
    }
}
