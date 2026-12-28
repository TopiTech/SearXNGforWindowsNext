    (function () {
      'use strict';

      // Minimal SVG Icons (Zero-Dependency)
      var ICONS = {
        search: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>',
        sparkles: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z"></path></svg>',
        copy: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"></rect><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path></svg>',
        check: '<svg class="ui-icon icon-emerald" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"></polyline></svg>',
        download: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>',
        fileText: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="16" y1="13" x2="8" y2="13"></line><line x1="16" y1="17" x2="8" y2="17"></line></svg>',
        externalLink: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path><polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line></svg>',
        alert: '<svg class="ui-icon icon-danger" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>',
        warning: '<svg class="ui-icon icon-amber" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>',
        clock: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg>',
        sun: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"></circle><path d="M12 2v2"></path><path d="M12 20v2"></path><path d="m4.93 4.93 1.41 1.41"></path><path d="m17.66 17.66 1.41 1.41"></path><path d="M2 12h2"></path><path d="M20 12h2"></path><path d="m6.34 17.66-1.41 1.41"></path><path d="m19.07 4.93-1.41 1.41"></path></svg>',
        moon: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"></path></svg>',
        zap: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon></svg>',
        play: '<svg class="ui-icon" viewBox="0 0 24 24" fill="currentColor" stroke="none" aria-hidden="true"><polygon points="6 3 20 12 6 21 6 3"></polygon></svg>',
        image: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="18" height="18" x="3" y="3" rx="2" ry="2"></rect><circle cx="9" cy="9" r="2"></circle><path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21"></path></svg>'
      };

      function icon(name, extraClass) {
        var svg = ICONS[name] || '';
        if (extraClass && svg) {
          return svg.replace('class="ui-icon"', 'class="ui-icon ' + extraClass + '"');
        }
        return svg;
      }

      var state = {
        mode: 'deep',
        ctxTab: 'markdown',
        markdown: '',
        prompt: '',
        jsonStr: '',
        curlStr: '',
        maxTokens: 3000,
        classicCategory: '',
        classicPage: 1,
        classicCount: 10,
        settingsEngines: [],
        settingsCurrentCat: '',
        settingsSearch: '',
        togglesModified: false,
        selectedCardIndex: -1
      };
      var shortcutsEnabled = true;

      function announceStatus(msg) {
        var el = document.getElementById('search-status-announcer');
        if (!el) return;
        el.textContent = '';
        if (msg) el.textContent = String(msg);
      }

      // AbortController for cancelable requests
      var currentAbortController = null;
      var activeRequestId = 0;
      var settingsLoadController = null;
      var agentHubLoadController = null;
      var activeInlineControllers = new Set();
      var activePingControllers = new Set();
      function cancelInlineRequests() {
        activeInlineControllers.forEach(function (ctrl) {
          try { ctrl.abort(); } catch (e) {}
        });
        activeInlineControllers.clear();
        document.querySelectorAll('.inline-scrape-drawer[data-loading="1"]').forEach(function (drawer) {
          delete drawer.dataset.loading;
          drawer.dataset.failed = '1';
          drawer.textContent = '抽出が中断されました。再試行できます。';
          var card = drawer.closest('.result-card, .classic-card');
          if (card) {
            var btn = card.querySelector('[data-action="toggle-scrape"]');
            if (btn) btn.disabled = false;
          }
        });
      }
      function cancelPingRequests() {
        activePingControllers.forEach(function (ctrl) {
          try { ctrl.abort(); } catch (e) {}
        });
        activePingControllers.clear();
      }
      function cancelPendingRequest() {
        activeRequestId += 1;
        cancelInlineRequests();
        if (currentAbortController) {
          try { currentAbortController.abort(); } catch (e) {}
          currentAbortController = null;
        }
      }

      function clearContextState() {
        state.markdown = '';
        state.prompt = '';
        state.jsonStr = '';
        state.curlStr = '';
        updateContextView();
      }

      function prefersReducedMotion() {
        try {
          return Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
        } catch (e) {
          return false;
        }
      }

      function escapeHtml(str) {
        return String(str == null ? '' : str)
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;')
          .replace(/'/g, '&#39;');
      }

      function safeHttpUrl(url) {
        var s = String(url == null ? '' : url).trim();
        if (!s) return '#';
        if (!/^https?:\/\//i.test(s)) return '#';
        try {
          var parsed = new URL(s);
          if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
            return parsed.href;
          }
        } catch (e) {}
        return '#';
      }

      function safeImageUrl(url) {
        var s = String(url == null ? '' : url).trim();
        if (!s) return '';
        if (/^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[a-z0-9+/=]+$/i.test(s)) {
          return s;
        }
        var http = safeHttpUrl(s);
        return (http === '#') ? '' : http;
      }

      function createFaviconElement(domain) {
        var fav = document.createElement('img');
        fav.className = 'card-favicon';
        fav.alt = '';
        fav.loading = 'lazy';
        fav.referrerPolicy = 'no-referrer';
        if (safeGetStorage('sxng_pref_ext_favicon', 'off') === 'on') {
          fav.src = 'https://www.google.com/s2/favicons?domain=' + encodeURIComponent(domain) + '&sz=32';
        } else {
          var firstChar = Array.from(String(domain || '?').replace(/^www\./i, ''))[0] || '?';
          var ch = firstChar.toUpperCase();
          var svg = '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">' +
            '<rect width="16" height="16" rx="3" fill="#4b5563"/>' +
            '<text x="8" y="11.5" text-anchor="middle" font-family="system-ui,sans-serif" font-size="10" font-weight="600" fill="#f9fafb">' +
            escapeHtml(ch) + '</text></svg>';
          fav.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
        }
        fav.onerror = function () { this.hidden = true; };
        return fav;
      }

      function escapeShellDoubleQuoted(str) {
        return String(str == null ? '' : str)
          .replace(/[\r\n]+/g, ' ')
          .replace(/[\\$"`]/g, function (ch) { return String.fromCharCode(92) + ch; });
      }

      function formatMarkdownLink(title, url) {
        var safeTitle = String(title || url || '').replace(/[\r\n]+/g, ' ').split('\\').join('\\\\').split('[').join('\\[').split(']').join('\\]');
        var checked = safeHttpUrl(url);
        if (checked === '#') return safeTitle;
        var safeUrl = checked.split('(').join('%28').split(')').join('%29').replace(/\s+/g, '%20');
        return '[' + safeTitle + '](' + safeUrl + ')';
      }

      function parseJsonResponse(r) {
        return r.text().then(function (txt) {
          var parsed = null;
          if (txt) {
            try {
              parsed = JSON.parse(txt);
            } catch (e) {
              parsed = null;
            }
          }
          if (!r.ok) {
            var rawErr = (parsed && parsed.error !== undefined && parsed.error !== null) ? parsed.error : null;
            var msg = '';
            if (typeof rawErr === 'string') {
              msg = rawErr;
            } else if (rawErr && typeof rawErr === 'object') {
              msg = (typeof rawErr.message === 'string' && rawErr.message) ? rawErr.message : JSON.stringify(rawErr);
            } else if (rawErr !== null) {
              msg = String(rawErr);
            }
            if (!msg) msg = 'HTTP ' + r.status;
            var err = new Error(msg);
            err.status = r.status;
            err.payload = parsed;
            throw err;
          }
          if (parsed === null) {
            throw new Error('Invalid JSON response');
          }
          return parsed;
        });
      }

      function fetchJson(url, options) {
        return fetch(url, options).then(parseJsonResponse);
      }

      function formatFetchErrorInfo(err, httpLabel, netLabel) {
        var isHttp = Boolean(err && typeof err.status === 'number');
        var heading = isHttp ? httpLabel : (netLabel || '通信エラー');
        var message = (err && err.message) ? String(err.message) : String(err || 'Unknown error');
        return { isHttp: isHttp, heading: heading, message: message };
      }

      function safeGetStorage(key, fallback) {
        try {
          var val = localStorage.getItem(key);
          return val !== null ? val : fallback;
        } catch (e) {
          return fallback;
        }
      }

      function safeSetStorage(key, value) {
        try {
          localStorage.setItem(key, value);
          return true;
        } catch (e) {
          return false;
        }
      }

      function safeRemoveStorage(key) {
        try {
          localStorage.removeItem(key);
        } catch (e) {}
      }

      var toastTimer = null;
      function showToast(msg, isError) {
        var toast = document.getElementById('toast-notice');
        if (!toast) return;
        if (toastTimer) clearTimeout(toastTimer);
        toast.innerHTML = (isError ? icon('alert') : icon('check')) + '<span>' + escapeHtml(msg) + '</span>';
        toast.classList.toggle('is-error', Boolean(isError));
        toast.classList.add('show');
        toastTimer = setTimeout(function () {
          toast.classList.remove('show');
          toastTimer = null;
        }, 2400);
      }

      function addListener(id, event, fn) {
        var el = document.getElementById(id);
        if (el) el.addEventListener(event, fn);
      }

      // Theme initialization
      var savedTheme = safeGetStorage('sxng_ai_theme', 'dark') || 'dark';
      document.documentElement.setAttribute('data-theme', savedTheme);
      function updateThemeIcon(t) {
        var btn = document.getElementById('theme-toggle-btn');
        if (!btn) return;
        var isDark = (t === 'dark');
        btn.innerHTML = (isDark ? icon('sun') : icon('moon')) + '<span>' + (isDark ? 'ライト' : 'ダーク') + '</span>';
      }
      updateThemeIcon(savedTheme);

      addListener('theme-toggle-btn', 'click', function () {
        var cur = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', cur);
        safeSetStorage('sxng_ai_theme', cur);
        updateThemeIcon(cur);
      });

      // Server status indicator: verify /healthz
      (function checkServerHealth() {
        var dot = document.getElementById('health-dot');
        if (!dot) return;
        fetch('/healthz')
          .then(function (r) {
            var online = r.ok;
            dot.setAttribute('aria-label', online ? 'Server Online' : 'Server Error');
            dot.setAttribute('title', online ? 'Server Online' : 'Server Error');
            dot.classList.toggle('is-error', !online);
          })
          .catch(function () {
            dot.setAttribute('aria-label', 'Server Offline');
            dot.setAttribute('title', 'Server Offline');
            dot.classList.add('is-error');
          });
      })();

      function isUrlText(text) {
        var s = (text || '').trim();
        return /^https?:\/\/\S+$/i.test(s);
      }

      function estimateTokens(text) {
        if (!text) return 0;
        var cjk = (text.match(/[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\uff00-\uffef]/g) || []).length;
        var other = text.length - cjk;
        return Math.round(cjk / 1.5 + other / 4.0);
      }

      function copyWithFeedback(text, btn, label) {
        if (!text || !btn) return;
        if (!btn.dataset.origHtml) {
          btn.dataset.origHtml = btn.innerHTML;
        }
        var orig = btn.dataset.origHtml;
        var done = function () {
          if (btn._copyTimer) clearTimeout(btn._copyTimer);
          btn.innerHTML = icon('check') + '<span>' + escapeHtml(label || 'コピー完了') + '</span>';
          btn._copyTimer = setTimeout(function () {
            btn.innerHTML = orig;
            btn._copyTimer = null;
          }, 1600);
        };
        var fail = function () {
          if (btn._copyTimer) clearTimeout(btn._copyTimer);
          btn.innerHTML = icon('alert') + '<span>コピー失敗</span>';
          btn._copyTimer = setTimeout(function () {
            btn.innerHTML = orig;
            btn._copyTimer = null;
          }, 2000);
        };
        var fallbackCopy = function () {
          var prevFocus = document.activeElement;
          var ta = document.createElement('textarea');
          ta.value = text;
          ta.setAttribute('readonly', '');
          ta.className = 'copy-offscreen';
          document.body.appendChild(ta);
          var ok = false;
          try {
            ta.focus();
            ta.select();
            ok = document.execCommand('copy');
          } catch (e) {
            ok = false;
          } finally {
            document.body.removeChild(ta);
            if (prevFocus && typeof prevFocus.focus === 'function') {
              try { prevFocus.focus({ preventScroll: true }); } catch (e) {}
            }
          }
          if (ok) {
            done();
          } else {
            fail();
          }
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(done).catch(fallbackCopy);
        } else {
          fallbackCopy();
        }
      }

      /* -------------------------------------------------------------
       * URL & Browser History Synchronization (pushState / popstate)
       * ------------------------------------------------------------- */
      var suppressUrlSync = false;
      var activeRequestContainer = null;
      var initialResultsEmptyHtml = (document.getElementById('results-container') || {}).innerHTML || '';
      var initialClassicEmptyHtml = (document.getElementById('classic-results-container') || {}).innerHTML || '';

      function bindSampleQueryChips() {
        document.querySelectorAll('.sample-q').forEach(function (chip) {
          if (chip.dataset.bound) return;
          chip.dataset.bound = '1';
          chip.addEventListener('click', function () {
            document.getElementById('q').value = chip.dataset.q;
            setMode('deep');
            executeCurrentAction();
          });
        });
        document.querySelectorAll('.sample-classic-q').forEach(function (chip) {
          if (chip.dataset.bound) return;
          chip.dataset.bound = '1';
          chip.addEventListener('click', function () {
            document.getElementById('q').value = chip.dataset.q;
            setMode('classic');
            executeCurrentAction();
          });
        });
      }

      function setSelectValue(id, rawValue, fallback) {
        var el = document.getElementById(id);
        if (!el) return '';
        var candidate = rawValue != null ? String(rawValue) : '';
        var hasOption = Array.prototype.some.call(el.options, function (opt) {
          return opt.value === candidate;
        });
        if (hasOption) {
          el.value = candidate;
          return candidate;
        }
        if (fallback != null && fallback !== '') {
          el.value = fallback;
          return el.value;
        }
        return el.value;
      }

      function updateUrlState(replace) {
        if (suppressUrlSync) return;
        var params = new URLSearchParams();
        var qVal = document.getElementById('q').value.trim();
        if (qVal) params.set('q', qVal);
        var prefMode = safeGetStorage('sxng_pref_mode', 'deep') || 'deep';
        var defaultTabMode = (prefMode === 'classic') ? 'classic' : 'deep';
        var defaultDepth = (prefMode === 'balanced') ? 'balanced' : 'advanced';
        var defaultCount = safeGetStorage('sxng_pref_count', '10') || '10';
        var defaultTok = safeGetStorage('sxng_pref_tokens', '3000') || '3000';
        var defaultClassicCount = defaultCount;
        if (state.mode && state.mode !== defaultTabMode) params.set('mode', state.mode);
        if (state.mode === 'deep') {
          var depth = document.getElementById('opt-depth').value;
          if (depth && depth !== defaultDepth) params.set('depth', depth);
          var countEl = document.getElementById('opt-count');
          if (countEl && countEl.value && countEl.value !== defaultCount) params.set('count', countEl.value);
          var tokEl = document.getElementById('opt-tokens');
          if (tokEl && tokEl.value && tokEl.value !== defaultTok) params.set('tokens', tokEl.value);
          var siteInput = document.getElementById('opt-site');
          var siteVal = siteInput ? siteInput.value.trim() : '';
          if (siteVal) params.set('site', siteVal);
        } else if (state.mode === 'classic') {
          if (state.classicCategory) params.set('category', state.classicCategory);
          var trEl = document.getElementById('classic-time-range');
          var trVal = trEl ? trEl.value : '';
          if (trVal) params.set('time_range', trVal);
          var cCountEl = document.getElementById('classic-count');
          if (cCountEl && cCountEl.value && cCountEl.value !== defaultClassicCount) params.set('count', cCountEl.value);
          if (state.classicPage > 1) params.set('page', String(state.classicPage));
        }

        var qs = params.toString();
        var basePath = window.location.pathname || '/';
        var targetUrl = qs ? (basePath + '?' + qs) : basePath;
        var currentSearch = window.location.search || '';
        var targetSearch = qs ? '?' + qs : '';

        if (currentSearch !== targetSearch) {
          if (replace) {
            history.replaceState({ q: qVal, mode: state.mode, cat: state.classicCategory, page: state.classicPage }, '', targetUrl);
          } else {
            history.pushState({ q: qVal, mode: state.mode, cat: state.classicCategory, page: state.classicPage }, '', targetUrl);
          }
        }
      }

      window.addEventListener('popstate', function () {
        var p = new URLSearchParams(window.location.search);
        var q = p.get('q') || p.get('url') || '';
        var qTrim = q.trim();
        var rawMode = (p.get('mode') || '').trim().toLowerCase();
        var savedPrefMode = safeGetStorage('sxng_pref_mode', null);
        var m = rawMode || (savedPrefMode && ['deep', 'classic', 'balanced'].indexOf(savedPrefMode) !== -1 ? savedPrefMode : 'deep');
        var rawDepth = (p.get('depth') || '').trim().toLowerCase();
        var depth = ['advanced', 'code', 'basic', 'fast', 'balanced'].indexOf(rawDepth) !== -1 ? rawDepth : (m === 'balanced' ? 'balanced' : 'advanced');
        if (m === 'balanced') m = 'deep';
        if (['deep', 'classic', 'agent', 'settings'].indexOf(m) === -1) m = 'deep';
        var rawCat = (p.get('category') || p.get('categories') || '').trim().toLowerCase();
        var cat = rawCat === 'general' ? '' : (p.get('category') || p.get('categories') || '').trim();
        var tr = p.get('time_range') || '';
        var pg = Math.min(100, Math.max(1, parseInt(p.get('page') || p.get('pageno') || '1', 10) || 1));
        var site = p.get('site') || '';
        var popCount = p.get('count') || p.get('max_results') || safeGetStorage('sxng_pref_count', null);
        var popTok = p.get('tokens') || p.get('max_tokens') || safeGetStorage('sxng_pref_tokens', null);

        document.getElementById('q').value = q;
        setSelectValue('opt-depth', depth, 'advanced');
        setSelectValue('opt-count', popCount, '10');
        setSelectValue('classic-count', popCount, '10');
        setSelectValue('opt-tokens', popTok, '3000');
        var popTokEl = document.getElementById('opt-tokens');
        state.maxTokens = popTokEl ? (parseInt(popTokEl.value, 10) || 3000) : 3000;
        if (document.getElementById('opt-site')) {
          document.getElementById('opt-site').value = site;
        }
        setSelectValue('classic-time-range', tr, '');
        state.classicCategory = cat;
        state.classicPage = pg;

        document.querySelectorAll('#classic-cat-chips .cat-btn').forEach(function (b) {
          var active = (b.dataset.cat === cat);
          b.classList.toggle('active', active);
          b.setAttribute('aria-pressed', active ? 'true' : 'false');
        });

        suppressUrlSync = true;
        try {
          setMode(m, true);
          if (m === 'deep' || m === 'classic') {
            if (qTrim && isUrlText(qTrim)) {
              if (m !== 'deep') setMode('deep', true);
              runScrapeMode(qTrim);
            } else if (qTrim) {
              if (m === 'classic') runClassicSearch(qTrim, pg);
              else runUnifiedSearch(qTrim);
            } else {
              cancelPendingRequest();
              activeRequestContainer = null;
              var rList = document.getElementById('results-container');
              if (rList && initialResultsEmptyHtml) {
                rList.innerHTML = initialResultsEmptyHtml;
              }
              var cList = document.getElementById('classic-results-container');
              if (cList && initialClassicEmptyHtml) {
                cList.innerHTML = initialClassicEmptyHtml;
              }
              var tBar = document.getElementById('telemetry-bar');
              if (tBar) tBar.classList.remove('visible');
              var cMeta = document.getElementById('classic-telemetry-pill');
              if (cMeta) cMeta.hidden = true;
              var cAns = document.getElementById('classic-answers-container');
              if (cAns) cAns.innerHTML = '';
              var cPag = document.getElementById('classic-pagination-bar');
              if (cPag) cPag.hidden = true;
              clearContextState();
              bindSampleQueryChips();
            }
          }
        } finally {
          suppressUrlSync = false;
        }
      });

      /* -------------------------------------------------------------
       * Search History Management (localStorage)
       * ------------------------------------------------------------- */
      var HISTORY_STORAGE_KEY = 'sxng_query_history';
      function getQueryHistory() {
        try {
          var parsed = JSON.parse(safeGetStorage(HISTORY_STORAGE_KEY, '[]') || '[]');
          if (!Array.isArray(parsed)) return [];
          return parsed.filter(function (item) { return typeof item === 'string' && item; });
        } catch (e) {
          return [];
        }
      }
      function saveQueryHistory(query) {
        var q = (query || '').trim();
        if (!q || isUrlText(q)) return;
        var hist = getQueryHistory().filter(function (item) { return item !== q; });
        hist.unshift(q);
        if (hist.length > 8) hist = hist.slice(0, 8);
        safeSetStorage(HISTORY_STORAGE_KEY, JSON.stringify(hist));
        renderQueryHistory();
      }
      function renderQueryHistory() {
        var wrap = document.getElementById('recent-searches-wrap');
        if (!wrap) return;
        var hist = getQueryHistory();
        if (!hist.length) {
          wrap.hidden = true;
          wrap.innerHTML = '';
          return;
        }
        wrap.hidden = false;
        wrap.innerHTML = '<span class="recent-label">' + icon('clock') + ' 最近の検索:</span>';
        hist.forEach(function (term) {
          var chip = document.createElement('button');
          chip.type = 'button';
          chip.className = 'recent-chip';
          chip.textContent = term;
          chip.addEventListener('click', function () {
            document.getElementById('q').value = term;
            executeCurrentAction();
          });
          wrap.appendChild(chip);
        });
        var clearBtn = document.createElement('button');
        clearBtn.type = 'button';
        clearBtn.className = 'recent-clear-btn';
        clearBtn.textContent = '履歴クリア';
        clearBtn.addEventListener('click', function () {
          safeRemoveStorage(HISTORY_STORAGE_KEY);
          renderQueryHistory();
        });
        wrap.appendChild(clearBtn);
      }
      renderQueryHistory();

      /* -------------------------------------------------------------
       * Autocompleter Suggest Dropdown (/autocompleter)
       * ------------------------------------------------------------- */
      var suggestBox = document.getElementById('suggest-box');
      var suggestDebounceTimer = null;
      var suggestAbortController = null;
      var activeSuggestIndex = -1;
      var preSuggestQuery = '';
      var isImeComposing = false;

      function closeSuggest() {
        if (suggestDebounceTimer) {
          clearTimeout(suggestDebounceTimer);
          suggestDebounceTimer = null;
        }
        if (suggestAbortController) {
          try { suggestAbortController.abort(); } catch (e) {}
          suggestAbortController = null;
        }
        suggestBox.classList.remove('show');
        suggestBox.innerHTML = '';
        activeSuggestIndex = -1;
        preSuggestQuery = '';
        var qEl = document.getElementById('q');
        if (qEl) {
          qEl.setAttribute('aria-expanded', 'false');
          qEl.removeAttribute('aria-activedescendant');
        }
      }

      function setActiveSuggestAria() {
        var qEl = document.getElementById('q');
        if (!qEl) return;
        qEl.setAttribute('aria-expanded', 'true');
        if (activeSuggestIndex >= 0) {
          var items = suggestBox.querySelectorAll('.suggest-item');
          if (items[activeSuggestIndex]) {
            qEl.setAttribute('aria-activedescendant', items[activeSuggestIndex].id);
          }
        } else {
          qEl.removeAttribute('aria-activedescendant');
        }
      }

      function extractSuggestions(data) {
        if (!data) return [];
        var raw = [];
        if (Array.isArray(data)) {
          // OpenSearch 5-tuple format: [query, [sug1, sug2, ...], ...]
          if (data.length >= 2 && Array.isArray(data[1])) {
            raw = data[1];
          } else {
            // Flat list format: [sug1, sug2, ...]
            raw = data;
          }
        } else if (typeof data === 'object' && Array.isArray(data.suggestions)) {
          raw = data.suggestions;
        }

        var results = [];
        var seen = Object.create(null);
        for (var i = 0; i < raw.length; i++) {
          var item = raw[i];
          var str = '';
          if (typeof item === 'string') {
            str = item;
          } else if (item && typeof item === 'object') {
            str = item.phrase || item.query || item.suggestion || item.text || item.value || '';
          }
          if (typeof str === 'string') {
            var trimmed = str.trim();
            if (trimmed && trimmed !== '[object Object]' && !seen[trimmed]) {
              seen[trimmed] = true;
              results.push(trimmed);
            }
          }
        }
        return results;
      }

      function getActiveAutocompleteBackend() {
        // Only send explicit user preference; unset leaves server settings.yml in charge.
        return safeGetStorage('sxng_pref_autocomplete', null);
      }

      function fetchSuggestions(query) {
        var backend = getActiveAutocompleteBackend();
        var isCjk = /[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]/.test(query || '');
        if (!query || (query.length < 2 && !isCjk) || isUrlText(query) || backend === 'off') {
          closeSuggest();
          return;
        }
        if (suggestAbortController) {
          try { suggestAbortController.abort(); } catch (e) {}
        }
        suggestAbortController = new AbortController();
        var sugSignal = suggestAbortController.signal;
        var extra = (backend && backend !== 'off') ? ('&autocomplete=' + encodeURIComponent(backend)) : '';
        fetch('/autocompleter?q=' + encodeURIComponent(query) + extra, {
          signal: sugSignal,
          headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json'
          }
        })
          .then(parseJsonResponse)
          .then(function (data) {
            if (sugSignal.aborted) return;
            var curQ = document.getElementById('q').value.trim();
            if (!curQ || isUrlText(curQ) || curQ.toLowerCase() !== query.toLowerCase()) {
              if (!curQ || isUrlText(curQ)) {
                closeSuggest();
              }
              return;
            }
            var list = extractSuggestions(data);
            if (!list.length) {
              closeSuggest();
              return;
            }
            suggestBox.innerHTML = '';
            activeSuggestIndex = -1;
            list.slice(0, 8).forEach(function (item, idx) {
              var div = document.createElement('div');
              div.className = 'suggest-item';
              div.setAttribute('role', 'option');
              div.id = 'suggest-opt-' + idx;
              div.setAttribute('aria-selected', 'false');
              div.innerHTML = icon('search') + '<span>' + escapeHtml(item) + '</span>';
              div.addEventListener('pointerdown', function (e) {
                if (e.pointerType === 'mouse' && e.button !== 0) return;
                e.preventDefault();
                document.getElementById('q').value = item;
                closeSuggest();
                executeCurrentAction();
              });
              suggestBox.appendChild(div);
            });
            suggestBox.classList.add('show');
            setActiveSuggestAria();
          })
          .catch(function (err) {
            if (err && err.name === 'AbortError') return;
            closeSuggest();
          });
      }

      function scheduleSuggestFetch(val) {
        clearTimeout(suggestDebounceTimer);
        if (isImeComposing) return;
        suggestDebounceTimer = setTimeout(function () {
          if (!isImeComposing) fetchSuggestions(val);
        }, 180);
      }

      document.getElementById('q').addEventListener('compositionstart', function () {
        isImeComposing = true;
        clearTimeout(suggestDebounceTimer);
      });
      document.getElementById('q').addEventListener('compositionend', function () {
        isImeComposing = false;
        var val = this.value.trim();
        syncInputOptionsVisibility();
        scheduleSuggestFetch(val);
      });
      document.getElementById('q').addEventListener('input', function (e) {
        preSuggestQuery = '';
        var val = this.value.trim();
        syncInputOptionsVisibility();
        if (e && e.isComposing) return;
        scheduleSuggestFetch(val);
      });
      document.getElementById('q').addEventListener('focusout', function (e) {
        if (e && e.relatedTarget && suggestBox && suggestBox.contains(e.relatedTarget)) return;
        closeSuggest();
      });

      document.getElementById('q').addEventListener('keydown', function (e) {
        if (e.isComposing || e.keyCode === 229) return;
        var items = suggestBox.querySelectorAll('.suggest-item');
        if (!items.length || !suggestBox.classList.contains('show')) return;

        function applySuggestIndex(nextIdx) {
          if (activeSuggestIndex === -1) {
            preSuggestQuery = document.getElementById('q').value;
          }
          activeSuggestIndex = nextIdx;
          items.forEach(function (el, i) {
            el.classList.toggle('active', i === activeSuggestIndex);
            el.setAttribute('aria-selected', i === activeSuggestIndex ? 'true' : 'false');
          });
          if (items[activeSuggestIndex] && items[activeSuggestIndex].scrollIntoView) {
            items[activeSuggestIndex].scrollIntoView({ block: 'nearest' });
          }
          var selSpan = items[activeSuggestIndex].querySelector('span');
          if (selSpan) document.getElementById('q').value = selSpan.textContent;
          setActiveSuggestAria();
        }

        if (e.key === 'ArrowDown') {
          e.preventDefault();
          applySuggestIndex((activeSuggestIndex + 1) % items.length);
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          applySuggestIndex(activeSuggestIndex <= 0 ? (items.length - 1) : (activeSuggestIndex - 1));
        } else if (e.key === 'Enter') {
          if (activeSuggestIndex >= 0 && items[activeSuggestIndex]) {
            e.preventDefault();
            var chosen = items[activeSuggestIndex].querySelector('span').textContent;
            document.getElementById('q').value = chosen;
            closeSuggest();
            executeCurrentAction();
          }
        } else if (e.key === 'Escape') {
          e.stopPropagation();
          var restoreQ = (activeSuggestIndex >= 0) ? preSuggestQuery : null;
          closeSuggest();
          if (restoreQ !== null) {
            document.getElementById('q').value = restoreQ;
            syncInputOptionsVisibility();
          }
        }
      });

      document.addEventListener('click', function (e) {
        if (!document.getElementById('ws-form').contains(e.target)) {
          closeSuggest();
        }
      });

      /* -------------------------------------------------------------
       * UI Mode & Visibility Sync
       * ------------------------------------------------------------- */
      function syncInputOptionsVisibility() {
        if (state.mode === 'agent' || state.mode === 'settings') return;
        var qVal = document.getElementById('q').value.trim();
        var searchOpts = document.getElementById('search-options-row');
        var classicOpts = document.getElementById('classic-options-row');
        var scrapeOpts = document.getElementById('scrape-options-row');
        var runBtn = document.getElementById('run-btn');
        var isUrl = isUrlText(qVal);

        if (isUrl) {
          searchOpts.hidden = true;
          classicOpts.hidden = true;
          scrapeOpts.hidden = false;
          runBtn.innerHTML = icon('fileText') + '<span>URL 本文抽出</span>';
        } else if (state.mode === 'classic') {
          searchOpts.hidden = true;
          classicOpts.hidden = false;
          scrapeOpts.hidden = true;
          runBtn.innerHTML = icon('search') + '<span>検索</span>';
        } else {
          searchOpts.hidden = false;
          classicOpts.hidden = true;
          scrapeOpts.hidden = true;
          var depthVal = document.getElementById('opt-depth').value;
          runBtn.innerHTML = (depthVal === 'fast')
            ? (icon('zap') + '<span>Fast Search</span>')
            : (depthVal === 'balanced'
              ? (icon('sparkles') + '<span>Retrieval Search</span>')
              : (icon('sparkles') + '<span>Deep Search</span>'));
        }
      }

      function setMode(mode) {
        var skipHistory = arguments[1];
        var prevMode = state.mode;
        closeSuggest();
        if (mode !== prevMode) {
          cancelPingRequests();
          if (settingsLoadController) {
            try { settingsLoadController.abort(); } catch (e) {}
            settingsLoadController = null;
          }
          if (agentHubLoadController) {
            try { agentHubLoadController.abort(); } catch (e) {}
            agentHubLoadController = null;
          }
        }
        if (mode !== prevMode && (!skipHistory || mode === 'agent' || mode === 'settings')) {
          activeRequestContainer = null;
          cancelPendingRequest();
        }
        state.mode = mode;
        state.selectedCardIndex = -1;
        document.querySelectorAll('.nav-tab').forEach(function (t) {
          var isSelected = (t.dataset.mode === mode);
          t.classList.toggle('active', isSelected);
          t.setAttribute('aria-selected', isSelected ? 'true' : 'false');
          t.setAttribute('tabindex', isSelected ? '0' : '-1');
        });

        var inputPanel = document.getElementById('input-panel');
        var mainSplit = document.getElementById('main-split-view');
        var classicView = document.getElementById('classic-search-view');
        var agentHub = document.getElementById('agent-hub-view');
        var settingsView = document.getElementById('settings-view');

        inputPanel.hidden = (mode === 'agent' || mode === 'settings');
        mainSplit.hidden = (mode !== 'deep');
        classicView.hidden = (mode !== 'classic');
        agentHub.hidden = (mode !== 'agent');
        settingsView.hidden = (mode !== 'settings');

        if (mode === 'agent') {
          loadAgentHub();
        } else if (mode === 'settings') {
          loadSettingsDashboard();
        } else {
          syncInputOptionsVisibility();
        }

        var tBar = document.getElementById('telemetry-bar');
        if (tBar) {
          if (mode !== 'deep') {
            tBar.classList.remove('visible');
          } else if (state.markdown) {
            tBar.classList.add('visible');
          }
        }

        if (!skipHistory) {
          updateUrlState(false);
        }
      }

      document.getElementById('opt-depth').addEventListener('change', function () {
        syncInputOptionsVisibility();
        updateUrlState(true);
      });
      addListener('opt-count', 'change', function () {
        updateUrlState(true);
      });
      addListener('opt-tokens', 'change', function () {
        state.maxTokens = parseInt(this.value, 10) || 3000;
        updateContextView();
        updateUrlState(true);
      });
      addListener('opt-site', 'change', function () {
        updateUrlState(true);
      });

      var navTabs = Array.prototype.slice.call(document.querySelectorAll('.nav-tab'));
      navTabs.forEach(function (btn, idx) {
        btn.addEventListener('click', function () {
          setMode(btn.dataset.mode);
        });
        btn.addEventListener('keydown', function (e) {
          var nextIdx = -1;
          if (e.key === 'ArrowRight') nextIdx = (idx + 1) % navTabs.length;
          else if (e.key === 'ArrowLeft') nextIdx = (idx + navTabs.length - 1) % navTabs.length;
          else if (e.key === 'Home') nextIdx = 0;
          else if (e.key === 'End') nextIdx = navTabs.length - 1;
          if (nextIdx >= 0) {
            e.preventDefault();
            navTabs[nextIdx].focus();
            setMode(navTabs[nextIdx].dataset.mode);
          }
        });
      });

      // Classic Category buttons
      document.querySelectorAll('#classic-cat-chips .cat-btn').forEach(function (btn) {
        btn.addEventListener('click', function () {
          document.querySelectorAll('#classic-cat-chips .cat-btn').forEach(function (b) {
            b.classList.remove('active');
            b.setAttribute('aria-pressed', 'false');
          });
          btn.classList.add('active');
          btn.setAttribute('aria-pressed', 'true');
          state.classicCategory = btn.dataset.cat || '';
          state.classicPage = 1;
          var qVal = document.getElementById('q').value.trim();
          if (qVal) {
            runClassicSearch(qVal, 1);
          } else {
            cancelPendingRequest();
          }
        });
      });

      document.querySelectorAll('.chip[data-preset]').forEach(function (chip) {
        chip.addEventListener('click', function () {
          var p = chip.dataset.preset;
          var siteInput = document.getElementById('opt-site');
          if (p === 'docs') siteInput.value = 'docs.python.org, developer.mozilla.org, react.dev, fastapi.tiangolo.com';
          else if (p === 'github') siteInput.value = 'github.com, stackoverflow.com';
          else if (p === 'academic') siteInput.value = 'arxiv.org, wikipedia.org';
          else if (p === 'clear') siteInput.value = '';
        });
      });

      bindSampleQueryChips();

      /* -------------------------------------------------------------
       * Lightweight Vanilla Markdown Preview Renderer
       * ------------------------------------------------------------- */
      function renderSimpleMarkdown(md) {
        if (!md) return '<p class="text-muted">(コンテキストが空です)</p>';
        var text = escapeHtml(String(md).replace(/[\u0001\u0002]/g, '')).replace(/\r\n?/g, '\n');

        // 1. Extract fenced code blocks in a single linear pass (handles unclosed fences cleanly)
        var codeBlocks = [];
        var srcLines = text.split('\n');
        var outLines = [];
        var inFence = false;
        var fenceLang = '';
        var fenceBuf = [];
        for (var li = 0; li < srcLines.length; li++) {
          var line = srcLines[li];
          if (!inFence) {
            var openMatch = /^```([a-zA-Z0-9_-]*)[ \t]*$/.exec(line);
            if (openMatch) {
              inFence = true;
              fenceLang = openMatch[1] || '';
              fenceBuf = [];
              continue;
            }
            outLines.push(line);
          } else {
            if (/^```[ \t]*$/.test(line)) {
              var token = '\u0001@@CODE_BLOCK_' + codeBlocks.length + '@@\u0001';
              codeBlocks.push('<pre><code class="lang-' + fenceLang + '">' + fenceBuf.join('\n') + '</code></pre>');
              outLines.push('', token, '');
              inFence = false;
              fenceLang = '';
              fenceBuf = [];
            } else {
              fenceBuf.push(line);
            }
          }
        }
        if (inFence) {
          var openToken = '\u0001@@CODE_BLOCK_' + codeBlocks.length + '@@\u0001';
          codeBlocks.push('<pre><code class="lang-' + fenceLang + '">' + fenceBuf.join('\n') + '</code></pre>');
          outLines.push('', openToken, '');
        }
        text = outLines.join('\n');

        // 2. Extract inline code with unique non-printable tokens
        var inlineCodes = [];
        text = text.replace(/`([^`\n]+)`/g, function (_, code) {
          var token = '\u0002@@INLINE_CODE_' + inlineCodes.length + '@@\u0002';
          inlineCodes.push('<code>' + code + '</code>');
          return token;
        });

        // 3. Normalize single-newline block transitions so packed markdown renders headings, lists, and blockquotes cleanly
        text = text.replace(/^(#{1,6} .*)$/gm, '\n\n$1\n\n');
        text = text.replace(/^(-{3,})$/gm, '\n\n$1\n\n');
        text = text.replace(/^(?!&gt;)(.+)\n(?=&gt;)/gm, '$1\n\n');
        text = text.replace(/^(&gt;.*)\n(?!&gt;|\n)/gm, '$1\n\n');
        text = text.replace(/^(?![\-\*]\s)(.+)\n(?=[\-\*]\s)/gm, '$1\n\n');
        text = text.replace(/^([\-\*]\s.*)\n(?![\-\*]\s|\n)/gm, '$1\n\n');

        var rawBlocks = text.split(/\n{2,}/);
        var htmlBlocks = [];

        for (var i = 0; i < rawBlocks.length; i++) {
          var block = rawBlocks[i].trim();
          if (!block) continue;

          // Check if block is a preserved code block token
          if (/^\u0001@@CODE_BLOCK_\d+@@\u0001$/.test(block)) {
            htmlBlocks.push(block);
            continue;
          }

          // Check if block is horizontal rule
          if (/^-{3,}$/.test(block)) {
            htmlBlocks.push('<hr>');
            continue;
          }

          // Check if block is heading (h1-h6)
          var headingMatch = /^(#{1,6}) (.*)$/.exec(block);
          if (headingMatch) {
            var hLevel = headingMatch[1].length;
            htmlBlocks.push('<h' + hLevel + '>' + headingMatch[2] + '</h' + hLevel + '>');
            continue;
          }

          // Check if block is blockquote
          if (/^&gt;\s?(.*$)/m.test(block)) {
            var bqLines = block.split(/\n/).map(function (line) {
              return line.replace(/^&gt;\s?/, '');
            });
            htmlBlocks.push('<blockquote>' + bqLines.join('<br>') + '</blockquote>');
            continue;
          }

          // Check if block is an unordered list (lines starting with - or *)
          var lines = block.split(/\n/);
          var isList = lines.length > 0 && lines.every(function (l) { return /^[\-\*]\s+/.test(l.trim()); });
          if (isList) {
            var listItems = lines.map(function (l) {
              return '<li>' + l.trim().replace(/^[\-\*]\s+/, '') + '</li>';
            });
            htmlBlocks.push('<ul>' + listItems.join('') + '</ul>');
            continue;
          }

          // Regular paragraph: replace single newlines with <br>
          htmlBlocks.push('<p>' + block.replace(/\n/g, '<br>') + '</p>');
        }

        var fullHtml = htmlBlocks.join('\n');

        // 4. Tokenize links BEFORE bold/italic so URLs containing '*' cannot be corrupted
        var linkTokens = [];
        fullHtml = fullHtml.replace(/\[((?:\\.|[^\]\\\n<>])+)\]\((https?:\/\/[^\s\)\"\'<>\u0001\u0002]+)\)/g, function (_, label, rawUrl) {
          var strippedRaw = rawUrl.split('&quot;')[0].split('&#39;')[0];
          var cleanUrl = safeHttpUrl(strippedRaw.replace(/&amp;/g, '&'));
          var displayLabel = label.replace(/\\([\\\[\]])/g, '$1')
            .replace(/\*\*([^*\n<>]+)\*\*/g, '<strong>$1</strong>')
            .replace(/\*([^*\n<>]+)\*/g, '<em>$1</em>');
          if (cleanUrl === '#') {
            return displayLabel;
          }
          var token = '\u0001@@LINK_' + linkTokens.length + '@@\u0001';
          linkTokens.push('<a href="' + escapeHtml(cleanUrl) + '" target="_blank" rel="noopener noreferrer">' + displayLabel + '</a>');
          return token;
        });

        // 5. Bold & Italic (applied outside code blocks, links, and HTML tags/newlines)
        fullHtml = fullHtml.replace(/\*\*([^*\n<>]+)\*\*/g, '<strong>$1</strong>');
        fullHtml = fullHtml.replace(/\*([^*\n<>]+)\*/g, '<em>$1</em>');

        // 6. Single-pass linear restore for links, inline code, and fenced code blocks
        fullHtml = fullHtml.replace(/\u0001@@LINK_(\d+)@@\u0001/g, function (m, idx) {
          var i = parseInt(idx, 10);
          return i < linkTokens.length ? linkTokens[i] : m;
        });
        fullHtml = fullHtml.replace(/\u0002@@INLINE_CODE_(\d+)@@\u0002/g, function (m, idx) {
          var i = parseInt(idx, 10);
          return i < inlineCodes.length ? inlineCodes[i] : m;
        });
        fullHtml = fullHtml.replace(/\u0001@@CODE_BLOCK_(\d+)@@\u0001/g, function (m, idx) {
          var i = parseInt(idx, 10);
          return i < codeBlocks.length ? codeBlocks[i] : m;
        });

        return fullHtml;
      }

      function updateContextView() {
        var ta = document.getElementById('ctx-output');
        var taPanel = document.getElementById('ctx-output-panel');
        var prev = document.getElementById('ctx-preview');

        if (state.ctxTab === 'preview') {
          ta.hidden = true;
          if (taPanel) taPanel.hidden = true;
          prev.hidden = false;
          prev.innerHTML = renderSimpleMarkdown(state.markdown || state.prompt || '');
        } else {
          prev.hidden = true;
          if (taPanel) taPanel.hidden = false;
          ta.hidden = false;
          if (state.ctxTab === 'markdown') ta.value = state.markdown || '';
          else if (state.ctxTab === 'prompt') ta.value = state.prompt || '';
          else if (state.ctxTab === 'json') ta.value = state.jsonStr || '';
          else if (state.ctxTab === 'curl') ta.value = state.curlStr || '';
        }

        var tok = estimateTokens(state.markdown || '');
        var budget = state.maxTokens || 3000;
        var pct = Math.min(100, Math.round((tok / Math.max(budget, 1)) * 100));
        document.getElementById('token-usage-label').textContent = '~' + tok + ' / ' + budget + ' tokens (' + pct + '%)';
        document.getElementById('token-bar-fill').style.width = pct + '%';
      }

      var ctxTabs = Array.prototype.slice.call(document.querySelectorAll('.ctx-tab'));
      function selectCtxTab(ctxName) {
        state.ctxTab = ctxName;
        var taPanel = document.getElementById('ctx-output-panel');
        ctxTabs.forEach(function (t) {
          var isSelected = (t.dataset.ctx === state.ctxTab);
          t.classList.toggle('active', isSelected);
          t.setAttribute('aria-selected', isSelected ? 'true' : 'false');
          t.setAttribute('tabindex', isSelected ? '0' : '-1');
          if (isSelected && ctxName !== 'preview' && taPanel && t.id) {
            taPanel.setAttribute('aria-labelledby', t.id);
          }
        });
        updateContextView();
      }
      ctxTabs.forEach(function (tab, idx) {
        tab.addEventListener('click', function () {
          selectCtxTab(tab.dataset.ctx);
        });
        tab.addEventListener('keydown', function (e) {
          var nextIdx = -1;
          if (e.key === 'ArrowRight') nextIdx = (idx + 1) % ctxTabs.length;
          else if (e.key === 'ArrowLeft') nextIdx = (idx + ctxTabs.length - 1) % ctxTabs.length;
          else if (e.key === 'Home') nextIdx = 0;
          else if (e.key === 'End') nextIdx = ctxTabs.length - 1;
          if (nextIdx >= 0) {
            e.preventDefault();
            ctxTabs[nextIdx].focus();
            selectCtxTab(ctxTabs[nextIdx].dataset.ctx);
          }
        });
      });

      document.getElementById('ctx-copy-btn').addEventListener('click', function () {
        var val = (state.ctxTab === 'preview' || state.ctxTab === 'markdown') ? state.markdown : document.getElementById('ctx-output').value;
        copyWithFeedback(val, this, 'コピー完了');
      });
      document.getElementById('copy-md-main').addEventListener('click', function () {
        copyWithFeedback(state.markdown, this, 'Markdownコピー済');
      });
      document.getElementById('copy-prompt-main').addEventListener('click', function () {
        copyWithFeedback(state.prompt, this, 'プロンプトコピー済');
      });
      document.getElementById('copy-json-main').addEventListener('click', function () {
        copyWithFeedback(state.jsonStr, this, 'JSONコピー済');
      });
      document.getElementById('download-md-btn').addEventListener('click', function () {
        if (!state.markdown) return;
        var blob = new Blob([state.markdown], { type: 'text/markdown;charset=utf-8' });
        var objUrl = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = objUrl;
        a.download = 'searxng-context.md';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(objUrl); }, 1000);
      });

      /* -------------------------------------------------------------
       * Skeleton Loader Renderer
       * ------------------------------------------------------------- */
      function renderSkeletonCards(container, count) {
        container.innerHTML = '';
        container.setAttribute('aria-busy', 'true');
        for (var i = 0; i < (count || 4); i++) {
          var card = document.createElement('div');
          card.className = 'skeleton-card';
          card.innerHTML =
            '<div class="skeleton-line meta"></div>' +
            '<div class="skeleton-line title"></div>' +
            '<div class="skeleton-line body1"></div>' +
            '<div class="skeleton-line body2"></div>';
          container.appendChild(card);
        }
      }

      function renderHighlights(container, highlights, fallbackContent) {
        var list = (Array.isArray(highlights) && highlights.length) ? highlights : (fallbackContent ? [fallbackContent] : []);
        list.forEach(function (h) {
          if (h == null) return;
          var hStr = typeof h === 'string' ? h : (typeof h === 'object' ? (h.text || h.quote || '') : String(h));
          if (!hStr) return;
          if (hStr.indexOf('```') === 0) {
            var pre = document.createElement('pre');
            pre.className = 'highlight-code';
            pre.textContent = hStr.replace(/^```[a-zA-Z0-9_-]*\n?/, '').replace(/```$/, '');
            container.appendChild(pre);
          } else {
            var div = document.createElement('div');
            div.className = 'highlight-block';
            div.textContent = hStr;
            container.appendChild(div);
          }
        });
      }

      /* -------------------------------------------------------------
       * Deep Search Mode Result Cards
       * ------------------------------------------------------------- */
      function renderSearchResults(items, query) {
        var container = document.getElementById('results-container');
        container.innerHTML = '';
        state.selectedCardIndex = -1;

        if (!items || !items.length) {
          var empty = document.createElement('div');
          empty.className = 'empty-state';
          empty.innerHTML = '<h2>検索結果が見つかりませんでした</h2><p>別のキーワードまたはフィルタ条件でお試しください。</p>';
          container.appendChild(empty);
          return;
        }

        items.forEach(function (item, idx) {
          var card = document.createElement('article');
          card.className = 'result-card';
          card.dataset.index = String(idx);

          var top = document.createElement('div');
          top.className = 'card-top';

          var leftMeta = document.createElement('div');
          leftMeta.className = 'card-left-meta';

          var rankSpan = document.createElement('span');
          rankSpan.className = 'card-rank';
          rankSpan.textContent = '[' + (idx + 1) + ']';

          var domainWrap = document.createElement('span');
          domainWrap.className = 'card-domain-wrap';

          var domain = item.domain || (function () {
            try { return new URL(item.url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
          })();

          if (domain) {
            domainWrap.appendChild(createFaviconElement(domain));
          }

          var domSpan = document.createElement('span');
          domSpan.className = 'card-domain';
          domSpan.textContent = domain;
          domainWrap.appendChild(domSpan);

          leftMeta.appendChild(rankSpan);
          leftMeta.appendChild(domainWrap);

          var badges = document.createElement('div');
          badges.className = 'card-badges';

          if (typeof item.score === 'number' && item.score > 0) {
            var scorePill = document.createElement('span');
            scorePill.className = 'pill ' + (item.score >= 1.5 ? 'pill-emerald' : 'pill-accent');
            scorePill.textContent = 'Score ' + item.score.toFixed(2);
            badges.appendChild(scorePill);
          }
          if (item.is_scraped) {
            var scPill = document.createElement('span');
            scPill.className = 'pill pill-emerald';
            scPill.innerHTML = icon('check', 'ui-icon-sm') + '<span>本文抽出済</span>';
            badges.appendChild(scPill);
          } else if (item.source || item.engine) {
            var srcPill = document.createElement('span');
            srcPill.className = 'pill';
            srcPill.textContent = item.source || item.engine;
            badges.appendChild(srcPill);
          }

          top.appendChild(leftMeta);
          top.appendChild(badges);
          card.appendChild(top);

          var itemHref = safeHttpUrl(item.url);
          var titleEl = document.createElement('div');
          titleEl.className = 'card-title';
          var link = document.createElement('a');
          link.href = itemHref;
          if (itemHref !== '#') {
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
          }
          link.textContent = item.title || item.url || '';
          titleEl.appendChild(link);
          card.appendChild(titleEl);

          var hlWrap = document.createElement('div');
          renderHighlights(hlWrap, item.highlights, item.content);
          card.appendChild(hlWrap);

          var actions = document.createElement('div');
          actions.className = 'card-actions';

          var drawerId = 'deep-scrape-drawer-' + idx;
          var scrapeBtn = document.createElement('button');
          scrapeBtn.type = 'button';
          scrapeBtn.className = 'btn btn-sm';
          scrapeBtn.setAttribute('data-action', 'toggle-scrape');
          scrapeBtn.innerHTML = icon('fileText') + '<span>本文抽出</span>';
          scrapeBtn.setAttribute('aria-expanded', 'false');
          scrapeBtn.setAttribute('aria-controls', drawerId);
          if (itemHref === '#') {
            scrapeBtn.disabled = true;
          }
          scrapeBtn.addEventListener('click', function () {
            if (itemHref === '#') return;
            var existing = card.querySelector('.inline-scrape-drawer');
            if (existing && existing.dataset.loading === '1') {
              return;
            }
            if (existing && existing.dataset.failed !== '1') {
              var isHidden = existing.hidden;
              existing.hidden = !isHidden;
              scrapeBtn.setAttribute('aria-expanded', isHidden ? 'true' : 'false');
              return;
            }
            var drawer = existing || document.createElement('div');
            drawer.className = 'inline-scrape-drawer';
            drawer.id = drawerId;
            drawer.hidden = false;
            drawer.dataset.loading = '1';
            delete drawer.dataset.failed;
            drawer.innerHTML = '<span class="ui-spinner"></span> URLから本文を抽出中...';
            if (!existing) card.appendChild(drawer);
            scrapeBtn.disabled = true;
            scrapeBtn.setAttribute('aria-expanded', 'true');
            var inlineCtrl = new AbortController();
            activeInlineControllers.add(inlineCtrl);
            fetchJson('/api/scrape_analyze?url=' + encodeURIComponent(itemHref) + '&q=' + encodeURIComponent(query || ''), { signal: inlineCtrl.signal })
              .then(function (res) {
                if (inlineCtrl.signal.aborted || !drawer.isConnected) return;
                delete drawer.dataset.loading;
                scrapeBtn.disabled = false;
                if (res.error) {
                  drawer.dataset.failed = '1';
                  drawer.innerHTML = icon('alert') + ' 抽出失敗: ' + escapeHtml(res.error);
                  return;
                }
                drawer.textContent = res.content || '(本文なし)';
              })
              .catch(function (e) {
                if (inlineCtrl.signal.aborted || !drawer.isConnected) return;
                delete drawer.dataset.loading;
                scrapeBtn.disabled = false;
                drawer.dataset.failed = '1';
                var errInfo = formatFetchErrorInfo(e, '抽出失敗', '通信エラー');
                drawer.innerHTML = icon('alert') + ' ' + errInfo.heading + ': ' + escapeHtml(errInfo.message);
              })
              .finally(function () {
                activeInlineControllers.delete(inlineCtrl);
              });
          });

          var copyItemBtn = document.createElement('button');
          copyItemBtn.type = 'button';
          copyItemBtn.className = 'btn btn-sm';
          copyItemBtn.setAttribute('aria-label', '引用をコピー');
          copyItemBtn.setAttribute('data-action', 'copy-citation');
          copyItemBtn.innerHTML = icon('copy') + '<span>引用コピー</span>';
          copyItemBtn.addEventListener('click', function () {
            var hParts = [];
            if (Array.isArray(item.highlights)) {
              hParts = item.highlights.map(function (h) {
                if (typeof h === 'string') return h;
                if (h && typeof h === 'object') return String(h.text || h.quote || '');
                return h != null ? String(h) : '';
              }).filter(Boolean);
            }
            var hText = hParts.length ? hParts.join('\n\n') : String(item.content || '');
            var citeMd = '### [' + (idx + 1) + '] ' + formatMarkdownLink(item.title, item.url) + '\n> ' + hText.replace(/\n/g, '\n> ');
            copyWithFeedback(citeMd, copyItemBtn, 'コピー完了');
          });

          actions.appendChild(scrapeBtn);
          actions.appendChild(copyItemBtn);

          if (domain) {
            var filterDomBtn = document.createElement('button');
            filterDomBtn.type = 'button';
            filterDomBtn.className = 'btn btn-sm';
            filterDomBtn.textContent = 'site:' + domain;
            filterDomBtn.addEventListener('click', function () {
              document.getElementById('opt-site').value = domain;
              if (state.mode !== 'deep') setMode('deep');
              executeCurrentAction();
            });
            actions.appendChild(filterDomBtn);
          }

          card.appendChild(actions);
          container.appendChild(card);
        });
      }

      function normalizeSearchResponse(res, fallbackDepth, query) {
        var rawItems = Array.isArray(res && res.results)
          ? res.results.filter(function (it) { return it && typeof it === 'object'; })
          : [];
        var normalizedItems = rawItems.map(function (it) {
          var copy = {};
          for (var k in it) {
            if (Object.prototype.hasOwnProperty.call(it, k)) copy[k] = it[k];
          }
          if ((!copy.highlights || !copy.highlights.length) && Array.isArray(it.evidence) && it.evidence.length) {
            copy.highlights = it.evidence
              .map(function (ev) {
                var txt = ev && (ev.text || ev.quote || '');
                if (!txt) return '';
                return (ev.heading && ev.heading !== 'General') ? ('[' + ev.heading + '] ' + txt) : txt;
              })
              .filter(Boolean);
            if (copy.is_scraped === undefined) {
              copy.is_scraped = true;
            }
          }
          if (!copy.content && it.snippet) {
            copy.content = it.snippet;
          }
          if (!copy.source && !copy.engine && Array.isArray(it.engines) && it.engines.length) {
            copy.source = it.engines.join(', ');
          }
          return copy;
        });

        var md = (res && res.markdown) || '';
        var promptText = (res && res.rag_prompt) || '';
        if (!promptText && md) {
          promptText = '以下のWeb検索結果（引用番号 [1]〜）を根拠として、質問に正確かつ詳細に回答してください。\n\n## 質問\n' + (query || '') + '\n\n## 検索コンテキスト\n' + md;
        }
        var searchMeta = (res && res.search && typeof res.search === 'object') ? res.search : {};
        var queryMeta = (res && res.query && typeof res.query === 'object') ? res.query : {};
        var scrapedCount = (res && res.scraped_count != null)
          ? res.scraped_count
          : normalizedItems.filter(function (it) { return Boolean(it.is_scraped); }).length;

        return {
          items: normalizedItems,
          markdown: md,
          prompt: promptText,
          depthLabel: (res && res.search_depth) || searchMeta.mode || fallbackDepth,
          intentLabel: queryMeta.intent || (res && res.intent) || 'general',
          resultsCount: (res && res.results_count != null) ? res.results_count : normalizedItems.length,
          scrapedCount: scrapedCount,
          estimatedTokens: (res && res.estimated_tokens != null) ? res.estimated_tokens : estimateTokens(md),
          elapsedMs: (res && res.elapsed_ms != null) ? res.elapsed_ms : (searchMeta.elapsed_ms || 0),
          partial: Boolean((res && res.partial) || searchMeta.partial),
          warnings: Array.isArray(res && res.warnings) ? res.warnings : []
        };
      }

      function runUnifiedSearch(query) {
        cancelPendingRequest();
        var pendingTelBar = document.getElementById('telemetry-bar');
        if (pendingTelBar) pendingTelBar.classList.remove('visible');
        clearContextState();
        var urlSyncReplace = suppressUrlSync;
        var reqId = activeRequestId;
        currentAbortController = new AbortController();
        var signal = currentAbortController.signal;

        var depth = document.getElementById('opt-depth').value;
        var count = document.getElementById('opt-count').value;
        var maxTok = parseInt(document.getElementById('opt-tokens').value, 10) || 3000;
        var siteVal = document.getElementById('opt-site').value.trim();
        state.maxTokens = maxTok;

        var container = document.getElementById('results-container');
        activeRequestContainer = container;
        renderSkeletonCards(container, parseInt(count, 10) || 4);

        saveQueryHistory(query);
        closeSuggest();

        var params = new URLSearchParams({
          q: query,
          depth: depth,
          max_results: count,
          max_tokens: String(maxTok)
        });
        if (depth === 'balanced') params.set('mode', 'balanced');
        if (siteVal) params.set('site', siteVal);

        var url = '/deep_search?' + params.toString();
        var origin = window.location.origin;
        var curlModeArg = (depth === 'balanced')
          ? ' --data-urlencode "mode=balanced"'
          : ' --data-urlencode "depth=' + escapeShellDoubleQuoted(depth) + '"';
        var nextCurlStr = 'curl -sG "' + origin + '/deep_search" --data-urlencode "q=' + escapeShellDoubleQuoted(query) + '"' +
          curlModeArg +
          ' --data-urlencode "max_results=' + escapeShellDoubleQuoted(count) + '"' +
          ' --data-urlencode "max_tokens=' + escapeShellDoubleQuoted(String(maxTok)) + '"' +
          (siteVal ? (' --data-urlencode "site=' + escapeShellDoubleQuoted(siteVal) + '"') : '') +
          ' --data-urlencode "format=markdown"';

        fetchJson(url, { signal: signal })
          .then(function (res) {
            if (signal.aborted || reqId !== activeRequestId) return;
            container.setAttribute('aria-busy', 'false');
            var telBar = document.getElementById('telemetry-bar');
            if (res.error && (!res.results || !res.results.length)) {
              clearContextState();
              if (telBar) telBar.classList.remove('visible');
              container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' エラー</h2><p>' + escapeHtml(res.error) + '</p></div>';
              announceStatus('検索エラー: ' + String(res.error));
              if (state.mode === 'deep') updateUrlState(urlSyncReplace);
              return;
            }
            var norm = normalizeSearchResponse(res, depth, query);
            state.markdown = norm.markdown;
            state.prompt = norm.prompt;
            state.jsonStr = JSON.stringify(res, null, 2);
            state.curlStr = nextCurlStr;

            var badges = document.getElementById('telemetry-badges');
            if (telBar && state.mode === 'deep') telBar.classList.add('visible');
            if (badges) {
              var partialBadge = norm.partial ? '<span class="pill pill-amber">部分結果</span>' : '';
              var warnBadge = (norm.warnings && norm.warnings.length)
                ? '<span class="pill pill-amber" title="' + escapeHtml(norm.warnings.join(' / ')) + '">警告 ' + norm.warnings.length + '件</span>'
                : '';
              badges.innerHTML =
                '<span class="pill pill-accent">' + escapeHtml(norm.depthLabel) + ' (' + escapeHtml(norm.intentLabel) + ')</span>' +
                '<span class="pill pill-emerald">' + escapeHtml(norm.resultsCount) + '件 (本文抽出: ' + escapeHtml(norm.scrapedCount) + '件)</span>' +
                partialBadge +
                warnBadge +
                '<span class="pill">~' + escapeHtml(norm.estimatedTokens) + ' tokens</span>' +
                '<span class="pill">' + escapeHtml(norm.elapsedMs) + ' ms</span>';
            }

            renderSearchResults(norm.items, query);
            if (!norm.items.length && norm.warnings && norm.warnings.length) {
              container.innerHTML = '<div class="empty-state"><h2>検索結果なし</h2><p>' + escapeHtml(norm.warnings.join(' / ')) + '</p></div>';
            }
            announceStatus('検索完了: ' + norm.resultsCount + '件');
            updateContextView();
            if (state.mode === 'deep') updateUrlState(urlSyncReplace);
          })
          .catch(function (err) {
            if (signal.aborted || reqId !== activeRequestId) {
              if (activeRequestContainer !== container) {
                container.setAttribute('aria-busy', 'false');
                if (container.querySelector('.skeleton-card') && initialResultsEmptyHtml) {
                  container.innerHTML = initialResultsEmptyHtml;
                  clearContextState();
                  var abortTelBar = document.getElementById('telemetry-bar');
                  if (abortTelBar) abortTelBar.classList.remove('visible');
                  bindSampleQueryChips();
                }
              }
              return;
            }
            container.setAttribute('aria-busy', 'false');
            clearContextState();
            var telBar = document.getElementById('telemetry-bar');
            if (telBar) telBar.classList.remove('visible');
            var errInfo = formatFetchErrorInfo(err, 'エラー', '通信エラー');
            container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' ' + errInfo.heading + '</h2><p>' + escapeHtml(errInfo.message) + '</p></div>';
            announceStatus(errInfo.heading + ': ' + errInfo.message);
            if (state.mode === 'deep') updateUrlState(urlSyncReplace);
          });
      }

      /* -------------------------------------------------------------
       * Classic Search Mode Implementation (Text & Image Gallery)
       * ------------------------------------------------------------- */
      function updateClassicPagination(page, items) {
        var pagBar = document.getElementById('classic-pagination-bar');
        if (!pagBar) return;
        pagBar.hidden = false;
        var hasItems = Boolean(items && items.length > 0);
        var hasMore = hasItems && page < 100;
        var isLastPage = !hasMore;

        var indicator = document.getElementById('classic-page-indicator');
        if (indicator) {
          indicator.textContent = hasMore ? ('ページ ' + page + ' (次あり)') : ('ページ ' + page);
        }

        var prevBtn = document.getElementById('classic-prev-btn');
        if (prevBtn) prevBtn.disabled = (page <= 1);
        var nextBtn = document.getElementById('classic-next-btn');
        if (nextBtn) nextBtn.disabled = isLastPage;
      }

      function renderClassicSearchResults(items, query, page, category) {
        var activeCat = (category !== undefined && category !== null) ? category : (state.classicCategory || '');
        var container = document.getElementById('classic-results-container');
        container.innerHTML = '';
        state.selectedCardIndex = -1;

        if (!items || !items.length) {
          if (page > 1) {
            container.innerHTML = '<div class="empty-state"><h2>これ以上の検索結果はありません</h2><p>前のページに戻るか、キーワードを変更してください。</p></div>';
            updateClassicPagination(page, []);
          } else {
            container.innerHTML = '<div class="empty-state"><h2>検索結果が見つかりませんでした</h2><p>キーワードを変更するか、カテゴリーフィルターを切り替えてみてください。</p></div>';
            var pagBar = document.getElementById('classic-pagination-bar');
            if (pagBar) pagBar.hidden = true;
          }
          return;
        }

        // Image grid mode
        if (activeCat === 'images') {
          var grid = document.createElement('div');
          grid.className = 'image-results-grid';
          items.forEach(function (item) {
            var card = document.createElement('article');
            card.className = 'image-card';

            var thumbWrap = document.createElement('a');
            thumbWrap.className = 'image-card-thumb-wrap';
            var imgHref = safeHttpUrl(item.url);
            thumbWrap.href = imgHref;
            if (imgHref !== '#') {
              thumbWrap.target = '_blank';
              thumbWrap.rel = 'noopener noreferrer';
            }
            thumbWrap.title = item.title || '';

            var thumbSrc = item.thumbnail_src || item.thumbnail;
            var fullSrc = item.img_src || thumbSrc;
            var displaySrc = thumbSrc || fullSrc;
            var safeSrc = displaySrc ? safeImageUrl(displaySrc) : '';
            var safeFullSrc = fullSrc ? safeImageUrl(fullSrc) : '';

            if (safeSrc) {
              var img = document.createElement('img');
              img.className = 'image-card-thumb';
              img.src = safeSrc;
              img.alt = item.title || '';
              img.loading = 'lazy';
              img.referrerPolicy = 'no-referrer';
              img.onerror = function () {
                if (!this.dataset.retried && safeFullSrc && safeSrc !== safeFullSrc) {
                  this.dataset.retried = '1';
                  this.src = safeFullSrc;
                } else {
                  this.hidden = true;
                  if (!thumbWrap.querySelector('.image-card-placeholder')) {
                    var ph = document.createElement('div');
                    ph.className = 'image-card-placeholder';
                    ph.innerHTML = icon('image') + '<span>画像を表示できません</span>';
                    thumbWrap.appendChild(ph);
                  }
                }
              };
              thumbWrap.appendChild(img);
            } else {
              var ph = document.createElement('div');
              ph.className = 'image-card-placeholder';
              ph.innerHTML = icon('image') + '<span>画像プレビューなし</span>';
              thumbWrap.appendChild(ph);
            }

            if (item.resolution) {
              var resBadge = document.createElement('span');
              resBadge.className = 'image-res-badge';
              resBadge.textContent = item.resolution;
              thumbWrap.appendChild(resBadge);
            }

            var body = document.createElement('div');
            body.className = 'image-card-body';

            var a = document.createElement('a');
            var imgItemHref = safeHttpUrl(item.url);
            a.className = 'image-card-title';
            a.href = imgItemHref;
            if (imgItemHref !== '#') {
              a.target = '_blank';
              a.rel = 'noopener noreferrer';
            }
            a.textContent = item.title || item.url || '';

            var domRow = document.createElement('div');
            domRow.className = 'image-card-meta';

            var dom = document.createElement('span');
            dom.className = 'image-card-domain';
            dom.textContent = item.domain || (function () {
              try { return new URL(item.url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
            })();

            domRow.appendChild(dom);

            if (item.img_src) {
              var fullImgHref = safeHttpUrl(item.img_src);
              if (fullImgHref !== '#') {
                var fullLink = document.createElement('a');
                fullLink.className = 'image-full-link';
                fullLink.href = fullImgHref;
                fullLink.target = '_blank';
                fullLink.rel = 'noopener noreferrer';
                fullLink.title = '元画像を別タブで開く';
                fullLink.setAttribute('aria-label', '元画像を別タブで開く');
                fullLink.innerHTML = icon('externalLink');
                domRow.appendChild(fullLink);
              }
            }

            body.appendChild(a);
            body.appendChild(domRow);

            card.appendChild(thumbWrap);
            card.appendChild(body);
            grid.appendChild(card);
          });
          container.appendChild(grid);

          updateClassicPagination(page, items);
          return;
        }

        // Dedicated Video list mode
        if (activeCat === 'videos') {
          var vList = document.createElement('div');
          vList.className = 'video-results-list';
          items.forEach(function (item, idx) {
            var card = document.createElement('article');
            card.className = 'video-card';
            card.dataset.index = String(idx);

            var vItemHref = safeHttpUrl(item.url);
            var thumbWrap = document.createElement('a');
            thumbWrap.className = 'video-thumb-wrap';
            thumbWrap.href = vItemHref;
            if (vItemHref !== '#') {
              thumbWrap.target = '_blank';
              thumbWrap.rel = 'noopener noreferrer';
            }
            thumbWrap.title = item.title || '';

            var videoThumb = item.thumbnail || item.thumbnail_src || item.img_src;
            if (!videoThumb && item.url) {
              try {
                var parsedYt = new URL(item.url);
                var ytHost = (parsedYt.hostname || '').toLowerCase();
                var ytId = '';
                if (ytHost === 'youtu.be') {
                  ytId = (parsedYt.pathname || '').replace(/^\/+/, '').split('/')[0];
                } else if (ytHost === 'youtube.com' || ytHost === 'www.youtube.com' || ytHost === 'm.youtube.com') {
                  if (parsedYt.pathname === '/watch') ytId = parsedYt.searchParams.get('v') || '';
                  else if (parsedYt.pathname.indexOf('/shorts/') === 0) ytId = parsedYt.pathname.slice(8).split('/')[0];
                }
                if (/^[a-zA-Z0-9_-]{11}$/.test(ytId)) {
                  videoThumb = 'https://i.ytimg.com/vi/' + ytId + '/hqdefault.jpg';
                }
              } catch (e) {}
            }
            var safeVideoSrc = videoThumb ? safeImageUrl(videoThumb) : '';

            if (safeVideoSrc) {
              var img = document.createElement('img');
              img.className = 'video-thumb-img';
              img.src = safeVideoSrc;
              img.alt = item.title || '';
              img.loading = 'lazy';
              img.referrerPolicy = 'no-referrer';
              img.onerror = function () {
                this.hidden = true;
                if (!thumbWrap.querySelector('.video-thumb-placeholder')) {
                  var ph = document.createElement('div');
                  ph.className = 'video-thumb-placeholder';
                  ph.innerHTML = icon('play') + '<span>動画プレビュー</span>';
                  thumbWrap.appendChild(ph);
                }
              };
              thumbWrap.appendChild(img);
            } else {
              var ph = document.createElement('div');
              ph.className = 'video-thumb-placeholder';
              ph.innerHTML = icon('play') + '<span>動画</span>';
              thumbWrap.appendChild(ph);
            }

            var playOverlay = document.createElement('div');
            playOverlay.className = 'video-play-overlay';
            playOverlay.innerHTML = icon('play');
            thumbWrap.appendChild(playOverlay);

            if (item.length) {
              var durBadge = document.createElement('span');
              durBadge.className = 'video-duration-badge';
              durBadge.textContent = item.length;
              thumbWrap.appendChild(durBadge);
            }

            var contentDiv = document.createElement('div');
            contentDiv.className = 'video-card-content';

            var metaRow = document.createElement('div');
            metaRow.className = 'classic-meta-row';

            var urlSpan = document.createElement('span');
            urlSpan.className = 'classic-url-tag';
            var domain = item.domain || (function () {
              try { return new URL(item.url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
            })();
            if (domain) {
              urlSpan.appendChild(createFaviconElement(domain));
            }
            var dName = document.createElement('span');
            dName.textContent = domain || item.url;
            urlSpan.appendChild(dName);

            var badgeGroup = document.createElement('div');
            badgeGroup.className = 'card-badge-group';

            var engName = item.source || item.engine;
            if (engName) {
              var engPill = document.createElement('span');
              engPill.className = 'pill pill-accent';
              engPill.textContent = engName;
              badgeGroup.appendChild(engPill);
            }

            metaRow.appendChild(urlSpan);
            metaRow.appendChild(badgeGroup);
            contentDiv.appendChild(metaRow);

            var titleLink = document.createElement('a');
            titleLink.className = 'video-title-link';
            titleLink.href = vItemHref;
            if (vItemHref !== '#') {
              titleLink.target = '_blank';
              titleLink.rel = 'noopener noreferrer';
            }
            titleLink.textContent = item.title || item.url || '';
            contentDiv.appendChild(titleLink);

            if (item.content) {
              var descDiv = document.createElement('div');
              descDiv.className = 'video-snippet-text';
              descDiv.textContent = item.content;
              contentDiv.appendChild(descDiv);
            }

            var actRow = document.createElement('div');
            actRow.className = 'classic-actions-row';

            var watchBtn = document.createElement('a');
            watchBtn.className = 'btn btn-sm btn-primary';
            watchBtn.href = vItemHref;
            if (vItemHref !== '#') {
              watchBtn.target = '_blank';
              watchBtn.rel = 'noopener noreferrer';
            }
            watchBtn.setAttribute('aria-label', '動画を新しいタブで再生');
            watchBtn.innerHTML = icon('play') + '<span>動画を再生</span>';
            actRow.appendChild(watchBtn);

            var copyBtn = document.createElement('button');
            copyBtn.type = 'button';
            copyBtn.className = 'btn btn-sm';
            copyBtn.setAttribute('aria-label', '動画URLをコピー');
            copyBtn.setAttribute('data-action', 'copy-citation');
            copyBtn.innerHTML = icon('copy') + '<span>URLコピー</span>';
            copyBtn.addEventListener('click', function () {
              var citeText = formatMarkdownLink(item.title, item.url);
              copyWithFeedback(citeText, copyBtn, 'コピー済');
            });
            actRow.appendChild(copyBtn);

            contentDiv.appendChild(actRow);

            card.appendChild(thumbWrap);
            card.appendChild(contentDiv);
            vList.appendChild(card);
          });
          container.appendChild(vList);

          updateClassicPagination(page, items);
          return;
        }

        // Standard 1-column list
        items.forEach(function (item, idx) {
          var card = document.createElement('article');
          card.className = 'classic-card';
          card.dataset.index = String(idx);

          var metaRow = document.createElement('div');
          metaRow.className = 'classic-meta-row';

          var urlSpan = document.createElement('span');
          urlSpan.className = 'classic-url-tag';
          var domain = item.domain || (function () {
            try { return new URL(item.url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
          })();

          if (domain) {
            urlSpan.appendChild(createFaviconElement(domain));
          }
          var dName = document.createElement('span');
          dName.textContent = domain || item.url;
          urlSpan.appendChild(dName);

          var badgeGroup = document.createElement('div');
          badgeGroup.className = 'card-badge-group';

          var engName = item.source || item.engine;
          if (engName) {
            var engPill = document.createElement('span');
            engPill.className = 'pill pill-accent';
            engPill.textContent = engName;
            badgeGroup.appendChild(engPill);
          }

          metaRow.appendChild(urlSpan);
          metaRow.appendChild(badgeGroup);
          card.appendChild(metaRow);

          var cItemHref = safeHttpUrl(item.url);
          var titleLink = document.createElement('a');
          titleLink.className = 'classic-title-link';
          titleLink.href = cItemHref;
          if (cItemHref !== '#') {
            titleLink.target = '_blank';
            titleLink.rel = 'noopener noreferrer';
          }
          titleLink.textContent = item.title || item.url || '';
          card.appendChild(titleLink);

          var snippetDiv = document.createElement('div');
          snippetDiv.className = 'classic-snippet-text';
          snippetDiv.textContent = item.content || '(スニペットなし)';
          card.appendChild(snippetDiv);

          var actRow = document.createElement('div');
          actRow.className = 'classic-actions-row';

          var scrapeBtn = document.createElement('button');
          scrapeBtn.type = 'button';
          scrapeBtn.className = 'btn btn-sm';
          scrapeBtn.setAttribute('data-action', 'toggle-scrape');
          scrapeBtn.innerHTML = icon('fileText') + '<span>本文抽出</span>';
          var drawerId = 'classic-scrape-drawer-' + idx;
          scrapeBtn.setAttribute('aria-expanded', 'false');
          scrapeBtn.setAttribute('aria-controls', drawerId);
          if (cItemHref === '#') {
            scrapeBtn.disabled = true;
          }
          scrapeBtn.addEventListener('click', function () {
            if (cItemHref === '#') return;
            var ex = card.querySelector('.inline-scrape-drawer');
            if (ex && ex.dataset.loading === '1') {
              return;
            }
            if (ex && ex.dataset.failed !== '1') {
              var isHidden = ex.hidden;
              ex.hidden = !isHidden;
              scrapeBtn.setAttribute('aria-expanded', isHidden ? 'true' : 'false');
              return;
            }
            var d = ex || document.createElement('div');
            d.className = 'inline-scrape-drawer';
            d.id = drawerId;
            d.hidden = false;
            d.dataset.loading = '1';
            delete d.dataset.failed;
            d.innerHTML = '<span class="ui-spinner"></span> URL本文を抽出中...';
            if (!ex) card.appendChild(d);
            scrapeBtn.disabled = true;
            scrapeBtn.setAttribute('aria-expanded', 'true');
            var cInlineCtrl = new AbortController();
            activeInlineControllers.add(cInlineCtrl);
            fetchJson('/api/scrape_analyze?url=' + encodeURIComponent(cItemHref) + '&q=' + encodeURIComponent(query || ''), { signal: cInlineCtrl.signal })
              .then(function (res) {
                if (cInlineCtrl.signal.aborted || !d.isConnected) return;
                delete d.dataset.loading;
                scrapeBtn.disabled = false;
                if (res.error) {
                  d.dataset.failed = '1';
                  d.innerHTML = icon('alert') + ' 抽出エラー: ' + escapeHtml(res.error);
                } else {
                  d.textContent = res.content || '(本文なし)';
                }
              })
              .catch(function (e) {
                if (cInlineCtrl.signal.aborted || !d.isConnected) return;
                delete d.dataset.loading;
                scrapeBtn.disabled = false;
                d.dataset.failed = '1';
                var errInfo = formatFetchErrorInfo(e, '抽出エラー', '通信エラー');
                d.innerHTML = icon('alert') + ' ' + errInfo.heading + ': ' + escapeHtml(errInfo.message);
              })
              .finally(function () {
                activeInlineControllers.delete(cInlineCtrl);
              });
          });

          var copyBtn = document.createElement('button');
          copyBtn.type = 'button';
          copyBtn.className = 'btn btn-sm';
          copyBtn.setAttribute('aria-label', '引用をコピー');
          copyBtn.setAttribute('data-action', 'copy-citation');
          copyBtn.innerHTML = icon('copy') + '<span>引用コピー</span>';
          copyBtn.addEventListener('click', function () {
            var citeText = '### ' + formatMarkdownLink(item.title, item.url) + '\n> ' + (item.content || '').replace(/\n/g, '\n> ');
            copyWithFeedback(citeText, copyBtn, 'コピー済');
          });

          actRow.appendChild(scrapeBtn);
          actRow.appendChild(copyBtn);
          card.appendChild(actRow);

          container.appendChild(card);
        });

        // Pagination
        updateClassicPagination(page, items);
      }

      function runClassicSearch(query, page) {
        cancelPendingRequest();
        var urlSyncReplace = suppressUrlSync;
        var reqId = activeRequestId;
        currentAbortController = new AbortController();
        var signal = currentAbortController.signal;

        page = page || 1;
        state.classicPage = page;
        var cat = state.classicCategory || '';
        var tr = document.getElementById('classic-time-range').value || '';
        var count = document.getElementById('classic-count').value || '10';

        var container = document.getElementById('classic-results-container');
        var telPill = document.getElementById('classic-telemetry-pill');
        var ansContainer = document.getElementById('classic-answers-container');
        var pagBar = document.getElementById('classic-pagination-bar');
        if (telPill) telPill.hidden = true;
        if (ansContainer) ansContainer.innerHTML = '';
        if (pagBar) pagBar.hidden = true;
        activeRequestContainer = container;
        renderSkeletonCards(container, parseInt(count, 10) || 5);

        saveQueryHistory(query);
        closeSuggest();

        var params = new URLSearchParams({
          q: query,
          mode: 'classic',
          time_range: tr,
          count: count,
          page: String(page)
        });
        if (cat) {
          params.set('categories', cat);
        }

        fetchJson('/deep_search?' + params.toString(), { signal: signal })
          .then(function (res) {
            if (signal.aborted || reqId !== activeRequestId) return;
            container.setAttribute('aria-busy', 'false');
            var ansContainer = document.getElementById('classic-answers-container');
            var pagBar = document.getElementById('classic-pagination-bar');
            if (res.error && (!res.results || !res.results.length)) {
              if (telPill) telPill.hidden = true;
              if (ansContainer) ansContainer.innerHTML = '';
              if (pagBar) pagBar.hidden = true;
              container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' エラー</h2><p>' + escapeHtml(res.error) + '</p></div>';
              announceStatus('検索エラー: ' + String(res.error));
              if (state.mode === 'classic') updateUrlState(urlSyncReplace);
              return;
            }
            if (telPill) {
              telPill.hidden = false;
              var unrespHtml = '';
              if (res.unresponsive_engines && res.unresponsive_engines.length) {
                var unrespText = res.unresponsive_engines.map(function (u) {
                  return Array.isArray(u) ? (u[0] + (u[1] ? ' (' + u[1] + ')' : '')) : String(u);
                }).join(', ');
                unrespHtml = ' <span class="pill pill-amber" title="' + escapeHtml(unrespText) + '">一部エンジン停止: ' + escapeHtml(res.unresponsive_engines.length) + '件</span>';
              }
              telPill.innerHTML = '取得: ' + escapeHtml(res.results_count || 0) + '件 (' + escapeHtml(res.elapsed_ms || 0) + ' ms)' +
                (cat ? ' &middot; カテゴリー: ' + escapeHtml(cat) : '') +
                (tr ? ' &middot; 期間: ' + escapeHtml(tr) : '') +
                unrespHtml;
            }

            // Direct answers box
            if (ansContainer) {
              ansContainer.innerHTML = '';
              if (res.answers && res.answers.length) {
                res.answers.forEach(function (a) {
                  var ansText = '';
                  if (typeof a === 'string') {
                    ansText = a;
                  } else if (a && typeof a === 'object') {
                    ansText = a.answer || a.text || a.content || JSON.stringify(a);
                  } else {
                    ansText = String(a || '');
                  }
                  var abox = document.createElement('div');
                  abox.className = 'classic-answer-box';
                  abox.innerHTML = '<strong>ダイレクトアンサー:</strong><br>' + escapeHtml(ansText);
                  ansContainer.appendChild(abox);
                });
              }
            }

            renderClassicSearchResults(res.results || [], query, page, cat);
            announceStatus('Classic 検索完了: ' + (res.results_count || 0) + '件');
            if (state.mode === 'classic') updateUrlState(urlSyncReplace);
          })
          .catch(function (err) {
            if (signal.aborted || reqId !== activeRequestId) {
              if (activeRequestContainer !== container) {
                container.setAttribute('aria-busy', 'false');
                if (container.querySelector('.skeleton-card') && initialClassicEmptyHtml) {
                  container.innerHTML = initialClassicEmptyHtml;
                  bindSampleQueryChips();
                }
              }
              return;
            }
            container.setAttribute('aria-busy', 'false');
            if (telPill) telPill.hidden = true;
            var ansContainer = document.getElementById('classic-answers-container');
            if (ansContainer) ansContainer.innerHTML = '';
            var pagBar = document.getElementById('classic-pagination-bar');
            if (pagBar) pagBar.hidden = true;
            var errInfo = formatFetchErrorInfo(err, 'エラー', '通信エラー');
            container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' ' + errInfo.heading + '</h2><p>' + escapeHtml(errInfo.message) + '</p></div>';
            announceStatus(errInfo.heading + ': ' + errInfo.message);
            if (state.mode === 'classic') updateUrlState(urlSyncReplace);
          });
      }

      addListener('classic-prev-btn', 'click', function () {
        var prevBtn = document.getElementById('classic-prev-btn');
        if (prevBtn && prevBtn.disabled) return;
        if (state.classicPage > 1) {
          var qVal = document.getElementById('q').value.trim();
          if (qVal) {
            runClassicSearch(qVal, state.classicPage - 1);
            window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? 'auto' : 'smooth' });
          }
        }
      });
      addListener('classic-next-btn', 'click', function () {
        var nextBtn = document.getElementById('classic-next-btn');
        if (nextBtn && nextBtn.disabled) return;
        var qVal = document.getElementById('q').value.trim();
        if (qVal && state.classicPage < 100) {
          runClassicSearch(qVal, Math.min(100, state.classicPage + 1));
          window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? 'auto' : 'smooth' });
        }
      });
      var classicDeepBtn = document.getElementById('classic-deep-btn');
      if (classicDeepBtn) {
        classicDeepBtn.addEventListener('click', function () {
          var qVal = document.getElementById('q').value.trim();
          if (!qVal) {
            showToast('検索キーワードを入力してください');
            document.getElementById('q').focus();
            return;
          }
          setMode('deep');
          runUnifiedSearch(qVal);
        });
      }
      addListener('classic-time-range', 'change', function () {
        var qVal = document.getElementById('q').value.trim();
        if (qVal && state.mode === 'classic') runClassicSearch(qVal, 1);
      });
      addListener('classic-count', 'change', function () {
        var qVal = document.getElementById('q').value.trim();
        if (qVal && state.mode === 'classic') runClassicSearch(qVal, 1);
      });

      /* -------------------------------------------------------------
       * Scrape Mode Implementation
       * ------------------------------------------------------------- */
      function runScrapeMode(targetUrl) {
        cancelPendingRequest();
        var pendingTelBar = document.getElementById('telemetry-bar');
        if (pendingTelBar) pendingTelBar.classList.remove('visible');
        clearContextState();
        var urlSyncReplace = suppressUrlSync;
        var reqId = activeRequestId;
        currentAbortController = new AbortController();
        var signal = currentAbortController.signal;

        var maxLen = document.getElementById('opt-scrape-len').value || '8000';
        var focusQ = document.getElementById('opt-scrape-query').value.trim();
        var container = document.getElementById('results-container');
        activeRequestContainer = container;
        container.setAttribute('aria-busy', 'true');
        container.innerHTML = '<div class="empty-state"><h2><span class="ui-spinner"></span> URL 本文抽出中...</h2><p>' + escapeHtml(targetUrl) + '</p></div>';

        closeSuggest();

        var api = '/api/scrape_analyze?url=' + encodeURIComponent(targetUrl) + '&max_length=' + encodeURIComponent(maxLen);
        if (focusQ) api += '&q=' + encodeURIComponent(focusQ);
        var nextScrapeCurl = focusQ
          ? ('curl -sG "' + window.location.origin + '/api/scrape_analyze" --data-urlencode "url=' + escapeShellDoubleQuoted(targetUrl) + '" --data-urlencode "max_length=' + escapeShellDoubleQuoted(maxLen) + '" --data-urlencode "q=' + escapeShellDoubleQuoted(focusQ) + '"')
          : ('curl -sG "' + window.location.origin + '/scrape" --data-urlencode "url=' + escapeShellDoubleQuoted(targetUrl) + '" --data-urlencode "max_length=' + escapeShellDoubleQuoted(maxLen) + '"');

        fetchJson(api, { signal: signal })
          .then(function (res) {
            if (signal.aborted || reqId !== activeRequestId) return;
            container.setAttribute('aria-busy', 'false');
            var telBar = document.getElementById('telemetry-bar');
            if (res.error) {
              clearContextState();
              if (telBar) telBar.classList.remove('visible');
              container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' 抽出エラー</h2><p>' + escapeHtml(res.error) + '</p></div>';
              announceStatus('抽出エラー: ' + String(res.error));
              if (state.mode === 'deep') updateUrlState(urlSyncReplace);
              return;
            }
            state.markdown = res.markdown || res.content || '';
            state.prompt = res.rag_prompt || ('以下のWebページ抽出本文を根拠として要点を解説してください。\n\nURL: ' + targetUrl + '\n\n' + state.markdown);
            state.jsonStr = JSON.stringify(res, null, 2);
            state.curlStr = nextScrapeCurl;

            var badges = document.getElementById('telemetry-badges');
            if (telBar && state.mode === 'deep') telBar.classList.add('visible');
            if (badges) {
              badges.innerHTML =
                '<span class="pill pill-emerald">' + icon('check', 'ui-icon-sm') + ' 本文抽出完了 (' + escapeHtml(res.char_count || 0) + ' 文字)</span>' +
                '<span class="pill pill-accent">~' + escapeHtml(res.estimated_tokens || 0) + ' tokens</span>' +
                '<span class="pill">' + escapeHtml(res.elapsed_ms || 0) + ' ms</span>';
            }

            container.innerHTML = '';
            var card = document.createElement('article');
            card.className = 'result-card';
            var title = document.createElement('div');
            title.className = 'card-title';
            var a = document.createElement('a');
            var scrapeHref = safeHttpUrl(res.url);
            a.href = scrapeHref;
            if (scrapeHref !== '#') {
              a.target = '_blank';
              a.rel = 'noopener noreferrer';
            }
            a.textContent = res.url;
            title.appendChild(a);
            card.appendChild(title);

            if (res.highlights && res.highlights.length) {
              var hlHeader = document.createElement('div');
              hlHeader.className = 'hl-section-title';
              hlHeader.textContent = 'BM25 関連ハイライト (' + (res.query || '') + ')';
              card.appendChild(hlHeader);
              renderHighlights(card, res.highlights, '');
            }

            var pre = document.createElement('div');
            pre.className = 'scrape-result-content';
            pre.textContent = res.content || '';
            card.appendChild(pre);
            container.appendChild(card);
            announceStatus('URL 本文抽出完了: ' + (res.char_count || 0) + ' 文字');
            updateContextView();
            if (state.mode === 'deep') updateUrlState(urlSyncReplace);
          })
          .catch(function (err) {
            if (signal.aborted || reqId !== activeRequestId) {
              if (activeRequestContainer !== container) {
                container.setAttribute('aria-busy', 'false');
                if (initialResultsEmptyHtml) {
                  container.innerHTML = initialResultsEmptyHtml;
                  clearContextState();
                  var scrapeAbortTelBar = document.getElementById('telemetry-bar');
                  if (scrapeAbortTelBar) scrapeAbortTelBar.classList.remove('visible');
                  bindSampleQueryChips();
                }
              }
              return;
            }
            clearContextState();
            var telBar = document.getElementById('telemetry-bar');
            if (telBar) telBar.classList.remove('visible');
            container.setAttribute('aria-busy', 'false');
            var errInfo = formatFetchErrorInfo(err, '抽出エラー', '通信エラー');
            container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' ' + errInfo.heading + '</h2><p>' + escapeHtml(errInfo.message) + '</p></div>';
            announceStatus(errInfo.heading + ': ' + errInfo.message);
            if (state.mode === 'deep') updateUrlState(urlSyncReplace);
          });
      }

      /* -------------------------------------------------------------
       * Settings Dashboard Implementation
       * ------------------------------------------------------------- */
      function setUnsavedChanges(modified) {
        state.togglesModified = Boolean(modified);
        var bar = document.getElementById('unsaved-bar');
        if (bar) {
          bar.classList.toggle('show', state.togglesModified);
        }
        document.body.classList.toggle('has-unsaved', state.togglesModified);
      }

      function syncEngineDirtyState() {
        var isDirty = state.settingsEngines.some(function (e) {
          if (!e || typeof e !== 'object') return false;
          var origEn = (e._origEnabled !== undefined) ? !!e._origEnabled : !!e.default_enabled;
          return !!e.enabled !== origEn;
        });
        setUnsavedChanges(isDirty);
      }

      function effectiveEngineStatus(e) {
        if (!e.enabled) return 'disabled';
        if (e._origStatus === 'suspended' && (e.suspend_remaining_sec || 0) > 0) return 'suspended';
        return 'online';
      }

      var engineSettingsGeneration = 0;
      var engineMutationInFlight = false;
      var engineSearchDebounceTimer = null;
      var generalPrefsGen = 0;

      function setEngineMutationControlsDisabled(disabled) {
        engineMutationInFlight = Boolean(disabled);
        document.querySelectorAll(
          '#settings-view input[type="checkbox"], #engine-search-input, #settings-engine-cat-chips button, ' +
          '#btn-enable-all-cat, #btn-disable-all-cat, #btn-reset-engines-def, ' +
          '#btn-save-settings-engines, #btn-save-unsaved, #btn-discard-unsaved, .engine-item-card button'
        ).forEach(function (el) {
          el.disabled = engineMutationInFlight || el.dataset.pinging === '1';
        });
      }

      function setGeneralPrefsControlsDisabled(disabled) {
        var savePrefsBtn = document.getElementById('btn-save-general-prefs');
        var resetPrefsBtn = document.getElementById('btn-reset-general-prefs');
        if (savePrefsBtn) savePrefsBtn.disabled = Boolean(disabled);
        if (resetPrefsBtn) resetPrefsBtn.disabled = Boolean(disabled);
      }

      window.addEventListener('beforeunload', function (e) {
        if (state.togglesModified) {
          e.preventDefault();
          e.returnValue = '未保存の設定変更があります。ページを離れますか？';
          return e.returnValue;
        }
      });

      addListener('btn-discard-unsaved', 'click', function () {
        if (engineMutationInFlight) return;
        engineSettingsGeneration += 1;
        var capturedGen = engineSettingsGeneration;
        setEngineMutationControlsDisabled(true);
        Promise.resolve(loadSettingsDashboard(true, capturedGen))
          .then(function (ok) {
            if (engineSettingsGeneration !== capturedGen || ok === 'aborted') return;
            if (ok !== false) {
              setUnsavedChanges(false);
              showToast('変更を破棄しました');
            } else {
              showToast('設定の再読み込みに失敗したため破棄を中止しました', true);
            }
          })
          .finally(function () {
            setEngineMutationControlsDisabled(false);
          });
      });

      addListener('btn-save-unsaved', 'click', function () {
        var saveEngBtn = document.getElementById('btn-save-settings-engines');
        if (saveEngBtn) saveEngBtn.click();
      });

      function renderSettingsEngineCards() {
        var grid = document.getElementById('settings-engines-grid');
        grid.innerHTML = '';

        var filter = (state.settingsSearch || '').toLowerCase().trim();
        var cat = state.settingsCurrentCat || '';

        var list = state.settingsEngines.filter(function (e) {
          if (!e || typeof e !== 'object') return false;
          var engName = (e.name != null ? String(e.name) : '').toLowerCase();
          var engCats = Array.isArray(e.categories)
            ? e.categories.filter(function (c) { return typeof c === 'string'; })
            : [];
          var engBang = (e.shortcut != null ? String(e.shortcut) : '').toLowerCase();
          if (cat && engCats.indexOf(cat) === -1) return false;
          if (filter) {
            var matchName = engName.indexOf(filter) !== -1;
            var matchCat = engCats.some(function (c) { return c.toLowerCase().indexOf(filter) !== -1; });
            var matchBang = engBang.indexOf(filter) !== -1;
            if (!matchName && !matchCat && !matchBang) return false;
          }
          return true;
        });

        if (!list.length) {
          grid.innerHTML = '<div class="grid-msg text-muted">該当する検索エンジンがありません</div>';
          return;
        }

        var frag = document.createDocumentFragment();
        list.forEach(function (e) {
          var engName = e.name != null ? String(e.name) : '';
          var engCats = Array.isArray(e.categories)
            ? e.categories.filter(function (x) { return typeof x === 'string' && x; })
            : [];
          var engShortcut = e.shortcut != null ? String(e.shortcut) : '';

          var c = document.createElement('div');
          c.className = 'engine-item-card';

          var top = document.createElement('div');
          top.className = 'engine-item-header';

          var title = document.createElement('div');
          title.className = 'engine-item-title';

          var dot = document.createElement('span');
          function applyDotVisual() {
            dot.className = 'engine-status-dot ' + (
              e.status === 'suspended' ? 'dot-suspended' : (e.enabled ? 'dot-online' : 'dot-disabled')
            );
            if (e.status === 'suspended') {
              dot.title = '一時停止 / レート制限中 (' + (e.suspend_remaining_sec || 0) + 's 残り)' + (e.suspend_reason ? ' — ' + e.suspend_reason : '');
            } else if (e.enabled) {
              dot.title = '稼働中';
            } else {
              dot.title = '無効';
            }
          }
          applyDotVisual();

          var nameSpan = document.createElement('span');
          nameSpan.textContent = engName;

          title.appendChild(dot);
          title.appendChild(nameSpan);

          if (engShortcut) {
            var bang = document.createElement('span');
            bang.className = 'pill pill-bang';
            bang.textContent = '!' + engShortcut;
            title.appendChild(bang);
          }

          // Toggle switch
          var swLabel = document.createElement('label');
          swLabel.className = 'switch-label';
          var chk = document.createElement('input');
          chk.type = 'checkbox';
          chk.checked = !!e.enabled;
          chk.disabled = engineMutationInFlight;
          chk.setAttribute('aria-label', (engName || '検索エンジン') + ' の有効化/無効化');
          chk.addEventListener('change', function () {
            if (engineMutationInFlight) {
              chk.checked = !!e.enabled;
              return;
            }
            engineSettingsGeneration += 1;
            e.enabled = chk.checked;
            e.status = effectiveEngineStatus(e);
            applyDotVisual();
            syncEngineDirtyState();
            updateOverviewStats();
          });
          var sld = document.createElement('span');
          sld.className = 'switch-slider';
          swLabel.appendChild(chk);
          swLabel.appendChild(sld);

          top.appendChild(title);
          top.appendChild(swLabel);
          c.appendChild(top);

          // Meta info row with Ping test
          var meta = document.createElement('div');
          meta.className = 'engine-item-meta';

          engCats.forEach(function (catName) {
            var cp = document.createElement('span');
            cp.className = 'pill';
            cp.textContent = catName;
            meta.appendChild(cp);
          });

          var latPill = document.createElement('span');
          latPill.className = 'pill';
          latPill.textContent = (typeof e.latency_ms === 'number' && isFinite(e.latency_ms) && e.latency_ms > 0) ? (e.latency_ms + ' ms') : '-- ms';
          meta.appendChild(latPill);

          if (typeof e.reliability === 'number' && isFinite(e.reliability)) {
            var relPill = document.createElement('span');
            relPill.className = 'pill ' + (e.reliability >= 90 ? 'pill-emerald' : 'pill-amber');
            relPill.textContent = '信頼性 ' + e.reliability + '%';
            meta.appendChild(relPill);
          }

          // Individual Engine Test (Ping) button
          var testBtn = document.createElement('button');
          testBtn.type = 'button';
          testBtn.className = 'btn btn-sm btn-push-end';
          testBtn.disabled = engineMutationInFlight;
          testBtn.textContent = 'テスト';
          testBtn.addEventListener('click', function () {
            if (engineMutationInFlight || testBtn.dataset.pinging === '1') return;
            testBtn.dataset.pinging = '1';
            testBtn.disabled = true;
            testBtn.innerHTML = '<span class="ui-spinner"></span>';
            var t0 = performance.now();
            var pingCtrl = new AbortController();
            activePingControllers.add(pingCtrl);
            fetchJson('/deep_search?q=test&count=1&engines=' + encodeURIComponent(engName) + '&mode=classic&no_fallback=1', { signal: pingCtrl.signal })
              .then(function (res) {
                if (pingCtrl.signal.aborted || !testBtn.isConnected) return;
                var elapsed = Math.round(performance.now() - t0);
                if (res.results && res.results.length) {
                  e.latency_ms = elapsed;
                  latPill.textContent = elapsed + ' ms';
                  latPill.className = 'pill pill-emerald';
                  showToast(engName + ': 疎通成功 (' + elapsed + 'ms)');
                } else {
                  showToast(engName + ': 応答なし / 0件', true);
                }
              })
              .catch(function (err) {
                if (pingCtrl.signal.aborted || !testBtn.isConnected) return;
                showToast(engName + ': ' + (err && err.message ? err.message : '通信エラー'), true);
              })
              .finally(function () {
                delete testBtn.dataset.pinging;
                testBtn.disabled = engineMutationInFlight;
                testBtn.textContent = 'テスト';
                activePingControllers.delete(pingCtrl);
              });
          });
          meta.appendChild(testBtn);

          c.appendChild(meta);
          frag.appendChild(c);
        });
        grid.appendChild(frag);
      }

      function updateOverviewStats() {
        var active = state.settingsEngines.filter(function (e) { return e && e.enabled; }).length;
        var suspended = state.settingsEngines.filter(function (e) { return e && e.status === 'suspended'; }).length;
        document.getElementById('stat-active-engines').textContent = active + ' / ' + state.settingsEngines.length;
        document.getElementById('stat-suspended-engines').textContent = String(suspended);
      }

      function loadSettingsDashboard(forceReload, expectedGen) {
        var grid = document.getElementById('settings-engines-grid');
        if (state.settingsEngines.length && !forceReload) {
          renderSettingsEngineCards();
          return Promise.resolve(true);
        }

        cancelPingRequests();
        if (settingsLoadController) {
          try { settingsLoadController.abort(); } catch (e) {}
        }
        settingsLoadController = new AbortController();
        var loadSignal = settingsLoadController.signal;

        grid.innerHTML = '<div class="grid-msg"><span class="ui-spinner"></span> エンジン稼働状況を取得中...</div>';

        return fetchJson('/api/settings/engines', { signal: loadSignal })
          .then(function (res) {
            if (loadSignal.aborted) return 'aborted';
            if (expectedGen !== undefined && engineSettingsGeneration !== expectedGen) return false;
            if (!res || res.success === false) throw new Error((res && res.error) || 'Failed to load engines');
            state.settingsEngines = (Array.isArray(res.engines) ? res.engines : [])
              .filter(function (eng) { return eng && typeof eng === 'object'; })
              .map(function (eng) {
                eng._origEnabled = !!eng.enabled;
                eng._origStatus = eng.status || (eng.enabled ? 'online' : 'disabled');
                return eng;
              });
            if (!safeGetStorage('sxng_pref_safesearch', null) && res.safesearch !== undefined && res.safesearch !== null && document.getElementById('pref-safesearch')) {
              setSelectValue('pref-safesearch', String(res.safesearch), '1');
            }
            if (!safeGetStorage('sxng_pref_autocomplete', null) && res.autocomplete !== undefined && res.autocomplete !== null && document.getElementById('pref-autocomplete')) {
              var rawAc = String(res.autocomplete).trim().toLowerCase();
              var normAc = rawAc === '' ? 'off' : rawAc;
              var acSel = document.getElementById('pref-autocomplete');
              ensureAutocompleteOption(acSel, normAc);
              setSelectValue('pref-autocomplete', normAc, 'duckduckgo');
            }

            var totalStr = (typeof res.total_engines === 'number' && isFinite(res.total_engines)) ? String(res.total_engines) : '--';
            var activeStr = (typeof res.active_engines === 'number' && isFinite(res.active_engines)) ? String(res.active_engines) : '--';
            var suspStr = (typeof res.suspended_engines === 'number' && isFinite(res.suspended_engines)) ? String(res.suspended_engines) : '0';
            var latStr = (typeof res.avg_latency_ms === 'number' && isFinite(res.avg_latency_ms)) ? (res.avg_latency_ms + ' ms') : '-- ms';
            var relStr = (typeof res.avg_reliability === 'number' && isFinite(res.avg_reliability)) ? (res.avg_reliability + '%') : '--%';
            document.getElementById('stat-active-engines').textContent = activeStr + ' / ' + totalStr;
            document.getElementById('stat-suspended-engines').textContent = suspStr;
            document.getElementById('stat-avg-latency').textContent = latStr;
            document.getElementById('stat-avg-reliability').textContent = relStr;

            // Render category chips (preserving state.settingsCurrentCat if still present)
            var catsList = Array.isArray(res.categories)
              ? res.categories.filter(function (c) { return typeof c === 'string' && c; })
              : [];
            if (state.settingsCurrentCat && catsList.indexOf(state.settingsCurrentCat) === -1) {
              state.settingsCurrentCat = '';
            }
            var chipsContainer = document.getElementById('settings-engine-cat-chips');
            chipsContainer.innerHTML = '';
            var allBtn = document.createElement('button');
            allBtn.type = 'button';
            allBtn.disabled = engineMutationInFlight;
            var allActive = !state.settingsCurrentCat;
            allBtn.className = 'cat-btn' + (allActive ? ' active' : '');
            allBtn.setAttribute('aria-pressed', allActive ? 'true' : 'false');
            allBtn.textContent = 'すべて (' + (res.total_engines != null ? res.total_engines : state.settingsEngines.length) + ')';
            allBtn.addEventListener('click', function () {
              if (engineMutationInFlight) return;
              chipsContainer.querySelectorAll('.cat-btn').forEach(function (b) {
                b.classList.remove('active');
                b.setAttribute('aria-pressed', 'false');
              });
              allBtn.classList.add('active');
              allBtn.setAttribute('aria-pressed', 'true');
              state.settingsCurrentCat = '';
              renderSettingsEngineCards();
            });
            chipsContainer.appendChild(allBtn);

            catsList.forEach(function (cat) {
              var count = state.settingsEngines.filter(function (e) {
                return Array.isArray(e.categories) && e.categories.indexOf(cat) !== -1;
              }).length;
              var b = document.createElement('button');
              b.type = 'button';
              b.disabled = engineMutationInFlight;
              var isCatActive = state.settingsCurrentCat === cat;
              b.className = 'cat-btn' + (isCatActive ? ' active' : '');
              b.setAttribute('aria-pressed', isCatActive ? 'true' : 'false');
              b.textContent = cat + ' (' + count + ')';
              b.addEventListener('click', function () {
                if (engineMutationInFlight) return;
                chipsContainer.querySelectorAll('.cat-btn').forEach(function (btn) {
                  btn.classList.remove('active');
                  btn.setAttribute('aria-pressed', 'false');
                });
                b.classList.add('active');
                b.setAttribute('aria-pressed', 'true');
                state.settingsCurrentCat = cat;
                renderSettingsEngineCards();
              });
              chipsContainer.appendChild(b);
            });

            renderSettingsEngineCards();
            return true;
          })
          .catch(function (err) {
            if (loadSignal.aborted) return 'aborted';
            if (expectedGen !== undefined && engineSettingsGeneration !== expectedGen) return false;
            var msg = (err && err.message) ? err.message : String(err || 'Unknown error');
            grid.innerHTML = '<div class="grid-msg text-danger">' + icon('alert') + ' エンジン設定の取得に失敗しました: ' + escapeHtml(msg) + '</div>';
            return false;
          });
      }

      function selectSettingsSubtab(name) {
        var engBtn = document.getElementById('subtab-engines-btn');
        var genBtn = document.getElementById('subtab-general-btn');
        var engSec = document.getElementById('section-settings-engines');
        var genSec = document.getElementById('section-settings-general');
        if (name === 'engines') {
          engBtn.classList.add('active');
          engBtn.setAttribute('aria-selected', 'true');
          engBtn.setAttribute('tabindex', '0');
          genBtn.classList.remove('active');
          genBtn.setAttribute('aria-selected', 'false');
          genBtn.setAttribute('tabindex', '-1');
          engSec.hidden = false;
          genSec.hidden = true;
        } else if (name === 'general') {
          genBtn.classList.add('active');
          genBtn.setAttribute('aria-selected', 'true');
          genBtn.setAttribute('tabindex', '0');
          engBtn.classList.remove('active');
          engBtn.setAttribute('aria-selected', 'false');
          engBtn.setAttribute('tabindex', '-1');
          engSec.hidden = true;
          genSec.hidden = false;
        }
      }

      addListener('subtab-engines-btn', 'click', function () {
        selectSettingsSubtab('engines');
      });
      addListener('subtab-general-btn', 'click', function () {
        selectSettingsSubtab('general');
      });

      var subtabBtns = [document.getElementById('subtab-engines-btn'), document.getElementById('subtab-general-btn')].filter(Boolean);
      subtabBtns.forEach(function (btn, idx) {
        btn.addEventListener('keydown', function (e) {
          var next = null;
          if (e.key === 'ArrowRight' || e.key === 'ArrowDown') next = subtabBtns[(idx + 1) % subtabBtns.length];
          else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') next = subtabBtns[(idx - 1 + subtabBtns.length) % subtabBtns.length];
          else if (e.key === 'Home') next = subtabBtns[0];
          else if (e.key === 'End') next = subtabBtns[subtabBtns.length - 1];
          if (next) {
            e.preventDefault();
            next.focus();
            selectSettingsSubtab(next.getAttribute('data-subtab'));
          }
        });
      });

      addListener('engine-search-input', 'input', function () {
        if (engineMutationInFlight) return;
        state.settingsSearch = this.value;
        if (engineSearchDebounceTimer) clearTimeout(engineSearchDebounceTimer);
        engineSearchDebounceTimer = setTimeout(function () {
          engineSearchDebounceTimer = null;
          renderSettingsEngineCards();
        }, 120);
      });

      addListener('btn-enable-all-cat', 'click', function () {
        if (engineMutationInFlight) return;
        engineSettingsGeneration += 1;
        var cat = state.settingsCurrentCat;
        state.settingsEngines.forEach(function (e) {
          if (!e || typeof e !== 'object') return;
          if (!cat || (Array.isArray(e.categories) && e.categories.indexOf(cat) !== -1)) {
            e.enabled = true;
            e.status = effectiveEngineStatus(e);
          }
        });
        updateOverviewStats();
        renderSettingsEngineCards();
        syncEngineDirtyState();
        showToast('カテゴリー内をすべて有効化しました');
      });

      addListener('btn-disable-all-cat', 'click', function () {
        if (engineMutationInFlight) return;
        engineSettingsGeneration += 1;
        var cat = state.settingsCurrentCat;
        state.settingsEngines.forEach(function (e) {
          if (!e || typeof e !== 'object') return;
          if (!cat || (Array.isArray(e.categories) && e.categories.indexOf(cat) !== -1)) {
            e.enabled = false;
            e.status = 'disabled';
          }
        });
        updateOverviewStats();
        renderSettingsEngineCards();
        syncEngineDirtyState();
        showToast('カテゴリー内をすべて無効化しました');
      });

      addListener('btn-reset-engines-def', 'click', function () {
        if (engineMutationInFlight) return;
        engineSettingsGeneration += 1;
        state.settingsEngines.forEach(function (e) {
          if (!e || typeof e !== 'object') return;
          e.enabled = !!e.default_enabled;
          e.status = effectiveEngineStatus(e);
        });
        updateOverviewStats();
        renderSettingsEngineCards();
        syncEngineDirtyState();
        showToast('デフォルト構成を復元しました');
      });

      addListener('btn-save-settings-engines', 'click', function () {
        var saveBtn = document.getElementById('btn-save-settings-engines');
        if (engineMutationInFlight || (saveBtn && saveBtn.disabled)) return;
        var disabled = [];
        var enabled = [];
        var submittedEnabled = {};
        state.settingsEngines.forEach(function (e) {
          if (!e || typeof e !== 'object') return;
          var isEn = !!e.enabled;
          var defEn = !!e.default_enabled;
          var origEn = (e._origEnabled !== undefined) ? !!e._origEnabled : defEn;
          if (isEn !== defEn || isEn !== origEn) {
            submittedEnabled[e.name] = isEn;
            if (isEn) enabled.push(e.name);
            else disabled.push(e.name);
          }
        });

        if (!enabled.length && !disabled.length) {
          setUnsavedChanges(false);
          showToast('変更はありません');
          return;
        }

        var unsavedSaveBtn = document.getElementById('btn-save-unsaved');
        var unsavedDiscardBtn = document.getElementById('btn-discard-unsaved');
        var capturedGen = ++engineSettingsGeneration;
        setEngineMutationControlsDisabled(true);
        if (saveBtn) saveBtn.disabled = true;
        if (unsavedSaveBtn) unsavedSaveBtn.disabled = true;
        if (unsavedDiscardBtn) unsavedDiscardBtn.disabled = true;
        postSettingsJsonWithTimeout({ disabled_engines: disabled, enabled_engines: enabled })
          .then(function (res) {
            if (!res || res.success === false || res.synced_settings_yml === false) {
              throw new Error((res && res.error) || 'Failed to persist settings.yml');
            }
            if (engineSettingsGeneration !== capturedGen) return;
            state.settingsEngines.forEach(function (e) {
              if (e && Object.prototype.hasOwnProperty.call(submittedEnabled, e.name)) {
                e._origEnabled = submittedEnabled[e.name];
              }
            });
            showToast('検索エンジン構成を保存しました');
            // Clear the dirty flag only after a confirmed save and only if no
            // newer local edit occurred while the POST was in flight.
            setUnsavedChanges(false);
          })
          .catch(function (err) {
            showToast('保存に失敗しました' + (err && err.message ? ': ' + err.message : ''), true);
          })
          .finally(function () {
            setEngineMutationControlsDisabled(false);
            if (saveBtn) saveBtn.disabled = false;
            if (unsavedSaveBtn) unsavedSaveBtn.disabled = false;
            if (unsavedDiscardBtn) unsavedDiscardBtn.disabled = false;
          });
      });

      function applySearchPreferenceControls(countVal, tokVal) {
        if (countVal) {
          setSelectValue('pref-default-count', countVal);
          setSelectValue('opt-count', countVal);
          setSelectValue('classic-count', countVal);
        }
        if (tokVal) {
          setSelectValue('pref-default-tokens', tokVal);
          setSelectValue('opt-tokens', tokVal);
          state.maxTokens = parseInt(tokVal, 10) || 3000;
          if (state.markdown || state.prompt || state.jsonStr || state.curlStr) {
            updateContextView();
          }
        }
      }

      function ensureAutocompleteOption(selectEl, value) {
        if (!selectEl || !value) return;
        var normVal = String(value).trim().toLowerCase();
        if (normVal === 'off' || !/^[a-z0-9_-]{1,32}$/.test(normVal)) return;
        var hasOpt = Array.prototype.some.call(selectEl.options, function (opt) { return opt.value === normVal; });
        if (!hasOpt) {
          var dynOpt = document.createElement('option');
          dynOpt.value = normVal;
          dynOpt.textContent = normVal;
          selectEl.appendChild(dynOpt);
        }
      }

      function postSettingsJsonWithTimeout(payload, timeoutMs) {
        var ms = (typeof timeoutMs === 'number' && timeoutMs > 0) ? timeoutMs : 20000;
        var ctrl = new AbortController();
        var timedOut = false;
        var timer = setTimeout(function () {
          timedOut = true;
          try { ctrl.abort(); } catch (e) {}
        }, ms);
        return fetch('/api/settings/engines', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: ctrl.signal
        })
          .then(parseJsonResponse)
          .catch(function (err) {
            if (timedOut) {
              throw new Error('リクエストがタイムアウトしました');
            }
            throw err;
          })
          .finally(function () {
            clearTimeout(timer);
          });
      }

      function loadGeneralPreferences() {
        var mode = safeGetStorage('sxng_pref_mode', null);
        var ss = safeGetStorage('sxng_pref_safesearch', null);
        var count = safeGetStorage('sxng_pref_count', null);
        var tok = safeGetStorage('sxng_pref_tokens', null);
        var ac = safeGetStorage('sxng_pref_autocomplete', null);

        if (mode) setSelectValue('pref-default-mode', mode);
        if (ss) setSelectValue('pref-safesearch', ss);
        applySearchPreferenceControls(count, tok);
        if (ac) {
          var normSavedAc = String(ac).trim().toLowerCase() || 'off';
          ensureAutocompleteOption(document.getElementById('pref-autocomplete'), normSavedAc);
          setSelectValue('pref-autocomplete', normSavedAc);
        }
      }
      loadGeneralPreferences();

      addListener('btn-save-general-prefs', 'click', function () {
        var savePrefsBtn = document.getElementById('btn-save-general-prefs');
        if (savePrefsBtn && savePrefsBtn.disabled) return;
        var mode = document.getElementById('pref-default-mode') ? document.getElementById('pref-default-mode').value : 'deep';
        var ss = document.getElementById('pref-safesearch') ? document.getElementById('pref-safesearch').value : '1';
        var count = document.getElementById('pref-default-count') ? document.getElementById('pref-default-count').value : '10';
        var tok = document.getElementById('pref-default-tokens') ? document.getElementById('pref-default-tokens').value : '3000';
        var ac = document.getElementById('pref-autocomplete') ? document.getElementById('pref-autocomplete').value : 'duckduckgo';

        var capturedPrefsGen = ++generalPrefsGen;
        setGeneralPrefsControlsDisabled(true);
        postSettingsJsonWithTimeout({ safesearch: ss, default_mode: mode, autocomplete: ac })
          .then(function (res) {
            if (!res || res.success === false || res.synced_settings_yml === false) {
              throw new Error((res && res.error) || 'Failed to persist preferences');
            }
            if (generalPrefsGen !== capturedPrefsGen) return;
          })
          .then(function () {
            if (generalPrefsGen !== capturedPrefsGen) return;
            var ok = safeSetStorage('sxng_pref_mode', mode)
              & safeSetStorage('sxng_pref_safesearch', ss)
              & safeSetStorage('sxng_pref_count', count)
              & safeSetStorage('sxng_pref_tokens', tok)
              & safeSetStorage('sxng_pref_autocomplete', ac);
            state.maxTokens = parseInt(tok, 10) || 3000;
            applySearchPreferenceControls(count, tok);
            if (!ok) {
              showToast('サーバーに保存しましたがブラウザ記憶域の保存に失敗しました', true);
            } else {
              showToast('一般設定を保存しました');
            }
          })
          .catch(function (err) {
            if (generalPrefsGen !== capturedPrefsGen) return;
            showToast('一般設定の保存に失敗しました' + (err && err.message ? ': ' + err.message : ''), true);
          })
          .finally(function () {
            if (generalPrefsGen === capturedPrefsGen) {
              setGeneralPrefsControlsDisabled(false);
            }
          });
      });

      addListener('btn-reset-general-prefs', 'click', function () {
        var resetPrefsBtn = document.getElementById('btn-reset-general-prefs');
        if (resetPrefsBtn && resetPrefsBtn.disabled) return;
        var capturedPrefsGen = ++generalPrefsGen;
        setGeneralPrefsControlsDisabled(true);
        postSettingsJsonWithTimeout({ reset_preferences: true })
          .then(function (res) {
            if (!res || res.success === false || res.synced_settings_yml === false) {
              throw new Error((res && res.error) || 'Failed to reset preferences');
            }
            if (generalPrefsGen !== capturedPrefsGen) return;
            var defSs = (res && res.safesearch != null) ? String(res.safesearch) : '1';
            var defAc = (res && res.autocomplete !== undefined && res.autocomplete !== null) ? String(res.autocomplete).trim().toLowerCase() : 'duckduckgo';
            if (defAc === '') defAc = 'off';
            if (document.getElementById('pref-default-mode')) document.getElementById('pref-default-mode').value = 'deep';
            if (document.getElementById('pref-safesearch')) setSelectValue('pref-safesearch', defSs, '1');
            applySearchPreferenceControls('10', '3000');
            if (document.getElementById('pref-autocomplete')) {
              ensureAutocompleteOption(document.getElementById('pref-autocomplete'), defAc);
              setSelectValue('pref-autocomplete', defAc, 'duckduckgo');
            }
            safeRemoveStorage('sxng_pref_mode');
            safeRemoveStorage('sxng_pref_safesearch');
            safeRemoveStorage('sxng_pref_count');
            safeRemoveStorage('sxng_pref_tokens');
            safeRemoveStorage('sxng_pref_autocomplete');
            showToast('初期設定を復元しました');
          })
          .catch(function () {
            if (generalPrefsGen !== capturedPrefsGen) return;
            showToast('初期設定の復元に失敗しました', true);
          })
          .finally(function () {
            if (generalPrefsGen === capturedPrefsGen) {
              setGeneralPrefsControlsDisabled(false);
            }
          });
      });

      /* -------------------------------------------------------------
       * Agent & MCP Hub Implementation
       * ------------------------------------------------------------- */
      function loadAgentHub() {
        var container = document.getElementById('hub-cards-container');
        if (container.dataset.loaded === '1') return;
        if (agentHubLoadController) {
          try { agentHubLoadController.abort(); } catch (e) {}
        }
        agentHubLoadController = new AbortController();
        var hubSignal = agentHubLoadController.signal;
        container.innerHTML = '<div class="empty-state"><h2><span class="ui-spinner"></span> 連携情報を取得中...</h2></div>';

        fetchJson('/api/ai_info', { signal: hubSignal })
          .then(function (info) {
            if (hubSignal.aborted) return;
            if (!info || typeof info !== 'object' || !info.snippets || typeof info.snippets !== 'object' || !Object.keys(info.snippets).length) {
              throw new Error('Invalid AI info response');
            }
            var snippets = info.snippets;
            container.dataset.loaded = '1';
            container.innerHTML = '';
            var items = [
              {
                title: 'GenAI Retrieval API (/api/retrieval)',
                desc: 'GenAIモデル・自律エージェント向けの構造化グラウンディングAPI (schema_version: 1.0)。根拠パッセージ・検証メタデータ・BM25スコアを返します。',
                code: (snippets.curl_retrieval || '') + '\n\n# PowerShell:\n' + (snippets.pwsh_retrieval || '')
              },
              {
                title: 'HTTP Deep Search API (/deep_search)',
                desc: '1回のHTTPリクエストで検索・並列スクレイピング・BM25ハイライト抽出を実行し、MarkdownまたはJSONを返します。',
                code: (snippets.curl_deep_md || '') + '\n\n# PowerShell:\n' + (snippets.pwsh_deep || '')
              },
              {
                title: 'Tavily 互換 API (/tavily/search, /extract, /crawl, /map)',
                desc: 'LangChain, LlamaIndex, Dify, CrewAI 等から接続先URLを差し替えるだけでそのまま利用できます。',
                code: snippets.tavily_curl || ''
              },
              {
                title: 'Exa 互換 API (/exa/search, /contents, /findSimilar, /answer)',
                desc: 'Exaクライアント互換の検索・類似ページ探索・引用付き回答APIを提供します。',
                code: snippets.exa_curl || ''
              },
              {
                title: 'Claude Code (統合 MCP 登録コマンド)',
                desc: 'ターミナルで1行実行するだけで、web_search / web_extract / web_crawl / find_similar を追加します。Streamable HTTP: ' + (snippets.mcp_http || '/mcp'),
                code: snippets.claude_code || ''
              },
              {
                title: 'Cursor / Windsurf / Claude Desktop (mcp.json)',
                desc: '.cursor/mcp.json 等に貼り付けるだけでローカルMCPサーバーとして連携できます。',
                code: snippets.cursor_mcp || ''
              },
              {
                title: 'OpenCode (opencode.json)',
                desc: 'プロジェクトルートの opencode.json に設定してネイティブ検索ツールとして利用できます。',
                code: snippets.opencode_json || ''
              },
              {
                title: 'ターミナル CLI (searxng_cli.py)',
                desc: 'MCP非対応のエージェント（Codex CLI, Aider等）やスクリプトから直接ワンパス深層検索を実行できます。',
                code: snippets.cli_deep || ''
              }
            ];
            items.forEach(function (it) {
              var card = document.createElement('div');
              card.className = 'hub-card';
              var h3 = document.createElement('h3');
              var span = document.createElement('span');
              span.textContent = it.title;
              var copyBtn = document.createElement('button');
              copyBtn.type = 'button';
              copyBtn.className = 'btn btn-sm';
              copyBtn.setAttribute('aria-label', it.title + ' の設定コードをコピー');
              copyBtn.innerHTML = icon('copy') + '<span>コピー</span>';
              copyBtn.addEventListener('click', function () {
                copyWithFeedback(it.code, copyBtn, 'コピー済');
              });
              h3.appendChild(span);
              h3.appendChild(copyBtn);

              var p = document.createElement('p');
              p.textContent = it.desc;

              var pre = document.createElement('pre');
              pre.className = 'hub-pre';
              pre.textContent = it.code;

              card.appendChild(h3);
              card.appendChild(p);
              card.appendChild(pre);
              container.appendChild(card);
            });
          })
          .catch(function (err) {
            if (hubSignal.aborted) return;
            var msg = (err && err.message) ? err.message : String(err || 'Unknown error');
            container.innerHTML = '<div class="empty-state"><p class="text-danger">' + icon('alert') + ' エラー: ' + escapeHtml(msg) + '</p></div>';
          });
      }

      function executeCurrentAction() {
        var qVal = document.getElementById('q').value.trim();
        if (!qVal) {
          showToast('検索キーワードまたはURLを入力してください');
          document.getElementById('q').focus();
          return;
        }

        closeSuggest();

        if (isUrlText(qVal)) {
          if (state.mode !== 'deep') {
            setMode('deep', true);
          }
          syncInputOptionsVisibility();
          runScrapeMode(qVal);
        } else if (state.mode === 'classic') {
          syncInputOptionsVisibility();
          runClassicSearch(qVal, 1);
        } else {
          syncInputOptionsVisibility();
          runUnifiedSearch(qVal);
        }
      }

      addListener('ws-form', 'submit', function (e) {
        e.preventDefault();
        executeCurrentAction();
      });

      /* -------------------------------------------------------------
       * Keyboard Navigation & Global Shortcuts (j/k, c, s, Alt+1..4)
       * ------------------------------------------------------------- */
      function updateShortcutsToggleUi() {
        var btn = document.getElementById('shortcuts-toggle-btn');
        if (!btn) return;
        btn.setAttribute('aria-pressed', shortcutsEnabled ? 'true' : 'false');
        btn.textContent = shortcutsEnabled ? 'ショートカット: ON' : 'ショートカット: OFF';
      }
      shortcutsEnabled = safeGetStorage('sxng_pref_shortcuts', 'on') !== 'off';
      updateShortcutsToggleUi();
      addListener('shortcuts-toggle-btn', 'click', function () {
        shortcutsEnabled = !shortcutsEnabled;
        safeSetStorage('sxng_pref_shortcuts', shortcutsEnabled ? 'on' : 'off');
        updateShortcutsToggleUi();
        showToast(shortcutsEnabled ? 'ショートカット (j/k/c/s) を有効にしました' : 'ショートカット (j/k/c/s) を無効にしました');
      });

      document.addEventListener('keydown', function (e) {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === 'Escape') {
          closeSuggest();
          cancelInlineRequests();
          var toast = document.getElementById('toast-notice');
          if (toast && toast.classList.contains('show')) {
            toast.classList.remove('show');
          }
          document.querySelectorAll('.inline-scrape-drawer').forEach(function (d) {
            d.hidden = true;
          });
          document.querySelectorAll('button[aria-expanded="true"]').forEach(function (b) {
            b.setAttribute('aria-expanded', 'false');
          });
          return;
        }

        var active = document.activeElement;
        var qInput = document.getElementById('q');
        var isEditing = active && (['INPUT', 'TEXTAREA', 'SELECT'].indexOf(active.tagName) !== -1 || active.isContentEditable);

        // Alt + 1..4 Mode Switching
        if (e.altKey && !e.ctrlKey && !e.metaKey) {
          if (e.key === '1') { e.preventDefault(); setMode('deep'); return; }
          if (e.key === '2') { e.preventDefault(); setMode('classic'); return; }
          if (e.key === '3') { e.preventDefault(); setMode('agent'); return; }
          if (e.key === '4') { e.preventDefault(); setMode('settings'); return; }
        }

        if ((e.key === '/' && active !== qInput && !isEditing) ||
            ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k')) {
          e.preventDefault();
          if (state.mode === 'agent' || state.mode === 'settings') {
            setMode('deep');
          }
          qInput.focus();
          qInput.select();
          return;
        }

        if (e.ctrlKey || e.metaKey || e.altKey) return;

        // Power user j/k card navigation when not editing and single-key shortcuts are enabled
        if (shortcutsEnabled && !isEditing && (state.mode === 'deep' || state.mode === 'classic')) {
          var containerId = (state.mode === 'deep') ? 'results-container' : 'classic-results-container';
          var cards = Array.prototype.slice.call(document.querySelectorAll('#' + containerId + ' article'));
          if (!cards.length) return;

          function activateCard(targetIdx) {
            state.selectedCardIndex = targetIdx;
            cards.forEach(function (c, idx) {
              var isSel = (idx === state.selectedCardIndex);
              c.classList.toggle('selected-card', isSel);
              if (isSel) c.setAttribute('aria-current', 'true');
              else c.removeAttribute('aria-current');
            });
            var targetCard = cards[state.selectedCardIndex];
            if (targetCard) {
              targetCard.setAttribute('tabindex', '-1');
              targetCard.focus({ preventScroll: true });
              targetCard.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'nearest' });
            }
          }

          if (e.key === 'j') {
            e.preventDefault();
            activateCard(Math.min(cards.length - 1, state.selectedCardIndex + 1));
          } else if (e.key === 'k') {
            e.preventDefault();
            activateCard(Math.max(0, state.selectedCardIndex - 1));
          } else if (e.key === 'c' && state.selectedCardIndex >= 0 && state.selectedCardIndex < cards.length) {
            e.preventDefault();
            var copyBtn = cards[state.selectedCardIndex].querySelector('button[data-action="copy-citation"], button[aria-label*="コピー"]');
            if (copyBtn) copyBtn.click();
          } else if (e.key === 's' && state.selectedCardIndex >= 0 && state.selectedCardIndex < cards.length) {
            e.preventDefault();
            var scrapeBtn = cards[state.selectedCardIndex].querySelector('button[data-action="toggle-scrape"], button[aria-controls*="scrape-drawer"]');
            if (scrapeBtn) scrapeBtn.click();
          } else if (e.key === 'Enter' && state.selectedCardIndex >= 0 && state.selectedCardIndex < cards.length && active === cards[state.selectedCardIndex]) {
            var link = cards[state.selectedCardIndex].querySelector('a');
            var rawHref = link ? link.getAttribute('href') : '';
            if (link && rawHref && rawHref !== '#') window.open(link.href, '_blank', 'noopener,noreferrer');
          }
        }
      });

      // Parse initial URL parameters and reconcile with saved user preferences
      var urlParams = new URLSearchParams(window.location.search);
      var rawInitMode = (urlParams.get('mode') || '').trim().toLowerCase();
      var rawInitDepth = (urlParams.get('depth') || '').trim().toLowerCase();

      var savedMode = safeGetStorage('sxng_pref_mode', null);
      if (savedMode && ['deep', 'classic', 'balanced'].indexOf(savedMode) !== -1) {
        setSelectValue('pref-default-mode', savedMode, 'deep');
      }
      var savedCount = safeGetStorage('sxng_pref_count', null);
      var savedTok = safeGetStorage('sxng_pref_tokens', null);
      applySearchPreferenceControls(savedCount, savedTok);

      var initDepth = ['advanced', 'code', 'basic', 'fast', 'balanced'].indexOf(rawInitDepth) !== -1 ? rawInitDepth : '';
      var rawInitCat = (urlParams.get('category') || urlParams.get('categories') || '').trim();
      var initCat = rawInitCat.toLowerCase() === 'general' ? '' : rawInitCat;
      var initTimeRange = urlParams.get('time_range');
      var initPage = Math.min(100, Math.max(1, parseInt(urlParams.get('page') || urlParams.get('pageno'), 10) || 1));
      var initQ = urlParams.get('q') || urlParams.get('url');
      var initSite = urlParams.get('site');
      var initCount = urlParams.get('count') || urlParams.get('max_results');
      var initTokens = urlParams.get('tokens') || urlParams.get('max_tokens');

      if (initSite && document.getElementById('opt-site')) {
        document.getElementById('opt-site').value = initSite;
      }
      if (initCount) {
        setSelectValue('opt-count', initCount);
        setSelectValue('classic-count', initCount);
      }
      if (initTokens) {
        setSelectValue('opt-tokens', initTokens);
      }
      var initTokEl = document.getElementById('opt-tokens');
      state.maxTokens = initTokEl ? (parseInt(initTokEl.value, 10) || 3000) : 3000;
      if (initDepth) {
        setSelectValue('opt-depth', initDepth, 'advanced');
      }
      if (initTimeRange && ['day', 'week', 'month', 'year'].indexOf(initTimeRange) !== -1) {
        setSelectValue('classic-time-range', initTimeRange, '');
      }
      if (initCat) {
        state.classicCategory = initCat;
        document.querySelectorAll('#classic-cat-chips .cat-btn').forEach(function (b) {
          var isCurrent = (b.dataset.cat === initCat);
          b.classList.toggle('active', isCurrent);
          b.setAttribute('aria-pressed', isCurrent ? 'true' : 'false');
        });
      }
      if (initPage > 1) {
        state.classicPage = initPage;
      }
      var effectiveInitMode = rawInitMode;
      if (!effectiveInitMode && savedMode && ['deep', 'classic', 'balanced'].indexOf(savedMode) !== -1) {
        effectiveInitMode = savedMode;
      }
      if (effectiveInitMode === 'balanced') {
        if (!initDepth) {
          setSelectValue('opt-depth', 'balanced', 'advanced');
        }
        setMode('deep', true);
      } else if (effectiveInitMode && ['deep', 'classic', 'agent', 'settings'].indexOf(effectiveInitMode) !== -1) {
        setMode(effectiveInitMode, true);
      }
      updateContextView();
      if (initQ && initQ.trim()) {
        document.getElementById('q').value = initQ;
        syncInputOptionsVisibility();
        if (state.mode === 'deep' || state.mode === 'classic') {
          suppressUrlSync = true;
          try {
            if (!isUrlText(initQ.trim()) && state.mode === 'classic' && initPage > 1) {
              runClassicSearch(initQ.trim(), initPage);
            } else {
              executeCurrentAction();
            }
          } finally {
            suppressUrlSync = false;
          }
        }
      }
    })();
