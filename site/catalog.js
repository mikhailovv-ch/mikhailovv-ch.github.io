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
  }
  for (const item of items) {
    const article = document.createElement('article');
    article.className = 'sketch';
    if (item.cover) {
      const img = document.createElement('img');
      img.src = item.cover; img.alt = ''; img.loading = 'lazy';
      article.append(img);
    }
    const time = document.createElement('time');
    time.dateTime = item.date;
    time.textContent = new Date(item.date).toLocaleDateString('ru-RU');
    const heading = document.createElement('h3');
    const link = document.createElement('a');
    link.href = item.path; link.textContent = item.title;
    heading.append(link); article.append(time, heading); root.append(article);
  }
}).catch(() => {
  document.querySelector('#catalog').textContent = 'Не удалось загрузить коллекцию. Попробуйте обновить страницу.';
});
