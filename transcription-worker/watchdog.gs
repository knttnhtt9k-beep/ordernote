// Optional independent Google Apps Script watchdog.
// Deploy as a spreadsheet-bound script only after the production worker has run.
// Set TRANSCRIPTION_ALERT_EMAIL in Script Properties before calling install.
function installTranscriptionWatchdog() {
  const props = PropertiesService.getScriptProperties();
  const email = (props.getProperty("TRANSCRIPTION_ALERT_EMAIL") || "").trim();
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    throw new Error("通知先 TRANSCRIPTION_ALERT_EMAIL を設定してください。");
  }
  const spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = spreadsheet && spreadsheet.getSheetByName("文字起こし稼働状況");
  if (!sheet || !(sheet.getRange("B2").getValue() instanceof Date)) {
    throw new Error("本番の初回稼働を確認してから監視を開始してください。");
  }
  props.setProperty("TRANSCRIPTION_WATCHDOG_SHEET_ID", spreadsheet.getId());
  // Only replace triggers belonging to this watchdog; never touch other scripts.
  for (const trigger of ScriptApp.getProjectTriggers()) {
    if (trigger.getHandlerFunction() === "checkTranscriptionHeartbeat") {
      ScriptApp.deleteTrigger(trigger);
    }
  }
  ScriptApp.newTrigger("checkTranscriptionHeartbeat").timeBased().everyMinutes(30).create();
}

function heartbeatProblem(lastStarted, status, now) {
  if (!(lastStarted instanceof Date) || isNaN(lastStarted.getTime())) return "未稼働・監視記録なし";
  const minutes = (now.getTime() - lastStarted.getTime()) / 60000;
  if (status === "処理中") return minutes > 145 ? "処理中断・145分超" : "";
  if (minutes > 120) return "自動実行停止疑い・120分超";
  if (status === "終了（要確認）") return "直近処理にエラー";
  return "";
}

function checkTranscriptionHeartbeat() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return;
  try {
    const props = PropertiesService.getScriptProperties();
    const target = props.getProperty("TRANSCRIPTION_WATCHDOG_SHEET_ID");
    const email = props.getProperty("TRANSCRIPTION_ALERT_EMAIL");
    if (!target || !email) return;
    const sheet = SpreadsheetApp.openById(target).getSheetByName("文字起こし稼働状況");
    const lastStarted = sheet ? sheet.getRange("B2").getValue() : null;
    const status = sheet ? sheet.getRange("B4").getDisplayValue() : "";
    const issue = heartbeatProblem(lastStarted, status, new Date());
    const previous = props.getProperty("TRANSCRIPTION_WATCHDOG_LAST_ISSUE") || "";
    // Starting another run is not evidence of recovery.
    if (!issue && previous && status !== "終了（成功）") return;
    if (issue !== previous) {
      // Send only incident state transitions, no customer names, transcript or video URLs.
      if (issue) {
        MailApp.sendEmail(email, "【文字起こし】稼働状況の確認が必要です",
          issue + "\n管理シートの「文字起こし稼働状況」タブをご確認ください。");
      } else if (previous) {
        MailApp.sendEmail(email, "【文字起こし】稼働状況が復旧しました",
          "直近の稼働判定が正常に戻りました。");
      }
      // Mark only after a successful send, allowing notification failure to retry.
      props.setProperty("TRANSCRIPTION_WATCHDOG_LAST_ISSUE", issue);
    }
  } finally {
    lock.releaseLock();
  }
}
