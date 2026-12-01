// Ghent Explorer · automatic walk tracking receiver (Google Apps Script)
//
// A background location app on your phone (Overland on iPhone, GPSLogger on Android)
// sends its points here. They are kept in a Google Sheet in your own Google Drive, and
// Ghent Explorer reads them when you open it. Only points around Ghent at walking speed
// are kept, and points older than KEEP_DAYS are removed.
//
// Setup (Ghent Explorer › Explore › Your walks walks you through it):
//   1. Paste this file into a new project on script.google.com and save.
//   2. Run "setup" once and allow access (it creates the sheet).
//   3. Deploy › New deployment › Web app · Execute as: Me · Who has access: Anyone.

const TOKEN = "__TOKEN__";        // secret: only requests with ?token=<this> are accepted
const AREA = { s: 51.00, n: 51.10, w: 3.62, e: 3.82 };   // keep only points around Ghent
const MAX_SPEED = 3.5;            // m/s: faster points are cycling, a tram or a car
const MAX_ACC = 60;               // m: less precise points are dropped
const KEEP_DAYS = 180;

function setup() {
  const sh = sheet_();
  Logger.log("Ready. Points are stored in: " + sh.getParent().getUrl());
}

function doPost(e) { return handle_(e, true); }
function doGet(e) { return handle_(e, false); }

function handle_(e, isPost) {
  const q = (e && e.parameter) || {};
  if (q.token !== TOKEN) return out_({ result: "error", error: "wrong token" });
  const rows = [];
  if (isPost && e.postData && e.postData.contents) {
    let body = null;
    try { body = JSON.parse(e.postData.contents); } catch (x) {}
    if (body && Array.isArray(body.locations)) {            // Overland (iOS / Android)
      body.locations.forEach(function (f) {
        const c = f && f.geometry && f.geometry.coordinates, p = (f && f.properties) || {};
        if (c) add_(rows, Date.parse(p.timestamp), c[1], c[0], p.horizontal_accuracy, p.speed, (p.motion || []).join(" "));
      });
    } else if (body && body._type === "location") {         // OwnTracks
      add_(rows, body.tst * 1000, body.lat, body.lon, body.acc, body.vel != null ? body.vel / 3.6 : null, "");
    }
  }
  if (q.lat && q.lon) {                                      // GPSLogger custom URL, or any app using query parameters
    let t = q.time ? Number(q.time) : Date.now();
    if (!isFinite(t)) t = Date.parse(q.time); else if (t < 1e12) t *= 1000;
    add_(rows, t, Number(q.lat), Number(q.lon), q.acc, q.spd, q.motion || "");
  }
  const received = isPost || (q.lat && q.lon);
  if (received) {
    if (rows.length) {
      const lock = LockService.getScriptLock();
      lock.waitLock(20000);
      try {
        const sh = sheet_();
        sh.getRange(sh.getLastRow() + 1, 1, rows.length, 6).setValues(rows);
        prune_(sh);
      } finally { lock.releaseLock(); }
    }
    return out_({ result: "ok", kept: rows.length });
  }
  // Ghent Explorer asks for new points: ?token=…&since=<ms>
  const since = Number(q.since) || 0, limit = 20000;
  const sh = sheet_(), n = sh.getLastRow();
  const all = n > 1 ? sh.getRange(2, 1, n - 1, 6).getValues() : [];
  const pts = all.filter(function (r) { return r[0] > since; }).sort(function (a, b) { return a[0] - b[0]; });
  return out_({ result: "ok", points: pts.slice(0, limit), more: pts.length > limit, total: all.length, last: all.length ? all[all.length - 1][0] : null });
}

function add_(rows, t, lat, lon, acc, spd, motion) {
  lat = Number(lat); lon = Number(lon); acc = Number(acc); spd = Number(spd);
  if (!isFinite(t) || !isFinite(lat) || !isFinite(lon)) return;
  if (lat < AREA.s || lat > AREA.n || lon < AREA.w || lon > AREA.e) return;
  if (isFinite(acc) && acc > MAX_ACC) return;
  if (isFinite(spd) && spd > MAX_SPEED) return;
  if (/driving|cycling|automotive/.test(motion || "")) return;
  rows.push([Math.round(t), Math.round(lat * 1e6) / 1e6, Math.round(lon * 1e6) / 1e6,
    isFinite(acc) ? Math.round(acc) : -1, isFinite(spd) && spd >= 0 ? Math.round(spd * 100) / 100 : -1, String(motion || "")]);
}

function prune_(sh) {
  if (Math.random() > 0.05) return;                         // now and then is enough
  const n = sh.getLastRow(); if (n < 2) return;
  const cut = Date.now() - KEEP_DAYS * 864e5;
  const ts = sh.getRange(2, 1, n - 1, 1).getValues();
  let old = 0; while (old < ts.length && ts[old][0] < cut) old++;
  if (old) sh.deleteRows(2, old);
}

function sheet_() {
  const props = PropertiesService.getScriptProperties();
  let ss = null;
  const id = props.getProperty("sheet");
  if (id) { try { ss = SpreadsheetApp.openById(id); } catch (x) {} }
  if (!ss) {
    ss = SpreadsheetApp.create("Ghent Explorer · walked points");
    props.setProperty("sheet", ss.getId());
    ss.getSheets()[0].getRange(1, 1, 1, 6).setValues([["time (ms)", "lat", "lon", "accuracy (m)", "speed (m/s)", "motion"]]);
    ss.getSheets()[0].setFrozenRows(1);
  }
  return ss.getSheets()[0];
}

function out_(o) {
  return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
}
