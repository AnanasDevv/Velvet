'use strict';

// ---------------------------------------------------------------- window bits
// The native titlebar is gone (see velvetwin.py), so this file puts back the
// two things it was good for: a close button and somewhere to grab the window.
// Everything else - minimize, maximize, resizing - is deliberately impossible.
(() => {
  const ctl = document.createElement('div');
  ctl.className = 'win-ctl';
  ctl.innerHTML = `<button class="wc-btn wc-close" type="button" title="Close Velvet" aria-label="Close Velvet"><i></i></button>`;
  document.body.appendChild(ctl);
  ctl.querySelector('.wc-close').addEventListener('click', () => api('win_close', {}, 4000).catch(() => {}));

  // drag: press an empty spot on the top bars or the brand block and the
  // window follows the cursor (HTCAPTION, so it feels exactly like a titlebar)
  const grab = e => {
    if (e.button !== 0) return;
    if (e.target.closest('button, input, textarea, select, label, a, .switch, .tabs, .tab-track, .corner-btns, .menu, .mains, .dc-bar, .quick, [data-nodrag]'))
      return;
    api('win_drag', {}, 4000).catch(() => {});
  };
  document.addEventListener('mousedown', e => {
    if (e.target.closest('.topbar') || e.target.closest('.pane-top') || e.target.closest('.rail-brand')) grab(e);
  }, true);
})();
