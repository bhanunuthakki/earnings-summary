/* Runs in the head, before the first paint. */

/* The saved choice, else the system's. */
(() => {
  let t = null;
  try { t = localStorage.getItem('counterread-theme'); } catch {}
  if (t !== 'light' && t !== 'dark') {
    t = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  document.documentElement.dataset.theme = t;
})();

/* A collapsed rail never opens and shuts again while the page loads. */
(() => {
  try {
    if (localStorage.getItem('counterread-rail') === 'min') {
      document.documentElement.classList.add('rail-min');
    }
  } catch {}
})();
