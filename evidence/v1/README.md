# Evidence format, version 1

How an app states that something failed or that a job was done, in a way a program can read.

An app writes Evidence as JSON log lines on stdout. It states facts and doesn't know who reads them or what they do with them. Without someone collecting its stdout, nothing leaves the machine.

Two kinds of record exist: `error` and `heartbeat`. Notes and usage events can be added later as new kinds.

## Files

These paths are stable. Other repositories copy the whole `evidence/v1/` directory and note the commit they copied.

| Path | Content |
|---|---|
| `evidence/v1/README.md` | This document |
| `evidence/v1/record.schema.json` | Schema of one record, meaning the whole log line |
| `evidence/v1/app.schema.json` | Schema of the list each app publishes |
| `evidence/v1/heartbeats.schema.json` | Schema of `heartbeats.json` |
| `evidence/v1/examples/{record,app}/valid/*.json` | Must be accepted |
| `evidence/v1/examples/{record,app,heartbeats}/invalid/*.json` | Must be rejected. Each breaks one rule |
| `evidence/v1/examples/reasons.json` | Which rule each invalid example breaks |
| `evidence/heartbeats.json` | How often each heartbeat is expected. **Don't copy it**, read it from `main` |

The schemas use JSON Schema 2020-12. Their patterns work in Go's RE2, JavaScript and Python, and must match the whole value. In jq and Python, `$` also matches before a final newline, so use `\A` and `\z` in jq and `re.fullmatch` in Python.

## The line

```json
{
  "time": "2026-01-15T08:00:03.120456789+01:00",
  "level": "ERROR",
  "msg": "loading the shelf failed",
  "err": "query shelf: relation \"books\" does not exist",
  "evidence": {
    "v": 1,
    "id": "5d1c0a4e8b7f42d69e03c1a7b25f8d64",
    "kind": "error",
    "app": "bookshelf",
    "version": "3f9a1c07be52d48e6a0b9c13d7f5e82460ab1c9d",
    "install": "a81f3c5e7d9042b6950e1d3c7a2b4f68",
    "surface": "server",
    "code": "shelf.load_failed",
    "cause": "own",
    "op": "shelf.show",
    "file": "internal/shelf/page.go",
    "func": "App.show"
  }
}
```

It is one physical line of at most 16 KiB, because Docker splits longer ones.

Fields beside the group:

| Field | Required | Value | Publishable |
|---|---|---|---|
| `time` | yes | When it happened, or for a web page when the server received it. RFC 3339, with an offset or `Z`, any zone | yes |
| `level` | yes | `ERROR` for an error, `INFO` for a heartbeat. Upper case | no |
| `msg` | yes | Text for the owner, at most 500 characters | no |
| `err` | no | The raw error text, cut to 2,000 characters. This is the only place for it besides `msg` | no |
| anything else | no | Whatever helps with debugging. No name may start with `evidence_` | no |

The `evidence` group sits at the top level of the line. No other object in the line has a key named `evidence`.

| Field | In Loki | Error | Heartbeat | Value | Publishable |
|---|---|---|---|---|---|
| `v` | `evidence_v` | required | required | The number `1` | yes |
| `id` | `evidence_id` | required | required | 32 lower-case hex digits, random for each record. The reference ID | yes |
| `kind` | `evidence_kind` | required | required | `error` or `heartbeat` | yes |
| `app` | `evidence_app` | required | required | Repository name in lower case: letters, digits, `-`, at most 40. All containers built from one repository are one app | yes |
| `version` | `evidence_version` | required | required | Full commit of the running build, 40 lower-case hex digits, or `unset` | yes |
| `install` | `evidence_install` | required | required | 32 lower-case hex digits, or `unset` | no |
| `user` | `evidence_user` | optional | optional | 32 lower-case hex digits | no |
| `surface` | `evidence_surface` | required | required | `server`, or `web` for a page in a browser. A heartbeat is always `server` | yes |
| `code` | `evidence_code` | required | not allowed | What went wrong. Dotted name, at most 64 | yes |
| `cause` | `evidence_cause` | required | not allowed | `own`, `dependency` or `unknown` | yes |
| `op` | `evidence_op` | optional, not on `web` | required | What the app was doing. Dotted name, at most 64 | yes |
| `file` | `evidence_file` | optional | not allowed | Path from the root of the repository, at most 200, no line number | yes |
| `func` | `evidence_func` | optional, only with `file` | not allowed | Function in that file, at most 120 | yes |

- A dotted name has two or more parts of lower-case letters, digits and `_`, each starting with a letter: `shelf.load_failed`.
- **Leave out** an optional field whose value isn't known. `null`, an empty string and any field not in this table make the record invalid.
- "Publishable" means that a public issue may show the value once the record is valid. Everything else is private, including fields this document doesn't mention. The schema carries the same marks as `x-publishable`.
- No record contains a name, an email address or a credential, not even in a private field.

## Install, version and user

- **`install`** is random, made once with `openssl rand -hex 16` and set in the app's configuration. All containers of one install share it. Each app gets its own. It is never derived from a host name or an account, and never sent to a browser.
- **`version`** is built into the image. An uncommitted build is `unset`.
- **`unset`** is what the app writes when either has no value, or one that doesn't fit the pattern. The app still starts and still writes records. A reader treats an install it doesn't know, `unset` included, as someone else's.
- **`user`** is random too, and never derived from a name, an email or a login. An app with one user and no login leaves it out.

## Errors

Every line at `ERROR` in an app that writes Evidence is an error record. `ERROR` means a person or an agent should act. A retry that may still succeed is `WARN` and has no group, and a request the client abandoned isn't an error.

One failure is one record, written where it is handled and not again by the callers. Ten failures are ten records.

Records are written whatever log level is configured. A panic or uncaught exception writes one too, before the process exits.

### `cause`

| Value | Use it when |
|---|---|
| `own` | The app's own code did something wrong: a crash, a broken query, a template that doesn't render |
| `dependency` | Something outside the code failed: a service, the network, a database that is down, an expired key, a used-up quota, a missing or wrong setting |
| `unknown` | The code can't tell. This is the default |

The code decides from the type of the error or from where it happened, never by searching the error text.

### `code`

- Named `<area>.<what_failed>` in the app's published list. The area is the part of the app, not the language or framework.
- It is a constant in the source code. Never build it from error text, a type name, input or an ID.
- If the failure has a code of its own, that wins over the code of the place that handles it: `covers.rate_limited`, with the `op` saying that a shelf was being shown.
- One code may appear with different causes.
- `app.panic` is a crash in any language: a panic or an exception nobody caught. Its `cause` is `own`.
- Codes starting with `web.` are for web pages and are fixed below.
- Changing a code makes an old problem look new, so rename one only when its meaning changes.

### `file` and `func`

The place is the app's own function that reported the failure. Helpers that many functions share to log or answer an error are skipped, and their caller counts. For a crash, or in a language whose exceptions carry a stack, it is the innermost frame in the app's own code.

Leave out both if there is no such frame, and leave out `func` if its name doesn't fit.

**Go.** Build with `-trimpath` and start from `runtime.Frame`:

- `file`: `Frame.File` without the module path. `example.com/bookshelf/internal/shelf/page.go` becomes `internal/shelf/page.go`.
- `func`: take `Frame.Function` after its last `/`. Remove the package name and its dot, `[...]`, `(*` and `)`. Stop at the first part that is `func` plus digits, digits only, or `gowrap` or `deferwrap` plus digits, and drop a trailing `-fm`. Keep at most two parts.

| `Frame.Function` ends in | `func` |
|---|---|
| `shelf.sortBooks` | `sortBooks` |
| `shelf.(*App).show` | `App.show` |
| `shelf.(*App).show.func1` | `App.show` |
| `shelf.(*App).show.(*App).show.func1.func3` | `App.show` |
| `shelf.(*Cache[...]).Get` | `Cache.Get` |
| `shelf.init.0` | `init` |

Remove `[...]` before looking for the last `/`. For a panic, start below `runtime.gopanic` and skip frames outside the module.

**Other languages.** `file` as above. `func` is `Type.method` or `function`, without package, arguments, or markers for lambdas and closures. Each part is letters, digits, `_` or `$`, and doesn't start with a digit. An anonymous function takes the name of the function around it. If there is none, leave `func` out. A new language gets its own paragraph here before its first app writes records.

### Web pages

A page reports to its own backend, which writes the record. The page sends only three things: the error's type name, the path of the script and the function name. It never sends the message, the page's address or an ID.

The body is untrusted text. The backend writes everything else itself and decides:

| What the page saw | `code` | `cause` |
|---|---|---|
| `error.name` is `Error` | `web.error` | `own` |
| `TypeError` | `web.type_error` | `own` |
| `RangeError` | `web.range_error` | `own` |
| `ReferenceError` | `web.reference_error` | `own` |
| `SyntaxError` | `web.syntax_error` | `own` |
| `URIError` | `web.uri_error` | `own` |
| a `DOMException`, sent as that name | `web.dom_exception` | `unknown` |
| anything else, such as `Script error.` or a thrown value that isn't an `Error` | `web.other` | `unknown` |

- Without a `file`, `cause` is `unknown`, because the error may come from a browser extension.
- `file` is the repository path of a script the backend serves. The backend looks the reported path up in its own list and leaves out `file` if it isn't there. An error in an inline script therefore has none.
- `func` is the last part of the reported name, and only if that name appears in the script the backend serves. Otherwise leave it out.
- A minified or bundled script has no usable location. Leave out both.
- Uncaught errors and unhandled rejections get the same codes. The page's code catches its own failed requests, because a browser reports a lost connection as a `TypeError`.
- `op` and `err` are left out.
- The backend limits the size and the rate of these requests. A request that doesn't fit writes no record.

## Heartbeats

A heartbeat says that an operation did what it was meant to do. It is written when the operation has finished, not when it starts.

- A run that found nothing to do still writes one. A run that should have produced something and didn't writes none, even if no error occurred.
- `op` names the operation, and errors during it use the same `op`.
- Counts and durations go beside the group.
- Keep them rare: one for each run of a job, or for each item if items are few.

### When each is expected

`evidence/heartbeats.json` is the only place that says so. The app doesn't know. An alert rule or program that uses other numbers is wrong. Each entry has `app`, `op` and one of:

- `daily`: at least one heartbeat on every calendar day in `zone`, with a `time` from `from` up to and including `by`. Both are wall-clock times on the same day, so they follow daylight saving time. It is missing once `by` has passed. The hour from 02:00 is not allowed, because it can be skipped or happen twice. The only zone so far is `Europe/Berlin`.
- `every_hours`: missing once that many hours have passed since the last heartbeat, or if none is found in a period that long.

Only heartbeats with a known `install` of the owner count, and any one of them is enough. Add an entry after the app has written its first heartbeat, or it is reported missing at once.

## What an app publishes

Each app keeps `docs/evidence.json` on its default branch, checked by `app.schema.json`:

- `codes`: every error code it can write, including `app.panic` and the `web.` ones it uses, each with a sentence
- `ops`: every operation, each with a sentence
- `fields`: every field of the group it can write

The sentences are public and may appear in issues. A code or operation the app no longer writes stays in the list, because older builds may still run. The app's tests check that its code uses no code or operation that isn't listed, and that the records it writes fit `record.schema.json`.

A record whose `code` or `op` isn't in that list is invalid, even if it fits the schema.

## Reading records

**Find them** with a line filter:

```logql
{compose_project="bookshelf"} |~ `"evidence"\s*:\s*\{`
```

This also returns records that are broken or of an unknown version, so that a reader can report them. Quotes inside a JSON string are escaped, so a message that contains this text doesn't match. `| json | evidence_v != ""` instead would hide lines that are cut off or lack `v`.

To narrow a search, add `| json` and use the names in the table, for example `| json | evidence_kind="error" | evidence_cause="own"`. All values are then text, so it is `evidence_v="1"`. A field that is left out equals `""`, and so does one that is `null`.

**Read them** like this:

1. Parse the original line, not the labels Loki derives from it.
2. Loki returns several streams. Merge them, and sort by Loki's timestamp for paging. Use the record's `time` for what is shown and for heartbeats.
3. Drop records whose `id` was seen already. Lines can arrive late, so read a few minutes again.
4. Check the line against the schema, and `code` and `op` against the app's list. Check that `app` is the one expected from the containers that were searched.

**An invalid record** counts as neither an error nor a heartbeat, and none of its values are published, not even the ones that look right. It isn't dropped silently: the reader tells the owner in private that an app writes invalid records, once a day at most for each app. It continues with the other lines.

**An unknown version** is an invalid record. The reader doesn't guess from the fields it recognizes. The message says that the version is unknown.

## Changing the format

- New optional fields, kinds and allowed values keep `v` at 1. Removing or renaming something, changing what it means or requiring more makes version 2, in `evidence/v2/`.
- Either way a reader rejects what it doesn't know. So change this directory first, then the readers, then the apps.
- A reader of version 2 keeps reading version 1 until no app writes it and the last such lines have expired.
