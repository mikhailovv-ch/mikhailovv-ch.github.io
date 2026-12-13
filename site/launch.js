const app = window.Telegram?.WebApp;
app?.ready();
app?.expand();

const query = new URLSearchParams(location.search);
const hash = new URLSearchParams(location.hash.slice(1));
const slug = query.get('tgWebAppStartParam') || hash.get('tgWebAppStartParam')
  || query.get('startapp') || hash.get('startapp')
  || query.get('sketch') || hash.get('sketch');

if (slug && /^[a-z0-9][a-z0-9_-]{0,63}$/.test(slug)) {
  const work = document.querySelector(`.sketch[href="sketches/${slug}/"]`);
  if (work) location.replace(work.href);
}

const root = document.documentElement;
const theme = app?.themeParams || {};
const variables = {
  bg_color: '--paper',
  text_color: '--ink',
  hint_color: '--muted',
  link_color: '--accent',
  section_separator_color: '--line',
};
for (const [key, variable] of Object.entries(variables)) {
  if (theme[key]) root.style.setProperty(variable, theme[key]);
}
if (app?.colorScheme) root.dataset.theme = app.colorScheme;
