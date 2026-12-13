'use strict';

const root = document.body.dataset.root;
const byId = id => document.getElementById(id);
const error = byId('error');

async function api(path, body) {
  error.textContent = '';
  const response = await fetch(root + path, body ? {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  } : {});
  if (!response.ok) throw Error(response.status === 409
    ? 'The board has changed. Please choose the stop again.'
    : 'Spot-checks are unavailable. Please try again later.');
  if (response.status !== 204) return response.json();
}

function failed(e) {
  error.textContent = e instanceof TypeError ? 'Check your connection and try again.' : e.message;
}

for (const button of document.querySelectorAll('[data-id]')) {
  button.onclick = async () => {
    if (!confirm('Delete this report?')) return;
    try {
      await api('/reports/' + button.dataset.id + '/delete', {});
      location.reload();
    } catch (e) { failed(e); }
  };
}

function show(id) {
  error.textContent = '';
  for (const section of document.querySelectorAll('section')) section.hidden = section.id !== id;
  window.scrollTo(0, 0);
}

function element(tag, text, css = '') {
  const node = document.createElement(tag);
  node.className = css;
  node.textContent = text;
  return node;
}

function busLabel(bus) {
  const row = element('div', '', 'pair');
  const info = element('span', bus.destination, 'grow');
  const fleet = bus.fleet_number ? ' · Fleet\u00a0' + bus.fleet_number : '';
  const delay = bus.delay_minutes;
  let status = 'Scheduled only';
  if (bus.row_type === 'last known') status = 'Last known';
  if (bus.row_type === 'passed') status = bus.minutes_since_passed === null
    ? 'Passed' : 'Passed about ' + bus.minutes_since_passed + 'm ago';
  if (bus.row_type === 'live') status = delay === null
    ? 'Live' : 'Live ' + (delay >= 0 ? '+' : '') + delay + 'm';
  info.append(element('small', status + fleet, 'tag'));
  row.append(element('span', bus.route, 'route'), info, element('strong', bus.scheduled.slice(11,16)));
  return row;
}

let selected, report, undoTimer;
const categories = document.querySelectorAll('.category');

function stopLabel(name, direction) {
  return direction ? name + ' · ' + direction : name;
}

async function board([code, name, , , direction]) {
  show('board');
  byId('stop').textContent = stopLabel(name, direction);
  const list = byId('buses');
  list.textContent = 'Checking buses…';
  try {
    const rows = await api('/buses/' + encodeURIComponent(code));
    list.textContent = rows.length ? '' : 'No buses in this half hour.';
    const due = bus => Date.parse(bus.scheduled) + bus.delay_seconds * 1000;
    for (const bus of rows.sort((a,b) => due(a) - due(b))) {
      const button = element('button', '');
      button.append(busLabel(bus));
      button.onclick = () => {
        selected = {...bus, stopLabel: stopLabel(bus.stop_name, direction)};
        byId('bus').replaceChildren(busLabel(bus), element('small', selected.stopLabel));
        show('categories');
      };
      list.append(button);
    }
  } catch (e) { list.textContent = ''; failed(e); }
}

function locate() {
  const pending = api('/stops');
  const search = byId('search');
  let nearest = [], stops = [], message = 'Finding nearby stops…';
  function display() {
    const term = search.value.trim().toLowerCase();
    const matches = term ? stops.filter(([code, name, , , direction]) =>
      [name, direction, code].join(' ').toLowerCase().includes(term)).slice(0, 20) : nearest;
    byId('location').textContent = term ? (matches.length ? 'Matching stops' : 'No matching stops') : message;
    byId('results').replaceChildren(...matches.map(stop => {
      const button = element('button', '', 'pair');
      const title = element('span', stop[1], 'grow');
      const detail = element('small', '');
      if (stop[4]) detail.append(element('span', stop[4] + ' · ', 'tag'));
      detail.append(stop[0]);
      title.append(detail);
      button.append(title, element('span', '›', 'arrow'));
      button.onclick = () => board(stop);
      return button;
    }));
  }
  search.oninput = display;
  pending.then(data => { stops = data; display(); }).catch(failed);
  function fallback() {
    message = 'Search for your stop above.';
    display();
  }
  if (!navigator.geolocation) return fallback();
  navigator.geolocation.getCurrentPosition(({coords}) => {
    const scale = Math.cos(coords.latitude * Math.PI / 180);
    const distance = stop => (stop[2] - coords.latitude) ** 2 + ((stop[3] - coords.longitude) * scale) ** 2;
    pending.then(data => {
      nearest = data.slice().sort((a,b) => distance(a) - distance(b)).slice(0,3);
      message = 'Nearest stops';
      display();
    }).catch(failed);
  }, fallback, {timeout: 6000, maximumAge: 30000});
}

if (byId('nearby')) {
  locate();
  byId('back').onclick = () => show('nearby');
  byId('change').onclick = () => show('board');
  byId('again').onclick = () => location.reload();
  for (const button of categories) {
    button.onclick = async () => {
      const controls = [...categories, byId('change')];
      controls.forEach(item => item.disabled = true);
      try {
        const category = button.textContent;
        const {stop_code: stop, choice, tap} = selected;
        report = await api('/reports', {stop, choice, category, tap});
        byId('receipt').replaceChildren(busLabel(report.bus), element('p', category), element('small', stop + ' · ' + selected.stopLabel));
        show('saved');
        undoTimer = setTimeout(() => byId('undo').hidden = true, 30000);
      } catch (e) { failed(e); }
      finally { controls.forEach(item => item.disabled = false); }
    };
  }
  byId('undo').onclick = async () => {
    try {
      await api('/reports/' + report.id + '/delete', {});
      clearTimeout(undoTimer);
      location.reload();
    } catch (e) { failed(e); }
  };
  byId('note').oninput = () => byId('add').textContent = 'Save note';
  byId('add').onclick = async () => {
    try {
      await api('/reports/' + report.id + '/note', {note: byId('note').value});
      byId('add').textContent = 'Note saved';
    } catch (e) { failed(e); }
  };
}
