/* Runs in the head, before the first paint. kernel.reader_style splits this file at the @section
   lines. */

/* @section theme */
/* The saved choice, else the system's. */
(() => {
  let t = null;
  try { t = localStorage.getItem('counterread-theme'); } catch {}
  if (t !== 'light' && t !== 'dark') {
    t = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  document.documentElement.dataset.theme = t;
})();

/* @section rail */
/* A collapsed rail never opens and shuts again while the page loads. */
(() => {
  try {
    if (localStorage.getItem('counterread-rail') === 'min') {
      document.documentElement.classList.add('rail-min');
    }
  } catch {}
})();
