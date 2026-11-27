# MACTrack
> [!IMPORTANT]
> This project has no official affiliation with and is not endorsed by McMaster University and any related entities.

## Functionality
MACTrack fetches data from Avenue to Learn, Simple Syllabus, Crowdmark, and Childsmath so that McMaster students have an easy to parse feed of assignments, quizzes, tests, and exams, with their respective due dates, status, weight, grade, and any additional information.

Data is stored locally, and is not sent to any remote server.

One of the ways to view said data is through the [web interface](https://github.com/spirit-of-light/MACTrack-web).

## Installation
`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`

## Operation
Start the server

`.venv/bin/python server.py`

On the first run a `token.txt` file will be generated.

Load the firefox extension by going to `about:debugging#/runtime/this-firefox` and loading a temporary add-on, picking `extension/manifest.json`. Paste the token from `token.txt` into the extension configuration, and ensure that it has all permissions enabled. Click the extension icon to sync data. The extension also automatically syncs every 3 hours.

Temporary add-ons are removed after firefox restarts, so this process will have to be repeated.

> [!NOTE]
> The extension is a temporary solution, and will be replaced soon.

## ZenNotes bridge
Set `MACTRACK_VAULT` to the path of your ZenNotes vault. The server then writes your items as notes into the `MACTrack` folder of the vault. `MACTRACK_VAULT_FOLDER` changes the name of this folder. `MACTRACK_VAULT_READBACK=0` stops the edits from the vault to MACTrack.

Do one bridge run

`.venv/bin/python server.py --zennotes`

A first bridge run needs data: run `server.py --sync` first.

Send the pending edits from the vault to MACTrack

`.venv/bin/python server.py --zennotes --accept-edits`

> [!WARNING]
> The bridge copies marks, course grades and item URLs into the vault. zn MCP clients, the zn server mode and backups of the vault can read them. An MCP client can send them to a remote AI service.

### Rollback procedure
`tracker.db`, `zennotes.json` and the bridge folder belong together. Restore them together, from the same time. `zennotes.json` is in `~/.local/state/mactrack/` (or `$XDG_STATE_HOME/mactrack/`).

The first start of this version rebuilds the `items` table of `tracker.db` once. The server, `--sync` and `--zennotes` all do this.

Before the first start of this version, and before the first bridge run:
1. Stop the server.
2. Copy `tracker.db` to a backup file.
3. Copy `zennotes.json` to a backup file, if it exists.
4. Make a snapshot of the vault file system (for example ZFS), or copy the bridge folder.

To roll back:
1. Stop the server.
2. Revert the bridge commits with `git revert`.
3. Restore `tracker.db`, `zennotes.json` and the bridge folder from the same backup.
4. If you restore only the bridge folder, delete `zennotes.json`. Then the next run sends no edit from the vault.
5. To find the edits from the vault, look in `tracker.db` for `overridden` entries with `"origin": "zennotes"`.
6. To remove the notes, delete the bridge folder. The bridge never deletes a note.
