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
  const allowed = () => current() && session.duration > 0 && !session.page.clockStale && !ANNOTATIONS_WS.switchingPage;
  const pct = n => (100 * clamp(n / session.duration, 1)) + '%';

  // Trimming and translating are different operations. Only a native audio
  // range can be trimmed, but a resolved/legacy item can move as a whole.
  function rangeOf(item) {
    if (!item) return null;
    const t = item.timing || {};
    const manual = t.trigger_mode === 'manual';
    const cue = !manual && annotationListeningCue(item);
    if (manual ? !Number.isFinite(t.manual_start_sec) : !cue || t.trigger_mode !== 'anchor_start') return null;
    const start = manual
      ? t.manual_start_sec - (t.time_reference === 'audio' ? 0 : ANNOTATIONS_WS.page.audio_start_sec || 0)
      : cue.start + Number(t.offset_sec || 0);
    if (!Number.isFinite(start)) return null;
    const duration = t.hold_mode === 'duration';
    const end = Number.isFinite(t.manual_end_sec) ? t.manual_end_sec :
      start + Number(t.draw_duration_sec || .6) + (duration ? Number(t.hold_duration_sec || 0) + Number(t.exit_duration_sec || 0) : 0);
    const editable = manual && t.time_reference === 'audio' && ['slide_end', 'duration'].includes(t.hold_mode)
      && !t.exit_duration_sec && item.status?.content !== 'disabled';
    const allowAiDurationTrim = !manual && t.trigger_mode === 'anchor_start'
      && item.status?.content !== 'disabled' && t.hold_mode !== 'duration';
    if (!Number.isFinite(end) || end <= start) return null;
    return {start: round(start), end: round(end), mode: t.hold_mode || 'slide_end',
      editable, allowAiDurationTrim, movable: item.status?.content !== 'disabled'};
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
    if (r.start < 0 || r.start > 3600 || r.end > session.duration + 1e-6 || (r.mode !== 'duration' && r.end > 3600))
      return '请把区间放在本页音频内（0 至 ' + session.duration.toFixed(2) + ' 秒）。';
    if (d <= 0) return '结束时间必须晚于起笔时间。';
    const hold = r.mode === 'duration';
    if (d > (hold ? 120 : 10)) return hold ? '显示区间最长 120 秒。' : '单次绘制最长 10 秒，请缩短区间或分两条画。';
    const minimum = (4 * Math.max(1, strokes) - 2) / 30;
    if (d + 1e-6 < minimum + (hold ? .2 : 0))
      return '这段时间太短，' + strokes + ' 笔至少需要 ' + (Math.ceil((minimum + (hold ? .2 : 0)) * 100) / 100) + ' 秒。';
    if (!hold && Number.isFinite(session.page.slide_duration_sec)) {
      const last = session.page.slide_duration_sec - .2;
      if (Math.ceil((r.end + (session.page.audio_start_sec || 0)) * 30 - 1e-7) > last * 30 + 1e-6)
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

  // Translate by a delta in audio seconds without ever baking a speech
  // anchor into a manual timestamp or recomputing hold/draw/fade durations.
  function translated(item, original, delta) {
    if (!original?.movable || !Number.isFinite(delta)) return {error:'请先选择可以定位的批注。'};
    const start = round(original.start + delta), end = round(original.end + delta);
    const timing = {...item.timing};
    if (start < 0 || end > session.duration + 1e-6) return {error:'已到本页音频边界，未移动批注。'};
    if (timing.trigger_mode === 'anchor_start') {
      timing.offset_sec = round((timing.offset_sec || 0) + delta);
      if (Math.abs(timing.offset_sec) > 5) return {error:'相对触发词最多偏移 5 秒，请换一个触发词。'};
    } else {
      timing.manual_start_sec = round(timing.manual_start_sec + delta);
      if (timing.manual_start_sec < 0 || timing.manual_start_sec > 3600)
        return {error:'起笔时间必须在 0 至 3600 秒之间。'};
      if (Number.isFinite(timing.manual_end_sec)) {
        timing.manual_end_sec = round(timing.manual_end_sec + delta);
        const error = problem({...original, start, end}, item.target?.path_strokes?.length || 1);
        if (error) return {error};
      }
      if (timing.calibration_stale) timing.calibration_stale = false;
    }
    // Do not let the renderer silently compress a drawing against the page end.
    const delay = session.page.audio_start_sec || 0;
    const last = session.page.slide_duration_sec;
    if (Number.isFinite(last) && !Number.isFinite(timing.manual_end_sec)
      && Math.ceil((start + delay) * 30 - 1e-7) + Math.ceil(timing.draw_duration_sec * 30 - 1e-7)
        > (last - .2) * 30 + 1e-6) return {error:'本页末尾需留出 0.2 秒展示完整笔迹。'};
    return {timing, start};
  }

  function trimAiDrawDuration(item, original, nextEndSec) {
    if (!item || !original?.allowAiDurationTrim || !Number.isFinite(nextEndSec)) {
      return {error:'无法调整该批注的绘制时长。'};
    }
    const draw = round(nextEndSec - original.start);
    if (draw < 0.2 || draw > 5.0) return {error:'AI 批注绘制时长需在 0.2 至 5.0 秒之间。'};
    const delay = session.page.audio_start_sec || 0;
    const last = session.page.slide_duration_sec;
    if (Number.isFinite(last)
      && Math.ceil((original.start + delay) * 30 - 1e-7) + Math.ceil(draw * 30 - 1e-7)
        > (last - .2) * 30 + 1e-6) {
      return {error:'本页末尾需留出 0.2 秒展示完整笔迹。'};
    }
    return {timing: {...item.timing, draw_duration_sec: draw}, end: round(original.start + draw)};
  }

  function nudge(delta) {
    if (!allowed() || !Number.isFinite(delta) || !delta || !canLeave()) return false;
    flushAnnotationEditorEdits();
    const item = selected();
    const {timing, start, error} = translated(item, rangeOf(item), delta);
    if (error) { paint(); hint(error, true); return false; }
    pause();
    clearDraft();
    pushAnnotationHistory();
    queueAnnotationItemPatch(item.annotation_id, {timing});
    renderAnnotationItemEditor();
    seek(start);
    return true;
  }

  function pause() {
    if (!session) return;
    session.preview = null;
    session.audio.pause();
    updateClock();
  }

  function seek(t) {
    if (!allowed() || !Number.isFinite(t)) return;
    session.preview = null;
    session.audio.pause();
    session.audio.currentTime = clamp(t, session.duration);
    clearRebind();
    updateClock();
    if (!session.drag) revealTime(session.audio.currentTime);
  }

  // Only a completed user seek changes where the next pen stroke belongs.
  // Audition, nudging, cancelled drags and selection all use plain seek().
  function seekForDrawing(t) {
    if (!allowed() || !Number.isFinite(t)) return;
    seek(t);
    if (session.error || ANNOTATIONS_ED.repair || ANNOTATIONS_WS.pendingNarrationAnchor
      || ANNOTATIONS_ED.freehandStrokes.length || ANNOTATIONS_ED.freehandPoints.length) return;
    // An untouched “＋ 新批注” is just a suggested range; a user-selected
    // interval, however, stays put while the user checks the narration.
    if (session.placeholder && !selected() && ANNOTATIONS_ED.drawMode === 'freehand') {
      clearDraft();
      paint();
      return;
    }
    if (!annotationFreehandGroupActive()) return;
    const r = range(), at = session.audio.currentTime;
    if (!r || (at >= r.start - 1e-6 && at <= r.end + 1e-6)) return;
    // Completed strokes are already queued/saved. Deselect only; do not create
    // an undo entry, allocate a placeholder or rewrite the old timing here.
    selectAnnotationItem(null);
    if (selected()) return;
    setAnnotationDrawMode('freehand');
    hint('已结束上一组，下一笔从播放头开始。');
  }

  function play() {
    const s = session;
    clearRebind();
    s.audio.play().catch(error => {
      if (s !== session || !current() || error.name === 'AbortError') return;
      pause();
      hint('无法播放本页音频，请检查音频文件。', true);
    });
  }

  function audition(loop = false) {
    const item = selected(), r = range();
    if (!allowed() || !r || (item && !r.movable) || session.drag || session.error || ANNOTATIONS_ED.repair) return;
    const start = item ? Math.max(0, r.start - .75) : r.start;
    // Audition the actual drawing, not a potentially very long static hold.
    const end = item ? Math.min(session.duration, r.start + (item.timing.draw_duration_sec || .6) + .75) : r.end;
    if (end <= start) return;
    seek(start);
    session.preview = {start, end, id:item?.annotation_id, loop};
    play();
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

  // Keep the requested start. Near the last frame shorten only the suggested
  // draw, never silently move the new stroke earlier than the playhead.
  function playheadRange() {
    const page = session.page;
    const endLimit = Number.isFinite(page.slide_duration_sec)
      ? Math.min(session.duration, Math.floor((page.slide_duration_sec - .2) * 30 + 1e-7) / 30
        - (page.audio_start_sec || 0)) : session.duration;
    const start = round(session.audio.currentTime);
    const end = Math.floor(Math.min(endLimit, start + .6) * 1e6 + 1e-7) / 1e6;
    return {start, end, mode:'slide_end', editable:true};
  }

  function updateRangePlaceholders() {
    if (!allowed() || ANNOTATIONS_WS.selectedAnnotationId || session.draft) return;
    const r = playheadRange();
    el('range-start').placeholder = r.start.toFixed(2);
    el('range-end').placeholder = r.end > r.start ? r.end.toFixed(2) : '—';
  }

  function preset() {
    if (!allowed()) return;
    const {start, end} = playheadRange();
    if (end - start + 1e-6 < 2 / 30) {
      hint('离页尾太近，请将播放头往前移，给笔迹留出绘制和展示时间。', true);
      return;
    }
    pause();
    setCanvasPanning(false);
    newRange(start, end, true);
    if (session.placeholder) hint('直接在画面上画，松手即保存。也可以选「框选」圈住文字。');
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


  // The waveform, subtitle blocks, annotation clips and the playhead all use
  // one coordinate system. Scroll the track, never the whole workspace.
  function revealTime(time) {
    const scroll = el('track-scroll');
    if (!scroll || session.zoom <= 1) return;
    const x = time / session.duration * el('track').clientWidth;
    if (x < scroll.scrollLeft || x > scroll.scrollLeft + scroll.clientWidth - 5)
      scroll.scrollLeft = x - scroll.clientWidth * .3;
  }

  function ruler() {
    const track = el('track'), node = el('time-ruler');
    const width = track.clientWidth, duration = session.duration;
    node.setAttribute('aria-valuemin', '0');
    node.setAttribute('aria-valuemax', String(duration));
    if (!duration || !width) {node.replaceChildren(); return;}
    const steps = [.01,.02,.05,.1,.2,.5,1,2,5,10,15,30,60,120,300,600,900,1800,3600];
    const step = steps.find(value => value * width / duration >= 78) || duration;
    const ticks = document.createDocumentFragment();
    const mark = t => {
      const span = document.createElement('span');
      span.style.left = pct(t);
      span.textContent = clock(t).replace(/\.00$/, '');
      ticks.append(span);
    };
    mark(0);
    for (let i = 1; i * step < duration - duration * 74 / width; i++) mark(round(i * step));
    mark(duration);
    node.replaceChildren(ticks);
  }

  function zoom(factor) {
    if (!allowed() || session.drag) return;
    const scroll = el('track-scroll'), track = el('track');
    const at = session.audio.currentTime / session.duration;
    const x = at * track.clientWidth - scroll.scrollLeft;
    const anchor = x >= 0 && x <= scroll.clientWidth ? x : scroll.clientWidth / 2;
    session.zoom = Math.max(1, Math.min(32, factor));
    track.style.width = (100 * session.zoom) + '%';
    scroll.scrollLeft = at * track.clientWidth - anchor;
    ruler();
    paint();
  }

  // The viewport is not a scroll container: dragging, keys and selection all
  // use one transform, so cropping never changes the annotation coordinates.
  const canvasViewport = () => el('canvas-viewport');
  const canvasFrame = () => el('canvas-frame');
  const canvasZoomLevels = [1, 1.25, 1.5, 2, 3, 4];
  function canvasMetrics() {
    const viewport = canvasViewport();
    if (!viewport?.clientWidth || !viewport.clientHeight || !session) return null;
    const {clientWidth:w, clientHeight:h} = viewport;
    const inset = parseFloat(getComputedStyle(viewport).getPropertyValue('--annotation-canvas-inset')) || 0;
    const {width,height} = getProjectCanvasGeometry();
    const fit = Math.min((w - 2*inset) / width, (h - 2*inset) / height);
    return {w, h, fw:width * fit * session.canvasZoom, fh:height * fit * session.canvasZoom};
  }

  function applyCanvasPan(metrics = canvasMetrics()) {
    if (!session || session.canvasZoom === 1 || !metrics?.fw || !metrics.fh) return;
    const {w,h,fw,fh} = metrics;
    const bound = (delta, visible, size) => size <= visible ? (visible - size) / 2 :
      Math.max(visible - size, Math.min(0, delta));
    const pan = session.canvasPan;
    pan.x = bound(pan.x, w, fw);
    pan.y = bound(pan.y, h, fh);
    canvasFrame().style.transform = 'translate(' + pan.x + 'px, ' + pan.y + 'px)';
    session.canvasCenter = {x:(w/2 - pan.x)/fw, y:(h/2 - pan.y)/fh};
  }

  function repositionCanvas(center, metrics = canvasMetrics()) {
    if (!metrics?.fw || !metrics.fh || !center) return;
    session.canvasPan = {x:metrics.w/2 - metrics.fw * center.x, y:metrics.h/2 - metrics.fh * center.y};
    applyCanvasPan(metrics);
  }

  function revealCanvasItem(item, center = false) {
    if (!session) return;
    const locate = el('canvas-locate');
    const target = item?.target?.polygons;
    const bounds = target?.length ? window.AnnotationsCore?.polygonBounds?.(target) : null;
    if (locate) locate.disabled = !bounds;
    if (session.canvasZoom === 1 || !bounds || session.canvasDrag) return;
    const metrics = canvasMetrics();
    if (!metrics?.fw || !metrics.fh) return;
    const {width,height} = getProjectCanvasGeometry();
    const {w,h,fw,fh} = metrics, pan = session.canvasPan;
    const align = (start, length, visible, delta) => {
      const margin = Math.min(24, visible / 8);
      const end = start + length;
      if (center || length > visible - 2*margin) return visible/2 - (start+end)/2;
      if (delta + start < margin) return margin - start;
      if (delta + end > visible - margin) return visible - margin - end;
      return delta;
    };
    pan.x = align(bounds.left / width * fw, bounds.width / width * fw, w, pan.x);
    pan.y = align(bounds.top / height * fh, bounds.height / height * fh, h, pan.y);
    applyCanvasPan(metrics);
  }

  function setCanvasZoom(zoom, focusSelected = false) {
    const viewport = canvasViewport(), frame = canvasFrame();
    if (!viewport || !frame || !session) return;
    const expanded = zoom > 1, center = session.canvasCenter || {x:.5, y:.5};
    const previousZoom = session.canvasZoom;
    if (!expanded) setCanvasPanning(false);
    session.canvasZoom = zoom;
    viewport.classList.toggle('annotation-canvas-expanded', expanded);
    viewport.style.setProperty('--annotation-canvas-zoom', zoom);
    const expand = el('expand'), controls = el('canvas-navigation');
    if (expand) {
      expand.setAttribute('aria-pressed', String(expanded));
      expand.textContent = expanded ? '恢复大小' : '放大画面';
    }
    const pan = el('pan');
    if (pan) pan.hidden = !expanded;
    if (controls) controls.hidden = !expanded;
    const output = el('canvas-zoom-level');
    if (output) output.textContent = Math.round(zoom*100) + '%';
    if (el('canvas-less')) el('canvas-less').disabled = zoom <= canvasZoomLevels[1];
    if (el('canvas-more')) el('canvas-more').disabled = zoom >= canvasZoomLevels.at(-1);
    const owner = session;
    cancelAnimationFrame(owner.canvasLayoutFrame);
    if (expanded) {
      // Let the new absolute frame, including its width and image aspect ratio,
      // finish layout before clamping the transform against its real bounds.
      owner.canvasLayoutFrame = requestAnimationFrame(() => {
        owner.canvasLayoutFrame = null;
        if (session !== owner || owner.canvasZoom !== zoom) return;
        repositionCanvas(center);
        revealCanvasItem(selected(), focusSelected && previousZoom === 1);
      });
    } else {
      owner.canvasLayoutFrame = null;
      frame.style.transform = '';
      session.canvasPan = {x:0, y:0};
      session.canvasCenter = null;
    }
  }

  function stepCanvasZoom(direction) {
    const i = canvasZoomLevels.indexOf(session.canvasZoom);
    setCanvasZoom(canvasZoomLevels[Math.max(1, Math.min(canvasZoomLevels.length-1, i+direction))]);
  }

  function setCanvasPanning(active) {
    const viewport = canvasViewport();
    const pan = el('pan');
    if (!viewport || !session || (active && session.canvasZoom === 1)) return;
    if (active && !canLeave()) return;
    if (active && ANNOTATIONS_ED.drawMode) setAnnotationDrawMode(null);
    if (!active && session.canvasDrag) {
      const {id} = session.canvasDrag;
      session.canvasDrag = null;
      if (viewport.hasPointerCapture?.(id)) viewport.releasePointerCapture(id);
    }
    session.canvasPanning = active;
    viewport.classList.toggle('annotation-canvas-panning', active);
    pan?.setAttribute('aria-pressed', String(active));
    if (pan) pan.textContent = active ? '停止移动' : '移动画面';
    const select = el('btn-select');
    const picking = !active && !ANNOTATIONS_ED.drawMode;
    select?.classList.toggle('active', picking);
    select?.setAttribute('aria-pressed', String(picking));
  }

  function startCanvasPan(event) {
    const viewport = canvasViewport();
    if (!session || session.canvasZoom === 1 || !session.canvasPanning || event.button !== 0
      || ANNOTATIONS_ED.drawMode || !viewport?.contains(event.target)) return;
    event.preventDefault();
    event.stopPropagation();
    viewport.setPointerCapture?.(event.pointerId);
    session.canvasDrag = {id: event.pointerId, x: event.clientX, y: event.clientY,
      originX: session.canvasPan.x, originY: session.canvasPan.y};
  }

  function moveCanvasPan(event) {
    const drag = session?.canvasDrag;
    if (!drag || drag.id !== event.pointerId) return;
    event.preventDefault();
    session.canvasPan.x = drag.originX + event.clientX - drag.x;
    session.canvasPan.y = drag.originY + event.clientY - drag.y;
    applyCanvasPan();
  }

  function stopCanvasPan(event) {
    if (!session?.canvasDrag || session.canvasDrag.id !== event.pointerId) return;
    session.canvasDrag = null;
  }

  function keyCanvasPan(event) {
    if (!session?.canvasPanning || session.canvasDrag) return;
    const dir = {ArrowLeft:[1,0], ArrowRight:[-1,0], ArrowUp:[0,1], ArrowDown:[0,-1]}[event.key];
    if (!dir) return;
    event.preventDefault();
    const step = event.shiftKey ? 160 : 40;
    session.canvasPan.x += dir[0] * step;
    session.canvasPan.y += dir[1] * step;
    applyCanvasPan();
  }

  // Move the existing review cards together, rather than painting duplicates.
  // This keeps visual order, assistive-technology order, inputs and state aligned.
  function layoutAnnotationInspector() {
    const workbench = el('workspace-body');
    const inspector = el('inspector');
    const timeline = el('range');
    const rail = workbench?.querySelector('.annotation-review-column');
    if (!workbench?.clientWidth || !inspector || !timeline || !rail) return;
    const narrow = workbench.getBoundingClientRect().width < 720;
    const parent = narrow ? timeline.parentElement : rail;
    const projectReview = el('project-review');
    const anchor = narrow ? timeline : rail.querySelector('.annotation-reference-tools');
    const nodes = [projectReview, inspector].filter(Boolean);
    const ordered = nodes.every(node => node.parentElement === parent)
      && (!projectReview || projectReview.nextElementSibling === inspector)
      && (anchor ? inspector.nextElementSibling === anchor : true);
    if (ordered) return;
    const focus = nodes.some(node => node.contains(document.activeElement)) ? document.activeElement : null;
    for (const node of nodes) {
      if (typeof parent.moveBefore === 'function') parent.moveBefore(node, anchor);
      else parent.insertBefore(node, anchor);
    }
    if (focus && document.activeElement !== focus) focus.focus({preventScroll:true});
  }

  function validInterval(o) {
    return o && Number.isFinite(o.start_sec) && Number.isFinite(o.end_sec)
      && o.start_sec >= 0 && o.start_sec < o.end_sec && o.start_sec < session.duration;
  }

  function clearRebind() {
    if (!session?.rebind) return;
    session.rebind = null;
    el('cue-rebind')?.remove();
  }

  function onCueWord(word, cue) {
    seek(word.start_sec);
    const item = selected();
    if (!item || item.status?.content === 'disabled' || ANNOTATIONS_ED.repair || session.error
      || typeof window.annotationRebindToWord !== 'function') return;
    // A click only seeks. Destructive re-linking requires a second explicit
    // action, invalidated on navigation, alignment refresh or selection change.
    const s = session, id = item.annotation_id;
    s.rebind = {id, word, cue};
    const button = document.createElement('button');
    button.type = 'button';
    button.id = 'annotation-cue-rebind';
    button.className = 'secondary compact-action-btn';
    button.textContent = '改用「' + word.text + '」触发';
    button.title = '仅更换所选批注的触发词：' + word.text;
    button.addEventListener('click', () => {
      if (s !== session || !allowed() || s.rebind?.word !== word || id !== selected()?.annotation_id
        || !s.page.narration_cues?.includes(cue) || !cue.words.includes(word) || !canLeave()) return;
      pause();
      flushAnnotationEditorEdits();
      clearRebind();
      window.annotationRebindToWord(word, cue);
    });
    el('cue-current').append(button);
  }

  function buildCues() {
    const s = session, source = s.page.narration_cues;
    if (s.cueSource === source && s.cueDuration === s.duration) return;
    clearRebind();
    s.cueSource = source;
    s.cueDuration = s.duration;
    s.shown = undefined;
    s.activeCue = s.activeWord = null;
    const track = el('cue-track');
    track.replaceChildren();
    s.cues = (Array.isArray(source) ? source : []).filter(cue =>
      validInterval(cue) && typeof cue.text === 'string' && cue.text.trim() && cue.beat_id)
      .sort((a,b) => a.start_sec - b.start_sec);
    for (const [index, cue] of s.cues.entries()) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'annotation-cue-clip';
      button.dataset.cueIndex = index;
      button.dataset.beatId = cue.beat_id;
      button.title = '跳到 ' + clock(cue.start_sec) + ' · ' + cue.text;
      button.textContent = cue.text;
      button.style.left = pct(cue.start_sec);
      button.style.width = pct(Math.min(s.duration, cue.end_sec) - cue.start_sec);
      button.addEventListener('click', () => seekForDrawing(cue.start_sec));
      track.append(button);
    }
    track.hidden = !s.cues.length;
  }

  // Unicode code points, not UTF-16 offsets. Punctuation and unaligned text
  // stay ordinary text: a sentence cue never invents word-level precision.
  function showCue(cue, currentCue) {
    clearRebind();
    const output = el('cue-current');
    output.replaceChildren();
    session.words = [];
    session.activeWord = null;
    if (!cue) {
      output.textContent = session.cues.length ? '已到最后一句之后。' :
        '暂无对齐字幕，可拖动时间尺试听，或在音频轨上拖选区间。';
      return;
    }
    const prefix = document.createElement('span');
    prefix.className = 'annotation-cue-label';
    const text = document.createElement('div');
    text.className = 'annotation-cue-text';
    const chars = Array.from(cue.text);
    let offset = 0;
    for (const word of Array.isArray(cue.words) ? cue.words : []) {
      if (!validInterval(word) || !Array.isArray(word.range)
        || word.start_sec < cue.start_sec || word.end_sec > cue.end_sec + 1e-6) continue;
      const [from,to] = word.range;
      if (!Number.isInteger(from) || !Number.isInteger(to) || from < offset || to <= from
        || to > chars.length || chars.slice(from,to).join('') !== word.text || !word.text.trim()) continue;
      text.append(chars.slice(offset,from).join(''));
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'annotation-cue-word';
      button.textContent = word.text;
      button.title = '定位到 ' + clock(word.start_sec) + ' · ' + word.text;
      button.addEventListener('click', () => onCueWord(word, cue));
      text.append(button);
      session.words.push({word, button});
      offset = to;
    }
    text.append(chars.slice(offset).join(''));
    prefix.textContent = currentCue ? (session.words.length ? '点词定位' : '按句定位') : '下一句';
    output.append(prefix, text);
  }

  function updateCues(t) {
    const s = session;
    const index = s.cues.findIndex(cue => t >= cue.start_sec && t < cue.end_sec);
    const following = s.cues.find(cue => cue.start_sec > t);
    const cue = s.cues[index] || following || null;
    if (s.shown !== cue || s.activeCue !== index) {
      const track = el('cue-track');
      track.children[s.activeCue]?.removeAttribute('aria-current');
      if (index >= 0) track.children[index]?.setAttribute('aria-current', 'true');
      s.shown = cue;
      s.activeCue = index;
      showCue(cue, index >= 0);
    }
    const active = s.words.find(({word}) => t >= word.start_sec && t < word.end_sec);
    if (active !== s.activeWord) {
      s.activeWord?.button.removeAttribute('aria-current');
      s.activeWord = active;
      if (active) {
        const button = active.button, text = button.parentElement;
        button.setAttribute('aria-current','true');
        if (button.offsetLeft < text.scrollLeft || button.offsetLeft + button.offsetWidth > text.scrollLeft + text.clientWidth)
          text.scrollLeft = Math.max(0, button.offsetLeft - text.clientWidth / 3);
      }
    }
    const previous = index >= 0 ? s.cues[index - 1] : s.cues.findLast(cue => cue.end_sec <= t);
    s.previous = previous; s.following = following;
    el('cue-prev').disabled = !allowed() || !previous;
    el('cue-next').disabled = !allowed() || !following;
  }

  function updateClock() {
    if (!current()) return;
    const s = session, {audio, duration, preview} = s;
    if (preview && (audio.currentTime >= preview.end || audio.ended)) {
      if (preview.loop) {
        audio.currentTime = preview.start;
        if (audio.paused) play();
      } else {
        s.preview = null;
        audio.pause();
        audio.currentTime = preview.end;
      }
    } else if (duration && !audio.paused && audio.currentTime >= duration) audio.pause();
    const t = Math.min(audio.currentTime || 0, duration);
    const playing = !audio.paused && !audio.ended;
    updateRangePlaceholders();
    el('range-clock').textContent = clock(t) + ' / ' + clock(duration);
    el('playhead').style.left = duration ? pct(t) : '0';
    el('time-ruler').setAttribute('aria-valuenow', String(round(t)));
    el('time-ruler').setAttribute('aria-valuetext', clock(t));
    const section = el('range');
    section.dataset.playing = String(playing);
    const button = el('range-play');
    button.textContent = playing ? '暂停' : '播放';
    button.setAttribute('aria-label', playing ? '暂停本页音频' : '播放本页音频');
    el('range-loop').setAttribute('aria-pressed', String(!!s.preview?.loop));
    el('range-audition').textContent = s.preview ? '停止试听' : !selected() && range() ? '试听选段' : '试听这笔';
    updateCues(t);
    if (playing) revealTime(t);
    if (s.lastTime !== t || s.lastPlaying !== playing) {
      s.lastTime = t; s.lastPlaying = playing;
      section.dispatchEvent(new CustomEvent('annotation-clock', {detail:{time:t, playing}}));
    }
    cancelAnimationFrame(s.animation);
    if (playing) s.animation = requestAnimationFrame(updateClock);
  }

  function paintClips() {
    const clips = el('time-clips');
    const focusId = clips.contains(document.activeElement) ? document.activeElement.dataset.annotationId : null;
    let restoreFocus;
    const rows = [];
    const pixels = Math.max(1, clips.clientWidth);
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
      btn.dataset.movable = String(r.movable);
      btn.setAttribute('aria-pressed', String(active));
      const number = window.AnnotationReview?.numberFor?.(item.annotation_id) || String(index + 1).padStart(2, '0');
      const name = item.anchor?.quote || (item.target?.path_strokes?.length ? '手绘' : '框选');
      btn.title = '批注 ' + number + ' · ' + name + ' · ' + r.start.toFixed(2) + '–' + r.end.toFixed(2) + ' 秒' +
        (item.timing?.hold_mode === 'slide_end' ? ' · 画完保留到翻页' : '') +
        (r.movable ? ' · 可拖动整笔' : ' · 已禁用');
      btn.setAttribute('aria-label', btn.title);
      const label = document.createElement('span');
      const start = Math.max(0, r.start), end = Math.min(session.duration, r.end);
      const width = pixels * (end - start) / session.duration;
      label.textContent = width < 55 ? number : number + '  ' + name;
      btn.append(label);
      // Keep a readable number even at fit zoom; the actual bar still spans
      // the exact time range. Reserve label space when packing adjacent clips.
      const min = 25 * session.duration / pixels;
      const alignEnd = width < 24 && start + min > session.duration;
      btn.classList.toggle('is-compact', width < 24);
      btn.classList.toggle('at-end', alignEnd);
      let row = rows.findIndex(right => right <= (alignEnd ? end - min : start));
      if (row < 0) row = rows.length;
      rows[row] = alignEnd ? end : Math.max(end, start + min);
      Object.assign(btn.style, {left: pct(start), top: (30 * row) + 'px', width: pct(end - start)});
      if (item.status?.content === 'disabled') btn.classList.add('is-disabled');
      if (focusId === item.annotation_id) restoreFocus = btn;
      result.append(btn);
    }
    // Render anchor-unresolved active items as dashed placeholders on their beat
    // span using a distinct class so existing .annotation-time-clip counts stay exact.
    const unresolved = session.page.items
      .map((item, index) => ({item, index}))
      .filter(({item}) => item.status?.content !== 'disabled' && !rangeOf(item));
    for (const {item, index} of unresolved) {
      const beatCue = session.cues.find(c => c.beat_id === item.anchor?.beat_id);
      const start = beatCue ? Math.max(0, beatCue.start_sec) : 0;
      const end = beatCue
        ? Math.min(session.duration, Math.max(start + 0.6, beatCue.end_sec))
        : Math.min(session.duration, Math.max(0.6, session.duration * 0.12));
      if (!(end > start)) continue;
      const btn = document.createElement('button');
      const active = ANNOTATIONS_WS.selectedAnnotationId === item.annotation_id;
      btn.className = 'annotation-unresolved-clip' + (active ? ' selected' : '');
      btn.type = 'button';
      btn.dataset.annotationId = item.annotation_id;
      const number = window.AnnotationReview?.numberFor?.(item.annotation_id) || String(index + 1).padStart(2, '0');
      const name = item.anchor?.quote || '待定位批注';
      btn.title = '未对齐语音 · 批注 ' + number + ' · ' + name + ' · 点击选中后可在字幕点词或拖选时间';
      btn.setAttribute('aria-label', btn.title);
      const label = document.createElement('span');
      label.textContent = number + ' · 未对齐 ' + name;
      btn.append(label);
      const row = rows.length;
      rows.push(end);
      Object.assign(btn.style, {left: pct(start), top: (30 * row) + 'px', width: pct(end - start)});
      result.append(btn);
    }
    clips.replaceChildren(result);
    clips.style.setProperty('--annotation-track-rows', String(Math.max(1, rows.length)));
    restoreFocus?.focus({preventScroll:true});
  }

  function paint() {
    if (!current()) return;
    const item = selected(), r = range();
    if (session.page.clockStale) {
      if (!session.audio.paused || session.preview) pause();
      clearRebind();
    }
    if (session.preview && (session.preview.id !== item?.annotation_id || !r || (item && !r.movable))) pause();
    if (session.rebind && (session.rebind.id !== item?.annotation_id || ANNOTATIONS_ED.repair
      || session.error || item.status?.content === 'disabled')) clearRebind();
    buildCues();
    const ready = allowed();
    const editing = !session.drag && !session.error;
    const editable = ready && (!item || !!r?.editable) && !ANNOTATIONS_ED.repair;
    const disabled = !item || item.status?.content === 'disabled';
    const selection = el('range-selection');
    selection.hidden = !ready || !r || !(r.end > r.start) || r.end <= 0 || r.start >= session.duration;
    if (!selection.hidden) {
      selection.style.left = pct(r.start);
      selection.style.width = pct(Math.min(session.duration, r.end) - Math.max(0, r.start));
      selection.dataset.movable = String(!session.placeholder && (r.editable || r.movable));
      if (session.drag?.action === 'move' && item) {
        const active = el('time-clips').querySelector('.selected');
        if (active) {
          active.style.left = selection.style.left;
          active.style.width = selection.style.width;
        }
      }
    }
    for (const h of selection.querySelectorAll('[data-trim]')) {
      const canTrimHandle = editable || (h.dataset.trim === 'end' && ready && !!r?.allowAiDurationTrim && !ANNOTATIONS_ED.repair);
      h.disabled = !canTrimHandle;
      h.hidden = !canTrimHandle;
      h.setAttribute('aria-label', h.dataset.trim === 'start' ? '调整起笔时间' : r?.mode === 'duration' ? '调整消失时间' : '调整画完时间');
    }
    for (const edge of ['start','end']) {
      const field = el('range-' + edge);
      field.disabled = !editable;
      field.max = String(session.duration || 0);
      if (session.drag || document.activeElement !== field) {
        field.value = r ? (Number.isFinite(r[edge]) ? String(r[edge]) : '') : '';
        field.placeholder = item && !r ? '未定位' : edge === 'start' ? '0.00' : '0.60';
      }
    }
    updateRangePlaceholders();
    el('range-end-label').textContent = r?.mode === 'duration' ? '消失' : '画完';
    const mode = el('range-mode');
    mode.disabled = !editable || !r;
    mode.value = r?.mode || item?.timing?.hold_mode || 'slide_end';
    el('range-delete').disabled = !item || !!ANNOTATIONS_ED.repair;
    el('range-delete').textContent = item && disabled ? '恢复此笔' : '忽略此笔';
    el('range-redraw').disabled = disabled || !ready || !!ANNOTATIONS_ED.repair;
    el('inspector').dataset.hasSelection = String(!!item || !!r);
    el('range-new').disabled = !ready || !!ANNOTATIONS_ED.repair;
    el('range-play').disabled = !ready;
    const canListen = ready && r && (!item || r.movable) && !session.error && !ANNOTATIONS_ED.repair;
    for (const id of ['nudge-earlier', 'nudge-later']) el(id).disabled = !item || !canListen;
    for (const id of ['range-audition', 'range-loop']) el(id).disabled = !canListen;
    if (!session.preview) el('range-audition').textContent = !item && r ? '试听选段' : '试听这笔';
    el('zoom-in').disabled = !ready || session.zoom >= 32;
    el('zoom-out').disabled = !ready || session.zoom <= 1;
    el('zoom-fit').disabled = !ready;
    el('zoom-fit').title = '当前 ' + session.zoom + ' 倍，点击适合本页';
    el('time-ruler').setAttribute('aria-disabled', String(!ready));
    el('range-empty').hidden = !session.missing;
    el('range').dataset.audioState = ready ? 'ready' : session.missing ? 'missing' : 'loading';
    el('wave-track').setAttribute('aria-disabled', String(!ready));
    for (const name of ['region', 'freehand']) el('btn-' + name).disabled = !ready;
    if (el('btn-preview')) el('btn-preview').disabled = !ready || !session.page.items.some(i => i.status?.content !== 'disabled');
    if (session.page.clockStale) hint('旁白已更新，请重新打开本页再调整时间。', true);
    else if (!ready) hint(session.missing ? '缺少可播放的本页旁白。' : '正在读取音频…');
    else if (session.error) hint(session.error, true);
    else if (ANNOTATIONS_ED.repair) hint(ANNOTATIONS_ED.drawMode === 'region'
      ? '重新框选范围，或取消重画。'
      : '画完点“完成绘制”，或取消重画。');
    else if (item?.timing?.calibration_stale) hint('配音已更换，请重新试听，再拖动区间确认起笔。', true);
    else if (item && disabled) hint('已忽略，可点“恢复此笔”重新启用。');
    else if (item && !r) hint(item.__deferredAdd ? '请先在讲稿中选择关联短语。'
      : '拖动播放头试听，再点「以当前音频位置起笔」。');
    else if (item && !r.editable) hint(item.timing?.trigger_mode === 'anchor_start'
      ? (session.cues.some(cue => cue.words?.length) ? '拖动整笔只改时间。点字幕中的词，可以更换触发词。' : '拖动整笔只改时间，不改变讲稿关联。')
      : '拖动整笔可调整时间，不改变绘制时长。');
    else if (!r && ANNOTATIONS_ED.drawMode === 'freehand') hint('下一笔从播放头开始。');
    else if (!r) hint('拖选一段旁白，再到画面上勾画。');
    else hint(r.mode === 'duration' ? '在区间内显示，到右端消失。' : '从左端起笔，到右端画完，保留到翻页。');
    if (editing) paintClips();
    updateCues(session.audio.currentTime || 0);
    updateAnnotationConfirmButton();
  }


  function selectClip(id) {
    if (!allowed() || !id || !canLeave()) return false;
    selectAnnotationItem(id);
    const r = range();
    if (!window.AnnotationReview?.onSelect && r) seek(r.start);
    return id === selected()?.annotation_id;
  }

  function pointerTime(drag, x) {
    return Math.min(session.duration, Math.round(clamp((x - drag.box.left) / drag.box.width, 1)
      * session.duration * 100) / 100);
  }

  function startPointer(event) {
    if (!allowed() || event.button !== 0 || session.drag) return;
    const source = event.currentTarget;
    const scrub = source === el('time-ruler') || source === el('playhead');
    if (!scrub && (ANNOTATIONS_ED.repair || ANNOTATIONS_ED.regionStart || ANNOTATIONS_ED.freehandPoints.length)) return;
    const clip = event.target.closest('[data-annotation-id]');
    if (clip && !selectClip(clip.dataset.annotationId)) return;
    const original = range();
    if (clip && !original?.movable) return;
    const box = el('wave-track').getBoundingClientRect();
    if (!box.width) return;
    const edge = event.target.closest('[data-trim]')?.dataset.trim;
    const inRange = event.target.closest('#annotation-range-selection');
    const move = clip || (inRange && !session.placeholder && (original?.editable || original?.movable));
    const action = scrub ? 'scrub' : edge || (move ? 'move' : 'new');
    event.preventDefault();
    source.setPointerCapture(event.pointerId);
    pause();
    session.drag = {id:event.pointerId, x:event.clientX, box, action, original, clip:!!clip,
      selection:ANNOTATIONS_WS.selectedAnnotationId, position:session.audio.currentTime,
      prev:session.draft, owner:session.owner, error:session.error, moved:false};
    if (scrub) seek(pointerTime(session.drag,event.clientX));
  }

  function movePointer(event) {
    const drag = session?.drag;
    if (!drag || drag.id !== event.pointerId || !allowed()) return;
    const to = pointerTime(drag, event.clientX);
    if (drag.action === 'scrub') {seek(to); return;}
    if (!drag.moved && Math.abs(event.clientX - drag.x) < 3) return;
    drag.moved = true;
    const from = pointerTime(drag, drag.x);
    const r = {...drag.original};
    if (drag.action === 'new') {
      Object.assign(r, {start: Math.min(from, to), end: Math.max(from, to), mode:'slide_end', editable:true});
    } else if (drag.action === 'move') {
      const length = round(r.end - r.start);
      r.start = round(clamp(r.start + to - from, Math.max(0, session.duration - length)));
      r.end = round(r.start + length);
    } else {
      r[drag.action] = to;
    }
    session.owner = ANNOTATIONS_WS.selectedAnnotationId;
    session.draft = r;
    session.error = drag.action === 'move' && selected() && !drag.prev
      ? translated(selected(), drag.original, round(r.start - drag.original.start)).error
      : (drag.action === 'end' && drag.original?.allowAiDurationTrim && selected() && !drag.prev)
        ? trimAiDrawDuration(selected(), drag.original, r.end).error
        : problem(r, drag.action === 'new' ? 1 : selected()?.target?.path_strokes?.length || 1);
    paint();
  }

  function stopPointer(event) {
    const drag = session?.drag;
    if (!drag || drag.id !== event.pointerId) return;
    const r = session.draft;
    Object.assign(session, {drag:null, draft:drag.prev, owner:drag.owner, error:drag.error});
    if (event.type !== 'pointerup' || !allowed() || drag.selection !== ANNOTATIONS_WS.selectedAnnotationId) {
      if (drag.action === 'scrub') seek(drag.position);
      paint();
      return;
    }
    if (drag.action === 'scrub') {seekForDrawing(pointerTime(drag, event.clientX)); return;}
    if (!drag.moved) {
      // A click selects the clip at its start. Only blank space seeks to the
      // pointer, never to the middle of an already selected drawing.
      if (!drag.clip) seekForDrawing(pointerTime(drag, event.clientX));
      return;
    }
    if (drag.action === 'new') {
      if (ANNOTATIONS_ED.freehandStrokes.length || session.error) {
        if (commit(r)) seek(r.start);
      } else newRange(r.start, r.end);
    } else if (drag.action === 'move' && selected() && !drag.prev) {
      const delta = round(r.start - drag.original.start);
      if (delta) nudge(delta);
      else paint();
    } else if (drag.action === 'end' && drag.original?.allowAiDurationTrim && selected() && !drag.prev) {
      const item = selected();
      const res = trimAiDrawDuration(item, drag.original, r.end);
      if (res.error) { paint(); hint(res.error, true); }
      else {
        pause();
        flushAnnotationEditorEdits();
        pushAnnotationHistory();
        queueAnnotationItemPatch(item.annotation_id, {timing: res.timing});
        renderAnnotationItemEditor();
        seek(res.end);
      }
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
    if (session.canvasZoom > 1) setCanvasZoom(1);
    session.abort.abort();
    session.resize?.disconnect();
    session.waveCleanup?.();
    session.audio.pause();
    clearRebind();
    cancelAnimationFrame(session.animation);
    session = null;
  }

  function bind() {
    dispose();
    const audio = el('range').querySelector('audio');
    const s = session = {page: ANNOTATIONS_WS.page, audio, duration:0, missing:false, abort:new AbortController(),
      cues:[], words:[], zoom:1, canvasZoom:1, canvasPanning:false, canvasPan:{x:0,y:0}, canvasCenter:null};
    const listen = (node, type, fn) => node?.addEventListener(type, fn, {signal:s.abort.signal});
    const expand = el('expand');
    let pan = el('pan');
    if (!pan && expand?.parentNode) {
      pan = document.createElement('button');
      pan.id = 'annotation-pan';
      pan.type = 'button';
      pan.hidden = true;
      pan.className = 'secondary compact-action-btn';
      pan.textContent = '移动画面';
      pan.setAttribute('aria-pressed', 'false');
      pan.title = '在画面上拖动，也可用方向键移动';
      expand.after(pan);
    }
    listen(expand, 'click', () => setCanvasZoom(s.canvasZoom === 1 ? 2 : 1, true));
    listen(pan, 'click', () => setCanvasPanning(!s.canvasPanning));
    listen(pan, 'keydown', keyCanvasPan);
    listen(el('canvas-less'), 'click', () => stepCanvasZoom(-1));
    listen(el('canvas-more'), 'click', () => stepCanvasZoom(1));
    listen(el('canvas-locate'), 'click', () => revealCanvasItem(selected(), true));
    const viewport = canvasViewport();
    viewport?.addEventListener('pointerdown', startCanvasPan, {capture:true, signal:s.abort.signal});
    listen(viewport, 'pointermove', moveCanvasPan);
    listen(viewport, 'pointerup', stopCanvasPan);
    listen(viewport, 'pointercancel', stopCanvasPan);
    listen(viewport, 'lostpointercapture', stopCanvasPan);
    layoutAnnotationInspector();
    const mode = el('range-mode');
    if (!mode.querySelector('option[value="beat_end"]')) {
      // Read-only cue mode: a speech-bound mark does not persist until the
      // slide ends. Never mislabel it or allow new unanchored beat ranges.
      const beat = new Option('保留到本句结束', 'beat_end');
      beat.hidden = beat.disabled = true;
      mode.add(beat);
    }
    const canvas = el('waveform');
    el('track').style.width = '100%';
    el('track-scroll').scrollLeft = 0;
    canvas.style.transform = '';
    canvas.getContext('2d')?.clearRect(0,0,canvas.width,canvas.height);
    s.resize = new ResizeObserver(entries => {
      if (!current() || session !== s) return;
      if (entries.some(entry => entry.target === el('workspace-body'))) layoutAnnotationInspector();
      if (s.duration > 0 && !s.drag && entries.some(entry => entry.target === el('track-scroll'))) {
        ruler(); paintClips();
        revealTime(audio.currentTime);
      }
      if (s.canvasZoom > 1 && !s.canvasDrag && !s.canvasLayoutFrame && entries.some(entry => entry.target === viewport)) {
        repositionCanvas(s.canvasCenter);
      }
    });
    for (const target of [el('track-scroll'), el('workspace-body'), viewport]) {
      if (target) s.resize.observe(target);
    }
    const ready = () => {
      if (!current() || session !== s || !(audio.duration > 0) || !Number.isFinite(audio.duration)) return;
      const actual = s.page.audio_content_duration_sec;
      s.duration = Math.floor(Math.min(audio.duration, actual > 0 ? actual : Infinity) * 1000) / 1000;
      s.missing = !s.duration;
      if (s.duration) canvas.style.transform = 'scaleX(' + (audio.duration / s.duration) + ')';
      ruler(); paint(); updateClock();
      if (!s.waveCleanup) s.waveCleanup = attachAnnotationWaveform(audio, canvas, () => {
        if (current() && session === s) hint('波形暂不可用，仍可拖选音频区间。');
      });
    };
    listen(audio,'loadedmetadata', ready);
    listen(audio,'error', () => {
      if (!current() || session !== s) return;
      s.duration = 0; s.missing = true; s.preview = null;
      paint(); updateClock();
    });
    for (const event of ['play','pause','seeked','ended','timeupdate']) listen(audio,event,updateClock);
    listen(el('range-new'),'click',preset);
    listen(el('range-goto-narration'),'click',() => (typeof openWorkspaceRepair === 'function'
      ? openWorkspaceRepair(6, window.getAnnotationHandoffTarget?.()) : navigateToStepForReview(6)));
    listen(el('range-play'),'click',() => {
      if (!allowed()) return;
      if (!audio.paused) {pause(); return;}
      s.preview = null;
      if (audio.currentTime >= s.duration - .001) audio.currentTime = 0;
      play();
    });
    listen(el('range-loop'),'click',() => {
      if (s.preview?.loop) pause();
      else if (s.preview) {s.preview.loop = true; updateClock();}
      else audition(true);
    });
    listen(el('range-audition'),'click',() => s.preview ? pause() : audition());
    listen(el('cue-prev'),'click',() => seekForDrawing(s.previous?.start_sec));
    listen(el('cue-next'),'click',() => seekForDrawing(s.following?.start_sec));
    listen(el('nudge-earlier'),'click',() => nudge(-.1));
    listen(el('nudge-later'),'click',() => nudge(.1));
    listen(el('zoom-in'),'click',() => zoom(s.zoom * 2));
    listen(el('zoom-out'),'click',() => zoom(s.zoom / 2));
    listen(el('zoom-fit'),'click',() => zoom(1));
    listen(el('time-ruler'),'keydown',e => {
      if (!allowed() || s.drag) return;
      const step = e.shiftKey ? 1 : .1;
      const target = {Home:0, End:s.duration, ArrowLeft:audio.currentTime-step, ArrowRight:audio.currentTime+step}[e.key];
      if (!Number.isFinite(target)) return;
      e.preventDefault();
      seekForDrawing(round(target));
    });
    for (const node of [el('wave-track'), el('time-clips'), el('time-ruler'), el('playhead')]) {
      listen(node,'pointerdown',startPointer);
      listen(node,'pointermove',movePointer);
      listen(node,'pointerup',stopPointer);
      listen(node,'pointercancel',stopPointer);
      listen(node,'lostpointercapture',stopPointer);
    }
    listen(el('wave-track'),'keydown',keyTrim);
    listen(document,'keydown',event => {
      if (event.key !== 'Escape' || event.defaultPrevented || !current() ||
          !el('range').getClientRects().length || document.querySelector('dialog[open]')) return;
      if (session.drag) {
        stopPointer({type:'pointercancel', pointerId:session.drag.id});
      } else if (s.preview) pause();
      else if (s.rebind) clearRebind();
      else if (ANNOTATIONS_ED.repair) cancelAnnotationRepair();
      else if (s.canvasPanning) setCanvasPanning(false);
      else if (session.error && !ANNOTATIONS_ED.freehandStrokes.length) {
        clearDraft(); paint();
      }
    });
    listen(el('time-clips'),'click',e => {
      if (!e.detail) selectClip(e.target.closest('[data-annotation-id]')?.dataset.annotationId);
    });
    for (const edge of ['start','end']) {
      const input = el('range-' + edge);
      listen(input,'change',() => {
        const r = range() || playheadRange();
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
    listen(el('range-delete'),'click', () => {
      if (canLeave()) window.toggleAnnotationReviewIgnored();
    });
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
    setCanvasPanning, revealCanvasItem, layoutInspector: layoutAnnotationInspector, pause, seek, audition, nudge, currentTime: () => current() ? session.audio.currentTime : 0,
    error: message => hint(message, true),
    remap: map => {
      if (!session) return;
      if (map.has(session.owner)) session.owner = map.get(session.owner);
      if (session.drag && map.has(session.drag.selection)) session.drag.selection = map.get(session.drag.selection);
      if (session.drag && map.has(session.drag.owner)) session.drag.owner = map.get(session.drag.owner);
      if (session.preview && map.has(session.preview.id)) session.preview.id = map.get(session.preview.id);
    },
    active: () => !!current(),
    ready: () => !!allowed(),
  };
})();
