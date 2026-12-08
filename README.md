# gitgraph

## Preface
I take very little credit for this one, I just got really frustrated with the available git clients that crash, don't refresh, list projects across the top so only 5 or 6 projects can be seen... don't even include a visual of the repo, hide GIT functions
"Hey Claude, make me a python based git that ...." 
That's what this is. Hope it helps.

For my motor control code, I curate exactly and hand write core functionality (and stopped putting it publicly online several years ago), this... I have never even openned the code in a text viewer.

A small git client: commit graph of all branches, plus fetch, pull, push, branch, checkout, merge, stash, stage and commit. Every button runs the system `git` and the terminal pane on the right shows each command with its output and a one-line note on what it does.

## Run

```
gitgraph.cmd [path\to\repo]
```

or `python gitgraph.py [repo]`. It opens its own window (pywebview on the WebView2 runtime built into Windows); closing the window stops gitgraph. With no path it reopens the last repository. Switch repositories in the Projects column on the left.

Needs Python 3, Git 2.31 or newer on PATH, and `pip install pywebview`. Without pywebview it falls back to a Chrome or Edge app window with its own profile and no extensions.

## Behaviour

- Uses the `git` on PATH, never a bundled copy.
- Refreshes every 3 s and whenever the window gets focus, so the view stays current. Status reads use `GIT_OPTIONAL_LOCKS=0`, so they never take `index.lock` and never collide with your own commands.
- Never asks for input: credentials go through Git Credential Manager, and a command that needs a terminal prompt fails with git's own message instead of hanging.
- Pull is fast-forward only by default; merge and rebase are options in the Pull dialog.
- Checking out a remote branch creates a local tracking branch. Checking out a bare commit offers to create a branch first, and a detached HEAD shows a banner with a way out.
- Merge, rebase and cherry-pick in progress show a banner with Continue and Abort.
- The line under the terminal pane runs any git command you type (`status`, `log --oneline -5`, `cherry-pick abc123`), with ↑ ↓ for history. Commands that need a real terminal (`rebase -i`, `add -p`, `gui`, `--help`) are refused with a note.
- Clone asks for a URL and a folder (default: next to the current repository), shows progress in the terminal pane, then adds the clone to Projects and opens it.
- Explorer (toolbar, or right-click a project or a changed file) opens the folder in File Explorer.

## Options

- `--port=N` uses a different port (default 47811).
- `--no-window` starts the server only; open http://127.0.0.1:47811/ yourself.
- `--browser` uses the Chrome/Edge app window instead of pywebview.
- `--stay` keeps the server running after a browser window closes.
- `--install` creates the Start Menu shortcut. The shortcut and the window share the app ID `gitgraph.app`, so a taskbar pin starts gitgraph rather than Python or Edge.

The server listens on 127.0.0.1 only and checks a per-run token on every request. Recent repositories are kept in `%USERPROFILE%\.gitgraph.json`.

## Credits

Written by Claude (Anthropic), working in Claude Code, from a one-line request for a git client that isn't slow, crashy and irritating. I asked for features and tested it on my own repositories as it went; the design and the code are Claude's.
