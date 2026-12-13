const app = window.Telegram?.WebApp;
app?.ready();
app?.expand();

const query = new URLSearchParams(location.search);
const hash = new URLSearchParams(location.hash.slice(1));
const slug = query.get('tgWebAppStartParam') || hash.get('tgWebAppStartParam')
  || query.get('startapp') || hash.get('startapp')
  || query.get('sketch') || hash.get('sketch');

if (slug && /^[a-z0-9][a-z0-9_-]{0,63}$/.test(slug)) {
  const work = document.querySelector(`.work[href="sketches/${slug}/"]`);
  if (work) location.replace(work.href);
}
