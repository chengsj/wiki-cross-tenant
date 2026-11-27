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

  function openModal(title, bodyHTML, footHTML) {
    $('#modal-title').textContent = title;
    $('#modal-body').innerHTML = bodyHTML;
    $('#modal-foot').innerHTML = footHTML || '';
    $('#modal-mask').hidden = false;
  }

  function closeModal() {
    $('#modal-mask').hidden = true;
    $('#modal-body').innerHTML = '';
    $('#modal-foot').innerHTML = '';
    stopPoll();
  }

  function stopPoll() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  // ---------- 视图切换 ----------

  function switchView(v) {
    view = v === 'tree' ? 'tree' : 'accounts';
    $('#view-accounts').hidden = view !== 'accounts';
    $('#view-tree').hidden = view !== 'tree';
    $$('#tabs .tab').forEach(function (t) {
      t.classList.toggle('active', t.dataset.view === view);
    });
    try { sessionStorage.setItem('wiki-console-view', view); } catch (e) {}
    // 顺手同步到地址栏，方便直接分享「打开就是目录页」的链接
    try { history.replaceState(null, '', location.pathname + location.search + '#' + view); } catch (e) {}
    if (view === 'tree') loadTree(true);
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
    h += '<button class="btn primary" disabled title="执行能力在 P3 实现，这一页先只做范围与状态">开始同步</button>';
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
    if (action === 'tree-refresh') { refreshTree(btn); return; }
    if (action === 'tree-expand') { expandAll(false); return; }
    if (action === 'tree-collapse') { expandAll(true); return; }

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
  if (saved !== 'tree' && saved !== 'accounts') {
    saved = '';
    try { saved = sessionStorage.getItem('wiki-console-view') || ''; } catch (e) {}
  }

  load().then(function (st) {
    var initial = saved === 'tree' || saved === 'accounts'
      ? saved
      : ((st.accounts || []).length ? 'accounts' : 'tree');
    switchView(initial);
  }).catch(function () {
    switchView('accounts');
  });
})();
