// One audio clock per slide. Persisted timing is authoritative; a transient
// range exists only during creation / drag or while fixing an invalid input.
window.AnnotationTimeline = (() => {
  'use strict';
  const el = id => document.getElementById('annotation-' + id);
  const round = n => Number(n.toFixed(6));
  const clamp = (n, max) => Math.min(max, Math.max(0, n));
  const clock = n => {
    const ticks = Math.round(n * 100);
    return Math.floor(ticks / 6000) + ':' + ((ticks % 6000) / 100).toFixed(2).padStart(5, '0');
  };
  const selected = () => annotationSelectedItem();
  let session = null;
  const current = () => session && session.page === ANNOTATIONS_WS.page;
  const allowed = () => current() && session.duration > 0 && !ANNOTATIONS_WS.switchingPage;
  const pct = n => (100 * clamp(n / session.duration, 1)) + '%';

  // Historical anchors, slide-clock positions and fades stay in the advanced
  // editor. Never convert an item to a new mode merely by opening the page.
  function rangeOf(item) {
    if (!item) return null;
    const t = item.timing || {};
    const manual = t.trigger_mode === 'manual';
    const cue = !manual && annotationListeningCue(item);
    if (!manual && !cue) return null;
    const start = manual
      ? t.manual_start_sec - (t.time_reference === 'audio' ? 0 : ANNOTATIONS_WS.page.audio_start_sec || 0)
      : cue.start + Number(t.offset_sec || 0);
    if (!Number.isFinite(start)) return null;
    const duration = t.hold_mode === 'duration';
    const end = Number.isFinite(t.manual_end_sec) ? t.manual_end_sec :
      start + Number(t.draw_duration_sec || .6) + (duration ? Number(t.hold_duration_sec || 0) + Number(t.exit_duration_sec || 0) : 0);
    const editable = manual && t.time_reference === 'audio' && ['slide_end', 'duration'].includes(t.hold_mode)
      && !t.exit_duration_sec && item.status?.content !== 'disabled';
    return {start: round(start), end: round(end), mode: duration ? 'duration' : 'slide_end', editable};
  }

  function range() {
    if (!current()) return null;
    if (session.draft && session.owner === ANNOTATIONS_WS.selectedAnnotationId) return session.draft;
    return rangeOf(selected());
  }

  function problem(r, strokes = 1) {
    if (!allowed()) return '请先加载本页音频。';
    if (!r || !Number.isFinite(r.start) || !Number.isFinite(r.end)) return '请在音频轨道拖选起笔和画完时间。';
    if (!r.editable) return '这条批注使用原有时间设置，请在更多设置中调整。';
    const d = round(r.end - r.start);
    if (r.start < 0 || r.start > 3600 || r.end > session.duration + 1e-6)
      return '请把区间放在本页音频内（0 至 ' + session.duration.toFixed(2) + ' 秒）。';
    if (d <= 0) return '结束时间必须晚于起笔时间。';
    const hold = r.mode === 'duration';
    if (d > (hold ? 120 : 10)) return hold ? '显示区间最长 120 秒。' : '单次绘制最长 10 秒，请缩短区间或分两条画。';
    const minimum = (4 * Math.max(1, strokes) - 2) / 30;
    if (d + 1e-6 < minimum + (hold ? .2 : 0))
      return '这段时间太短，' + strokes + ' 笔至少需要 ' + (Math.ceil((minimum + (hold ? .2 : 0)) * 100) / 100) + ' 秒。';
    if (!hold && Number.isFinite(session.page.slide_duration_sec)) {
      const last = session.page.slide_duration_sec - .2;
      if (Math.ceil((r.end + session.page.audio_start_sec) * 30 - 1e-7) > last * 30 + 1e-6)
        return '需要留出 0.2 秒展示完整笔迹，请提前画完。';
    }
    return '';
  }

  function timingFor(r, strokes = 1) {
    const d = round(r.end - r.start);
    const t = {trigger_mode: 'manual', time_reference: 'audio', manual_start_sec: r.start,
      offset_sec: 0, exit_duration_sec: 0, hold_mode: r.mode, calibration_stale: false};
    if (r.mode === 'duration') {
      t.draw_duration_sec = round(Math.min(d - .2, Math.max((4 * strokes - 2) / 30, Math.min(.6, d / 2))));
      t.hold_duration_sec = round(d - t.draw_duration_sec);
    } else {
      t.draw_duration_sec = d;
      t.manual_end_sec = r.end;
    }
    return t;
  }

  function hint(text, error = false) {
    const node = el('range-hint');
    if (!node) return;
    node.textContent = text;
    node.dataset.error = String(error);
    node.setAttribute('role', error ? 'alert' : 'status');
  }

  function apply(item) {
    const r = range();
    const count = item.target?.path_strokes?.length || 1;
    const reason = problem(r, count);
    if (reason) {
      hint(reason + ' 笔迹未丢失。', true);
      return false;
    }
    item.timing = timingFor(r, count);
    return true;
  }

  function clearDraft() {
    if (!session) return;
    session.draft = session.error = session.owner = null;
    session.placeholder = false;
  }

  function commit(r) {
    const item = selected();
    session.owner = ANNOTATIONS_WS.selectedAnnotationId;
    session.draft = r;
    session.placeholder = false;
    const count = (item?.target?.path_strokes?.length || 0) + ANNOTATIONS_ED.freehandStrokes.length;
    session.error = problem(r, Math.max(1, count));
    if (session.error) { paint(); return false; }
    ANNOTATIONS_WS.pendingNarrationAnchor = null;
    if (item) {
      const timing = timingFor(r, Math.max(1, count));
      clearDraft();
      const old = rangeOf(item);
      if (!old || old.start !== r.start || old.end !== r.end || old.mode !== r.mode || item.timing.calibration_stale) {
        flushAnnotationEditorEdits();
        pushAnnotationHistory();
        queueAnnotationItemPatch(item.annotation_id, {timing});
        renderAnnotationItemEditor();
      }
    } else if (!ANNOTATIONS_ED.drawMode) {
      setAnnotationDrawMode('freehand');
    }
    if (ANNOTATIONS_ED.freehandStrokes.length && !ANNOTATIONS_ED.repair) finishAnnotationFreehand(false);
    paint();
    return true;
  }

  function seek(t) {
    if (!allowed()) return;
    session.audio.pause();
    session.audio.currentTime = clamp(t, session.duration);
    updateClock();
  }

  function newRange(start, end, placeholder = false) {
    if (!allowed()) return;
    if (!canLeave()) return;
    ANNOTATIONS_WS.pendingNarrationAnchor = null;
    selectAnnotationItem(null);
    clearDraft();
    const r = {start, end, mode: 'slide_end', editable: true};
    if (commit(r)) {
      session.placeholder = placeholder;
      setAnnotationDrawMode('freehand');
      seek(start);
    }
  }

  function preset() {
    if (!allowed()) return;
    const endLimit = Number.isFinite(session.page.slide_duration_sec)
      ? Math.min(session.duration, session.page.slide_duration_sec - session.page.audio_start_sec - .2) : session.duration;
    const start = Math.max(0, Math.min(session.audio.currentTime, endLimit - .6));
    newRange(round(start), round(Math.min(endLimit, start + .6)), true);
  }

  function canLeave() {
    if (ANNOTATIONS_ED.freehandPoints.length || ANNOTATIONS_ED.regionStart || session?.drag) {
      hint('请先完成正在进行的拖动。', true);
      return false;
    }
    if (ANNOTATIONS_ED.repair) {
      hint('请先完成重画，或选择取消重画。', true);
      return false;
    }
    if (ANNOTATIONS_ED.freehandStrokes.length && !finishAnnotationFreehand(false)) return false;
    if (session?.error && selected()) {
      hint(session.error + ' 请修改或按 Esc 取消更改。', true);
      return false;
    }
    return true;
  }

  // Called only after the navigation save barrier. A pending timer by itself
  // must never prevent the first flush, while 409/422 are not thrown by it.
  function hasUnsaved() {
    const ws = ANNOTATIONS_WS;
    const unbound = ws.page.items.some(item => item.__deferredAdd);
    const pending = ws.failedOps.length || ws.conflict || ws.pendingOps.length || ws.saveInFlight;
    const incomplete = window.hasAnnotationEditorEdits?.() || (session?.error && selected());
    if (!pending && !unbound && !incomplete) return false;
    const reason = pending ? '本页批注尚未保存，请点击保存状态重试或处理冲突。'
      : unbound ? '请先关联选中的讲稿文字，或删除未关联的文字批注。'
      : '本页还有未完成的笔迹或区间，请先修正。';
    if (current()) hint(reason,true);
    showToast(reason);
    return true;
  }

  function updateClock() {
    if (!current()) return;
    const {audio, duration} = session;
    const t = Math.min(audio.currentTime || 0, duration);
    el('range-clock').textContent = clock(t) + ' / ' + clock(duration);
    el('playhead').style.left = duration ? pct(t) : '0';
    const playing = !audio.paused && !audio.ended;
    const button = el('range-play');
    button.textContent = playing ? '暂停' : '播放';
    button.setAttribute('aria-label', playing ? '暂停本页音频' : '播放本页音频');
    cancelAnimationFrame(session.animation);
    if (playing) session.animation = requestAnimationFrame(updateClock);
  }

  function paintClips() {
    const clips = el('time-clips');
    const rows = [];
    const intervals = session.page.items.map((item, index) => ({item, index, r: rangeOf(item)}))
      .filter(({r}) => r && r.end > 0 && r.start < session.duration)
      .sort((a, b) => a.r.start - b.r.start);
    const result = document.createDocumentFragment();
    for (const {item, index, r} of intervals) {
      const btn = document.createElement('button');
      const active = ANNOTATIONS_WS.selectedAnnotationId === item.annotation_id;
      btn.className = 'annotation-time-clip' + (active ? ' selected' : '');
      btn.type = 'button';
      btn.dataset.annotationId = item.annotation_id;
      btn.dataset.hold = r.mode;
      btn.setAttribute('aria-pressed', String(active));
      btn.title = '批注 ' + (index + 1) + ' · ' + r.start.toFixed(2) + '–' + r.end.toFixed(2) + ' 秒' +
        (r.editable && r.mode === 'slide_end' ? ' · 画完保留到翻页' : '');
      btn.setAttribute('aria-label', btn.title);
      btn.textContent = String(index + 1) + '  ' + (item.anchor?.quote || (item.target?.path_strokes?.length ? '手绘' : '框选'));
      let row = rows.findIndex(end => end <= r.start);
      if (row < 0) row = rows.length;
      rows[row] = r.end;
      Object.assign(btn.style, {left: pct(r.start), top: (30 * row) + 'px',
        width: pct(Math.min(session.duration, r.end) - Math.max(0, r.start))});
      if (item.status?.content === 'disabled') btn.classList.add('is-disabled');
      result.append(btn);
    }
    clips.replaceChildren(result);
    clips.style.setProperty('--annotation-track-rows', String(Math.max(1, rows.length)));
  }

  function paint() {
    if (!current()) return;
    const item = selected(), r = range();
    const ready = allowed();
    const editing = !session.drag && !session.error;
    const editable = ready && (!item || !!r?.editable) && !ANNOTATIONS_ED.repair;
    const disabled = !item || item.status?.content === 'disabled';
    const selection = el('range-selection');
    selection.hidden = !ready || !r || !(r.end > r.start) || r.end <= 0 || r.start >= session.duration;
    if (!selection.hidden) {
      selection.style.left = pct(r.start);
      selection.style.width = pct(Math.min(session.duration, r.end) - Math.max(0, r.start));
    }
    for (const h of selection.querySelectorAll('[data-trim]')) {
      h.disabled = !editable;
      h.hidden = !editable;
      h.setAttribute('aria-label', h.dataset.trim === 'start' ? '调整起笔时间' : r?.mode === 'duration' ? '调整消失时间' : '调整画完时间');
    }
    for (const edge of ['start','end']) {
      const field = el('range-' + edge);
      field.disabled = !editable;
      field.max = String(session.duration || 0);
      if (session.drag || document.activeElement !== field) {
        field.value = r ? (Number.isFinite(r[edge]) ? String(r[edge]) : '') : '';
        field.placeholder = edge === 'start' ? '0.00' : '0.60';
      }
    }
    el('range-end-label').textContent = r?.mode === 'duration' ? '消失' : '画完';
    const mode = el('range-mode');
    mode.disabled = !editable || !r;
    mode.value = r?.mode || 'slide_end';
    el('range-delete').disabled = !item || !!ANNOTATIONS_ED.repair;
    el('range-redraw').disabled = disabled || !ready || !!ANNOTATIONS_ED.repair;
    el('inspector').dataset.hasSelection = String(!!item || !!r);
    el('range-new').disabled = !ready || !!ANNOTATIONS_ED.repair;
    el('range-play').disabled = !ready;
    el('range-empty').hidden = !session.missing;
    el('range').dataset.audioState = ready ? 'ready' : session.missing ? 'missing' : 'loading';
    el('wave-track').setAttribute('aria-disabled', String(!ready));
    for (const name of ['region', 'freehand']) el('btn-' + name).disabled = !ready;
    if (el('btn-preview')) el('btn-preview').disabled = !ready || !session.page.items.some(i => i.status?.content !== 'disabled');
    if (!ready) hint(session.missing ? '缺少可播放的本页旁白。' : '正在读取音频…');
    else if (session.error) hint(session.error, true);
    else if (ANNOTATIONS_ED.repair) hint(ANNOTATIONS_ED.drawMode === 'region'
      ? '重新框选范围，或取消重画。'
      : '画完点“完成绘制”，或取消重画。');
    else if (item?.timing?.calibration_stale) hint('配音已更换，请重新试听，再拖动区间确认起笔。', true);
    else if (item && !r?.editable) hint('该批注使用原有时间设置，请在更多设置中调整。');
    else if (!r) hint('拖选一段旁白，再到画面上勾画。');
    else hint(r.mode === 'duration' ? '在区间内显示，到右端消失。' : '从左端起笔，到右端画完，保留到翻页。');
    if (editing) paintClips();
    updateAnnotationConfirmButton();
  }

  function startPointer(event) {
    if (!allowed() || event.button !== 0 || session.drag || ANNOTATIONS_ED.repair) return;
    const clip = event.target.closest('[data-annotation-id]');
    if (clip) {
      if (!canLeave()) return;
      selectAnnotationItem(clip.dataset.annotationId);
      const r = range();
      if (r) seek(r.start);
      if (!r?.editable) return;
    }
    const box = el('wave-track').getBoundingClientRect();
    if (!box.width) return;
    const edge = event.target.closest('[data-trim]')?.dataset.trim;
    const inRange = event.target.closest('#annotation-range-selection');
    const k = clip || (inRange && !session.placeholder && range()?.editable) ? 'move' : 'new';
    const source = event.currentTarget;
    event.preventDefault();
    source.setPointerCapture(event.pointerId);
    session.audio.pause();
    session.drag = {id:event.pointerId, x:event.clientX, box, action: edge || k, original: range(),
      prev: session.draft, owner:session.owner, error:session.error, moved: false};
  }

  function movePointer(event) {
    const drag = session?.drag;
    if (!drag || drag.id !== event.pointerId) return;
    if (!drag.moved && Math.abs(event.clientX - drag.x) < 3) return;
    drag.moved = true;
    const at = x => Math.min(session.duration, Math.round(clamp((x - drag.box.left) / drag.box.width, 1) * session.duration * 100) / 100);
    const from = at(drag.x), to = Math.min(session.duration, at(event.clientX));
    const r = {...drag.original};
    if (drag.action === 'new') {
      Object.assign(r, {start: Math.min(from, to), end: Math.max(from, to), mode:'slide_end', editable:true});
    } else if (drag.action === 'move') {
      const length = round(r.end - r.start);
      r.start = round(clamp(r.start + to - from, session.duration - length));
      r.end = round(r.start + length);
    } else {
      r[drag.action] = to;
    }
    session.owner = ANNOTATIONS_WS.selectedAnnotationId;
    session.draft = r;
    session.error = problem(r, drag.action === 'new' ? 1 : selected()?.target?.path_strokes?.length || 1);
    paint();
  }

  function stopPointer(event) {
    const drag = session?.drag;
    if (!drag || drag.id !== event.pointerId) return;
    const r = session.draft;
    Object.assign(session, {drag:null, draft:drag.prev, owner:drag.owner, error:drag.error});
    if (event.type === 'pointercancel') {paint(); return;}
    if (!drag.moved) {
      seek((event.clientX - drag.box.left) / drag.box.width * session.duration);
      return;
    }
    if (drag.action === 'new') {
      if (ANNOTATIONS_ED.freehandStrokes.length || session.error) {
        if (commit(r)) seek(r.start);
      } else newRange(r.start, r.end);
    } else if (commit(r)) seek(drag.action === 'end' ? r.end : r.start);
  }

  function keyTrim(e) {
    if (!['ArrowLeft','ArrowRight'].includes(e.key) || !allowed()) return;
    const edge = e.target.dataset.trim;
    const r = range();
    if (!r || !edge || !r.editable) return;
    e.preventDefault();
    const next = round(clamp(r[edge] + (e.key === 'ArrowLeft' ? -1 : 1) * (e.shiftKey ? 1 : .01), session.duration));
    if (commit({...r, [edge]:next})) seek(next);
  }

  function dispose() {
    if (!session) return;
    session.abort.abort();
    session.waveCleanup?.();
    session.audio.pause();
    cancelAnimationFrame(session.animation);
    session = null;
  }

  function bind() {
    dispose();
    const audio = el('range').querySelector('audio');
    const s = session = {page: ANNOTATIONS_WS.page, audio, duration:0, missing:false, abort:new AbortController()};
    const listen = (node, type, fn) => node?.addEventListener(type, fn, {signal:s.abort.signal});
    const canvas = el('waveform');
    canvas.getContext('2d')?.clearRect(0,0,canvas.width,canvas.height);
    const ready = () => {
      if (!current() || session !== s || !(audio.duration > 0) || !Number.isFinite(audio.duration)) return;
      const actual = s.page.audio_content_duration_sec;
      s.duration = Math.floor(Math.min(audio.duration, actual > 0 ? actual : Infinity) * 1000) / 1000;
      s.missing = false;
      el('time-ruler').replaceChildren();
      for (let i = 0; i <= 4; i++) {
        const span = document.createElement('span');
        span.textContent = clock(i * s.duration / 4).slice(0,-3);
        el('time-ruler').appendChild(span);
      }
      updateClock(); paint();
      if (!s.waveCleanup) s.waveCleanup = attachAnnotationWaveform(audio, canvas, () => {
        if (current() && session === s) hint('波形暂不可用，仍可拖选音频区间。');
      });
    };
    listen(audio,'loadedmetadata', ready);
    listen(audio,'error', () => {
      if (!current() || session !== s) return;
      s.duration = 0; s.missing = true;
      paint(); updateClock();
    });
    for (const event of ['play','pause','seeked','ended','timeupdate']) listen(audio,event,updateClock);
    listen(el('range-new'),'click',preset);
    listen(el('range-goto-narration'),'click',() => navigateToStepForReview(6));
    listen(el('range-play'),'click',() => {
      if (!allowed()) return;
      if (!audio.paused) {audio.pause(); return;}
      if (audio.currentTime >= s.duration - .001) audio.currentTime = 0;
      audio.play().catch(() => hint('无法播放本页音频，请检查音频文件。',true));
    });
    for (const node of [el('wave-track'), el('time-clips')]) {
      listen(node,'pointerdown',startPointer);
      listen(node,'pointermove',movePointer);
      listen(node,'pointerup',stopPointer);
      listen(node,'pointercancel',stopPointer);
    }
    listen(el('wave-track'),'keydown',keyTrim);
    listen(document,'keydown',event => {
      if (event.key !== 'Escape' || !current() || !el('range').getClientRects().length) return;
      if (session.drag) {
        stopPointer({type:'pointercancel', pointerId:session.drag.id});
      } else if (ANNOTATIONS_ED.repair) cancelAnnotationRepair();
      else if (session.error && !ANNOTATIONS_ED.freehandStrokes.length) {
        clearDraft(); paint();
      }
    });
    listen(el('time-clips'),'click',e => {
      if (e.detail !== 0 || !canLeave()) return; // keyboard activation
      const id = e.target.closest('[data-annotation-id]')?.dataset.annotationId;
      if (id) {selectAnnotationItem(id); if (range()) seek(range().start);}
    });
    for (const edge of ['start','end']) {
      const input = el('range-' + edge);
      listen(input,'change',() => {
        const r = range() || {start:0,end:.6,mode:'slide_end',editable:true};
        const value = input.valueAsNumber;
        if (commit({...r,[edge]:value})) seek(value);
      });
      listen(input,'keydown',e => {
        if (e.key === 'Enter') input.blur();
        if (e.key === 'Escape' && !ANNOTATIONS_ED.freehandStrokes.length) {
          const previous = rangeOf(selected())?.[edge];
          input.value = Number.isFinite(previous) ? String(previous) : '';
          clearDraft(); input.blur(); paint();
        }
      });
    }
    listen(el('range-mode'),'change',e => {
      const r = range();
      if (r?.editable) commit({...r, mode:e.target.value});
    });
    listen(el('range-redraw'),'click',() => {if (canLeave()) beginAnnotationRepair('freehand');});
    listen(el('range-delete'),'click', deleteAnnotationSelection);
    el('time-ruler').replaceChildren();
    audio.pause();
    audio.src = '/api/projects/' + encodeURIComponent(ANNOTATIONS_WS.projectId) + '/slides/' + encodeURIComponent(s.page.slide_id) + '/audio';
    updateClock();
  }

  function render() {
    if (!el('wave-track') || !ANNOTATIONS_WS.page.slide_id || annotationPrerequisitesBlocked()) return;
    if (!current()) bind();
    if (session.owner !== ANNOTATIONS_WS.selectedAnnotationId && !session.drag) clearDraft();
    paint();
  }

  return {render, range, rangeOf, problem, apply, dispose, canLeave, hasUnsaved, clearDraft, preset,
    pause: () => session?.audio.pause(),
    error: message => hint(message, true),
    remap: map => {if (session && map.has(session.owner)) session.owner = map.get(session.owner);},
    active: () => !!current(),
    ready: () => !!allowed(),
  };
})();
