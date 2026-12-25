# nominal in detail

The short version is in [README.md](README.md). Inside nominal, **F1** shows everything it can do.

- [Installing](#installing)
- [Keys and costs](#keys-and-costs)
- [Commands](#commands)
- [Inside nominal](#inside-nominal)
- [MCP servers](#mcp-servers)
- [Your own additions](#your-own-additions)
- [What is going on](#what-is-going-on)
- [Workers](#workers)
- [Quicker and better answers](#quicker-and-better-answers)
- [Times and tokens](#times-and-tokens)
- [Look and movement](#look-and-movement)
- [Shorter chats (compact)](#shorter-chats-compact)
- [Workers from other providers](#workers-from-other-providers)
- [Update](#update)
- [Uninstall](#uninstall)
- [Privacy](#privacy)
- [Warnings](#warnings)
- [Problems and solutions](#problems-and-solutions)

## Installing

Run `Setup.cmd` (Windows) or `./install.sh` (Linux, macOS) in the folder of the unpacked
[release](https://github.com/nomfpv/nominal/releases/latest) or of the cloned repository. Running it again is safe.

The installer:

1. takes the programs of the release. In a cloned repository it builds them with Rust, or downloads the newest release if there is no Rust,
2. downloads its own build of maki 0.8.2, checks its checksum and changes the name it shows to "miku" (folders keep the name maki),
3. writes nominal's settings into maki's folder (your own `init.lua` is kept as `init.lua.before-nominal`),
4. sets up the terminal profile, the commands and the shortcuts,
5. opens the key window if you have no key yet.

On Windows it installs Git, Windows Terminal and the JetBrainsMono Nerd Font with `winget` if they are missing.
If the build stops with "link.exe not found", run `winget install Microsoft.VisualStudio.2022.BuildTools`
and add "Desktop development with C++".

On Linux you install the packages yourself, the installer names what is missing:

| System | Packages |
|---|---|
| Fedora | `sudo dnf install gcc git curl tar konsole libnotify` |
| CachyOS, Arch | `sudo pacman -S --needed base-devel git curl tar konsole libnotify` |
| Debian, Ubuntu | `sudo apt install build-essential git curl tar konsole libnotify-bin` |

`konsole` is needed for new windows, `libnotify` for desktop notifications. No development libraries are
needed for the key window. The installer also adds [uv](https://docs.astral.sh/uv/) with Mistral Vibe, and
REA if you have `npm`.

On macOS you need the command line tools (`xcode-select --install`). `~/.local/bin` has to be in your PATH, the installer
says how. The JetBrainsMono Nerd Font is installed, but there is no "Nominal" profile: choose the font in the settings of your
terminal. After changing the name in maki, the installer signs its copy again (`codesign`, without a certificate), because
macOS ends programs whose signature is wrong. `nominal pop` opens Terminal, and macOS asks once whether that is allowed.

#### Building it on macOS

There is no download for macOS. With [Rust](https://rustup.rs), CMake and the command line tools you build maki with nominal's changes
once, and then nominal itself. Nobody tests this with every version:

```
git clone https://github.com/nomfpv/nominal && cd nominal
git clone --branch v0.8.2 --depth 1 https://github.com/tontinton/maki target/maki
for p in patches/*.patch; do git -C target/maki apply "$PWD/$p"; done
(cd target/maki && cargo build --release --locked --bin maki)
NOMINAL_MAKI_BUILT="$PWD/target/maki/target/release/maki" ./install.sh
```

To read PDFs and videos, nominal uses two more programs:

| Program | Windows | Fedora | CachyOS, Arch | Debian, Ubuntu | macOS |
|---|---|---|---|---|---|
| `pdftotext` (PDF) | comes with Git | `sudo dnf install poppler-utils` | `sudo pacman -S poppler` | `sudo apt install poppler-utils` | `brew install poppler` |
| `yt-dlp` (videos) | `winget install yt-dlp.yt-dlp` | `sudo dnf install yt-dlp` | `sudo pacman -S yt-dlp` | `sudo apt install yt-dlp` | `brew install yt-dlp` |

**Without a desktop** (a server, SSH): `./install.sh --no-desktop` or `install.ps1 -NoDesktop`.
This skips profiles, shortcuts and the extra programs. On Linux and macOS you still get the `nominal` command in
`~/.local/bin`. On Windows nothing is added to PATH: the program is `%LOCALAPPDATA%\nominal\bin\nominal.exe`.

## Keys and costs

You need one key, or a [subscription](#subscriptions), or a [model on your own computer](#local-ai). Add keys with `nominal setup`, or in a terminal:

```
nominal key                  # which keys are stored
nominal key set vibe         # paste a key (hidden)
nominal key remove vibe
```

| Name | Get it at | Who pays |
|---|---|---|
| `vibe` | [console.mistral.ai](https://console.mistral.ai/codestral/cli) | your monthly Mistral **Vibe** budget. The usual choice. |
| `api` | [console.mistral.ai](https://console.mistral.ai/api-keys) | your Mistral **API** budget. Also gives GLM 5.4. |
| `freepi` | [freepi.ai](https://freepi.ai/dashboard/api) | free DeepSeek V4.1 Flash, with ads. Text only, no images. |
| `google` | [aistudio.google.com](https://aistudio.google.com/apikey) | your Google AI Studio account |
| `claude` | [console.anthropic.com](https://console.anthropic.com/settings/keys) | your Anthropic API account. Puts Claude into `/model`. |
| `claude-token` | `claude setup-token` | your Claude subscription, for a computer where Claude Code has no login of its own |

### Subscriptions

| Subscription | What you need | In `/model` |
|---|---|---|
| Mistral (Vibe) | the key `vibe` | Mistral Vibe: DeepSeek, GLM and all Mistral chat models |
| Claude | [Claude Code](https://claude.com/claude-code), logged in once (`claude`) | Claude subscription: Opus, Sonnet, Haiku, Fable |
| Google (Antigravity) | the Antigravity CLI, logged in once (`agy`) | Antigravity subscription: everything `agy models` lists |

Switch with `Ctrl+L`, also in the middle of a chat: the next model is told what was said before.

Claude and Antigravity subscriptions work only in the provider's own program. So nominal runs `claude` or `agy` behind the
chat, and shows what they write and do. Each chat keeps its `claude` open, so only the first message waits for it to start.
That means:

- They use their own tools, MCP servers and settings, not nominal's. The live panel doesn't show their commands.
- `/undo` and "Changed files" cover what Claude changes with its edit tools. For Antigravity they don't: use git there.
- Claude's commands go on in the background after `Ctrl+B`, or when you ask for it, and the chat tells you when one ends.
  They end when you leave nominal, and when you switch the model, the thinking level or plan mode in that chat.
  Antigravity's commands can't be moved.
- They run commands without asking, like everything in nominal.
- Plan mode is passed on: they then only read.
- `/usage` shows how much of the Claude limits is used, as of the last answer. Antigravity doesn't tell.

With an Anthropic API key (`claude`), Claude runs with nominal's own tools instead. `nominal claude` starts Claude Code itself.

### Local AI

Models that run on your own computer, with [LM Studio](https://lmstudio.ai) or [Ollama](https://ollama.com). Both exist for Windows,
Linux and macOS. You need no key: nominal finds the server when it starts, and `/model` offers its models. Without any key or
subscription it starts with the local model.

**LM Studio**

1. Load a model that is trained for tool use, with a context of at least 32k (32768): "Context Length" where you load the model,
   or `lms load <model> --context-length 32768`. With less, a chat is full after a few steps.
2. Start the server: the switch in the Developer tab, or `lms server start`.
3. Start `nominal`. It begins with the loaded model, later with the one you used last. A model that is not loaded yet is loaded
   while you type your first message to it (nominal sends LM Studio a one-word chat for that): it takes a while, and the context
   is the one LM Studio chooses.

**Ollama** also loads the model while you type (at most every 4 minutes; not its cloud models). It often gives a model only 4k of
context. Set it with `OLLAMA_CONTEXT_LENGTH`, then start Ollama again:

| System | |
|---|---|
| Windows (PowerShell) | `setx OLLAMA_CONTEXT_LENGTH 32768`, then quit Ollama in the tray and open it again |
| macOS (app) | `launchctl setenv OLLAMA_CONTEXT_LENGTH 32768`, then quit Ollama and open it again |
| Linux (service) | `sudo systemctl edit ollama`, add `[Service]` and `Environment="OLLAMA_CONTEXT_LENGTH=32768"`, then `sudo systemctl restart ollama` |
| Linux, macOS, by hand | `OLLAMA_CONTEXT_LENGTH=32768 ollama serve` |

```
nominal local                            # what was found: servers, models, with LM Studio their context
nominal local http://192.168.1.20:1234   # a server on another computer or port
nominal local auto                       # look on this computer again (the default)
nominal local off                        # don't look, offer no local models
```

- nominal looks for the servers when it starts: a server you start later is there once you start nominal again.
- While you chat with a `local/` model, nominal asks its server again when you begin to type or send, at most every 10 seconds, and
  the chat's window follows the context the model is loaded with: LM Studio and others that tell it. A smaller context counts at
  once. A larger one than the chat had before counts after you open `/model`, which also lists what you downloaded in the meantime.
  Ollama's context is asked before every request.
- It looks at the usual ports of both, for Ollama at `OLLAMA_HOST` if you have set that.
- A local model can take minutes to read a long chat before it answers. With one found, nominal waits up to 15 minutes for the
  next piece of an answer, from the other providers too.
- With an address only that server counts. It can also be another one with OpenAI's API, like llama.cpp or vLLM. For LM Studio on
  another computer, turn on "Serve on Local Network" there.
- If LM Studio asks for a token, put it into `LM_API_TOKEN`. Windows (PowerShell): `setx LM_API_TOKEN "your token"`. Linux, macOS:
  `export LM_API_TOKEN="your token"` in `~/.bashrc` or `~/.zshrc`. Then open a new terminal. The commands a model runs don't get to see it.
- Workers can use the local models too: `nominal agent run --model local/<model> "task"`, with Ollama `ollama/<model>`.
- What stays on your computer: see [Privacy](#privacy).

### Where the keys are

Keys are stored in `%LOCALAPPDATA%\nominal\keys`, encrypted for your Windows account, or on Linux and macOS in `~/.config/nominal/env`
(a plain text file that only you can read). Keys set as environment variables work too.
nominal does not pass the model keys on to the commands the model runs.

`/model` offers the models of every key you have. `nominal usage` or `/usage` shows how much Mistral budget
is used, and the status line shows it as a small bar.

### A model for simple work

Reading many files, long logs and documents doesn't need your best model. Press `#` on a row in `/model` to choose another one for
that, and `#` again to take it back. It can be from any provider, also one on your own computer. Without a choice nothing changes.

- **In a chat with a Claude subscription**, Haiku (`claude-sub/claude-haiku-5-5`) is the natural choice. Claude then hands long
  reading to its own subagents with Haiku. Otherwise they run on the model of the chat and use up your limit faster. It saves limit
  but takes longer: ten long pages took about half the cost and almost three times as long.
- **With a model of another provider, or in a chat with Antigravity**, that work goes to a worker on the chosen model.
- **In all other chats** (Mistral, API keys, freepi, local) a worker that only reads runs on it, unless you or the model asked for
  another one. The model of the chat starts such workers by itself only after the next start of nominal.

Claude and Gemini decide themselves when they hand something over. Small things and everything that needs judgement stay with the model
of the chat.

A local model needs a context of 16k or more for this, better 32k, see [Local AI](#local-ai). `$` in `/model` chooses the model that
summarizes long chats.

## Commands

| Command | What it does |
|---|---|
| `nominal`, `ds` or `miku` | start in this folder. On Windows it opens as a Nominal tab (from another terminal: a window), because only that profile has the graphics. With `nominal glow off` it stays in this terminal. |
| `nominal <folder>` | new window in that folder |
| `nominal pop [folder]` | new window, default: this folder |
| `nominal here` | start in this terminal, with simpler pictures if it is not the Nominal profile |
| `nominal fast` | without thinking: faster, fewer tokens |
| `nominal claude` | Claude Code with your subscription token. Without a token: nominal with your Claude key, or without one Claude Code with its own login. |
| `nominal claude-api` | nominal with Claude chosen, using the API key |
| `nominal setup` | key window |
| `nominal key` | keys as text |
| `nominal local` | models on your own computer: what was found, `<address>`, `auto`, `off`. See [Local AI](#local-ai) |
| `nominal mcp` | MCP servers |
| `nominal compact [k]` | show or set when long chats are summarized |
| `nominal usage` | Mistral budget |
| `nominal doctor` | check the installation |
| `nominal update` | get the newest version. `nominal update off`: don't look for it by itself, `on`: do |
| `nominal agent` | agents of any provider in the background |

The same program also answers to `nominal-here`, `nominal-fast`, `nominal-usage`, `nominal-mcp`,
`nominal-update`, `nominal-claude`, `nominal-claude-api` and `nominal-agent`.

Anything else goes to miku: `nominal -c` continues the last chat in this folder, `nominal -p "question"`
just answers. A typo gets a "Did you mean" hint.

On Windows, the shortcuts "Nominal" and "Nominal Setup" are in the start menu. On KDE, the "Nominal" launcher
has the action "API keys".

## Inside nominal

| Key or command | What it does |
|---|---|
| `F1`, `/menu` | menu with everything, type to search |
| `Ctrl+L`, `/model` | choose the model |
| `Alt+T`, `/thinking`, `/effort` | how long it thinks |
| `Tab` | switch between planning and building |
| `Esc Esc` | stop the answer; when idle: go back to an earlier message |
| `Alt+G`, `/go [remark]` | continue after a stop |
| `Alt+S`, `Ctrl+X Ctrl+S` | send now: a running command moves to the background, so the model gets your message at once. Nothing is interrupted. Only Gemini with the Antigravity subscription hears nothing until its whole answer is done, so there the answer is stopped (on Linux and macOS it is not: press `Esc` twice first). Also for a message that already waits |
| `Enter` while it works | your message goes along: the model gets it after the step it is at, nothing is interrupted (with the Antigravity subscription it waits for the end of the answer). With DeepSeek, Mistral, GLM and API keys a running command moves to the background for that |
| `Ctrl+B` | move the running command to the background |
| `/bg <command>` | your own command in the background |
| `Ctrl+X`, `/tasks` | what runs in the background (`Ctrl+S` there stops one) |
| `/goal <what>` | work on a goal until it is done (`/goal i` show, `p` pause, `r` resume, `s` stop) |
| `Alt+V`, `/view [file]` | look at files and images |
| `Alt+W`, `/workers` | look inside the workers: steps, reports, stop |
| `Alt+L`, `/logs [file]` | the live output panel on the right |
| `Alt+B`, `/side` | the column on the right, in turn: plan, changes and workers / everything (speed, times, tokens, limits, git, your questions) / hidden (window of 116 columns or more) |
| `/speed` | how fast your models really are here, the fastest first. Enter switches to one |
| `/effects` | light and movement: `on`, `off`, or `glow` for the pictures by the graphics card |
| `Alt+R` | read the live output in a big window and scroll back |
| `Ctrl+S` | insert a file into your message |
| `!command`, `!!command` | run a command yourself; `!!` hides it from the model |
| `/new`, `/clear` | new chat |
| `/diff` | what changed in the files, with line numbers and the changed words marked. `Tab` next file, `e` opens it |
| `Alt+Up`, `Alt+Down` | to your question before or after, then back to the end |
| `/undo` | take back the model's file changes, message by message |
| `Ctrl+P`, `/sessions`, `/resume` | earlier chats |
| `/compact` | summarize this chat now |
| `/mcp`, `/memory`, `/theme`, `/btw` | MCP servers, memory, colors, a side question |
| `Ctrl+H`, `/help` | all shortcuts |
| `/exit`, `/quit` | quit |

These can be clicked:

| Click on | What happens |
|---|---|
| a picture's name in the chat | it opens in your picture app. A picture an answer names is also shown below it: sharp in Windows Terminal 1.22 or newer, kitty, Ghostty, iTerm2 and others that draw pictures, elsewhere in coarse blocks |
| a file's name, also like `src/shop.py:42` | the file opens at that line |
| `copy` on a block of code | the code is in the clipboard |
| the line below an answer (`✓ 19s · 2 files +4 -1`) | all changes |
| a changed file, a question or "Git" in the column on the right | its changes, its place in the chat, all changes |
| a worker, on the board above the input, in the chat or in the column on the right | it opens in place of the chat, `Esc` or "Main chat" goes back |
| your question at the top edge, `↓ 39 lines` at the bottom | to the question, to the end |

The model can also search the web, read web pages, PDFs and video subtitles, keep a todo list, ask you questions, start subagents
on any of your models, send you a desktop notification, and ask Claude Code or Antigravity (`agy`) for help
if they are installed.

## MCP servers

```
nominal mcp                                      # list
nominal mcp add <name> [--env K=V] -- <command>  # a server that runs as a program
nominal mcp add-http <name> <url> [--header K=V] # a server on the web
nominal mcp enable|disable <name>
nominal mcp remove <name>
nominal mcp -l list                              # -l: only for the project you are in
```

New chats use the change. Inside nominal, `/mcp` shows whether the servers are connected.
The list is in `mcp.toml` in maki's folder. With `-l` it is the project's `.maki/mcp.toml`;
maki asks first whether you trust the folder.

[REA](https://www.npmjs.com/package/rea-agents) (reverse engineering) is installed if you have `npm`, and added as a
server when the list is first made. On Linux, Hopper is found at `/opt/hopper`.

## Your own additions

maki's folder is `%APPDATA%\maki` on Windows and `~/.config/maki` on Linux and macOS.

- `lua/user.lua`: your own shortcuts, commands and settings. Installs and updates never touch it.
  [Lua API](https://maki.sh/docs/lua-api/)
- `~/.nominal/AGENTS.md`: your standing instructions for DeepSeek V4.1 Flash (from Mistral or freepi), and for no other model.
- `~/.nominal/CLAUDE.md`: your standing instructions for Claude.
- `~/.nominal/OTHER.md`: your standing instructions for all other models: Gemini, Mistral, GLM.
- `AGENTS.md` or `CLAUDE.md` in a project: rules for that project, read by every model. If a folder has both,
  `AGENTS.md` is used.

The three files in `~/.nominal` open from the **F1** menu under Settings. A change applies from your next message.
Background agents do not get these three files.

The other files nominal writes there are replaced by every update.

## What is going on

Above the input there is a line for everything that is going on, for as long as it lasts, with its time and the key for it:

| It says | That is |
|---|---|
| `waiting for model` | the model was asked and has not begun yet |
| `thinking` | what it thinks, or how much |
| `preparing` | it writes a step: which file, and how many lines so far |
| `writing` | it writes to you |
| `working` | the answer as a whole, while a tool runs |
| `running` | a command or tool in it |
| `in the background` | a command that goes on while you chat |
| `waiting` | messages you sent: they go along with the next step, or wait until the answer is done |
| `stopping` | the answer is stopped, then your message goes out (Antigravity only) |
| `summarizing` | a long chat is made shorter |
| `goal`, `goal paused` | `/goal` and its round |
| `plan mode` | the model only reads and plans |
| `done`, `failed`, `stopped` | how it ended, for a few seconds |

A command that changes its state keeps its line: the word changes in place. Light runs through what works right now, what is in
the background breathes slowly, what waits stands still.

## Workers

A worker is an agent of its own with its own tools. Ask for them: "let 3 workers review this", "one worker for each file, 20 of
them". On its own a model starts at most 4 at a time; if you ask for more, as many run as you ask for. What is left is the limit
of your provider and the memory of your computer (every worker is a program of its own).

From the moment they start there is a board above the input: how many are done, and for each one its state, its model, what it
does right now, its tools, tokens and time. With many workers each one gets a small tile, those that work first. It is the same
for workers of every provider, for those that Claude or Gemini start themselves, and for Claude's own subagents.

**Click a worker** and it opens where the chat was: its task, what it says, every step as it happens, its report. `Tab` and
`Shift+Tab` go to the next one, `Esc` or a click on "Main chat" goes back. The main chat works on in the meantime.

`Alt+W` or `/workers` shows all of them at once: left all workers of the chat, right the chosen one with its task, every step as it happens,
and its report or what went wrong.

| Key there | Does |
|---|---|
| `↑` `↓` | choose a worker |
| `PgUp` `PgDn` | scroll what it did |
| `Tab` | all, working, failed, done |
| `Enter` | open this one in place of the chat |
| `x`, `X` twice | stop this one, stop all |
| `Esc` | close |

You can go on chatting while they work: send a message, or press `Ctrl+B`, and they go on in the background. Their reports arrive
on their own. In plan mode workers only read too. Subagents of Claude itself stop together with its answer.

## Quicker and better answers

Three things happen by themselves, with every model, on your own computer and without a second model:

- **A head start.** The first message of a chat takes along a short map of the project and the places in the code it seems to be
  about, so the model doesn't have to look for them step by step. Files with secrets (`.env`, keys) are left out, and so is
  everything when you start in your home folder.
- **A check of its own work.** When the model changed code and is about to finish, the fitting check runs: `cargo check`, `tsc` of
  the project, `node --check`, `ruff` or Python's own syntax check, `go vet`, `bash -n`, JSON and TOML, and short tests that it ran
  here before. If something is broken, the model gets the errors and repairs them, at most twice for each message. If all is well,
  the model isn't asked again and it costs nothing.
- **Remembered commands.** Which build and test commands work in a project, and how long they take, is kept in
  `~/.nominal/learned` for the next chat.

The map and the errors are part of the chat, so they count as normal tokens. `NOMINAL_PROJECT=off` as an environment variable
turns all three off.

## Times and tokens

The side column shows how long everything takes and what it needs: the answer, each tool in it, workers, each of
your questions, and the whole chat. In a smaller window the status line shows the answer's. `↑` is what the
model read, over all its steps and with what came from the cache, `↓` what it wrote. `~` is an estimate from the size of the
output. For a worker that still works it is how full its context is, then all it used.

**Speed** is measured with every answer on your own connection, in tokens a second, and `/speed` compares your models with it.
With a Claude or Antigravity subscription it counts only the time in which text comes. With API keys the wait for the first
word is in it too, so the number is lower.

A Claude subscription answers sooner: its program starts when you begin to type, so it is ready when you press Enter. It is sent
nothing before that and costs no tokens. If no message comes, it is closed after ten minutes.

## Look and movement

The side column checks every answer: files it names that are not on the disk, and code that was changed with nothing run since.
In a smaller window the same note appears for a moment in the status line.

The light on the start screen, in the side column and above the input is calculated live. Its colors say what goes on:

| Light | Meaning |
|---|---|
| dim blue | waiting for the model |
| ice blue into teal | thinking |
| bright ice blue, faster with more tokens a second | writing |
| teal, with sparks | a tool runs |
| green | done |
| red | failed or stopped |

It runs next to everything else and never holds up a key, an answer or a command. A slow computer gets fewer frames. When nothing
goes on it stands still, on the start screen after a minute without a key. `/effects off` turns it off for good, the variable
`NOMINAL_STILL=1` for one start.

In the Nominal profile of Windows Terminal the graphics card draws all this at full resolution: a mosaic behind a logo of liquid
silver, a card with light on its border, a beam above the input. Text is never touched. As with every moving shader, Windows
Terminal then redraws its window all the time. That costs a good graphics card next to nothing, a laptop some battery.
`nominal glow off` turns it off, then the same places are drawn with characters, as in every other terminal.

Another terminal font: change it in the settings of Windows Terminal or Konsole for the profile "Nominal". Installs keep it on
Windows. The key window takes `body.ttf` and `head.ttf` from `%LOCALAPPDATA%\nominal\fonts` (Linux, macOS:
`~/.local/share/nominal/fonts`) if they are there.

## Shorter chats (compact)

A long chat is summarized shortly before it reaches this size: 40,000 tokens before, or a fifth with small sizes. The
default is 400,000 tokens. It is the number the chat shows after "of".

```
nominal compact          # show
nominal compact 200      # at most 200k, for new chats
```

## Workers from other providers

Every model can give work to the other providers. Just ask for it: "let Gemini review this", "start two Claude workers".
How you see them: [Workers](#workers).
This works in nominal with every model, and in Claude Code and Antigravity themselves, for which the installer adds a small
plugin. A worker can't start workers. By hand:

```
nominal agent run "task"                      # nominal itself, with your first key
nominal agent run --agent claude "task"       # your Claude subscription
nominal agent run --agent gemini --model gemini-4-carbon "task"
nominal agent models                          # all models of each
# more options: --effort --name --cwd --read-only --worktree --fast --timeout --resume
nominal agent list
nominal agent show <id>
nominal agent stop <id>
```

`--read-only` leaves only tools that read: no file changes, no commands, no MCP servers.

## Update

nominal looks for a new version on GitHub once a day, in the background. Installed from a release, it checks the checksum and
installs it for the next start. Installed from a cloned repository, it only tells you, so nothing touches your work there.
`nominal update off` ends this. By hand it is:

```
nominal update
```

Installed from a release, it downloads the newest one. Installed from a cloned repository, it runs `git pull` there and then the
installer, so keep that folder.

## Uninstall

**Windows**

1. Delete `%LOCALAPPDATA%\nominal` (the programs and your stored keys) and `%LOCALAPPDATA%\Microsoft\Windows Terminal\Fragments\Nominal`.
2. Delete the shortcuts "Nominal" (desktop, start menu) and "Nominal Setup" (start menu).
3. Remove `%LOCALAPPDATA%\nominal\bin` from your user PATH.
4. Optional, this also deletes chats and settings: `%APPDATA%\maki` and `%USERPROFILE%\.nominal`.

Extra programs stay: `uv tool uninstall mistral-vibe`, `npm uninstall -g rea-agents`.

**Linux, macOS**

```bash
rm -rf ~/.local/share/nominal
rm -f ~/.local/bin/{nominal,ds,miku} ~/.local/bin/nominal-{here,fast,usage,mcp,update,claude,claude-api,agent,setup}
rm -f ~/.local/share/applications/nominal.desktop
rm -f ~/.local/share/konsole/{Nominal.profile,Nominal.colorscheme}
rm -rf ~/.config/nominal                  # your keys
# Optional, this also deletes chats and settings:
rm -rf ~/.config/maki ~/.local/state/maki ~/.local/share/maki ~/.nominal
```

Extra programs stay: `uv tool uninstall mistral-vibe`, `npm uninstall -g --prefix ~/.local rea-agents`.

The plugins: `claude plugin uninstall nominal@nominal` and `agy plugin uninstall nominal`.

## Privacy

- The time zone inside nominal is set to China (`Asia/Shanghai`), so commits it makes do not show your real one.
- Your prompts, and the files the model reads, go to the provider of the model you use.
- With a [local model](#local-ai) the chat goes to no provider, only to your LM Studio or Ollama (or to the address you gave). Not
  everything stays at home, though: web search and web pages go out as with every model, and so does what you or the model give to
  a worker of another provider.
- With the first message of a chat goes a list of the project's files and a few matching lines of code
  (see [Quicker and better answers](#quicker-and-better-answers)).
- Web search terms go to [Exa](https://exa.ai). PDFs and videos are fetched from their own sites by your computer.
- maki's telemetry is off unless you turn it on (the `MAKI_ENABLE_TELEMETRY` variable).
- maki may ask GitHub at start whether there is a newer maki. nominal stays on its own tested version.
- `nominal usage` and the status bar ask Mistral for your budget.

## Warnings

- nominal **runs commands and changes files without asking**. There are no confirm boxes.
- The same is true for background agents and for the Claude Code and Antigravity helpers.
- Web pages and files can contain instructions that try to trick a model. Be careful with things you do not know.

## Problems and solutions

Start with `nominal doctor`. It says what is wrong.

| Problem | Solution |
|---|---|
| "nominal" is not found | Open a new terminal. Linux, macOS: `~/.local/bin` must be in your PATH. |
| "no API key yet" | `nominal setup`, or `nominal key set vibe`. With LM Studio or Ollama: `nominal local` shows whether it was found |
| A local model isn't in `/model` | Is the server on? `nominal local` shows what was found. Then start nominal again |
| A local model forgets, stops early or summarizes all the time | Its context is too small, see [Local AI](#local-ai) |
| The key window does not open | Use `nominal key set <name>`. Errors are in `nominal-setup.log` in your temp folder. |
| The build fails | `rustup update`, then run the installer again |
| "miku doesn't start" or "settings differ" | Run the installer again |
| `nominal pop` does nothing | Windows: install Windows Terminal. Linux: install Konsole. macOS: allow your terminal to control Terminal in System Settings, Privacy & Security, Automation. |
| macOS says a program is damaged or can't be checked | A browser downloaded it. Get it in the terminal instead, see [README.md](README.md#macos) |
| A PDF or video can't be read | The answer names the missing program, see [Installing](#installing) |
| Boxes instead of symbols | Install JetBrainsMono Nerd Font and use the "Nominal" profile. The classic PowerShell window gets the font Cascadia Mono while nominal runs, if it is installed: Windows 11 has it. |
| `Ctrl+B` does nothing in tmux | Press it twice |
| `git pull` fails on update | You changed files in the nominal folder. Undo or commit them first. |
