const downloadForm = document.querySelector('#download-form');
const importForm = document.querySelector('#import-form');
const tracksList = document.querySelector('#tracks');
const jobsList = document.querySelector('#jobs');
const favoritesFilter = document.querySelector('#only-favorites');
const notice = document.querySelector('#notice');
const statusNames = {
  queued: 'Na fila',
  running: 'Baixando ou convertendo',
  done: 'Na biblioteca',
  error: 'Falhou',
  cancelled: 'Cancelado',
};

let tracks = [];
let latestRefresh = 0;
let renderedLibrary = '';
let renderedJobs = '';

async function request(path, options) {
  const response = await fetch(path, options);
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(payload?.detail || `A solicitação falhou (HTTP ${response.status}).`);
  }
  return payload;
}

function showNotice(message) {
  notice.textContent = message;
  notice.hidden = !message;
}

function action(label, callback) {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = label;
  button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      await callback();
    } catch (error) {
      showNotice(error.message);
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

function row(title, detail) {
  const item = document.createElement('li');
  const content = document.createElement('div');
  const name = document.createElement('strong');
  const description = document.createElement('span');
  content.className = 'row-info';
  name.textContent = title;
  description.className = 'row-meta';
  description.textContent = detail;
  content.append(name, description);
  item.append(content);
  return item;
}

async function play(track) {
  const player = document.querySelector('#player');
  const media = document.createElement(/\.(mp4|webm)$/i.test(track.file_path) ? 'video' : 'audio');
  media.controls = true;
  media.src = track.playback_url;
  player.querySelector('h2').textContent = track.title;
  player.querySelector('#media').replaceChildren(media);
  player.hidden = false;
  try {
    await media.play();
  } catch (error) {
    if (media.isConnected) throw new Error('Não foi possível iniciar a reprodução no navegador.');
  }
}

function renderLibrary() {
  const favoritesOnly = favoritesFilter.checked;
  const visible = favoritesOnly ? tracks.filter(track => track.favorite) : tracks;
  const signature = JSON.stringify([favoritesOnly, visible]);
  if (signature === renderedLibrary) return;
  renderedLibrary = signature;

  tracksList.replaceChildren(...visible.map(track => {
    const extension = track.file_path.split('.').at(-1).toUpperCase();
    const item = row(track.title, extension);
    const favorite = action(track.favorite ? '★' : '☆', async () => {
      if (track.favorite) {
        await request(`/api/favorites/${track.video_id}`, { method: 'DELETE' });
      } else {
        await request('/api/favorites/add', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ video_id: track.video_id }),
        });
      }
      await refresh();
    });
    favorite.className = 'star';
    favorite.setAttribute('aria-label', `Favoritar ${track.title}`);
    favorite.setAttribute('aria-pressed', String(track.favorite));
    item.append(action('Tocar', () => play(track)), favorite);
    return item;
  }));

  const empty = document.querySelector('#library-empty');
  empty.textContent = favoritesOnly ? 'Nenhum favorito.' : 'Nenhuma mídia na biblioteca.';
  empty.hidden = visible.length !== 0;
}

function renderQueue(jobs) {
  const ordered = Object.values(jobs).sort((a, b) =>
    b.created_at - a.created_at || a.id.localeCompare(b.id)
  );
  const signature = JSON.stringify(ordered);
  if (signature === renderedJobs) return;
  renderedJobs = signature;

  jobsList.replaceChildren(...ordered.map(job => {
    const item = row(job.title, job.error ?? statusNames[job.status]);
    if (job.status === 'queued' || job.status === 'running') {
      item.append(action('Cancelar', async () => {
        await request(`/download/cancel/${job.id}`, { method: 'POST' });
        await refresh();
      }));
    }
    return item;
  }));
  document.querySelector('#queue-empty').hidden = ordered.length !== 0;
}

async function refresh() {
  const sequence = ++latestRefresh;
  const [library, jobs] = await Promise.all([request('/api/library'), request('/download/jobs')]);
  if (sequence !== latestRefresh) return;
  tracks = library.library;
  renderLibrary();
  renderQueue(jobs);
}

function bindForm(form, submit, done) {
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = form.querySelector('button');
    button.disabled = true;
    showNotice('');
    try {
      await submit(new FormData(form));
      form.reset();
      showNotice(done);
      await refresh();
    } catch (error) {
      showNotice(error.message);
    } finally {
      button.disabled = false;
    }
  });
}

bindForm(downloadForm, form => request('/download', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ url: form.get('url'), format: form.get('format') }),
}), 'Download adicionado à fila.');

bindForm(importForm, form => request('/api/library/import', {
  method: 'POST',
  body: form,
}), 'Arquivo importado.');

favoritesFilter.addEventListener('change', renderLibrary);

async function poll() {
  try {
    await refresh();
  } catch (error) {
    showNotice(error.message);
  } finally {
    window.setTimeout(poll, 2000);
  }
}

poll();
