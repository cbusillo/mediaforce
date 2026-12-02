function showUpdateNotice(message) {
  ObjC.import('CoreFoundation');
  const status = $.CFUserNotificationDisplayNotice(0, $.kCFUserNotificationNoteAlertLevel, null, null, null,
      $('Mediaforce updates need attention'), $(message), null);
  if (status !== 0) throw Error('Could not show the update notice (' + status + ')');
}
ObjC.import('AppKit');
function runningApps() {
  const apps = $.NSWorkspace.sharedWorkspace.runningApplications, rows = [];
  for (let i = 0; i < apps.count; i++) {
    const app = apps.objectAtIndex(i);
    if (!app.bundleURL.isNil()) rows.push([app.processIdentifier, app.bundleURL.URLByResolvingSymlinksInPath.path.js]);
  }
  return rows;
}
function recoveryPhase(record) {
  const text = $.NSString.stringWithContentsOfFileEncodingError(record, $.NSUTF8StringEncoding, null);
  try { return JSON.parse(ObjC.unwrap(text))?.phase; } catch { return null; }
}
function openForUpdate(url) {
  const options = $.NSWorkspaceLaunchWithoutActivation | $.NSWorkspaceLaunchAndHide;
  $.NSWorkspace.sharedWorkspace.launchApplicationAtURLOptionsConfigurationError(url, options, $({}), null);
}
function waitForNextCheck() {
  $.NSRunLoop.mainRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(60));
}
function recover(path, record, audience) {
  const url = $.NSURL.fileURLWithPath(path).URLByResolvingSymlinksInPath;
  let missing = false, notified = false;
  while ($.NSFileManager.defaultManager.fileExistsAtPath(record)) {
    const phase = recoveryPhase(record);
    if (phase === 'installing' || runningApps().some(row => row[1] === url.path.js)) {
      missing = notified = false;
    } else {
      if (['saving', 'prepared', 'starting', 'restoring', 'failed'].includes(phase)) {
        openForUpdate(url);
      }
      if (missing && !notified) {
        const message = 'Open Mediaforce to finish its update. Your work is on hold.';
        if (audience === 'proof') console.log(message);
        else showUpdateNotice(message);
        notified = true;
      }
      missing = true;
    }
    waitForNextCheck();
  }
}
function run(argv) {
  if (argv[0] === 'notice') return showUpdateNotice(argv[1]);
  if (argv[0] === 'recover') return recover(argv[1], argv[2], argv[3]);
  if (argv[0] === 'quit') { $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(argv[1])).terminate; return ''; }
  return runningApps().map(row => row.join('\t')).join('\n');
}
