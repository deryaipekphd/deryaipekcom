/**
 * Star ratings for house-hunt.html, stored in a "Ratings" tab of the House
 * Research sheet. This is Google Apps Script: it runs inside the sheet, not in
 * this repository. The copy here is only for reference.
 *
 * Setup (once), from the sheet:
 *   1. Extensions > Apps Script. Replace the editor's contents with this file.
 *   2. Project Settings > Script properties > add PASSCODE = a long phrase
 *      only the two of you know. Without it every request is refused.
 *   3. Deploy > New deployment > Web app. Execute as: Me. Who has access:
 *      Anyone. Copy the web-app URL into RATINGS_URL in house-hunt.html.
 *
 * The URL is public, so the passcode is what keeps strangers from reading or
 * writing ratings. The script can only touch the Ratings tab.
 *
 * Requests are POSTs with a JSON body:
 *   { code, action: "list" }
 *   { code, action: "rate", id, address, rater: "ipek" | "eli", stars: 0-5 }
 * stars 0 clears that person's rating. Both answer
 *   { ok: true, ratings: { "<listing id>": { ipek: 4, eli: 3 } } }
 */

var TAB = 'Ratings';
var HEADER = ['Listing ID', 'Address', 'Ipek', 'Eli', 'Total', 'Updated'];
var COLUMN = { ipek: 3, eli: 4 };

function doPost(e) {
  var out;
  try {
    var req = JSON.parse(e.postData.contents);
    var passcode = PropertiesService.getScriptProperties().getProperty('PASSCODE');
    if (!passcode) {
      out = { ok: false, error: 'setup' };
    } else if (String(req.code || '') !== passcode) {
      out = { ok: false, error: 'passcode' };
    } else if (req.action === 'list') {
      out = { ok: true, ratings: readRatings_(sheet_()) };
    } else if (req.action === 'rate') {
      out = rate_(req);
    } else {
      out = { ok: false, error: 'action' };
    }
  } catch (err) {
    out = { ok: false, error: 'server' };
  }
  return ContentService.createTextOutput(JSON.stringify(out))
    .setMimeType(ContentService.MimeType.JSON);
}

function doGet() {
  return ContentService.createTextOutput('House ratings endpoint.');
}

/** Text from the page goes into cells, so it must never be read as a formula. */
function clean_(value, maxLength) {
  return String(value == null ? '' : value).replace(/^[=+\-@\s]+/, '').slice(0, maxLength);
}

function sheet_() {
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var sh = ss.getSheetByName(TAB);
  if (!sh) {
    sh = ss.insertSheet(TAB);
    sh.getRange(1, 1, 1, HEADER.length).setValues([HEADER]);
    sh.setFrozenRows(1);
  }
  return sh;
}

function readRatings_(sh) {
  var out = {};
  var last = sh.getLastRow();
  if (last < 2) return out;
  var rows = sh.getRange(2, 1, last - 1, 4).getValues();
  for (var i = 0; i < rows.length; i++) {
    var id = String(rows[i][0]).trim();
    if (!id) continue;
    var entry = {};
    if (rows[i][2] !== '') entry.ipek = Number(rows[i][2]);
    if (rows[i][3] !== '') entry.eli = Number(rows[i][3]);
    out[id] = entry;
  }
  return out;
}

function rate_(req) {
  var id = clean_(req.id, 120);
  var col = Object.prototype.hasOwnProperty.call(COLUMN, req.rater) ? COLUMN[req.rater] : 0;
  var stars = Number(req.stars);
  if (!id || !col || Math.floor(stars) !== stars || stars < 0 || stars > 5) {
    return { ok: false, error: 'request' };
  }
  // Two people can rate at the same moment; take turns so neither write is lost.
  var lock = LockService.getScriptLock();
  lock.waitLock(10000);
  try {
    var sh = sheet_();
    var last = sh.getLastRow();
    var row = 0;
    if (last >= 2) {
      var ids = sh.getRange(2, 1, last - 1, 1).getValues();
      for (var i = 0; i < ids.length; i++) {
        if (String(ids[i][0]).trim() === id) { row = i + 2; break; }
      }
    }
    if (!row) {
      row = Math.max(last, 1) + 1;
      // Plain-text format first, so an ID such as 1e345678 is not turned into a number.
      sh.getRange(row, 1, 1, 2).setNumberFormat('@').setValues([[id, clean_(req.address, 200)]]);
      sh.getRange(row, 5).setFormula('=IF(COUNT(C' + row + ':D' + row + ')=2,C' + row + '+D' + row + ',"")');
    } else if (req.address && sh.getRange(row, 2).getValue() === '') {
      sh.getRange(row, 2).setNumberFormat('@').setValue(clean_(req.address, 200));
    }
    sh.getRange(row, col).setValue(stars === 0 ? '' : stars);
    sh.getRange(row, 6).setValue(new Date());
    return { ok: true, ratings: readRatings_(sh) };
  } finally {
    lock.releaseLock();
  }
}
