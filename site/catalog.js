fetch('catalog.json', {cache: 'no-cache'}).then(r => {
  if (!r.ok) throw new Error('catalog');
  return r.json();
}).then(items => {
  const root = document.querySelector('#catalog');
  root.replaceChildren();
  if (!items.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = 'Первая зарисовка скоро появится здесь.';
    root.append(empty);
    return;
  }
  items.forEach((item, index) => {
    const link = document.createElement('a');
    link.className = 'sketch' + (index === 0 ? ' feature' : '');
    link.href = item.path;

    if (item.cover) {
      const img = document.createElement('img');
      img.src = item.cover;
      img.alt = '';
      img.loading = index === 0 ? 'eager' : 'lazy';
      img.decoding = 'async';
      link.append(img);
    } else {
      const blank = document.createElement('span');
      blank.className = 'no-cover';
      blank.setAttribute('aria-hidden', 'true');
      link.append(blank);
    }

    const meta = document.createElement('span');
    meta.className = 'meta';
    const time = document.createElement('time');
    time.dateTime = item.date;
    time.textContent = new Date(item.date).toLocaleDateString('ru-RU', {day: 'numeric', month: 'long', year: 'numeric'});
    const heading = document.createElement('span');
    heading.className = 'title';
    heading.textContent = item.title;
    meta.append(heading, time);
    link.append(meta);
    root.append(link);
  });
}).catch(() => {
  document.querySelector('#catalog').textContent = 'Не удалось загрузить коллекцию. Попробуйте обновить страницу.';
});
