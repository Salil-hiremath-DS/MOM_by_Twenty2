/**
 * M.O.M by Twenty2 — Google Calendar add-on (private Marketplace listing for shiprocket.com).
 * - Open a Calendar event with a Google Meet link: the side panel shows the meeting name, M.O.M's status, Send / Stop / Open minutes.
 * - "Auto-join my meetings" (home screen): M.O.M joins every meeting with a Meet link in your calendar at its start time,
 *   and leaves (and writes the minutes) when nobody who was invited is left in the call. You can skip single meetings.
 * Every call to the M.O.M server carries the user's Google ID token; the server checks it (verified email, @shiprocket.com).
 */
const BASE = 'https://122-176-163-146.sslip.io';   // public address of the M.O.M server (also in appsscript.json)
const LABEL = {none: 'Not started', joining: 'Joining the meeting…', waiting: 'Waiting to be admitted', recording: 'Recording',
  finalizing: 'Preparing the transcript…', summarizing: 'Writing the minutes…', done: 'Minutes ready', failed: 'Stopped', join_failed: 'Not joined'};
const INK = '#0F0F10', GREY = '#667085';
const V = '3';   // bump when the pictures change, so Google does not show cached old ones
const TONE = {recording: '#12B76A', done: '#12B76A', joining: '#F79009', waiting: '#F79009', finalizing: '#F79009',
  summarizing: '#F79009', failed: '#D92D20', join_failed: '#D92D20'};
const SYNC_EVERY_MS = 2 * 60 * 1000;    // re-send the calendar to M.O.M at most this often when the panel is opened

function call_(method, path, body) {
  let token = null;
  try { token = ScriptApp.getIdentityToken(); } catch (err) {}
  if (!token) token = ScriptApp.getOAuthToken();      // background triggers may have no ID token; the server accepts both
  const opt = {method: method, muteHttpExceptions: true, contentType: 'application/json', headers: {Authorization: 'Bearer ' + token}};
  if (body) opt.payload = JSON.stringify(body);
  const r = UrlFetchApp.fetch(BASE + path, opt);
  let j = {};
  try { j = JSON.parse(r.getContentText()); } catch (e) {}
  if (r.getResponseCode() >= 300) throw new Error(j.detail || ('M.O.M server error ' + r.getResponseCode()));
  return j;
}

// ---------- Calendar ----------
function meetOf_(ev) {
  if (ev.hangoutLink && /meet\.google\.com/.test(ev.hangoutLink)) return ev.hangoutLink;
  const eps = (ev.conferenceData && ev.conferenceData.entryPoints) || [];
  const ep = eps.filter(function (p) { return p.entryPointType === 'video' && /meet\.google\.com/.test(p.uri); })[0];
  return ep ? ep.uri : null;
}

function attendeesOf_(ev) {
  const out = (ev.attendees || []).filter(function (a) { return !a.resource && a.responseStatus !== 'declined'; })
    .map(function (a) { return {email: a.email || '', name: a.displayName || ''}; });
  if (ev.organizer && ev.organizer.email) out.push({email: ev.organizer.email, name: ev.organizer.displayName || ''});
  return out;
}

function eventInfo_(e) {
  const cal = e && e.calendar;
  const info = {url: null, title: '', start: 0, end: 0, attendees: []};
  if (!cal) return info;
  try {
    const ev = Calendar.Events.get(cal.calendarId, cal.id);
    info.url = meetOf_(ev); info.title = ev.summary || '';
    if (ev.start && ev.start.dateTime) { info.start = Date.parse(ev.start.dateTime) / 1000; info.end = Date.parse(ev.end.dateTime) / 1000; }
    info.attendees = attendeesOf_(ev);
  } catch (err) {                                     // Calendar API unavailable: fall back to what the event trigger gives
    const cd = cal.conferenceData;
    const ep = cd && cd.entryPoints && cd.entryPoints.filter(function (p) { return p.entryPointType === 'video' && /meet\.google\.com/.test(p.uri); })[0];
    info.url = ep ? ep.uri : null;
    info.attendees = (cal.attendees || []).map(function (a) { return {email: a.email || '', name: a.displayName || ''}; });
  }
  return info;
}

function upcoming_() {
  const now = new Date(), until = new Date(now.getTime() + 36 * 3600 * 1000);
  const res = Calendar.Events.list('primary', {timeMin: now.toISOString(), timeMax: until.toISOString(), singleEvents: true,
                                               orderBy: 'startTime', maxResults: 100});
  const out = [];
  (res.items || []).forEach(function (ev) {
    if (ev.status === 'cancelled' || !ev.start || !ev.start.dateTime) return;
    const me = (ev.attendees || []).filter(function (a) { return a.self; })[0];
    if (me && me.responseStatus === 'declined') return;
    const url = meetOf_(ev);
    if (!url) return;
    out.push({meeting_url: url, title: ev.summary || '', start: Date.parse(ev.start.dateTime) / 1000,
              end: Date.parse(ev.end.dateTime) / 1000, attendees: attendeesOf_(ev)});
  });
  return out;
}

function meetKey_(url) { const m = /meet\.google\.com\/([a-z]{3,4}-[a-z]{4}-[a-z]{3,4})/i.exec(url || ''); return m ? m[1].toLowerCase() : null; }

function todayEvents_() {   // every Meet meeting in today's calendar (IST), earliest first
  const tz = 'Asia/Kolkata', day = Utilities.formatDate(new Date(), tz, 'yyyy-MM-dd');
  const from = new Date(day + 'T00:00:00+05:30'), to = new Date(from.getTime() + 24 * 3600 * 1000);
  const res = Calendar.Events.list('primary', {timeMin: from.toISOString(), timeMax: to.toISOString(), singleEvents: true,
                                               orderBy: 'startTime', maxResults: 100});
  const out = [];
  (res.items || []).forEach(function (ev) {
    if (ev.status === 'cancelled' || !ev.start || !ev.start.dateTime) return;
    const me = (ev.attendees || []).filter(function (a) { return a.self; })[0];
    const url = meetOf_(ev);
    if (!url) return;
    out.push({url: url, title: ev.summary || 'Untitled meeting', start: Date.parse(ev.start.dateTime) / 1000, end: Date.parse(ev.end.dateTime) / 1000,
              attendees: attendeesOf_(ev), declined: !!(me && me.responseStatus === 'declined')});
  });
  return out;
}

function syncSchedule() {   // also run by the hourly trigger
  const p = PropertiesService.getUserProperties();
  if (p.getProperty('auto') !== '1') return null;
  const r = call_('post', '/api/v1/schedule', {events: upcoming_()});
  p.setProperty('lastSync', String(Date.now()));
  return r;
}

function maybeSync_() {
  const p = PropertiesService.getUserProperties();
  if (p.getProperty('auto') !== '1') return;
  if (p.getProperty('triggers') !== TRIGGERS_V) ensureTrigger_(true);   // users who turned auto-join on before this version
  if (Date.now() - Number(p.getProperty('lastSync') || 0) < SYNC_EVERY_MS) return;
  try { syncSchedule(); } catch (err) {}
}

const TRIGGERS_V = '3';   // bump when the set of background triggers changes

function onCalendarChange(e) {   // runs within moments of any event being created, moved or edited
  try { syncSchedule(); } catch (err) { console.warn('calendar sync failed: ' + err.message); }
}

function ensureTrigger_(on) {   // calendar-change sync + hourly safety sync; if the permission is missing, sync still happens whenever the panel opens
  const p = PropertiesService.getUserProperties();
  try {
    ScriptApp.getProjectTriggers().forEach(function (t) {
      if (['syncSchedule', 'onCalendarChange'].indexOf(t.getHandlerFunction()) >= 0) ScriptApp.deleteTrigger(t);
    });
    if (on) {
      ScriptApp.newTrigger('onCalendarChange').forUserCalendar(Session.getEffectiveUser().getEmail()).onEventUpdated().create();
      ScriptApp.newTrigger('syncSchedule').timeBased().everyHours(1).create();
    }
    p.setProperty('triggers', on ? TRIGGERS_V : '0');
    return true;
  } catch (err) {
    console.warn('hourly sync trigger not set: ' + err.message);
    return false;
  }
}

/** Run this once from the Apps Script editor (select "authorize" > Run) to grant every permission in appsscript.json. */
function authorize() {
  ScriptApp.getProjectTriggers();
  Calendar.Events.list('primary', {maxResults: 1});
  ScriptApp.getIdentityToken();
  console.log('All permissions granted.');
}

// ---------- cards ----------
function header_() {
  return CardService.newCardHeader().setTitle('M.O.M').setSubtitle('Minutes of Meeting by Twenty2')
    .setImageUrl(BASE + '/static/mom_face.png?v=' + V).setImageStyle(CardService.ImageStyle.CIRCLE).setImageAltText('M.O.M');
}

function mood_(state) {
  if (state === 'done') return 'done';
  if (state === 'failed' || state === 'join_failed') return 'oops';
  if (['joining', 'waiting', 'recording', 'finalizing', 'summarizing'].indexOf(state) >= 0) return 'live';
  return 'ready';
}

function hero_(state) {
  return CardService.newCardSection().addWidget(CardService.newImage().setImageUrl(BASE + '/static/hero_' + mood_(state) + '.png?v=' + V)
    .setAltText('M.O.M by Twenty2'));
}

function button_(text, filled) {
  const b = CardService.newTextButton().setText(text);
  if (filled) b.setTextButtonStyle(CardService.TextButtonStyle.FILLED).setBackgroundColor(INK);
  return b;
}

function hm_(ts) { return Utilities.formatDate(new Date(ts * 1000), 'Asia/Kolkata', 'h:mm a'); }
function dayhm_(ts) { return Utilities.formatDate(new Date(ts * 1000), 'Asia/Kolkata', 'EEE d MMM, h:mm a'); }
function mins_(m) {
  if (!m.started || !m.ended) return '';
  const n = Math.max(1, Math.round((m.ended - m.started) / 60));
  return n < 60 ? n + ' min' : Math.floor(n / 60) + ' h' + (n % 60 ? ' ' + (n % 60) + ' min' : '');
}
function actions_(m) { return m.n_actions ? m.n_actions + (m.n_actions === 1 ? ' action item' : ' action items') : ''; }
function join_(parts) { return parts.filter(function (x) { return x; }).join(', '); }
function clip_(s, n) { s = String(s || '').replace(/\*\*/g, ''); return s.length > n ? s.slice(0, n - 1).trim() + '…' : s; }
function grey_(text) { return CardService.newTextParagraph().setText('<font color="' + GREY + '">' + text + '</font>'); }
function esc_(s) { return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }

function textCard_(msg, state) {
  return CardService.newCardBuilder().setHeader(header_()).addSection(hero_(state || 'none'))
    .addSection(CardService.newCardSection().addWidget(CardService.newTextParagraph().setText(msg))).build();
}

function statusCard_(info, st) {
  const params = {url: info.url, title: info.title || '', start: String(info.start || 0), end: String(info.end || 0),
                  att: JSON.stringify(info.attendees || [])};
  const card = CardService.newCardBuilder().setHeader(header_()).addSection(hero_(st.state));
  const s = CardService.newCardSection();
  const name = info.title || st.title;
  if (name) s.addWidget(CardService.newDecoratedText().setTopLabel('Meeting').setText('<b>' + esc_(name) + '</b>').setWrapText(true)
    .setBottomLabel(info.start ? dayhm_(info.start) + ' – ' + hm_(info.end) : ''));
  const tone = TONE[st.state] || GREY;
  s.addWidget(CardService.newDecoratedText().setTopLabel('Status')
    .setText('<font color="' + tone + '"><b>● ' + (LABEL[st.state] || st.state) + '</b></font>').setWrapText(true)
    .setButton(button_('Refresh', false).setOnClickAction(CardService.newAction().setFunctionName('refresh').setParameters(params))));
  if (st.error) s.addWidget(CardService.newTextParagraph().setText('<font color="#D92D20">' + esc_(st.error) + '</font>'));
  if (st.note) s.addWidget(CardService.newTextParagraph().setText('<font color="' + GREY + '">' + esc_(st.note) + '</font>'));
  if (st.state === 'done' && st.headline) s.addWidget(CardService.newDecoratedText().setTopLabel('In short').setText(esc_(clip_(st.headline, 280))).setWrapText(true)
    .setBottomLabel(join_([mins_(st), actions_(st), st.video ? 'video' : st.recording ? 'audio' : ''])));
  const active = ['joining', 'waiting', 'recording'].indexOf(st.state) >= 0;
  const working = ['finalizing', 'summarizing'].indexOf(st.state) >= 0;
  if (!active && !working && st.auto && st.auto_state === 'pending' && info.end > Date.now() / 1000) {
    s.addWidget(CardService.newDecoratedText().setTopLabel('Auto-join').setText('M.O.M will join at ' + hm_(st.auto_start || info.start)).setWrapText(true)
      .setButton(button_('Skip', false).setOnClickAction(CardService.newAction().setFunctionName('skipMeeting').setParameters(Object.assign({skip: '1'}, params)))));
  } else if (!active && !working && st.auto && st.auto_state === 'skipped') {
    s.addWidget(CardService.newDecoratedText().setTopLabel('Auto-join').setText('Skipped for this meeting').setWrapText(true)
      .setButton(button_('Undo', false).setOnClickAction(CardService.newAction().setFunctionName('skipMeeting').setParameters(Object.assign({skip: '0'}, params)))));
  }
  const footer = CardService.newFixedFooter();
  if (st.state === 'done' && st.link) {
    footer.setPrimaryButton(button_('Open minutes', true).setOpenLink(CardService.newOpenLink().setUrl(st.link)));
    footer.setSecondaryButton(button_('Send M.O.M again', false).setOnClickAction(CardService.newAction().setFunctionName('sendMom').setParameters(params)));
  } else if (!active && !working) {
    s.addWidget(CardService.newSelectionInput().setType(CardService.SelectionInputType.DROPDOWN).setTitle('Meeting language').setFieldName('lang')
      .addItem('Detect automatically', 'auto', true).addItem('English', 'english', false).addItem('Hindi / Hinglish', 'hindi', false));
    s.addWidget(CardService.newSelectionInput().setType(CardService.SelectionInputType.CHECK_BOX).setFieldName('record')
      .addItem('Save the recording of this meeting (video and audio)', 'on', st.record_default !== false));
    s.addWidget(CardService.newTextParagraph().setText('<font color="' + GREY + '">When M.O.M asks to join, click <b>Admit</b>. It leaves and writes the minutes when nobody who was invited is left in the call. Without a recording you still get the transcript and the minutes.</font>'));
    footer.setPrimaryButton(button_('Send M.O.M now', true)
      .setOnClickAction(CardService.newAction().setFunctionName('sendMom').setParameters(Object.assign({fromCard: '1'}, params))));
    if (st.link) footer.setSecondaryButton(button_('Open minutes', false).setOpenLink(CardService.newOpenLink().setUrl(st.link)));
  } else if (active && st.id) {
    footer.setPrimaryButton(button_('Stop and write minutes', true)
      .setOnClickAction(CardService.newAction().setFunctionName('stopMom').setParameters(Object.assign({id: st.id}, params))));
    if (st.link) footer.setSecondaryButton(button_('Live view', false).setOpenLink(CardService.newOpenLink().setUrl(st.link)));
  } else if (st.link) {
    footer.setPrimaryButton(button_('Open live view', true).setOpenLink(CardService.newOpenLink().setUrl(st.link)));
  }
  card.addSection(s);
  if (!working || st.link) card.setFixedFooter(footer);
  return card.build();
}

function infoFromParams_(p) {
  let att = [];
  try { att = JSON.parse(p.att || '[]'); } catch (err) {}
  return {url: p.url, title: p.title || '', start: Number(p.start || 0), end: Number(p.end || 0), attendees: att};
}

function status_(info) {
  return call_('get', '/api/v1/status?meeting_url=' + encodeURIComponent(info.url) + (info.start ? '&start=' + info.start : ''));
}

// ---------- triggers and actions ----------
function onEventOpen(e) {
  const info = eventInfo_(e);
  if (!info.url) return textCard_('This event has no Google Meet link. Add one to use M.O.M.', 'none');
  maybeSync_();
  try {
    let st = status_(info);
    // auto-join is on but this meeting is not scheduled yet (created after the last sync): sync now and ask again
    const autoOn = PropertiesService.getUserProperties().getProperty('auto') === '1';
    if (autoOn && !st.auto && info.end > Date.now() / 1000 && ['none', 'done', 'failed', 'join_failed'].indexOf(st.state) >= 0) {
      try { syncSchedule(); st = status_(info); } catch (err) {}
    }
    return statusCard_(info, st);
  }
  catch (err) { return textCard_('M.O.M is not reachable right now: ' + esc_(err.message), 'failed'); }
}

function refresh(e) {
  const info = infoFromParams_(e.parameters);
  let st;
  try { st = status_(info); }
  catch (err) { return CardService.newActionResponseBuilder().setNotification(CardService.newNotification().setText('M.O.M is not reachable right now: ' + err.message)).build(); }
  return CardService.newActionResponseBuilder().setNavigation(CardService.newNavigation().updateCard(statusCard_(info, st))).build();
}

function sendMom(e) {
  const info = infoFromParams_(e.parameters);
  const lang = (e.formInput && e.formInput.lang) || 'auto';
  const body = {meeting_url: info.url, lang: lang, title: info.title, attendees: info.attendees};
  if (e.parameters.fromCard === '1') body.record = !!(e.formInput && e.formInput.record);   // the card's checkbox; elsewhere the user's default
  let st, msg;
  try {
    st = call_('post', '/api/v1/join', body);
    msg = st.detail || (st.already ? 'M.O.M is already on this meeting.' : 'M.O.M is joining — admit it in Meet.');
  } catch (err) { return CardService.newActionResponseBuilder().setNotification(CardService.newNotification().setText(err.message)).build(); }
  return CardService.newActionResponseBuilder().setNotification(CardService.newNotification().setText(msg))
    .setNavigation(CardService.newNavigation().updateCard(statusCard_(info, st))).build();
}

function stopMom(e) {
  try { call_('post', '/api/v1/meetings/' + e.parameters.id + '/stop'); }
  catch (err) { return CardService.newActionResponseBuilder().setNotification(CardService.newNotification().setText(err.message)).build(); }
  return refresh(e);
}

function skipMeeting(e) {
  const info = infoFromParams_(e.parameters);
  try { call_('post', '/api/v1/schedule/skip', {meeting_url: info.url, start: info.start, skip: e.parameters.skip === '1'}); }
  catch (err) { return CardService.newActionResponseBuilder().setNotification(CardService.newNotification().setText(err.message)).build(); }
  if (e.parameters.home === '1') {
    return CardService.newActionResponseBuilder().setNavigation(CardService.newNavigation().updateCard(homeCard_())).build();
  }
  return refresh(e);
}

function toggleAuto(e) {
  const on = !!(e.formInput && e.formInput.auto);
  const p = PropertiesService.getUserProperties();
  try {
    call_('post', '/api/v1/autojoin', {enabled: on});
    p.setProperty('auto', on ? '1' : '0'); p.deleteProperty('lastSync');
    ensureTrigger_(on);
    if (on) syncSchedule();
  } catch (err) {
    return CardService.newActionResponseBuilder().setNotification(CardService.newNotification().setText(err.message)).build();
  }
  return CardService.newActionResponseBuilder()
    .setNotification(CardService.newNotification().setText(on ? 'Auto-join is on: M.O.M will join your Meet meetings.' : 'Auto-join is off.'))
    .setNavigation(CardService.newNavigation().updateCard(homeCard_())).build();
}

function toggleRecord(e) {
  const on = !!(e.formInput && e.formInput.record);
  try { call_('post', '/api/v1/autojoin', {record: on}); }
  catch (err) { return CardService.newActionResponseBuilder().setNotification(CardService.newNotification().setText(err.message)).build(); }
  return CardService.newActionResponseBuilder()
    .setNotification(CardService.newNotification().setText(on ? 'Recording is on: M.O.M saves the video and audio of your meetings.' : 'Recording is off: M.O.M keeps only the transcript and minutes.'))
    .setNavigation(CardService.newNavigation().updateCard(homeCard_())).build();
}

function homeCard_() {
  let auto = {enabled: false, upcoming: []}, rows = [];
  try {
    const p = PropertiesService.getUserProperties();
    if (p.getProperty('auto') === '1') {
      if (p.getProperty('triggers') !== TRIGGERS_V) ensureTrigger_(true);
      try { const r = syncSchedule(); if (r) auto = r; }
      catch (err) { console.error('sync failed: ' + err.message); auto = call_('get', '/api/v1/autojoin'); auto.syncError = err.message; }
    }
    else auto = call_('get', '/api/v1/autojoin');
    if (auto.enabled && p.getProperty('auto') !== '1') { p.setProperty('auto', '1'); ensureTrigger_(true); }
    rows = call_('get', '/api/v1/meetings');
  } catch (err) { return textCard_('M.O.M is not reachable right now: ' + esc_(err.message), 'failed'); }

  const a = CardService.newCardSection().setHeader('Settings');
  a.addWidget(CardService.newDecoratedText().setText('<b>Auto-join my meetings</b>').setWrapText(true)
    .setBottomLabel('M.O.M joins every Google Meet in your calendar at its start time and leaves when nobody invited is left.')
    .setSwitchControl(CardService.newSwitch().setFieldName('auto').setValue('on').setSelected(!!auto.enabled)
      .setOnChangeAction(CardService.newAction().setFunctionName('toggleAuto'))));
  a.addWidget(CardService.newDecoratedText().setText('<b>Save recordings</b>').setWrapText(true)
    .setBottomLabel('On: video and audio are kept, so you can replay meetings. Off: only the transcript and the minutes are kept.')
    .setSwitchControl(CardService.newSwitch().setFieldName('record').setValue('on').setSelected(auto.record !== false)
      .setOnChangeAction(CardService.newAction().setFunctionName('toggleRecord'))));

  // ---- today: every Meet meeting in the calendar with M.O.M's status ----
  const t = CardService.newCardSection().setHeader('Today');
  if (auto.syncError) t.addWidget(CardService.newTextParagraph().setText('<font color="#D92D20"><b>Calendar sync failed:</b> ' + esc_(auto.syncError) + '</font>'));
  let today = [], calErr = null;
  try { today = todayEvents_(); } catch (err) { calErr = err.message; console.error('calendar read failed: ' + err.message); }
  if (calErr) t.addWidget(CardService.newTextParagraph().setText('<font color="#D92D20"><b>Could not read your calendar:</b> ' + esc_(calErr) +
    '</font><br><font color="' + GREY + '">Turn on "Google Calendar API" in the Google Cloud project linked to this script, then reload.</font>'));
  const now = Date.now() / 1000, used = {}, shown = {};
  let listed = 0;
  if (!today.length && !calErr) t.addWidget(CardService.newTextParagraph().setText('<font color="' + GREY + '">No Google Meet meetings in your calendar today.</font>'));
  today.forEach(function (ev) {
    const key = meetKey_(ev.url);
    shown[key + '@' + ev.start] = true;
    const rec = rows.filter(function (m) { return meetKey_(m.meeting_url) === key && m.created >= ev.start - 1800 && m.created <= ev.end + 1800; })[0];
    if (rec) used[rec.id] = true;
    if (ev.end < now && (!rec || rec.state === 'join_failed' || rec.state === 'failed')) return;      // over, and there are no minutes to open
    listed++;
    const sched = (auto.upcoming || []).filter(function (u) { return u.url_key === key && Math.abs(u.start - ev.start) < 60; })[0];
    let label, tone = GREY;
    if (rec) { label = join_([LABEL[rec.state] || rec.state, mins_(rec)]); tone = TONE[rec.state] || GREY; }
    else if (ev.declined) label = 'You declined';
    else if (sched && sched.state === 'pending') { label = 'M.O.M will join at ' + hm_(sched.start); tone = '#175CD3'; }
    else if (sched && sched.state === 'skipped') label = 'Skipped';
    else if (ev.end < now) label = 'Not recorded';
    else label = auto.enabled ? 'Will be scheduled shortly' : 'Not scheduled';
    const w = CardService.newDecoratedText().setTopLabel(hm_(ev.start) + ' – ' + hm_(ev.end)).setText('<b>' + esc_(ev.title) + '</b>').setWrapText(true)
      .setBottomLabel(label);
    if (rec && rec.state === 'join_failed' && ev.end > now && !ev.declined) w.setButton(sendButton_(ev, 'Send again'));
    else if (rec && rec.link) w.setButton(button_(rec.state === 'done' ? 'Minutes' : 'Open', false).setOpenLink(CardService.newOpenLink().setUrl(rec.link)));
    else if (!rec && ev.end > now && !ev.declined)
      w.setButton(sendButton_(ev, 'Send'));
    t.addWidget(w);
  });

  if (today.length && !listed) t.addWidget(grey_('No more Google Meet meetings today.'));

  // ---- after today: what auto-join will do, with Skip ----
  const c = CardService.newCardSection().setHeader('Coming up');
  const later = !auto.enabled ? [] : (auto.upcoming || []).filter(function (u) {
    return (u.state === 'pending' || u.state === 'skipped') && u.start > now && !shown[u.url_key + '@' + u.start];
  }).slice(0, 8);
  later.forEach(function (u) {
    const skipped = u.state === 'skipped';
    c.addWidget(CardService.newDecoratedText().setTopLabel(dayhm_(u.start)).setText(esc_(u.title || 'Untitled meeting')).setWrapText(true)
      .setBottomLabel(skipped ? 'Skipped' : 'M.O.M will join')
      .setButton(button_(skipped ? 'Undo' : 'Skip', false).setOnClickAction(CardService.newAction().setFunctionName('skipMeeting').setParameters(
        {home: '1', skip: skipped ? '0' : '1', url: 'https://meet.google.com/' + u.url_key, start: String(u.start)}))));
  });
  if (later.length > 3) c.setCollapsible(true).setNumUncollapsibleWidgets(3);

  // ---- earlier meetings that have minutes ----
  const s = CardService.newCardSection().setHeader('Earlier');
  let past = rows;
  try { past = call_('get', '/api/v1/meetings?show=meetings&limit=20'); } catch (err) { console.warn('earlier meetings: ' + err.message); }
  past = past.filter(function (m) { return !used[m.id] && m.state === 'done'; }).slice(0, 10);
  if (!past.length) s.addWidget(grey_('Your meetings appear here once their minutes are ready.'));
  past.forEach(function (m) {
    const w = CardService.newDecoratedText().setTopLabel(join_([dayhm_(m.started || m.created), mins_(m)])).setText('<b>' + esc_(m.title || 'Untitled meeting') + '</b>').setWrapText(true)
      .setBottomLabel(m.state === 'done' ? join_([actions_(m), m.video ? 'video' : m.recording ? 'audio' : '']) || 'Minutes ready' : LABEL[m.state] || m.state);
    if (m.link) w.setButton(button_(m.state === 'done' ? 'Minutes' : 'Open', false).setOpenLink(CardService.newOpenLink().setUrl(m.link)));
    s.addWidget(w);
  });
  if (past.length > 4) s.setCollapsible(true).setNumUncollapsibleWidgets(4);

  const card = CardService.newCardBuilder().setHeader(header_()).addSection(t);
  if (later.length) card.addSection(c);
  return card.addSection(s).addSection(a).build();
}

function sendButton_(ev, text) {
  return button_(text, false).setOnClickAction(CardService.newAction().setFunctionName('sendMom').setParameters(
    {url: ev.url, title: ev.title, start: String(ev.start), end: String(ev.end), att: JSON.stringify(ev.attendees)}));
}

function onHomepage(e) { return homeCard_(); }
