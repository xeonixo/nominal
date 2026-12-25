# What's new

## Next

- **Models on your own computer**: if LM Studio or Ollama runs, its models are in `/model`, for workers too. You need no key for that.
  `nominal local` shows what was found, or takes the address of a server elsewhere. [More about it](INSTALL.md#local-ai)
- **A model for simple work**: press `#` on a model in `/model`, like Haiku in a Claude subscription, and long reading goes to it. That
  saves limit, but takes longer. [More about it](INSTALL.md#a-model-for-simple-work)

## 2.1.1

- **Workers have the logo of their model**: Claude, Gemini, DeepSeek, Mistral, Z.ai. A click on it tells the exact model and the
  effort it really works with, also when the model took another one than was asked for
- Workers that ended leave the board, the right side and `Alt+W` after 3 minutes. In `Alt+W`, `Tab` still shows all of them
- The cursor in the input no longer flickers while something moves on the screen

## 2.1.0

The biggest change so far: a new look, quicker and better answers, and workers you can open.

**A new look, the same for every model**

- What the model says stands out. Its steps hang below in columns: what, where, result, time
- Changed lines in red and green over the full width, with line numbers and the changed words marked
- A line above the input says what happens right now, with time, steps and tokens
- The bar at the bottom shows folder, branch, model, context and limits
- The column on the right shows only the plan, the changes and the workers. `Alt+B` switches to everything, or hides it
- A new start screen, and new colors in the terminal and in the key window

**Quicker and better answers**

- **Head start**: the first message takes along a map of the project and the places it is about
- **It checks its own work**: after changes the fitting check runs, and the model repairs what it broke
- **It remembers** which build and test commands work in a project
- Claude starts while you type. `/speed` compares how fast your models really are
- `NOMINAL_PROJECT=off` turns off the first three. The map and errors count as normal tokens

**Workers**

- Click a worker and it opens in place of the chat, `Esc` goes back
- As many as you ask for, from every provider, on a live board. `Alt+W` shows them all
- When they are done, Claude's answer to their reports now comes by itself, also when reading them takes long. Before, it could stay
  hidden until your next message

**While it works**

- Your message goes into the running work, nothing is interrupted
- `Ctrl+C` no longer ends work that is still running
- Live status with every model, not only with the Claude subscription
- `/goal` no longer pauses by itself between two quick rounds

**Click it**

- Files open at the right line, pictures in your picture app, code goes to the clipboard, the line below an answer shows its changes

**Also new**

- The code runs on **macOS** too, thanks to [@xeonixo](https://github.com/xeonixo). There is no download for it, you [build it yourself](INSTALL.md#building-it-on-macos)
- nominal updates itself. `nominal update off` ends that
- nominal brings its own build of maki 0.8.2. The changes are in [`patches/`](patches)

**Update**: `nominal update`, or download it below and run the installer again. Your keys, chats and settings stay.

## 2.0.1

- With a Claude subscription a short follow-up question took about 1.3 s instead of 4.5 s
- Lines above the input for every command, worker, goal and waiting message
- Times and tokens for every answer, tool and worker
- `Ctrl+B`, `/undo`, changed files and `/goal` work with the Claude subscription

## 2.0.0

- nominal built anew on [maki](https://github.com/tontinton/maki), for Windows and Linux
