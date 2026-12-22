  // Built into the page closure only for the single layout. Keep the host's
  // decision, media, draft and import paths, including authority confirmation.
  const renderPage = render, refreshPage = renderStatus, hostKey = keydown;
  render = function renderSingle() {
    renderPage();
    const get = selector => document.querySelector(selector);
    const app = get('main'), toolbar = get('.toolbar');
    const cards = [...app.querySelectorAll('article')];
    const strip = el('div', 'strip'), rated = el('b'), saved = el('span');
    const download = get('#export-results');
    const details = el('details', 'settings');
    details.append(el('summary', '', 'Sheet'), get('#reviewer'),
      get('main > button'), el('p', '', 'Downloads as ' + resultsFilename()));
    const header = get('header');
    const heading = header.querySelector('h1');
    if (desc.settings.brand) toolbar.prepend(el('strong', '', desc.settings.brand));
    toolbar.insertBefore(heading, get('#progress'));
    if (!header.children.length) header.remove();
    const [, importButton, help] = toolbar.querySelectorAll('button');
    help.textContent = 'Keys';
    download.textContent = 'Export JSON ↓';
    importButton.textContent = 'Import';
    toolbar.append(strip, rated, saved, importButton, download);
    toolbar.insertBefore(details, importButton);
    get('#messages .banner:not(.error)')?.remove();
    const cursor = storageKey + ':current';
    const ordinal = el('b'), nav = el('nav');
    const back = () => { if (focused) move(focused - 1); };
    const next = () => focused + 1 < cards.length ? move(focused + 1) : missing();
    const prev = button('← Back', back), forward = button('Next →', next);
    nav.append(prev, ordinal, button('Skip S', next),
      button('Next unrated N', missing), button('Undo U', undo), help, forward);
    app.append(nav);
    ordinal.setAttribute('aria-live', 'polite');
    const rows = cards.map((card, i) => {
      const item = allItems[i], keys = allScopes(item);
      const required = keys.filter(key => data.scopes[key].definition.required);
      const dot = button('', () => move(i));
      dot.title = (i + 1) + ' · ' + (item.title || item.id);
      dot.tabIndex = -1;
      strip.append(dot);
      const left = el('div'), gallery = el('div', 'gallery');
      const title = el('div', 'heading'), form = el('div', 'form');
      const h3 = card.querySelector('h3');
      title.append(h3);
      if (item.presentation ? item.presentation.before_media?.length :
          Object.keys(item.fields || {}).length)
        title.append(card.querySelector('dl'));
      left.append(title, gallery);
      const tiles = [...card.querySelectorAll('.media')];
      gallery.append(...tiles);
      if (item.presentation?.after_media?.length)
        left.append(card.querySelector(':scope > dl'));
      const views = item.views || [];
      const caption = el('span');
      const switches = el('div', 'switches');
      const controls = views.map((view, index) =>
        button(view.label, () => select(index)));
      let selected = 0;
      function select(index) {
        selected = index;
        controls.forEach((control, at) =>
          control.setAttribute('aria-pressed', String(at === index)));
        caption.textContent = views[index]?.caption || 'Enter or click to zoom';
        let count = 0;
        tiles.forEach((tile, at) => {
          const id = item.media[at].view;
          tile.hidden = !!id && id !== views[index]?.id;
          if (!tile.hidden) count++;
        });
        const columns = count === 4 ? 2 : Math.min(3, count || 1);
        gallery.style.setProperty('--columns', columns);
        gallery.style.setProperty('--rows', Math.min(2,
          Math.ceil(count / columns)));
      }
      if (item.media?.[0]?.kind === 'image') {
        select(0);
        switches.append(caption, ...controls);
        left.append(switches);
      } else tiles.forEach((tile, at) => audioControls(tile, item.media[at]));
      const inputs = [], hints = [];
      card.querySelectorAll('.decision').forEach((node, at) => {
        form.append(node);
        const key = keys[at], definition = data.scopes[key].definition;
        if (definition.help || Object.keys(definition.criteria || {}).length)
          hints.push(questionHelp(node, definition, key.split(':').at(-1),
            'criteria-' + i + '-' + at));
        const options = node.querySelector('.options');
        if (options.children.length === 3 &&
            options.querySelector('[data-choice],[data-flag]'))
          options.classList.add([...options.children].every(option =>
            option.textContent.length <= 12) ? 'short' : 'stack');
        const input = node.querySelector('textarea,input');
        if (!input) return;
        inputs.push({input, key, previous: answers[key]});
        if (input.matches('textarea') && !data.scopes[key].authority) {
          input.placeholder = 'Add a note · Esc to return';
          options.querySelector('button').remove();
          input.addEventListener('input', () => setAnswer(key, input.value));
        }
      });
      const extra = card.querySelector('details');
      if (extra) form.append(extra);
      card.append(left, form);
      return {dot, inputs, hints, cycle: () => views.length &&
        select((selected + 1) % views.length), complete: () =>
        required.length ? required.every(key => state(key) === 'answered') :
          keys.some(key => state(key) === 'answered')};
    });
    function missing() {
      for (let step = 1; step <= rows.length; step++) {
        const at = (focused + step) % rows.length;
        if (!rows[at].complete()) return move(at);
      }
      download.focus();
      note('All items rated. Export JSON to finish.');
    }
    function move(index) {
      rows[focused].hints.forEach(hint => hint.show(false));
      rows[focused].dot.removeAttribute('aria-current');
      rows[focused].dot.tabIndex = -1;
      focusItem(index);
      ordinal.textContent = (index + 1) + ' / ' + rows.length;
      prev.disabled = !index;
      forward.textContent = index === rows.length - 1 ? 'Finish ↵' : 'Next →';
      rows[index].dot.tabIndex = 0;
      rows[index].dot.setAttribute('aria-current', 'step');
      rows[index].dot.scrollIntoView({block: 'nearest', inline: 'nearest'});
      try { localStorage.setItem(cursor, allItems[index].id); } catch {}
    }
    renderStatus = () => {
      refreshPage();
      let count = 0;
      for (const {dot, inputs, complete} of rows) {
        const done = complete();
        if (done) count++;
        dot.classList.toggle('done', done);
        dot.setAttribute('aria-label', dot.title + (done ? ', rated' : ', unrated'));
        for (const field of inputs) {
          const {input, key} = field;
          input.disabled = blocked(key);
          if (field.previous === answers[key]) continue;
          field.previous = answers[key];
          const value = String(answers[key]?.value ?? '');
          if (input.value !== value) input.value = value;
        }
      }
      saved.textContent = storageSafe ? 'Local draft' : 'Export to save';
      rated.textContent = count + ' of ' + rows.length + ' rated';
      download.classList.toggle('ready', count === rows.length);
    };
    let start = 0;
    try {
      const id = localStorage.getItem(cursor);
      start = Math.max(0, allItems.findIndex(item => item.id === id));
    } catch {}
    renderStatus();
    move(start);
    window.scrollTo(0, 0);
    const dialog = get('#dialog');
    function zoom(image) {
      if (!image) return;
      image.focus({preventScroll: true});
      const copy = image.cloneNode();
      copy.removeAttribute('style');
      copy.tabIndex = -1;
      copy.addEventListener('click', () => dialog.close());
      dialog.replaceChildren(copy, button('Close · Esc', () => dialog.close()));
      dialog.showModal();
    }
    app.addEventListener('click', event => {
      if (!event.target.matches('.gallery img')) return;
      event.stopPropagation();
      zoom(event.target);
    }, true);
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !dialog.open)
        rows[focused].hints.forEach(hint => hint.show(false));
    }, true);
    keydown = event => {
      const active = document.activeElement;
      if (event.ctrlKey || event.metaKey || event.altKey || dialog.open ||
          active.matches('input,textarea,select') || active.isContentEditable)
        return;
      const key = event.key;
      const card = cards[focused];
      if (active.matches('audio') && ['ArrowLeft', 'ArrowRight', 'Enter', ' ']
          .includes(key)) return;
      const hints = rows[focused].hints;
      if (key === '?' && hints.length) {
        const open = !hints.every(hint => hint.pinned);
        hints.forEach(hint => hint.show(open));
      } else if ((key === 'z' && allItems[focused].media?.[0]?.kind === 'image')
          || (active.matches('img') && ['Enter', ' '].includes(key)))
        zoom(active.matches('img') ? active :
          card.querySelector('.media:not([hidden]) img'));
      else if (key === 'ArrowLeft' || key === 'k') back();
      else if (['ArrowRight', 's', 'j'].includes(key) ||
          (key === 'Enter' && !active.matches('button,summary'))) next();
      else if (key === 'n') missing();
      else if (key === 'a') card.querySelector('textarea')?.focus();
      else if (key === 'c') rows[focused].cycle();
      else if (!['/', 'f', 'J', 'K'].includes(key)) return hostKey(event);
      event.preventDefault();
    };
  };

  showLegend = () => {
    const dialog = document.querySelector('#dialog');
    dialog.replaceChildren(el('h2', '', 'Keyboard controls'), el('p', '',
      '← / → or k / j to move · s skip · n next unrated · u undo · ' +
      '? toggle all criteria · a first note · c cycle views · z zoom · Esc return. ' +
      'Use the keys beside each choice. Tab to controls and press Enter. ' +
      'Ordinary notes save as you type. Confirm authority answers explicitly.'),
      button('Close', () => dialog.close()));
    dialog.showModal();
  };

  function questionHelp(node, definition, name, id) {
    const tip = el('div', 'criteria');
    tip.id = id;
    tip.setAttribute('role', 'tooltip');
    if (definition.help) tip.append(text('p', '', definition.help));
    const options = node.querySelectorAll('[data-choice],[data-flag]');
    for (const [index, control] of options.entries()) {
      const label = control.dataset.value;
      if (!Object.hasOwn(definition.criteria || {}, label)) continue;
      const line = el('p');
      line.id = id + '-' + index;
      line.append(el('b', '', label + ' — '),
        text('span', '', definition.criteria[label]));
      control.setAttribute('aria-describedby', line.id);
      tip.append(line);
    }
    const hint = {pinned: false, show(open, pin = open) {
      hint.pinned = pin;
      tip.hidden = !open;
      toggle.setAttribute('aria-expanded', String(open));
    }};
    const toggle = button('?', () => hint.show(!hint.pinned));
    toggle.className = 'help';
    toggle.setAttribute('aria-label', 'Criteria for ' +
      (definition.question || name));
    toggle.setAttribute('aria-describedby', id);
    toggle.setAttribute('aria-controls', id);
    node.firstElementChild.after(toggle);
    node.querySelector('.options').before(tip);
    hint.show(false);
    const preview = () => { if (!hint.pinned) hint.show(true, false); };
    toggle.addEventListener('mouseenter', preview);
    toggle.addEventListener('focus', preview);
    toggle.addEventListener('blur', () => {
      if (!hint.pinned) hint.show(false);
    });
    node.addEventListener('mouseleave', () => {
      if (!hint.pinned && document.activeElement !== toggle) hint.show(false);
    });
    return hint;
  }

  function audioControls(tile, media) {
    tile.classList.add('track');
    const audio = () => tile.querySelector('audio');
    function play(seconds) {
      const player = audio();
      if (!player?.readyState) return note('Audio is not ready.', true);
      if (seconds !== undefined) {
        if (seconds >= player.duration) return note('Clip outside track.', true);
        player.currentTime = seconds;
      }
      player.play().catch(error => {
        if (error.name !== 'AbortError') note('Playback failed.', true);
      });
    }
    tile.prepend(el('b', '', media.alt || media.src),
      button('Play', () => play()), button('Stop', () => {
        const player = audio();
        if (player) { player.pause(); player.currentTime = 0; }
      }), ...(media.clips || []).map(clip =>
        button(clip.label, () => play(clip.seconds))));
    tile.addEventListener('play', event => {
      if (!tile.closest('.focused')) return event.target.pause();
      for (const other of document.querySelectorAll('audio'))
        if (other !== event.target) other.pause();
    }, true);
  }
