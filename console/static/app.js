/* 跨租户迁移控制台 · 前端
   页面 1：账号与自检    页面 2：源端目录与勾选
   原生 JS，无框架、无构建。所有来自服务端的字符串都过 esc() 再插入 DOM。 */
(function () {
  'use strict';

  var TOKEN_KEY = 'wiki-console-token';
  var token = '';
  var state = null;
  var pollTimer = null;
  var view = 'accounts';

  // 目录页状态：只存「用户意图」，事实全部来自 /api/tree
  var tree = {
    payload: null,
    flat: {},
    collapsed: {},
    filters: { status: '', q: '', type: '', trashed: false },
    qTimer: null,
    loading: false,
    busy: false
  };

  // ---------- 基础 ----------

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  function shortId(s) {
    s = String(s || '');
    if (s.length <= 14) return s;
    return s.slice(0, 8) + '…' + s.slice(-4);
  }

  function readToken() {
    var meta = $('meta[name="console-token"]');
    var injected = meta ? (meta.getAttribute('content') || '').trim() : '';
    if (injected) {
      try { sessionStorage.setItem(TOKEN_KEY, injected); } catch (e) {}
      return injected;
    }
    var url = new URLSearchParams(location.search).get('t');
    if (url) {
      try { sessionStorage.setItem(TOKEN_KEY, url); } catch (e) {}
      // 从地址栏抹掉，避免留在浏览器历史与截图里；之后靠 sessionStorage
      try { history.replaceState(null, '', location.pathname); } catch (e) {}
      return url;
    }
    try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; }
  }

  function api(path, opts) {
    opts = opts || {};
    var headers = { 'X-Console-Token': token };
    var init = { method: opts.method || 'GET', headers: headers };
    if (opts.body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    return fetch(path, init).then(function (res) {
      return res.text().then(function (txt) {
        var data;
        try { data = JSON.parse(txt); } catch (e) { data = { ok: false, error: '响应不是 JSON：' + txt.slice(0, 200) }; }
        if (!res.ok || data.ok === false) {
          var err = new Error(data.error || ('HTTP ' + res.status));
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  function toast(msg, kind) {
    var wrap = $('#toasts');
    var el = document.createElement('div');
    el.className = 'toast ' + (kind || '');
    el.textContent = msg;
    wrap.appendChild(el);
    setTimeout(function () {
      el.style.transition = 'opacity .25s';
      el.style.opacity = '0';
      setTimeout(function () { el.remove(); }, 260);
    }, kind === 'err' ? 7000 : 3800);
  }

  function busy(btn, on) {
    if (!btn) return;
    if (on) { btn.dataset.label = btn.textContent; btn.textContent = '处理中…'; btn.disabled = true; }
    else { btn.textContent = btn.dataset.label || btn.textContent; btn.disabled = false; }
  }

  // ---------- 弹层 ----------

  function openModal(title, bodyHTML, footHTML, wide) {
    $('#modal-title').textContent = title;
    $('#modal-body').innerHTML = bodyHTML;
    $('#modal-foot').innerHTML = footHTML || '';
    $('#modal').className = 'modal' + (wide ? ' wide' : '');
    $('#modal-mask').hidden = false;
  }

  function closeModal() {
    $('#modal-mask').hidden = true;
    $('#modal-body').innerHTML = '';
    $('#modal-foot').innerHTML = '';
    $('#modal').className = 'modal';
    stopPoll();
  }

  function stopPoll() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  // ---------- 视图切换 ----------

  function switchView(v) {
    view = (v === 'tree' || v === 'run' || v === 'runs') ? v : 'accounts';
    $('#view-accounts').hidden = view !== 'accounts';
    $('#view-tree').hidden = view !== 'tree';
    $('#view-run').hidden = view !== 'run';
    $('#view-runs').hidden = view !== 'runs';
    $$('#tabs .tab').forEach(function (t) {
      t.classList.toggle('active', t.dataset.view === view);
    });
    try { sessionStorage.setItem('wiki-console-view', view); } catch (e) {}
    // 顺手同步到地址栏，方便直接分享「打开就是目录页」的链接
    try { history.replaceState(null, '', location.pathname + location.search + '#' + view); } catch (e) {}
    if (view === 'tree') loadTree(true);
    if (view === 'run') enterRun();
    if (view === 'runs') loadRuns();
  }

  // ---------- 页面 1 渲染 ----------

  function renderEnv(st) {
    var cli = st.cli || {};
    var html = '';
    if (cli.ok) {
      html += '<span class="pill ok">lark-cli ' + esc(cli.version || '已就绪') + '</span>';
    } else {
      html += '<span class="pill err" title="' + esc(cli.error || '') + '">lark-cli 不可用</span>';
    }
    if (st.profile_error) {
      html += '<span class="pill warn" title="' + esc(st.profile_error) + '">读取账号列表异常</span>';
    }
    if (st.demo) {
      html += '<span class="pill warn" title="事实文件来自 state/demo">演示数据</span>';
    }
    $('#env').innerHTML = html;
    $('#acc-path').textContent = '账号映射：' + (st.acc_path || '');
  }

  function scopeLine(a) {
    var r = a.scope_report;
    if (!r) {
      return '<span class="muted">登录后自动检查权限</span>';
    }
    if (r.err) {
      return '<span class="tag warn">检查失败</span> <span class="muted">' + esc(r.err) + '</span>';
    }
    var pct = r.total ? Math.round(r.granted * 100 / r.total) : 0;
    var cls = r.missing_fatal && r.missing_fatal.length ? (pct >= 85 ? 'partial' : 'bad') : '';
    var out = '<div class="scope-line">'
      + '<div class="bar ' + cls + '"><i style="width:' + pct + '%"></i></div>'
      + '<span>' + r.granted + '/' + r.total + ' 就绪</span>';
    if (r.missing_fatal && r.missing_fatal.length) {
      out += '<span class="tag miss">缺 ' + r.missing_fatal.length + ' 项必需</span>';
    } else {
      out += '<span class="tag ok">齐全</span>';
    }
    out += '<button class="btn sm ghost" data-action="show-scopes" data-profile="' + esc(a.profile) + '">明细</button>';
    if (r.missing_fatal && r.missing_fatal.length) {
      out += '<button class="btn sm" data-action="login-missing" data-profile="' + esc(a.profile) + '">补齐</button>';
    }
    out += '</div>';
    return out;
  }

  function cardHTML(a) {
    var roleAttr = a.role ? ' data-role="' + esc(a.role) + '"' : '';
    var cls = 'card' + (a.exists ? '' : ' ghost');
    var h = '<div class="' + cls + '"' + roleAttr + ' data-profile="' + esc(a.profile) + '">';

    h += '<div class="card-top"><div class="card-title">';
    h += '<span class="role">' + esc(a.role_label) + '</span>';
    h += '<span class="name" title="' + esc(a.profile) + '">' + esc(a.display_name) + '</span>';
    h += '</div><div class="card-actions">';
    if (a.exists) {
      if (a.logged_in) {
        h += '<button class="btn sm" data-action="login" data-profile="' + esc(a.profile) + '">重新登录</button>';
        h += '<button class="btn sm ghost" data-action="logout" data-profile="' + esc(a.profile) + '">登出</button>';
      } else {
        h += '<button class="btn sm primary" data-action="login" data-profile="' + esc(a.profile) + '">扫码登录</button>';
      }
    }
    h += '<button class="btn sm danger" data-action="remove-account" data-profile="' + esc(a.profile) + '">移除</button>';
    h += '</div></div>';

    h += '<dl class="kv">';
    h += '<dt>App ID</dt><dd class="mono" title="' + esc(a.app_id) + '">' + esc(shortId(a.app_id)) + '</dd>';
    h += '<dt>品牌</dt><dd>' + esc(a.brand || '—') + '</dd>';

    h += '<dt>登录</dt><dd>';
    if (!a.exists) {
      h += '<span class="state off"><i class="dot"></i>lark-cli 里没有这个 profile</span>';
    } else if (a.logged_in) {
      h += '<span class="state on"><i class="dot"></i>' + esc(a.user_name || '已授权') + ' · token 有效</span>';
    } else {
      h += '<span class="state off"><i class="dot"></i>未登录（' + esc(a.token_status || 'unknown') + '）</span>';
    }
    h += '</dd>';

    h += '<dt>权限</dt><dd>' + scopeLine(a) + '</dd>';

    h += '<dt>Space</dt><dd><input class="inline" data-field="space_id" data-profile="' + esc(a.profile) + '"'
       + ' value="' + esc(a.space_id) + '" placeholder="知识库 ID"></dd>';
    h += '<dt>域名</dt><dd><input class="inline" data-field="domain" data-profile="' + esc(a.profile) + '"'
       + ' value="' + esc(a.domain) + '" placeholder="xxx.feishu.cn"></dd>';

    if (a.role === 'target') {
      h += '<dt>源端 ID</dt><dd class="inline-row">'
         + '<input class="inline" data-field="target_member_id" data-profile="' + esc(a.profile) + '"'
         + ' value="' + esc(a.target_member_id) + '" placeholder="目标用户在源租户视角的 open_id">'
         + '<button class="btn sm ghost" data-action="probe" data-profile="' + esc(a.profile) + '">探测</button>'
         + '</dd>';
    }

    h += '</dl></div>';
    return h;
  }

  function renderCards(st) {
    var list = st.accounts || [];
    if (!list.length) { $('#cards').innerHTML = ''; return; }
    $('#cards').innerHTML = list.map(cardHTML).join('');
  }

  function renderOrphans(st) {
    var el = $('#orphans');
    var list = st.orphans || [];
    if (!list.length) { el.hidden = true; el.innerHTML = ''; return; }
    el.hidden = false;
    var h = '<span><strong>' + list.length + ' 个 profile 未纳入控制台</strong></span>';
    h += '<span class="muted">在命令行建过、这里看不见的账号：</span>';
    list.forEach(function (o) {
      h += '<span class="pill">' + esc(shortId(o.profile))
         + (o.logged_in ? ' · ' + esc(o.user_name || '已登录') : ' · 未登录')
         + ' <button class="btn sm" data-action="adopt" data-profile="' + esc(o.profile) + '">纳入</button></span>';
    });
    el.innerHTML = h;
  }

  // ---------- 页面 1 加载 ----------

  function load() {
    return api('/api/state').then(function (st) {
      state = st;
      renderEnv(st);
      renderCards(st);
      renderOrphans(st);
      $('#content').hidden = false;
      $('#blocked').hidden = true;
      return st;
    }).catch(function (e) {
      if (e.data && /令牌/.test(e.data.error || '')) {
        $('#content').hidden = true;
        $('#blocked').hidden = false;
      } else {
        toast(e.message, 'err');
      }
      throw e;
    });
  }

  function createAccount(btn) {
    var appId = $('#f-app-id').value.trim();
    var secret = $('#f-secret').value;
    var hint = $('#add-hint');
    hint.className = 'hint';
    hint.textContent = '';

    if (!appId) { hint.className = 'hint err'; hint.textContent = '请填 App ID'; return; }
    if (!secret) { hint.className = 'hint err'; hint.textContent = '请填 App Secret'; return; }

    busy(btn, true);
    api('/api/accounts', {
      method: 'POST',
      body: {
        app_id: appId,
        secret: secret,
        display_name: $('#f-name').value.trim(),
        role: $('#f-role').value,
        space_id: $('#f-space').value.trim(),
        domain: $('#f-domain').value.trim(),
        brand: 'feishu'
      }
    }).then(function (r) {
      // 立刻清空内存里的 secret 输入框
      $('#f-secret').value = '';
      $('#f-app-id').value = '';
      $('#f-name').value = '';
      hint.className = 'hint ok';
      hint.textContent = r.message || '已写入';
      toast('账号已就绪，下一步扫码登录', 'ok');
      return load();
    }).catch(function (e) {
      hint.className = 'hint err';
      hint.textContent = (e.data && e.data.stage ? '[' + e.data.stage + '] ' : '') + e.message;
    }).then(function () { busy(btn, false); });
  }

  // ---------- 登录 ----------

  function startLogin(profile, onlyMissing) {
    var path = '/api/accounts/' + encodeURIComponent(profile) + (onlyMissing ? '/login-missing' : '/login');
    return api(path, { method: 'POST' }).then(function (r) {
      if (r.nothing_missing) { toast(r.message, 'ok'); return; }
      showLogin(profile, r);
    }).catch(function (e) {
      toast('发起登录失败：' + e.message, 'err');
    });
  }

  function showLogin(profile, r) {
    var body = '<div class="qr-wrap">';
    if (r.qr_data_url) {
      body += '<div class="qr-box"><img alt="授权二维码" src="' + r.qr_data_url + '"></div>';
    } else {
      body += '<div class="qr-box"><div class="ph">二维码生成失败<br>请复制下面的链接在浏览器打开</div></div>';
    }
    body += '<div class="url-box">'
         + '<input id="verify-url" readonly value="' + esc(r.verification_url) + '">'
         + '<button class="btn" data-action="copy-url">复制</button>'
         + '</div>';
    body += '<div class="login-status" id="login-status"><span class="spinner"></span>等待扫码授权…</div>';
    body += '<div class="countdown" id="countdown"></div>';
    if (r.warning) {
      body += '<div class="hint err" style="text-align:center">' + esc(r.warning) + '</div>';
    }
    body += '<div class="muted" style="text-align:center">用目标账号的手机飞书扫码，或打开链接授权。授权后本页会自动刷新。</div>';
    body += '</div>';

    openModal('登录 · ' + profile, body,
      '<button class="btn ghost" data-action="close-modal">取消</button>');

    var deadline = Date.now() + (r.expires_in || 600) * 1000;
    var cd = $('#countdown');
    var tick = setInterval(function () {
      var left = Math.max(0, deadline - Date.now());
      if (cd) cd.textContent = '剩余 ' + fmtClock(left);
      if (left <= 0) clearInterval(tick);
    }, 1000);
    if (cd) cd.textContent = '剩余 ' + fmtClock((r.expires_in || 600) * 1000);

    stopPoll();
    pollTimer = setInterval(function () { pollLogin(profile, tick); }, 2000);
  }

  function fmtClock(ms) {
    var s = Math.floor(ms / 1000);
    var m = Math.floor(s / 60);
    var ss = s % 60;
    return m + ':' + (ss < 10 ? '0' : '') + ss;
  }

  function pollLogin(profile, tick) {
    api('/api/accounts/' + encodeURIComponent(profile) + '/login-status')
      .then(function (s) {
        var el = $('#login-status');
        if (!el) { stopPoll(); return; }
        if (s.status === 'authorized') {
          stopPoll();
          if (tick) clearInterval(tick);
          el.innerHTML = '<span class="tag ok">已授权</span> <span class="muted">正在刷新账号状态…</span>';
          setTimeout(function () {
            closeModal();
            toast('登录成功', 'ok');
            load().catch(function () {});
          }, 700);
        } else if (s.status === 'expired' || s.status === 'denied' || s.status === 'error') {
          stopPoll();
          if (tick) clearInterval(tick);
          el.innerHTML = '<span class="tag miss">' + esc(s.status === 'expired' ? '二维码已过期' : s.status === 'denied' ? '授权被拒绝' : '登录失败')
            + '</span> <span class="muted">' + esc(s.error || '') + '</span>';
        }
      })
      .catch(function (e) {
        var el = $('#login-status');
        if (el) el.innerHTML = '<span class="tag miss">状态查询失败</span> <span class="muted">' + esc(e.message) + '</span>';
        stopPoll();
      });
  }

  function showScopes(profile) {
    var acc = (state.accounts || []).filter(function (a) { return a.profile === profile; })[0];
    if (!acc || !acc.scope_report) { toast('还没有权限数据，请先登录', 'err'); return; }
    var r = acc.scope_report;

    if (r.err) {
      openModal('权限 · ' + acc.display_name, '<p class="hint err">' + esc(r.err) + '</p>',
        '<button class="btn" data-action="close-modal">关闭</button>');
      return;
    }

    var h = '<table class="scopes"><thead><tr><th>能力</th><th>所需 scope（任一即可）</th><th>结果</th></tr></thead><tbody>';
    r.rows.forEach(function (row) {
      var cls = row.ok ? '' : ' class="miss"';
      h += '<tr' + cls + '>';
      h += '<td class="cap">' + esc(row.capability);
      if (row.side) h += '<span class="side-note">' + (row.side === 'source' ? '仅源端' : '仅目标端') + '</span>';
      if (!row.fatal) h += '<span class="side-note">非致命</span>';
      h += '</td>';
      h += '<td class="sc">' + row.scopes.map(esc).join('<br>') + '</td>';
      h += '<td>' + (row.ok ? '<span class="tag ok">已授权</span>'
                            : '<span class="tag ' + (row.fatal ? 'miss' : 'warn') + '">缺失</span>') + '</td>';
      h += '</tr>';
    });
    h += '</tbody></table>';
    h += '<p class="hint" style="margin-top:12px">'
       + '判定口径：粗粒度 scope（如 <code>drive:drive</code>）覆盖细粒度，候选里任一命中即算就绪。</p>';

    var foot = '<button class="btn ghost" data-action="close-modal">关闭</button>';
    if (r.missing_fatal && r.missing_fatal.length) {
      foot = '<button class="btn primary" data-action="login-missing" data-profile="' + esc(profile)
           + '">重新扫码补齐 ' + r.missing_fatal.length + ' 项</button>' + foot;
    }
    openModal('权限 · ' + acc.display_name + '（' + r.granted + '/' + r.total + '）', h, foot);
  }

  function probe(profile) {
    var tgt = (state.accounts || []).filter(function (a) { return a.profile === profile; })[0];
    var sources = (state.accounts || []).filter(function (a) { return a.role === 'source'; });
    if (!sources.length) { toast('请先添加并指定一个「源租户」账号', 'err'); return; }
    var src = sources[0];
    if (!src.space_id) { toast('请先填源端账号的 Space ID', 'err'); return; }

    openModal('探测目标用户在源租户的 open_id',
      '<div class="login-status"><span class="spinner"></span>正在读取源端空间成员…</div>', '');

    api('/api/probe-member-id', {
      method: 'POST',
      body: { source_profile: src.profile, target_profile: profile, source_space: src.space_id }
    }).then(function (r) {
      if (r.member_id) {
        var h = '<p style="margin-bottom:12px">' + esc(r.message) + '</p>';
        h += '<div class="url-box"><input readonly value="' + esc(r.member_id) + '">'
           + '<button class="btn primary" data-action="save-member" data-profile="' + esc(profile)
           + '" data-member="' + esc(r.member_id) + '">填入</button></div>';
        openModal('探测结果', h, '<button class="btn ghost" data-action="close-modal">关闭</button>');
        return;
      }
      var list = r.candidates || [];
      var h2 = '<p class="hint" style="margin-bottom:10px">' + esc(r.message) + '</p>';
      if (list.length) {
        h2 += '<table class="scopes"><thead><tr><th>名称</th><th>member_id</th><th>类型</th><th></th></tr></thead><tbody>';
        list.forEach(function (c) {
          h2 += '<tr><td>' + esc(c.name || '—') + '</td>'
              + '<td class="sc">' + esc(shortId(c.member_id)) + '</td>'
              + '<td>' + (c.is_external ? '<span class="tag warn">外部</span>' : '<span class="tag dim">内部</span>') + '</td>'
              + '<td><button class="btn sm" data-action="save-member" data-profile="' + esc(profile)
              + '" data-member="' + esc(c.member_id) + '">选这个</button></td></tr>';
        });
        h2 += '</tbody></table>';
      }
      h2 += '<p class="hint" style="margin-top:10px">也可以手动填写 open_id（ou_ 开头）。'
          + '需要先把这个目标账号加为源知识库的成员，否则协作者方案走不通。</p>';
      openModal('选择成员', h2, '<button class="btn ghost" data-action="close-modal">关闭</button>');
    }).catch(function (e) {
      var hint = e.data && e.data.hint ? '<p class="hint">' + esc(e.data.hint) + '</p>' : '';
      openModal('探测失败', '<p class="hint err">' + esc(e.message) + '</p>' + hint,
        '<button class="btn ghost" data-action="close-modal">关闭</button>');
    });
  }

  // ============================================================
  // 页面 2 · 目录
  // ============================================================

  var TYPE_LABEL = {
    docx: 'docx', sheet: 'sheet', bitable: 'bitable', file: 'file',
    slides: 'slides', mindnote: 'mindnote', doc: 'doc'
  };

  function fmtTime(v) {
    var n = Number(v);
    if (!v || !isFinite(n) || n <= 0) return '—';
    var d = new Date(n * 1000);
    var p = function (x) { return (x < 10 ? '0' : '') + x; };
    return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }

  function treeQuery() {
    var f = tree.filters;
    var qs = [];
    if (f.status) qs.push('status=' + encodeURIComponent(f.status));
    if (f.q) qs.push('q=' + encodeURIComponent(f.q));
    if (f.type) qs.push('type=' + encodeURIComponent(f.type));
    if (f.trashed) qs.push('trashed=1');
    return qs.length ? '?' + qs.join('&') : '';
  }

  function indexFlat(nodes) {
    tree.flat = {};
    (function walk(list) {
      list.forEach(function (n) {
        tree.flat[n.token] = n;
        walk(n.children || []);
      });
    })(nodes || []);
  }

  function loadTree(force) {
    if (tree.loading) return Promise.resolve();
    if (tree.payload && !force) return Promise.resolve();
    tree.loading = true;
    var body = $('#tree-body');
    if (body && !tree.payload) body.innerHTML = '<div class="tree-loading"><span class="spinner"></span> 读取源端目录…</div>';

    return api('/api/tree' + treeQuery()).then(function (p) {
      tree.payload = p;
      indexFlat(p.tree);
      renderTree();
    }).catch(function (e) {
      toast('读取目录失败：' + e.message, 'err');
      if (body) body.innerHTML = '<div class="tree-empty">读取失败：' + esc(e.message) + '</div>';
    }).then(function () { tree.loading = false; });
  }

  function chipHTML(key, label, count, active, staticChip) {
    return '<button class="chip' + (active ? ' on' : '') + (staticChip ? ' static' : '') + '"'
      + (staticChip ? '' : ' data-action="tree-filter" data-status="' + esc(key) + '"')
      + '>' + (label ? '<span>' + esc(label) + '</span>' : '')
      + '<b>' + count + '</b></button>';
  }

  function renderStats() {
    var p = tree.payload;
    var s = p.summary || {};
    var f = tree.filters;
    // 墓碑默认不显示，所以「共」不能把它算进去，否则 30 与列出的 29 对不上
    var visibleTotal = (s.total || 0) - (f.trashed ? 0 : (s.trashed || 0));
    var filtered = !!(f.status || f.q || f.type);
    var h = chipHTML('', '共', visibleTotal, !f.status);
    h += chipHTML('actionable', '待处理', s.actionable || 0, f.status === 'actionable');
    h += chipHTML('synced', '已同步', s.synced || 0, f.status === 'synced');
    h += chipHTML('stale', '源端有更新', s.stale || 0, f.status === 'stale');
    h += chipHTML('pending', '未同步', s.pending || 0, f.status === 'pending');
    h += chipHTML('failed', '失败', s.failed || 0, f.status === 'failed');
    h += chipHTML('skipped', '已跳过', s.skipped || 0, f.status === 'skipped');
    if (s.trashed) h += chipHTML('trashed', '已删除', s.trashed, f.status === 'trashed');
    if (filtered && p.matched !== undefined) {
      h += '<span class="muted">筛选命中 ' + p.matched + ' 个'
         + (f.status !== 'trashed' && !f.trashed ? '（不含已删除）' : '') + '</span>';
    }
    $('#tree-stats').innerHTML = h;
  }

  function renderTypes() {
    var sel = $('#tree-type');
    var types = (tree.payload && tree.payload.types) || {};
    var cur = tree.filters.type;
    var h = '<option value="">全部类型</option>';
    Object.keys(types).forEach(function (t) {
      h += '<option value="' + esc(t) + '">' + esc(TYPE_LABEL[t] || t) + '（' + types[t] + '）</option>';
    });
    sel.innerHTML = h;
    sel.value = cur;
  }

  function statusHTML(n) {
    return '<span class="st ' + esc(n.status) + '"><i class="dot"></i>' + esc(n.status_label || n.status) + '</span>';
  }

  function rowHTML(n) {
    var hasKids = (n.children || []).length > 0;
    var collapsed = !!tree.collapsed[n.token];
    var cls = 'tree-row' + (hasKids ? ' dir' : '') + (n.selected ? ' sel' : '')
      + (n.status === 'skipped' || n.status === 'trashed' ? ' dim' : '');

    // 缩进做在整行上（连勾选框一起右移），父子关系才一眼看得出；
    // 只缩进名字会跟勾选框对不齐，看着像同一层
    var h = '<div class="' + cls + '" data-token="' + esc(n.token) + '"'
          + ' style="padding-left:' + (14 + n.view_depth * 18) + 'px">';

    // 勾选：trashed 不参与
    h += '<div class="c-chk">';
    if (n.status !== 'trashed') {
      h += '<input type="checkbox" data-action="tree-select" data-token="' + esc(n.token) + '"'
         + (n.selected ? ' checked' : '')
         + (n.check === 'part' ? ' data-indet="1"' : '')
         + ' aria-label="选择 ' + esc(n.title) + '">';
    }
    h += '</div>';

    h += '<div class="c-name">';
    if (hasKids) {
      h += '<button class="caret' + (collapsed ? ' collapsed' : '') + '"'
         + ' data-action="tree-toggle" data-token="' + esc(n.token) + '"'
         + ' aria-label="' + (collapsed ? '展开' : '收起') + '"></button>';
    } else {
      h += '<span class="caret ph"></span>';
    }
    h += '<span class="name-txt" title="' + esc(n.title) + '">'
       + (n.status === 'trashed' ? '<span class="strike">' : '')
       + esc(n.title)
       + (n.status === 'trashed' ? '</span>' : '')
       + '</span>';
    h += '</div>';

    h += '<div class="c-type">' + esc(TYPE_LABEL[n.obj_type] || n.obj_type || '—') + '</div>';
    h += '<div class="c-time">' + esc(fmtTime(n.src_edit_time)) + '</div>';
    h += '<div class="c-status" title="' + esc(n.reason || '') + '">' + statusHTML(n) + '</div>';

    h += '<div class="c-act">';
    h += n.obj_token
      ? '<a class="lnk" target="_blank" rel="noreferrer noopener" href="' + esc(srcUrl(n)) + '">源</a>'
      : '<span class="lnk off">源</span>';
    h += n.dst_node_token
      ? '<a class="lnk" target="_blank" rel="noreferrer noopener" href="' + esc(dstUrl(n)) + '">目标</a>'
      : '<span class="lnk off">目标</span>';
    if (n.status === 'failed') {
      h += '<button class="lnk" data-action="tree-retry" data-token="' + esc(n.token) + '"'
         + ' title="只重跑这一篇">重试</button>';
    }
    if (n.status !== 'trashed') {
      h += '<button class="lnk" data-action="tree-skip" data-token="' + esc(n.token) + '"'
         + ' data-skip="' + (n.skipped ? '0' : '1') + '">' + (n.skipped ? '恢复' : '跳过') + '</button>';
    }
    h += '</div>';

    h += '</div>';

    if (hasKids && !collapsed) {
      n.children.forEach(function (c) { h += rowHTML(c); });
    }
    return h;
  }

  function srcUrl(n) {
    var d = (tree.payload.meta || {}).src_domain || '';
    return d ? 'https://' + d + '/wiki/' + n.token : '#';
  }

  function dstUrl(n) {
    var d = (tree.payload.meta || {}).dst_domain || '';
    return d ? 'https://' + d + '/wiki/' + n.dst_node_token : '#';
  }

  function renderFoot() {
    var s = (tree.payload && tree.payload.summary) || {};
    var sel = s.selected || 0;
    var dirs = s.selected_dirs || 0;
    var docs = s.selected_docs || 0;
    var h = '';
    if (!sel) {
      h += '<span class="muted">还没有勾选任何内容</span>';
    } else {
      h += '<span>已选 <b>' + sel + '</b> 项';
      if (dirs) h += '（' + docs + ' 篇文档 · ' + dirs + ' 个目录）';
      h += '</span>';
      var minutes = Math.max(1, Math.round(sel * 4 / 60));
      h += '<span class="muted">按每篇约 4 秒估算，约 ' + minutes + ' 分钟</span>';
    }
    h += '<span class="grow"></span>';
    if (run.job && run.job.status === 'running') {
      h += '<button class="btn primary" data-action="switch-view" data-view="run">同步进行中…</button>';
    } else {
      h += '<button class="btn sm ghost" data-action="prune-ask"'
         + ' title="把已迁过、但现在不在范围内的副本移进目标端的 _迁移回收站">清理范围外…</button>';
      h += '<button class="btn primary" data-action="tree-start"'
         + ' title="' + (sel ? '只同步勾中的范围（' + sel + ' 项）'
                             : '勾选为空：接下来只能整库同步') + '">'
         + (sel ? '同步已选 ' + sel + ' 项' : '开始同步') + '</button>';
    }
    $('#tree-foot').innerHTML = h;
  }

  function renderTree() {
    var p = tree.payload;
    if (!p) return;

    $('#tree-nofacts').hidden = !!p.has_facts;
    $('#tree-main').hidden = !p.has_facts;
    if (!p.has_facts) return;

    renderStats();
    renderTypes();

    var body = $('#tree-body');
    var scroller = body.scrollTop;
    var rows = (p.tree || []).map(rowHTML).join('');
    body.innerHTML = rows;
    body.scrollTop = scroller;
    $('#tree-empty').hidden = !!rows;

    // 半选态只能用 DOM 属性设置
    $$('#tree-body input[data-indet="1"]').forEach(function (el) { el.indeterminate = true; });

    renderFoot();
  }

  function applyStates(states) {
    Object.keys(states || {}).forEach(function (t) {
      var n = tree.flat[t];
      if (!n) return;
      var s = states[t];
      for (var k in s) {
        if (Object.prototype.hasOwnProperty.call(s, k)) n[k] = s[k];
      }
    });
  }

  function selectNode(token, selected) {
    var n = tree.flat[token];
    if (!n || tree.busy) return;
    tree.busy = true;
    api('/api/tree/select', {
      method: 'POST',
      body: { tokens: [token], selected: selected, subtree: (n.children || []).length > 0 }
    }).then(function (r) {
      applyStates(r.states);
      tree.payload.summary = r.summary;
      renderTree();
    }).catch(function (e) {
      toast('保存选择失败：' + e.message, 'err');
      renderTree();                            // 回滚到服务端的真相
    }).then(function () { tree.busy = false; });
  }

  function skipNode(token) {
    var n = tree.flat[token];
    if (!n || tree.busy) return;
    tree.busy = true;
    api('/api/tree/skip', {
      method: 'POST',
      body: { token: token, skipped: !n.skipped }
    }).then(function (r) {
      applyStates(r.states);
      tree.payload.summary = r.summary;
      renderTree();
      toast(r.skipped ? '已跳过，不会出现在下次同步里' : '已恢复', 'ok');
    }).catch(function (e) {
      toast('操作失败：' + e.message, 'err');
    }).then(function () { tree.busy = false; });
  }

  function refreshTree(btn) {
    busy(btn, true);
    api('/api/tree/refresh', { method: 'POST' })
      .then(function (p) {
        tree.payload = p;
        indexFlat(p.tree);
        renderTree();
        toast('已按最新的源树与账本重算状态', 'ok');
      })
      .catch(function (e) { toast('刷新失败：' + e.message, 'err'); })
      .then(function () { busy(btn, false); });
  }

  function setFilter(patch) {
    var f = tree.filters;
    Object.keys(patch).forEach(function (k) { f[k] = patch[k]; });
    tree.payload = null;                       // 强制重取（筛选在服务端做）
    loadTree(true);
  }

  function expandAll(collapsed) {
    tree.collapsed = {};
    if (collapsed) {
      Object.keys(tree.flat).forEach(function (t) {
        if ((tree.flat[t].children || []).length) tree.collapsed[t] = true;
      });
    }
    renderTree();
  }

  // ============================================================
  // 页面 3 · 运行
  // ============================================================

  var run = {
    job: null,          // 服务端当前任务快照（null = 还没跑过）
    next: 0,            // 已收到的最后一行日志序号，轮询时增量取
    timer: null,
    ready: null,        // 前置检查结果
    readyErr: '',
    lines: 0,
    busy: false
  };

  var RUN_TAG = {
    running: ['warn', '运行中'],
    succeeded: ['ok', '已完成'],
    failed: ['miss', '失败'],
    stopped: ['dim', '已中止']
  };

  function runTag(status) {
    var t = RUN_TAG[status] || ['dim', status || '未知'];
    return '<span class="tag ' + t[0] + '">' + t[1] + '</span>';
  }

  function enterRun() {
    renderRun();
    if (!run.job || run.job.status !== 'running') loadReady();
    refreshRun();
  }

  function loadReady() {
    return api('/api/run/ready').then(function (r) {
      run.ready = r;
      run.readyErr = '';
      renderRun();
    }).catch(function (e) {
      run.ready = null;
      run.readyErr = e.message;
      renderRun();
    });
  }

  // 全量取一次（进入页面 / 首次探测），之后只按 since 增量取
  function refreshRun() {
    return api('/api/run?since=0').then(function (p) {
      run.job = p.job || null;
      clearLog(true);
      if (p.lines && p.lines.length) appendLines(p.lines);
      run.next = p.next || 0;
      ensureLogPlaceholder();
      renderRun();
      ensureTimer();
      return p;
    }).catch(function (e) {
      toast('读取运行状态失败：' + e.message, 'err');
    });
  }

  function pollRun() {
    api('/api/run?since=' + run.next).then(function (p) {
      if (p.trimmed) {
        appendLines([{ n: 0, ts: '', text: '（' + p.trimmed + ' 行较早的日志已滚出内存，完整内容见日志文件）', level: 'sys' }]);
      }
      if (p.lines && p.lines.length) appendLines(p.lines);
      run.next = p.next || run.next;
      var was = run.job && run.job.status;
      run.job = p.job || null;
      if (was === 'running' && run.job && run.job.status !== 'running') onRunFinished();
      renderRun();
      ensureTimer();
    }).catch(function () { /* 服务重启/端口变了：下一次会自己恢复 */ });
  }

  function ensureTimer() {
    var need = !!(run.job && run.job.status === 'running');
    if (need && !run.timer) {
      run.timer = setInterval(pollRun, 1000);
    } else if (!need && run.timer) {
      clearInterval(run.timer);
      run.timer = null;
    }
  }

  function onRunFinished() {
    var job = run.job;
    if (job) {
      toast(job.status === 'succeeded' ? '同步完成' : (job.status === 'stopped' ? '已中止' : '同步失败'),
            job.status === 'succeeded' ? 'ok' : 'err');
    }
    // 账本变了，目录页的状态得跟着重算；用户不在那一页也先标记脏
    tree.payload = null;
    if (view === 'tree') loadTree(true);
    loadReady();
  }

  function ensureLogPlaceholder() {
    var el = $('#run-log');
    if (!el || run.lines) return;
    el.innerHTML = '<div class="run-log-empty">'
      + (run.job ? '这次运行还没有输出…' : '还没有运行记录。点右上角「开始同步」。')
      + '</div>';
  }

  function clearLog(silent) {
    var el = $('#run-log');
    if (!el) return;
    el.innerHTML = silent ? '' : '<div class="run-log-empty">已清屏（服务端与日志文件不受影响）</div>';
    run.lines = 0;
  }

  function appendLines(lines) {
    var el = $('#run-log');
    if (!el) return;
    if (!run.lines) el.innerHTML = '';
    var h = '';
    lines.forEach(function (l) {
      h += '<div class="run-line lv-' + esc(l.level || 'info') + '">'
         + '<span class="ts">' + esc(l.ts || '') + '</span>'
         + '<span class="tx">' + esc(l.text || '') + '</span></div>';
      run.lines += 1;
    });
    el.insertAdjacentHTML('beforeend', h);

    // 长跑会把 DOM 撑爆；只留最近 1500 行（完整日志本来就在文件里）
    while (el.childElementCount > 1500) el.removeChild(el.firstElementChild);

    var follow = $('#run-follow');
    if (!follow || follow.checked) el.scrollTop = el.scrollHeight;
    var cnt = $('#run-log-count');
    if (cnt) cnt.textContent = run.lines + ' 行';
  }

  function routeHTML(r) {
    if (!r || !r.source || !r.target) return '';
    return '<span class="run-route">'
      + '<b>' + esc(r.source.display_name) + '</b>'
      + '<span class="mono">' + esc(shortId(r.source.space_id)) + '</span>'
      + '<span class="arrow">→</span>'
      + '<b>' + esc(r.target.display_name) + '</b>'
      + '<span class="mono">' + esc(shortId(r.target.space_id)) + '</span>'
      + '</span>';
  }

  function renderRun() {
    var stateEl = $('#run-state');
    var actEl = $('#run-actions');
    var metaEl = $('#run-meta');
    var barEl = $('#run-bar');
    if (!stateEl) return;

    var job = run.job;
    var h = '';

    if (job) {
      h += runTag(job.status);
      h += '<span class="run-title">' + esc(job.title || '同步') + '</span>';
      h += '<span class="muted">耗时 ' + esc(job.elapsed) + '</span>';
    } else {
      var r = run.ready;
      if (run.readyErr) {
        h += '<span class="tag miss">检查失败</span><span class="muted">' + esc(run.readyErr) + '</span>';
      } else if (!r) {
        h += '<span class="spinner"></span><span class="muted">检查前置条件…</span>';
      } else {
        h += r.can_run ? '<span class="tag ok">可以开始</span>' : '<span class="tag miss">还不能开始</span>';
        h += routeHTML(r);
      }
    }
    stateEl.innerHTML = h;

    // ---- 按钮 ----
    var a = '';
    if (!job) {
      var can = !!(run.ready && run.ready.can_run);
      a += '<button class="btn primary" data-action="run-ask"' + (can ? '' : ' disabled')
         + ' title="' + (can ? '按整个知识库执行一次增量同步' : '先解决左边的阻断项') + '">开始同步</button>';
      a += '<button class="btn ghost" data-action="run-ready">重新检查</button>';
    } else if (job.status === 'running') {
      a += '<button class="btn danger" data-action="run-ask-stop">中止</button>';
    } else {
      a += '<button class="btn primary" data-action="run-ask">再跑一次</button>';
      a += '<button class="btn ghost" data-action="run-ready">重新检查</button>';
    }
    actEl.innerHTML = a;

    // ---- 进度条 ----
    var pr = (job && job.progress) || {};
    if (job && job.status === 'running') {
      barEl.hidden = false;
      var pct = pr.total ? Math.min(100, Math.round(pr.done * 100 / pr.total)) : 0;
      barEl.firstElementChild.style.width = pct + '%';
      barEl.classList.toggle('indet', !pr.total);
    } else {
      barEl.hidden = true;
    }

    // ---- 说明区 ----
    var m = '';
    if (job) {
      var c = job.counts || {};
      m += '<div class="run-facts">';
      m += '<span>进度 <b>' + (pr.done || 0) + '</b>' + (pr.total ? ' / ' + pr.total : '') + '</span>';
      m += '<span>复制成功 <b>' + (c.ok || 0) + '</b></span>';
      if (c.changed) m += '<span>更新 <b>' + c.changed + '</b></span>';
      if (c.deleted) m += '<span>回收 <b>' + c.deleted + '</b></span>';
      if (c.failed) m += '<span class="bad">失败 <b>' + c.failed + '</b></span>';
      if (job.exit_code !== null && job.exit_code !== undefined && job.status !== 'running') {
        m += '<span>退出码 <b>' + job.exit_code + '</b></span>';
      }
      m += '</div>';
      if (job.error) m += '<p class="hint err">' + esc(job.error) + '</p>';
      m += '<p class="hint">' + scopeText(job) + '</p>';
      m += '<p class="hint mono run-cmd" title="可复制到终端复现">' + esc(job.cmd) + '</p>';
      if (job.log_path) {
        m += '<p class="hint">日志文件 <span class="mono">' + esc(job.log_path) + '</span></p>';
      }
    } else if (run.ready) {
      var r2 = run.ready;
      if (r2.problems && r2.problems.length) {
        m += '<ul class="run-problems">';
        r2.problems.forEach(function (p) { m += '<li>' + esc(p) + '</li>'; });
        m += '</ul>';
      }
      if (r2.warnings && r2.warnings.length) {
        m += '<ul class="run-problems warn">';
        r2.warnings.forEach(function (p) { m += '<li>' + esc(p) + '</li>'; });
        m += '</ul>';
      }
      if (r2.cmd) m += '<p class="hint mono run-cmd" title="可复制到终端复现">' + esc(r2.cmd) + '</p>';
      var sc = r2.scope || {};
      var n = sc.nodes || 0;
      if (n > 0) {
        m += '<p class="hint">待同步范围：已勾选 <b>' + n + '</b> 项（'
          + (sc.docs || 0) + ' 篇文档'
          + ((sc.dirs || 0) ? ' · ' + sc.dirs + ' 个目录' : '')
          + '），折叠后 <b>' + (sc.roots || []).length + '</b> 个起点。开始时可改成整库。</p>';
      } else if (sc.has_facts === false) {
        m += '<p class="hint">还没有目录快照：首次运行会整库扫描一遍，之后就能按勾选同步。</p>';
      } else {
        m += '<p class="hint">勾选集为空：这次只能整库同步（开始前会再确认一次）。</p>';
      }
    }
    metaEl.innerHTML = m;
  }

  function scopeText(job) {
    if (!job || !job.scope) return '';
    if (job.scope === 'all') return '本次按<strong>整个知识库</strong>同步（忽略勾选）。';
    if (job.scope === 'prune') {
      return '本次<strong>清理范围外副本</strong>：只动目标端，把顶层节点移进 '
        + '<span class="mono">_迁移回收站</span>（源端不动）。';
    }
    if (job.scope === 'retry') {
      var one = (job.roots || [])[0] || '';
      return '本次<strong>只重试这一篇</strong>'
        + (one ? '（<span class="mono">' + esc(one) + '</span>）' : '')
        + '：其它节点本轮不扫描，不会被判删除。';
    }
    var n = (job.roots || []).length;
    return '本次按<strong>勾选范围</strong>同步：折叠后 ' + n + ' 个起点'
      + '（清单写在 <span class="mono">state/run-roots.txt</span>，可复制到终端复现）。';
  }

  function askStart() {
    var r = run.ready;
    if (!r || !r.can_run) { toast('前置条件未满足，先看阻断项', 'err'); return; }
    var sc = r.scope || {};
    var n = sc.nodes || 0;
    var roots = (sc.roots || []).length;
    var canSel = n > 0;
    var mix = (sc.docs || 0) + ' 篇文档'
      + ((sc.dirs || 0) ? ' · ' + sc.dirs + ' 个目录' : '');
    var body = '';
    if (canSel) {
      body += '<p class="hint">这次同步的范围：</p>'
        + '<label class="radio"><input type="radio" name="run-scope" value="selected" checked>'
        + '<span>按勾选 —— <b>' + n + '</b> 项（' + mix + '），折叠后 <b>' + roots + '</b> 个起点</span></label>'
        + '<label class="radio"><input type="radio" name="run-scope" value="all">'
        + '<span>整库 —— 忽略勾选，扫描整个源知识库</span></label>';
    } else {
      body += '<p>勾选集里没有可同步的节点，这次只能<strong>整库</strong>同步'
        + (sc.has_facts === false ? '（还没有目录快照，首次运行本来就只能整库首扫）' : '') + '。</p>'
        + '<input type="hidden" name="run-scope" value="all">';
    }
    body += '<dl class="kv">'
      + '<dt>源</dt><dd>' + esc(r.source.display_name) + ' · <span class="mono">' + esc(r.source.space_id) + '</span></dd>'
      + '<dt>目标</dt><dd>' + esc(r.target.display_name) + ' · <span class="mono">' + esc(r.target.space_id) + '</span></dd>'
      + '</dl>'
      + '<p class="hint">会向目标知识库写入文档，并临时改动源文档的协作者与外部分享设置（脚本会自己恢复）。</p>'
      + '<p class="hint mono run-cmd">' + esc(r.cmd) + '</p>';
    openModal('开始同步？', body,
      '<button class="btn ghost" data-action="close-modal">取消</button>'
      + '<button class="btn primary" data-action="run-start">确认开始</button>');
  }

  function doStart() {
    var picked = document.querySelector('input[name="run-scope"]:checked');
    var scope = picked ? picked.value : 'all';
    closeModal();
    if (run.busy) return;
    run.busy = true;
    renderRun();
    api('/api/run/start', { method: 'POST', body: { scope: scope } }).then(function (p) {
      closeLogAndReset(p);
      toast(scope === 'all' ? '已开始整库同步' : '已开始同步勾选范围', 'ok');
    }).catch(function (e) {
      toast('无法开始：' + e.message, 'err');
      loadReady();
    }).then(function () {
      run.busy = false;
      renderRun();
    });
  }

  function closeLogAndReset(p) {
    run.job = p.job || null;
    run.next = 0;
    clearLog(true);
    if (p.lines && p.lines.length) appendLines(p.lines);
    ensureLogPlaceholder();
    renderRun();
    ensureTimer();
  }

  function askStop() {
    var body = '<p>中止后：已完成复制并记账的节点会保留，下次运行自动续跑。</p>'
      + '<p class="hint">正在复制的那一篇可能在目标端留下<strong>未记账的副本</strong>，'
      + '下次运行会再复制一份。建议等当前这篇过去再停。</p>';
    openModal('中止这次同步？', body,
      '<button class="btn ghost" data-action="close-modal">继续跑</button>'
      + '<button class="btn danger" data-action="run-stop">中止</button>');
  }

  function doStop() {
    closeModal();
    api('/api/run/stop', { method: 'POST' }).then(function (r) {
      toast(r.message, 'ok');
      return refreshRun();
    }).catch(function (e) { toast('中止失败：' + e.message, 'err'); });
  }

  function askPrune() {
    openModal('清理范围外副本',
      '<p class="muted">正在检查…</p>',
      '<button class="btn ghost" data-action="close-modal">关闭</button>');
    api('/api/tree/prune/preview').then(function (p) {
      var top = p.top || [];
      if (!p.outside) {
        openModal('清理范围外副本',
          '<p>没有需要清理的副本：已迁过的节点都在当前范围内。</p>'
          + '<p class="hint">只有「改小了同步范围」之后才会有范围外的旧副本 —— '
          + '它们不会自动消失，需要在这里显式清理。</p>',
          '<button class="btn ghost" data-action="close-modal">关闭</button>');
        return;
      }
      var list = top.slice(0, 40).map(function (t) {
        return '<li>' + esc(t.title || '(无标题)') + '</li>';
      }).join('');
      var body = '<p>目标端有 <b>' + p.outside + '</b> 个已迁节点不在当前范围内'
        + '（顶层 <b>' + top.length + '</b> 个），会被移进目标端的 '
        + '<code>_迁移回收站</code>，可以手动恢复。</p>'
        + '<ul class="prune-list">' + list + '</ul>'
        + (top.length > 40 ? '<p class="hint">…… 还有 ' + (top.length - 40) + ' 个未列出</p>' : '')
        + '<p class="hint">只动目标端副本，源端文档一个字节都不碰；'
        + 'mapping 里对应的记录会一起清掉，所以下次重新勾选会重新复制一份。</p>'
        + '<p class="hint mono run-cmd">' + esc(p.cmd || '') + '</p>';
      openModal('清理范围外副本？', body,
        '<button class="btn ghost" data-action="close-modal">取消</button>'
        + '<button class="btn danger" data-action="prune-do">移进回收站</button>');
    }).catch(function (e) {
      openModal('清理范围外副本',
        '<p class="err">检查失败：' + esc(e.message) + '</p>',
        '<button class="btn ghost" data-action="close-modal">关闭</button>');
    });
  }

  function doPrune() {
    closeModal();
    api('/api/tree/prune', { method: 'POST' }).then(function (p) {
      closeLogAndReset(p);
      switchView('run');
      toast('已开始清理，进度看运行页', 'ok');
    }).catch(function (e) {
      toast('无法开始清理：' + e.message, 'err');
    });
  }

  function findNode(token, list) {
    list = list || ((tree.payload && tree.payload.tree) || []);
    for (var i = 0; i < list.length; i++) {
      if (list[i].token === token) return list[i];
      var hit = findNode(token, list[i].children || []);
      if (hit) return hit;
    }
    return null;
  }

  function askRetry(token) {
    var n = findNode(token);
    if (!n) { toast('树里找不到这个节点，先刷新', 'err'); return; }
    var detail = '';
    if (n.error) {
      detail = (n.error.stage || '') + ' · ' + (n.error.error || '');
    }
    var body = '<p>只重跑这一篇：<strong>' + esc(n.title) + '</strong></p>'
      + (detail ? '<p class="hint mono">' + esc(String(detail).slice(0, 300)) + '</p>' : '')
      + '<p class="hint">它会被当作唯一起点：其它节点本轮不扫描，也不会因为「没扫到」被判删除。</p>'
      + '<p class="hint">已经被「跳过」的其它节点仍然按跳过处理。</p>';
    openModal('重试这一篇？', body,
      '<button class="btn ghost" data-action="close-modal">取消</button>'
      + '<button class="btn primary" data-action="run-retry" data-token="' + esc(token) + '">开始重试</button>');
  }

  function doRetry(token) {
    closeModal();
    api('/api/run/retry', { method: 'POST', body: { token: token } }).then(function (p) {
      closeLogAndReset(p);
      switchView('run');
      toast('已开始重试这一篇', 'ok');
    }).catch(function (e) {
      toast('重试失败：' + e.message, 'err');
    });
  }

  // ---------- 页面 4 · 运行历史 ----------
  var runs = { data: null, loading: false, err: '' };

  var RUN_STATUS = {
    running: '进行中', succeeded: '已完成', failed: '失败', stopped: '已中止'
  };

  // 运行的 scope → 范围列的文案。新增 scope 要同步加在这里
  var SCOPE_LABEL = {
    all: '整库',
    selected: '勾选',
    retry: '单篇重试',
    prune: '清理范围外'
  };

  function fmtStamp(s) {
    // "2026-12-03T15:14:09" → "12-03 15:14"（年份对排查没帮助，月份日期才要）
    if (!s || s.length < 16) return s || '—';
    return s.slice(5, 10) + ' ' + s.slice(11, 16);
  }

  function fmtDur(sec) {
    sec = Math.max(0, parseInt(sec, 10) || 0);
    if (sec < 60) return sec + ' 秒';
    var m = Math.floor(sec / 60), s2 = sec % 60;
    if (m < 60) return m + ' 分 ' + s2 + ' 秒';
    return Math.floor(m / 60) + ' 时 ' + (m % 60) + ' 分';
  }

  function loadRuns() {
    runs.loading = true;
    runs.err = '';
    renderRuns();
    api('/api/runs?limit=50').then(function (p) {
      runs.data = p;
      runs.loading = false;
      renderRuns();
    }).catch(function (e) {
      runs.loading = false;
      runs.data = null;
      runs.err = e.message || '读取失败';
      renderRuns();
    });
  }

  function runRow(r) {
    var c = r.counts || {};
    var st = r.status || '';
    var cls = st === 'succeeded' ? 'ok'
      : st === 'failed' ? 'err'
        : st === 'running' ? 'live' : 'warn';
    var scope = SCOPE_LABEL[r.scope];
    if (scope === undefined) {
      // 早期版本的记录没有 scope 字段；新加 scope 类型时必须在这里登记，
      // 否则会显示成「未记录」（那就是把「我不认识」当成「没记录」）
      scope = r.scope ? r.scope : '未记录';
    } else if (r.scope === 'selected') {
      scope = r.roots_count ? '勾选 · ' + r.roots_count + ' 起点' : '勾选 · 0 起点';
    }
    if (r.demo) scope += ' · 演示';
    var h = '<div class="runs-row" data-id="' + esc(r.id) + '">';
    h += '<span class="c-time">' + esc(fmtStamp(r.started_at)) + '</span>';
    h += '<span class="c-scope">' + esc(scope) + '</span>';
    h += '<span class="c-status"><span class="run-tag ' + cls + '">'
      + esc(RUN_STATUS[st] || st || '?') + '</span>'
      + (r.exit_code !== null && r.exit_code !== undefined && st !== 'running'
        ? ' <span class="muted">rc=' + r.exit_code + '</span>' : '') + '</span>';
    // 清理不算「复制/更新/失败」，用同一组三列显示只会是 0·0·0，看着像没干活
    h += '<span class="c-stat">'
      + (r.scope === 'prune'
        ? '<span class="muted">回收</span> ' + (c.deleted || 0)
        : (c.ok || 0)
          + ' <i class="muted">/</i> ' + (c.changed || 0)
          + ' <i class="muted">/</i> ' + (c.failed || 0))
      + '</span>';
    h += '<span class="c-dur">' + esc(fmtDur(r.elapsed_sec)) + '</span>';
    h += '<span class="c-act">'
      + (r.has_log
        ? '<button class="lnk" data-action="runs-log" data-id="' + esc(r.id) + '">看日志</button>'
        : '<span class="muted">无日志</span>')
      + '</span>';
    h += '</div>';
    return h;
  }

  function renderRuns() {
    var body = $('#runs-body');
    if (!body) return;
    if (runs.loading && !runs.data) {
      body.innerHTML = '<div class="runs-empty">读取中…</div>';
      $('#runs-empty').hidden = true;
      return;
    }
    if (!runs.data) {
      body.innerHTML = '';
      $('#runs-empty').hidden = false;
      $('#runs-empty').textContent = '读取运行历史失败：' + (runs.err || '未知错误');
      return;
    }
    var list = runs.data.runs || [];
    $('#runs-empty').hidden = list.length > 0;
    $('#runs-empty').textContent = '还没有运行记录。到「运行」页点一次「开始同步」。';
    var cnt = $('#runs-count');
    if (cnt) {
      cnt.textContent = '共 ' + (runs.data.total || list.length) + ' 次'
        + ((runs.data.total || 0) > list.length ? '（显示最近 ' + list.length + ' 次）' : '');
    }
    body.innerHTML = list.map(runRow).join('');
  }

  function showRunLog(id) {
    api('/api/runs/' + encodeURIComponent(id) + '?tail=2000').then(function (p) {
      var lines = p.lines || [];
      if (!lines.length) {
        openModal('运行日志', '<p class="muted">这次运行没有留下日志内容。</p>',
          '<button class="btn ghost" data-action="close-modal">关闭</button>');
        return;
      }
      var h = '<div class="log-view">';
      h += lines.map(function (l) {
        var lv = l.level === 'info' ? '' : ' lv-' + l.level;
        return '<div class="run-line' + lv + '"><span class="ts">' + esc(l.ts)
          + '</span><span class="tx">' + esc(l.text) + '</span></div>';
      }).join('');
      h += '</div>';
      if (p.truncated) {
        h = '<p class="hint">日志共 ' + p.total + ' 行，这里显示最后 ' + lines.length
          + ' 行（完整内容见 <span class="mono">' + esc(id) + '.log</span>）。</p>' + h;
      }
      openModal('运行日志 · ' + id, h,
        '<button class="btn ghost" data-action="close-modal">关闭</button>', true);
    }).catch(function (e) {
      toast('读日志失败：' + e.message, 'err');
    });
  }

  // ---------- 事件 ----------

  function patchField(profile, field, value) {
    var body = {};
    body[field] = value;
    api('/api/accounts/' + encodeURIComponent(profile), { method: 'PATCH', body: body })
      .then(function () { toast('已保存', 'ok'); })
      .catch(function (e) { toast('保存失败：' + e.message, 'err'); });
  }

  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest('[data-action]');
    if (!btn) return;
    var action = btn.dataset.action;
    var profile = btn.dataset.profile || '';

    if (action === 'close-modal') { closeModal(); return; }
    if (action === 'switch-view') { switchView(btn.dataset.view); return; }
    if (action === 'create-account') { createAccount(btn); return; }
    if (action === 'login') { startLogin(profile, false); return; }
    if (action === 'login-missing') { closeModal(); startLogin(profile, true); return; }

    if (action === 'logout') {
      busy(btn, true);
      api('/api/accounts/' + encodeURIComponent(profile) + '/logout', { method: 'POST' })
        .then(function (r) { toast(r.message, 'ok'); return load(); })
        .catch(function (e) { toast('登出失败：' + e.message, 'err'); })
        .then(function () { busy(btn, false); });
      return;
    }

    if (action === 'remove-account') {
      if (!confirm('从控制台移除「' + profile + '」？\n\n只删这里的映射，lark-cli 里的 profile 和登录态都会保留。')) return;
      api('/api/accounts/' + encodeURIComponent(profile), { method: 'DELETE' })
        .then(function (r) { toast(r.message, 'ok'); return load(); })
        .catch(function (e) { toast('移除失败：' + e.message, 'err'); });
      return;
    }

    if (action === 'adopt') {
      api('/api/accounts/' + encodeURIComponent(profile), { method: 'PATCH', body: { display_name: profile } })
        .then(function () { toast('已纳入控制台，请补充角色与 Space', 'ok'); return load(); })
        .catch(function (e) { toast(e.message, 'err'); });
      return;
    }

    if (action === 'show-scopes') { showScopes(profile); return; }
    if (action === 'probe') { probe(profile); return; }

    if (action === 'save-member') {
      patchField(profile, 'target_member_id', btn.dataset.member);
      closeModal();
      return;
    }

    if (action === 'copy-url') {
      var input = $('#verify-url');
      if (!input) return;
      input.select();
      var done = function () { toast('链接已复制', 'ok'); };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(input.value).then(done, function () {
          try { document.execCommand('copy'); done(); } catch (e) { toast('复制失败，请手动选中', 'err'); }
        });
      } else {
        try { document.execCommand('copy'); done(); } catch (e) { toast('复制失败，请手动选中', 'err'); }
      }
      return;
    }

    // ---- 目录页 ----

    if (action === 'tree-toggle') {
      var tok = btn.dataset.token;
      if (tree.collapsed[tok]) delete tree.collapsed[tok];
      else tree.collapsed[tok] = true;
      renderTree();
      return;
    }

    if (action === 'tree-filter') {
      var st = btn.dataset.status;
      setFilter({ status: tree.filters.status === st ? '' : st });
      return;
    }

    if (action === 'tree-skip') { skipNode(btn.dataset.token); return; }
    if (action === 'tree-retry') { askRetry(btn.dataset.token); return; }
    if (action === 'prune-ask') { askPrune(); return; }
    if (action === 'prune-do') { doPrune(); return; }
    if (action === 'run-retry') { doRetry(btn.dataset.token); return; }
    if (action === 'tree-refresh') { refreshTree(btn); return; }
    if (action === 'tree-expand') { expandAll(false); return; }
    if (action === 'tree-collapse') { expandAll(true); return; }

    // ---- 运行页 ----
    if (action === 'tree-start') {
      // 从目录页点开始：先确保有前置检查结果，再弹确认
      var go = (run.ready && run.ready.can_run) ? Promise.resolve() : loadReady();
      go.then(askStart);
      return;
    }
    if (action === 'run-ask') { askStart(); return; }
    if (action === 'run-start') { doStart(); return; }
    if (action === 'run-ask-stop') { askStop(); return; }
    if (action === 'run-stop') { doStop(); return; }
    if (action === 'run-ready') { busy(btn, true); loadReady().then(function () { busy(btn, false); }); return; }
    if (action === 'run-clear') { clearLog(false); return; }

    // ---- 历史页 ----
    if (action === 'runs-refresh') { loadRuns(); return; }
    if (action === 'runs-log') { showRunLog(btn.dataset.id); return; }

    if (action === 'tree-demo-hint') {
      var box = $('#tree-demo-hint');
      if (box) box.hidden = !box.hidden;
      return;
    }
  });

  document.addEventListener('change', function (ev) {
    var el = ev.target;

    if (el.dataset && el.dataset.action === 'tree-select') {
      selectNode(el.dataset.token, el.checked);
      return;
    }
    if (el.id === 'tree-type') { setFilter({ type: el.value }); return; }
    if (el.id === 'tree-trashed') { setFilter({ trashed: el.checked }); return; }
    if (el.dataset && el.dataset.field && el.dataset.profile) {
      patchField(el.dataset.profile, el.dataset.field, el.value.trim());
    }
  });

  document.addEventListener('input', function (ev) {
    if (ev.target.id !== 'tree-q') return;
    var v = ev.target.value;
    clearTimeout(tree.qTimer);
    tree.qTimer = setTimeout(function () { setFilter({ q: v.trim() }); }, 220);
  });

  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape' && !$('#modal-mask').hidden) closeModal();
  });

  $('#modal-mask').addEventListener('click', function (ev) {
    if (ev.target === $('#modal-mask')) closeModal();
  });

  // ---------- 启动 ----------

  token = readToken();
  if (!token) {
    $('#blocked').hidden = false;
    $('#content').hidden = true;
    return;
  }

  // 恢复上次所在的页面；没有账号时直接进目录页（新用户更想看「有哪些文档」）
  var saved = (location.hash || '').replace('#', '');
  if (saved !== 'tree' && saved !== 'accounts' && saved !== 'run' && saved !== 'runs') {
    saved = '';
    try { saved = sessionStorage.getItem('wiki-console-view') || ''; } catch (e) {}
  }

  load().then(function (st) {
    var initial = (saved === 'tree' || saved === 'accounts' || saved === 'run' || saved === 'runs')
      ? saved
      : ((st.accounts || []).length ? 'accounts' : 'tree');
    switchView(initial);
    // 目录页的按钮要知道「后台是不是已经有任务在跑」；服务刚起时这一下很便宜
    if (initial !== 'run') refreshRun();
  }).catch(function () {
    switchView('accounts');
  });
})();
