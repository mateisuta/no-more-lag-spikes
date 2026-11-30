/* fps-doctor.js - the old name of no-more-lag-spikes.js, kept so pages and code written for fps-doctor keep working.
 * In Node it is the same module; in a page it loads no-more-lag-spikes.js from the same folder, in order, while the page
 * is still being read (then FpsDoctor and NoMoreLagSpikes are ready for the next <script>), else as soon as it can. */
(function () {
  if (typeof module === 'object' && module.exports) { module.exports = require('./no-more-lag-spikes.js'); return; }
  var D = typeof document !== 'undefined' ? document : null, me = D && D.currentScript;
  if (!me) return;
  var src = me.src.replace(/fps-doctor\.js(?=[?#]|$)/, 'no-more-lag-spikes.js');
  if (D.readyState === 'loading') D.write('<script src="' + src.replace(/"/g, '&quot;') + '"><\/script>');
  else { var s = D.createElement('script'); s.src = src; (D.head || D.documentElement).appendChild(s); }
})();
