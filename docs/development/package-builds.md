# Package Builds

`uv build` creates the Mediaforce wheel and source distribution.

The sdist uses an explicit source allowlist in `pyproject.toml`. User
runtime config, including root `config/defaults.toml` and
`config/folder-defaults.toml`, is excluded. This prevents user folder
rules, untracked IDE files, `.env`, `state/`, `scratch/`, runtime databases,
review media, and machine-local paths from entering an archive merely because
they exist in the checkout.

`mediaforce/package_defaults/defaults.toml` is a separate install-safe package
resource.
It contains no configured source roots, folder overrides, or machine-specific
absolute paths. Source checkouts continue to prefer root `config/defaults.toml`;
an installed wheel falls back to the package resource so its entrypoints do not
depend on a repository checkout.

## Verification

Build and verify both archives:

```bash
rm -rf dist
uv build
uv run python scripts/verify_package_contents.py dist/*.whl dist/*.tar.gz
```

The verifier requires:

- one byte-identical install-safe package default config
- no forbidden runtime/private archive members
- no current-machine or machine-specific user path in bounded scannable text
- no oversized scannable text or traversal path

Package verification complements the normal acceptance gate; it does not
replace backend, Mac app, CLI, or PyCharm checks.

The CI `tests` job runs the package build and verifier, and the required
`acceptance` check passes only when it does, so package privacy
is a required pull-request signal rather than a manual release convention.

## Embedded Mac server

The controller runs the server inside the app; [release flow](release-flow.md)
covers installing and updating it.

Build a signed app with its own universal Python runtime and locked server
packages using the existing Mac build entrypoint:

```bash
bash scripts/build-mac-app.sh bundle /absolute/output /absolute/runtime-cache
```

The cache holds the digest-pinned Python support archive. Packaging installs
only wheels from the lockfile, separately for the architectures in the built
Release app. Native code must support the app's minimum macOS version, and is
signed inside out with library validation retained. No encoder, SSH account,
private config, credential file, database or media is bundled. The existing
package verifier also accepts a staged `.app` directory.

The embedded entrypoint is `Mediaforce.app/Contents/MacOS/mediaforce-server`.
It requires `--config /absolute/saved-config.toml` and keeps the configured
database, settings and other writable state outside the app. A private `.env`
beside that database supplies optional environment defaults. An existing
credential source can instead be read in place with `--credentials /absolute/path`;
packaging and service installation never copy it. Shell environment values
continue to take precedence. The launcher starts Python in UTF-8 mode, so text
reads UTF-8 even under launchd, which sets no locale.

For an isolated installation with no existing service, the same executable
accepts the existing `service install|enable|restart|disable|uninstall|status|logs`
commands and uses
the existing `com.mediaforce.web` LaunchAgent and log paths. Its working
directory is the configured database's parent. Service setup verifies the
signed bundle and refuses to replace another runtime, build or config. A moved
copy of the same signed app can repair its saved path once the old copy is
absent; status and stop commands still address the saved service. Replacing
another service is the [install script](release-flow.md#installing-a-release-on-the-controller)'s
job; this build command does not perform a deployment. Closing the UI leaves the background service running.
The existing runtime lock prevents another app copy from opening the same
runtime or database, even on a different port.
For service commands, put `--config` before `service` and the bundled
`--credentials` option after `service`, before the action.

The application uses macOS certificate trust through `truststore`, preserving
HTTPS verification without a checkout-specific OpenSSL certificate path.
The verifier checks private/runtime names and the current build user's home
path throughout the app, including binaries and property lists. Its generic
machine-path heuristics apply to
Mediaforce's own files; Python and third-party packages contain public path
examples and are assembled from the digest-pinned runtime and hashed lockfile.
Upstream Python tests, development objects and local wheel-origin records are
omitted from the app.
Staged native code has debug symbols stripped before signing; qualification
rejects retained object-file debug maps. Sparkle's framework helpers are
signed as whole bundles, inside out, with the same team.

## Updates with Sparkle

A build checks for updates only when its Info.plist names a feed
(`MEDIAFORCE_UPDATE_FEED`) and public EdDSA key (`MEDIAFORCE_UPDATE_KEY`);
source builds leave both empty. The steps around Sparkle are in
`mediaforce/ops/controller_deploy.py`, run by the app as
`mediaforce-server service update reconcile|prepare|cancel|rollback`. Updates
install automatically between files. While the original files or samples run, an idle computer can
start a queued file whose estimated duration fits before their latest expected finish. When the finish time is unknown or has passed, a computer can start up to 15 minutes of estimated
work. Only the original files and running samples set that limit. An admitted file that overruns its
estimate finishes normally and can delay installation. Computers names the file and other work the
update is waiting for. New samples, library checks, publication and cleanup wait from the start. A step that fails is tried again after 1, 2 and 5 minutes, then
every 10, while the app runs; one still failing after an hour is told once in a
notification, and Check for Updates… gives the same reason until a step
succeeds. While `runtime/update-intent.json`
exists beside the database, it holds cleanup and, after draining, all new work; pauses a person set
are never changed. A failed new build rolls back on its own; a stuck update is
recovered by running `reconcile` or `rollback` from either the installed app or
the stage's saved copy.

While the installed service runs, it checks at startup and every five minutes that its
own update-enabled app is running. If the app has quit, the service opens it hidden.
If two checks in a row cannot find the app running, macOS shows a notice to open
Mediaforce and choose Check for Updates. The service keeps trying.
Source servers and command-line smoke runs skip this check.

Before the app saves and stops the service, it registers a temporary recovery
login item. If registration fails, the service stays up. While work is held,
the item checks at login and every minute. If the window app has exited, it
opens that installation in the background. While Sparkle may be replacing the
app or a rollback may be putting it back, it waits. If the app is still absent
on the next check, a notice asks you to open Mediaforce to finish the update.
The separate command-line installer handles its own recovery. After a restart, this runs
when you sign in. The reopened app uses the saved transaction and its usual
build, database and work checks. Finishing or backing out removes the login item.

Sparkle checks every hour (`SUScheduledCheckInterval`, its shortest). Check for
Updates… in the app menu runs that same background check at once, never
Sparkle's own update window, whose Install button would skip the wait between
files. It then answers in an alert: "You're up to date.", "Mediaforce 0.5.0
will install between files.", or why the check failed. The item is off while
a check or install is under way. A proof copy chooses it when its driver runs
`notifyutil -p com.mediaforce.web.proof.check-for-updates`.

`scripts/build-mac-app.sh proof OUTPUT CACHE BUILD FEED KEY` builds a copy for
update proofs with its own app ID, service label, port, support folder and
logs. An interrupted proof update writes its instruction to the proof service’s error log.
Run its service from a folder on the internal drive: a launchd agent
stalled reading an app on an external volume.

`release OUTPUT CACHE BUILD` builds the copy a [notarized release](release-flow.md#notarized-releases)
ships, `notarize APP ARCHIVE` has Apple notarize and staple it and writes the
zip, and `smoke APP` starts its server with a throwaway config on its own port.
`notarize` reads an App Store Connect API key from `NOTARY_KEY` (the `.p8`
file), `NOTARY_KEY_ID` and `NOTARY_ISSUER`; it also works on a proof copy.
`scripts/deploy-controller.sh` installs a notarized proof copy over a proof
service when given its `--feed`, `--public-key` and `--install` folder; the
live app takes none of them. A proof server refuses to start unless it can read
the live service's launch item and the config it names, since it must prove
its database is not the controller's or beside it.

Wheels are chosen for the app's minimum macOS. A build-machine library folder
left as a search path in a wheel's native code is removed before signing.
