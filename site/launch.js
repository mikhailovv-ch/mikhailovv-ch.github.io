const app = window.Telegram?.WebApp;
const query = new URLSearchParams(location.search);
const hash = new URLSearchParams(location.hash.slice(1));

if (app && (app.initData || (app.platform && app.platform !== 'unknown')
  || query.has('tgWebAppThemeParams') || hash.has('tgWebAppThemeParams'))) {
  function syncTheme() {
    document.documentElement.dataset.theme = app.colorScheme;
  }
  syncTheme();
  app.onEvent('themeChanged', syncTheme);
  app.ready();
  app.expand();
}

const slug = query.get('tgWebAppStartParam') || hash.get('tgWebAppStartParam')
  || query.get('startapp') || hash.get('startapp')
  || query.get('sketch') || hash.get('sketch');

if (slug && /^[a-z0-9][a-z0-9_-]{0,63}$/.test(slug)) {
  const work = document.querySelector(`.sketch[href="sketches/${slug}/"]`);
  if (work) location.replace(work.href);
}
