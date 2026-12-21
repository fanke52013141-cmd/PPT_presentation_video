// 勾画标注编辑器(可见步骤 6，内部 Step 10):画布框选、属性编辑、撤销/重做、
// 删除/锁定/禁用。状态与渲染入口在 annotations_workspace.js;
// 服务端操作协议见 annotation_routes(PATCH operations)。

const ANNOTATIONS_ED = {
  drawMode: null,
  repair: null,
  directDrag: null,
  regionStart: null,
  regionGhost: null,
  freehandPoints: [],
  freehandGhost: null,
  freehandStrokes: [],
  groupId: null, // the in-progress multi-stroke annotation; remapped after the first save
  editorTimer: null,
  calibrationCleanup: null,
};
window.hasAnnotationEditorEdits = () => Boolean(ANNOTATIONS_ED.pendingEdit || ANNOTATIONS_ED.repair
  || ANNOTATIONS_ED.freehandPoints.length || ANNOTATIONS_ED.freehandStrokes.length);

// ------------------------------------------------------------ 画布覆盖层

function fallbackStrokeFor(item) {
  // 服务端笔迹缺位时的兜底(仅编辑可见性;导出仍以服务端为准)
  const paths = item.target?.path_strokes;
  if (paths?.length) return paths.map(points => ({kind: 'polyline', points}));
  const manualPath = item.target?.path_points;
  if (Array.isArray(manualPath) && manualPath.length >= 2) {
    return [{ kind: 'polyline', points: manualPath }];
  }
  const polygons = item.target?.polygons || [];
  const bounds = AnnotationsCore.polygonBounds(polygons);
  if (!bounds) return [];
  const pad = Number(item.style?.padding ?? 8);
  const stroke = AnnotationsCore.buildRegionTarget(polygons);
  void stroke;
  if (item.style?.type === 'highlighter') {
    return [{ kind: 'rect', x: bounds.left - pad / 2, y: bounds.top - pad / 2, width: bounds.width + pad, height: bounds.height + pad }];
  }
  const right = bounds.left + bounds.width;
  const bottom = bounds.top + bounds.height;
  if (item.style?.type === 'underline') {
    const y = bottom + pad + Number(item.style?.width || 5) / 2;
    return [{ kind: 'polyline', points: [[bounds.left - pad, y], [(bounds.left + right) / 2, y + 5], [right + pad, y]] }];
  }
  const cx = bounds.left + bounds.width / 2;
  const cy = bounds.top + bounds.height / 2;
  const points = [];
  for (let i = 0; i < 48; i += 1) {
    const angle = (i / 48) * Math.PI * 2;
    points.push([cx + Math.cos(angle) * (bounds.width / 2 + pad), cy + Math.sin(angle) * (bounds.height / 2 + pad)]);
  }
  points.push(points[0]);
  return [{ kind: 'polyline', points }];
}

// 编辑态静态渲染采样点:落在绘制窗口之后的 hold 区间内,保证笔迹呈现
// "绘制完成"的完整形态(此前采样在 0.5,所有笔迹都只显示一半)。
const ANNOTATION_EDIT_SAMPLE_SEC = 1;
const ANNOTATION_EDIT_EVENT_WINDOW = { draw_end_sec: 1, hold_end_sec: 2, exit_end_sec: 3 };

function annotationEffectiveEvent(item, color) {
  return {
    annotation_id: item.annotation_id,
    start_sec: 0,
    ...ANNOTATION_EDIT_EVENT_WINDOW,
    style: { ...item.style, color },
    strokes: !String(item.annotation_id).startsWith('local_') && item.strokes?.length
      ? item.strokes : fallbackStrokeFor(item),
  };
}

function annotationShapeMarkup(item, shape, extraAttrs = '') {
  const color = item.style?.color || '#F46A38';
  const opacity = Math.max(0, Math.min(1, Number(item.style?.opacity ?? 0.85)));
  const disabled = item.status?.content === 'disabled';
  const owner = ` data-owner="${escHtml(item.annotation_id)}"${disabled ? ' data-disabled="true"' : ''}${extraAttrs}`;
  const effectiveOpacity = disabled ? opacity * 0.3 : opacity;
  if (shape.kind === 'path') {
    return `<path d="${escHtml(shape.d)}" fill="${shape.closed ? escHtml(color) : 'none'}" fill-opacity="${shape.closed ? Math.min(0.12, opacity * 0.14) : 0}" stroke="${escHtml(color)}" stroke-width="2.5" stroke-linejoin="round" opacity="${effectiveOpacity}"${owner} />`;
  }
  if (shape.kind === 'polyline') {
    return `<path d="${escHtml(shape.d)}" fill="none" stroke="${escHtml(color)}" stroke-width="${shape.strokeWidth}" stroke-linecap="round" stroke-linejoin="round" opacity="${effectiveOpacity}"${owner} />`;
  }
  if (shape.kind === 'rect') {
    return `<rect x="${shape.x}" y="${shape.y}" width="${shape.width}" height="${shape.height}" fill="${escHtml(color)}" opacity="${effectiveOpacity}" stroke="none"${owner} />`;
  }
  return '';
}

function renderAnnotationOverlay() {
  const overlay = document.getElementById('annotation-canvas-overlay');
  const image = document.getElementById('annotation-canvas-image');
  if (!overlay || !image) return;
  const geometry = typeof getProjectCanvasGeometry === 'function'
    ? getProjectCanvasGeometry()
    : { width: 1920, height: 1080 };
  overlay.setAttribute('viewBox', `0 0 ${geometry.width} ${geometry.height}`);
  const src = `/api/projects/${encodeURIComponent(ANNOTATIONS_WS.projectId)}/slides/${encodeURIComponent(ANNOTATIONS_WS.page.slide_id)}/image`;
  if (image.getAttribute('src') !== src) image.src = src;
  const items = ANNOTATIONS_WS.page.items || [];
  const shapes = [];
  items.forEach(item => {
    const polygons = item.target?.polygons || [];
    const bounds = AnnotationsCore.polygonBounds(polygons);
    if (!bounds) return;
    const pad = Number(item.style?.padding ?? 8);
    if (item.annotation_id === ANNOTATIONS_WS.selectedAnnotationId) {
      const fx = bounds.left - pad;
      const fy = bounds.top - pad;
      const fw = bounds.width + pad * 2;
      const fh = bounds.height + pad * 2;
      const canDirectEdit = !ANNOTATIONS_ED.drawMode && item.status?.content !== 'disabled';
      shapes.push(`<rect class="annotation-select-frame${canDirectEdit ? ' is-draggable' : ''}" x="${fx}" y="${fy}" width="${fw}" height="${fh}" fill="${canDirectEdit ? 'rgba(245, 197, 24, 0.06)' : 'none'}" stroke="#111827" stroke-width="2" stroke-dasharray="10 6" data-owner="${escHtml(item.annotation_id)}"${canDirectEdit ? ' data-drag-move="true"' : ''} />`);
      if (canDirectEdit) {
        const corners = [
          ['nw', fx, fy],
          ['ne', fx + fw, fy],
          ['sw', fx, fy + fh],
          ['se', fx + fw, fy + fh],
        ];
        corners.forEach(([handle, hx, hy]) => {
          shapes.push(`<circle class="annotation-resize-handle" cx="${hx}" cy="${hy}" r="11" fill="#FFE066" stroke="#1E1E1C" stroke-width="2.5" data-owner="${escHtml(item.annotation_id)}" data-resize-handle="${handle}" />`);
        });
      }
    }
    // Use the same full-resolution textured ink as the final animation frame.
    const event = annotationEffectiveEvent(item, item.style?.color || '#F46A38');
    AnnotationsPlayback.renderScene([event], ANNOTATION_EDIT_SAMPLE_SEC, 30).forEach((shape, index) => {
      if (event.strokes[index]?.kind === 'path') {
        const base = `/api/projects/${encodeURIComponent(ANNOTATIONS_WS.projectId)}/annotations/slides/${encodeURIComponent(ANNOTATIONS_WS.page.slide_id)}`;
        const url = `${base}/editor-ink/${encodeURIComponent(item.annotation_id)}/${index}?revision=${ANNOTATIONS_WS.page.revision}`;
        const opacity = Math.max(0, Math.min(1, Number(item.style?.opacity ?? 0.85)))
          * (item.status?.content === 'disabled' ? 0.3 : 1);
        shapes.push(`<image href="${escHtml(url)}" x="0" y="0" width="${geometry.width}" height="${geometry.height}" opacity="${opacity}" pointer-events="none" data-ink-owner="${escHtml(item.annotation_id)}" />`);
        // Full-canvas transparent images must not intercept other annotations.
        shapes.push(`<path d="${escHtml(shape.d)}" fill="transparent" data-owner="${escHtml(item.annotation_id)}" />`);
      } else {
        shapes.push(annotationShapeMarkup(item, shape));
      }
    });
  });
  // A save response may arrive between pointer-down and pointer-up, or while
  // the user is correcting an invalid interval. Do not remove those strokes.
  const pending = Array.from(overlay.querySelectorAll('[data-pending-stroke]'));
  overlay.innerHTML = shapes.join('');
  pending.forEach(node => overlay.appendChild(node));
  if (ANNOTATIONS_ED.freehandGhost) overlay.appendChild(ANNOTATIONS_ED.freehandGhost);
  overlay.querySelectorAll('[data-owner]').forEach(shape => {
    shape.addEventListener('click', () => {
      if (!ANNOTATIONS_ED.drawMode && !annotationOverlayAudition?.playing) selectAnnotationItem(shape.dataset.owner);
    });
  });
  if (annotationOverlayAudition?.playing && annotationOverlayAudition.page === ANNOTATIONS_WS.page) {
    renderAnnotationAuditionWindow(annotationOverlayAudition.time, true, true);
  }
}

// Inline listening shows only time-eligible ink. Frame-accurate animated
// export/preview continues to use the authoritative Remotion timeline.
let annotationOverlayAudition = null;
function renderAnnotationAuditionWindow(time, playing, force = false) {
  const overlay = document.getElementById('annotation-canvas-overlay');
  const pins = document.getElementById('annotation-review-pins');
  const timeline = window.AnnotationTimeline;
  if (!overlay) return;
  if (!playing || !Number.isFinite(time)) {
    if (!annotationOverlayAudition?.playing && !force) return;
    annotationOverlayAudition = null;
    overlay.querySelectorAll('[data-timing-hidden]').forEach(node => node.removeAttribute('data-timing-hidden'));
    pins?.removeAttribute('data-audition');
    return;
  }
  const page = ANNOTATIONS_WS.page;
  const active = new Set();
  for (const item of page.items || []) {
    if (item.status?.content === 'disabled' || item.status?.spatial === 'stale'
      || item.timing?.calibration_stale) continue;
    const range = timeline?.rangeOf?.(item);
    if (!range || time < range.start) continue;
    const hold = item.timing?.hold_mode;
    if (hold === 'beat_end') {
      const cue = page.narration_cues?.find(row => row.beat_id === item.anchor?.beat_id);
      if (time >= Math.max(range.end + .2, cue?.end_sec || 0) + Number(item.timing?.exit_duration_sec || 0)) continue;
    } else if (hold === 'duration' && time >= range.end) continue;
    active.add(item.annotation_id);
  }
  const signature = JSON.stringify([...active]);
  if (force || !annotationOverlayAudition || page !== annotationOverlayAudition.page || signature !== annotationOverlayAudition.signature) {
    overlay.querySelectorAll('[data-owner],[data-ink-owner]').forEach(node => {
      node.toggleAttribute('data-timing-hidden', !active.has(node.dataset.owner || node.dataset.inkOwner)
        || node.classList.contains('annotation-select-frame'));
    });
    pins?.setAttribute('data-audition', 'true');
  }
  annotationOverlayAudition = {page, time, signature, playing: true};
}

document.getElementById('annotation-range')?.addEventListener?.('annotation-clock', event => {
  renderAnnotationAuditionWindow(event.detail?.time, event.detail?.playing === true);
});

// ------------------------------------------------------------ 动画预览

// 同步预览复用正式 Remotion 组件、真实音频和服务端构建的时间轴。
function previewAnnotationAnimation() {
  if (window.AnnotationTimeline?.canLeave() === false || !finishAnnotationFreehand(true)) return;
  window.AnnotationTimeline?.pause();
  if (ANNOTATIONS_ED.repair) {showToast('请先完成重画，或点击取消重画。'); return;}
  return window.showAnnotationSyncPreview?.();
}

// ------------------------------------------------------------ 手工绘制

// A save can remap the group id, and a selection may change independently.
// Never attach a stroke to an arbitrary selected item on a stale group id.
function annotationFreehandGroupActive() {
  return ANNOTATIONS_ED.drawMode === 'freehand' && !ANNOTATIONS_ED.repair
    && !!ANNOTATIONS_ED.groupId && ANNOTATIONS_ED.groupId === ANNOTATIONS_WS.selectedAnnotationId;
}

function setAnnotationDrawMode(mode) {
  if (ANNOTATIONS_ED.repair && mode !== ANNOTATIONS_ED.drawMode) cancelAnnotationRepair();
  if (mode !== 'freehand' && !ANNOTATIONS_ED.finishing && ANNOTATIONS_ED.freehandStrokes.length && !finishAnnotationFreehand()) return;
  if (mode !== 'freehand') ANNOTATIONS_ED.groupId = null;
  if (mode && window.AnnotationTimeline?.active() && !window.AnnotationTimeline.ready()) return;
  window.AnnotationTimeline?.setCanvasPanning?.(false);
  const selectButton = document.getElementById('annotation-btn-select');
  if (selectButton) selectButton.classList.toggle('active', !mode);
  ANNOTATIONS_ED.drawMode = mode === 'region' || mode === 'freehand' ? mode : null;
  const frame = document.getElementById('annotation-canvas-frame');
  const regionButton = document.getElementById('annotation-btn-region');
  const freehandButton = document.getElementById('annotation-btn-freehand');
  if (frame) {
    frame.classList.toggle('region-mode', ANNOTATIONS_ED.drawMode === 'region');
    frame.classList.toggle('freehand-mode', ANNOTATIONS_ED.drawMode === 'freehand');
  }
  if (regionButton) regionButton.classList.toggle('active', ANNOTATIONS_ED.drawMode === 'region');
  if (freehandButton) freehandButton.classList.toggle('active', ANNOTATIONS_ED.drawMode === 'freehand');
  const done = document.getElementById('annotation-btn-finish-freehand');
  if (done) done.hidden = ANNOTATIONS_ED.drawMode !== 'freehand';
  selectButton?.setAttribute?.('aria-pressed', String(!mode));
  regionButton?.setAttribute?.('aria-pressed', String(mode === 'region'));
  freehandButton?.setAttribute?.('aria-pressed', String(mode === 'freehand'));
}

function cancelAnnotationRepair() {
  if (!ANNOTATIONS_ED.repair) return;
  ANNOTATIONS_ED.repair = null;
  ANNOTATIONS_ED.freehandStrokes = [];
  document.querySelectorAll('[data-pending-stroke]').forEach(node => node.remove());
  handleAnnotationDrawPointerCancel();
  setAnnotationDrawMode(null);
  window.AnnotationTimeline?.render();
  renderAnnotationItemEditor();
}

function beginAnnotationRepair(mode) {
  const item = annotationSelectedItem();
  if (!item || item.status?.content === 'disabled') return;
  if (String(item.annotation_id).startsWith('local_')) {
    showToast('请先保存新标注，再修改它的范围或笔迹。');
    return;
  }
  if (!ANNOTATIONS_ED.repair && ANNOTATIONS_ED.freehandStrokes.length) {
    showToast('请先完成当前绘制，再修改已有标注。');
    return;
  }
  cancelAnnotationRepair();
  finishAnnotationFreehand();
  ANNOTATIONS_ED.groupId = null;
  setAnnotationDrawMode(mode);
  ANNOTATIONS_ED.repair = {projectId: ANNOTATIONS_WS.projectId,
    slideId: ANNOTATIONS_WS.page.slide_id, annotationId: item.annotation_id,
    imageHash: ANNOTATIONS_WS.page.imageHash};
  renderAnnotationItemEditor();
  window.AnnotationTimeline?.render();
  document.getElementById('annotation-canvas-frame')?.scrollIntoView?.({block: 'center', behavior: 'auto'});
  const hint = mode === 'region' ? '点击画面上的文字，或拖出一个框；原讲稿和时机不变。' : '重新画出笔迹，点击完成绘制后替换当前标注；可取消。';
  const notice = document.getElementById('annotation-confirm-hint');
  if (notice) notice.textContent = hint;
  showToast(hint);
}

function commitAnnotationRepair(target) {
  const repair = ANNOTATIONS_ED.repair;
  if (!repair) return false;
  const item = ANNOTATIONS_WS.page.items.find(entry => entry.annotation_id === repair.annotationId);
  if (repair.projectId !== ANNOTATIONS_WS.projectId || repair.slideId !== ANNOTATIONS_WS.page.slide_id
      || repair.imageHash !== ANNOTATIONS_WS.page.imageHash || !item) {
    cancelAnnotationRepair();
    setAnnotationDrawMode(null);
    showToast('当前标注已变化，请重新选择后修改。');
    return true;
  }
  if (Number.isFinite(item.timing?.manual_end_sec) && window.AnnotationTimeline?.active()) {
    const error = window.AnnotationTimeline.problem(window.AnnotationTimeline.range(), target.path_strokes?.length || 1);
    if (error) { showToast(error); return false; }
  }
  pushAnnotationHistory();
  // A different target must be matched to its own reveal layer. Never
  // carry the previous word's layer IDs to a new location.
  queueAnnotationItemPatch(item.annotation_id, {target: {...target, mask_group_ids: target.mask_group_ids || []}},
    { expectedImageHash: repair.imageHash });
  ANNOTATIONS_ED.repair = null;
  setAnnotationDrawMode(null);
  renderAnnotationItemEditor();
  window.AnnotationTimeline?.render();
  showToast('已重画，原时间和讲稿关联已保留。');
  return true;
}

async function saveAnnotationEdits() {
  const projectId = ANNOTATIONS_WS.projectId, slideId = ANNOTATIONS_WS.page.slide_id;
  if (!finishAnnotationFreehand(true)) return;
  if (ANNOTATIONS_ED.repair) {showToast('请先完成重画，或点击取消重画保留原标注。'); return;}
  await flushAnnotationsSave();
  if (projectId !== ANNOTATIONS_WS.projectId || slideId !== ANNOTATIONS_WS.page.slide_id) return;
  if (ANNOTATIONS_WS.failedOps.length || ANNOTATIONS_WS.conflict || ANNOTATIONS_WS.pendingOps.length) {
    showToast('修改尚未保存，请点击保存状态提示处理失败或冲突。');
    return;
  }
  showToast('修改已保存。请同步预览，核对后确认本页。');
}

function annotationCanvasPoint(event) {
  const image = document.getElementById('annotation-canvas-image');
  if (!image) return null;
  const geometry = getProjectCanvasGeometry();
  return PPTFlow.mapClientPointToCanvas(
    event.clientX, event.clientY, image.getBoundingClientRect(), geometry.width, geometry.height,
  );
}

function limitAnnotationPathPoints(points, limit = 512) {
  if (points.length <= limit) return points;
  const stride = (points.length - 1) / (limit - 1);
  return Array.from({ length: limit }, (_value, index) => points[Math.round(index * stride)]);
}

function transformPolygonPoint(pt, oldB, newB, geometry) {
  const rx = oldB.width > 1 ? (pt[0] - oldB.left) / oldB.width : 0.5;
  const ry = oldB.height > 1 ? (pt[1] - oldB.top) / oldB.height : 0.5;
  const nx = Math.max(0, Math.min(geometry.width, Math.round(newB.left + rx * newB.width)));
  const ny = Math.max(0, Math.min(geometry.height, Math.round(newB.top + ry * newB.height)));
  return [nx, ny];
}

function buildTransformedAnnotationTarget(item, oldBounds, nextBounds, geometry) {
  const left = Math.max(0, Math.min(geometry.width - 4, Math.round(nextBounds.left)));
  const top = Math.max(0, Math.min(geometry.height - 4, Math.round(nextBounds.top)));
  const right = Math.max(left + 4, Math.min(geometry.width, Math.round(nextBounds.left + nextBounds.width)));
  const bottom = Math.max(top + 4, Math.min(geometry.height, Math.round(nextBounds.top + nextBounds.height)));
  const clamped = { left, top, width: right - left, height: bottom - top };
  const target = AnnotationsCore.buildRegionTarget([
    [left, top], [right, top], [right, bottom], [left, bottom],
  ]);
  if (Array.isArray(item.target?.path_strokes) && item.target.path_strokes.length) {
    target.path_strokes = item.target.path_strokes.map(stroke =>
      stroke.map(pt => transformPolygonPoint(pt, oldBounds, clamped, geometry)),
    );
  } else if (Array.isArray(item.target?.path_points) && item.target.path_points.length >= 2) {
    target.path_points = item.target.path_points.map(pt => transformPolygonPoint(pt, oldBounds, clamped, geometry));
  }
  return target;
}

function beginAnnotationDirectDrag(event, item, mode, handle) {
  const bounds = AnnotationsCore.polygonBounds(item?.target?.polygons || []);
  const point = annotationCanvasPoint(event);
  if (!bounds || !point) return false;
  window.stopAnnotationSyncPreview?.();
  window.AnnotationTimeline?.pause?.();
  ANNOTATIONS_ED.directDrag = {
    annotationId: item.annotation_id,
    imageHash: ANNOTATIONS_WS.page.imageHash,
    mode,
    handle: handle || '',
    startPoint: point,
    originalBounds: { ...bounds },
    currentBounds: { ...bounds },
    moved: false,
  };
  document.getElementById('annotation-canvas-frame')?.setPointerCapture?.(event.pointerId);
  event.preventDefault();
  return true;
}

function renderAnnotationDirectDragPreview(drag) {
  const overlay = document.getElementById('annotation-canvas-overlay');
  const item = (ANNOTATIONS_WS.page.items || []).find(entry => entry.annotation_id === drag.annotationId);
  if (!overlay || !item) return;
  const geometry = getProjectCanvasGeometry();
  const previewTarget = buildTransformedAnnotationTarget(item, drag.originalBounds, drag.currentBounds, geometry);
  const previewItem = { ...item, annotation_id: 'local_preview', target: previewTarget, strokes: [] };
  const pad = Number(item.style?.padding ?? 8);
  const b = drag.currentBounds;
  let layer = overlay.querySelector('[data-direct-drag-preview]');
  if (!layer) {
    layer = document.createElementNS('http://www.w3.org/2000/svg', 'g');
    layer.setAttribute('data-direct-drag-preview', 'true');
    overlay.appendChild(layer);
  }
  const rendered = AnnotationsPlayback.renderScene(
    [annotationEffectiveEvent(previewItem, item.style?.color || '#F46A38')],
    ANNOTATION_EDIT_SAMPLE_SEC,
    30,
  ).map(shape => annotationShapeMarkup(previewItem, shape)).join('');
  layer.innerHTML = `${rendered}<rect x="${b.left - pad}" y="${b.top - pad}" width="${b.width + pad * 2}" height="${b.height + pad * 2}" fill="none" stroke="#946200" stroke-width="2.5" stroke-dasharray="8 4" />`;
}

function moveAnnotationDirectDrag(event) {
  const drag = ANNOTATIONS_ED.directDrag;
  if (!drag) return false;
  const point = annotationCanvasPoint(event);
  if (!point) return true;
  const dx = point.x - drag.startPoint.x;
  const dy = point.y - drag.startPoint.y;
  if (!drag.moved && Math.hypot(dx, dy) < 3) return true;
  drag.moved = true;
  const geometry = getProjectCanvasGeometry();
  const ob = drag.originalBounds;
  let left = ob.left;
  let top = ob.top;
  let right = ob.left + ob.width;
  let bottom = ob.top + ob.height;
  if (drag.mode === 'move') {
    const clampedDx = Math.max(-ob.left, Math.min(geometry.width - right, dx));
    const clampedDy = Math.max(-ob.top, Math.min(geometry.height - bottom, dy));
    left += clampedDx;
    right += clampedDx;
    top += clampedDy;
    bottom += clampedDy;
  } else {
    if (drag.handle.includes('w')) left = Math.max(0, Math.min(right - 16, ob.left + dx));
    if (drag.handle.includes('e')) right = Math.min(geometry.width, Math.max(left + 16, ob.left + ob.width + dx));
    if (drag.handle.includes('n')) top = Math.max(0, Math.min(bottom - 16, ob.top + dy));
    if (drag.handle.includes('s')) bottom = Math.min(geometry.height, Math.max(top + 16, ob.top + ob.height + dy));
  }
  drag.currentBounds = { left, top, width: Math.max(16, right - left), height: Math.max(16, bottom - top) };
  renderAnnotationDirectDragPreview(drag);
  return true;
}

function finishAnnotationDirectDrag(event) {
  const drag = ANNOTATIONS_ED.directDrag;
  if (!drag) return false;
  ANNOTATIONS_ED.directDrag = null;
  document.querySelector?.('[data-direct-drag-preview]')?.remove();
  const frame = document.getElementById('annotation-canvas-frame');
  if (frame?.hasPointerCapture?.(event?.pointerId)) frame.releasePointerCapture?.(event.pointerId);
  if (!drag.moved) return true;
  const item = (ANNOTATIONS_WS.page.items || []).find(entry => entry.annotation_id === drag.annotationId);
  if (!item || drag.imageHash !== ANNOTATIONS_WS.page.imageHash) return true;
  const geometry = getProjectCanvasGeometry();
  const target = buildTransformedAnnotationTarget(item, drag.originalBounds, drag.currentBounds, geometry);
  pushAnnotationHistory();
  queueAnnotationItemPatch(
    item.annotation_id,
    { target },
    { expectedImageHash: drag.imageHash },
  );
  renderAnnotationOverlay();
  renderAnnotationItemEditor();
  showToast('已更新标注位置与大小，原讲稿与时机已保留。', 2200);
  return true;
}

function handleAnnotationDrawPointerDown(event) {
  if (!ANNOTATIONS_ED.drawMode && event.button === 0 && !ANNOTATIONS_WS.switchingPage) {
    const targetNode = event.target instanceof Element ? event.target : null;
    const resizeHandle = targetNode?.closest?.('[data-resize-handle]')?.dataset?.resizeHandle;
    const dragMoveNode = targetNode?.closest?.('[data-drag-move="true"]');
    const ownerId = targetNode?.closest?.('[data-owner]')?.dataset?.owner;
    if ((resizeHandle || dragMoveNode) && ownerId && ownerId === ANNOTATIONS_WS.selectedAnnotationId) {
      const item = annotationSelectedItem();
      if (item && item.status?.content !== 'disabled') {
        beginAnnotationDirectDrag(event, item, resizeHandle ? 'resize' : 'move', resizeHandle);
        return;
      }
    }
  }
  if (!ANNOTATIONS_ED.drawMode || event.button !== 0) return;
  event.preventDefault();
  if (ANNOTATIONS_WS.switchingPage || window.AnnotationTimeline?.active() && !window.AnnotationTimeline.ready()) return;
  if (window.AnnotationTimeline?.active() && !ANNOTATIONS_ED.repair && !ANNOTATIONS_WS.pendingNarrationAnchor) {
    const mode = ANNOTATIONS_ED.drawMode;
    if (!window.AnnotationTimeline.range() || (annotationSelectedItem() && !annotationFreehandGroupActive())) {
      window.AnnotationTimeline.preset();
      if (!window.AnnotationTimeline.range() || annotationSelectedItem()) return;
      setAnnotationDrawMode(mode);
    }
    if (mode === 'region') {
      const error = window.AnnotationTimeline.problem(window.AnnotationTimeline.range());
      if (error) { window.AnnotationTimeline.error(error); return; }
    }
    window.AnnotationTimeline.pause();
  }
  window.stopAnnotationSyncPreview?.();
  const frame = document.getElementById('annotation-canvas-frame');
  const image = document.getElementById('annotation-canvas-image');
  if (!frame || !image) return;
  const point = annotationCanvasPoint(event);
  if (!point) return;
  if (ANNOTATIONS_ED.drawMode === 'freehand') {
    ANNOTATIONS_ED.freehandPoints = [[Math.round(point.x), Math.round(point.y)]];
    ANNOTATIONS_ED.freehandGhost = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
    ANNOTATIONS_ED.freehandGhost.setAttribute('fill', 'none');
    ANNOTATIONS_ED.freehandGhost.setAttribute('stroke', '#f46a38');
    ANNOTATIONS_ED.freehandGhost.setAttribute('stroke-width', '8');
    ANNOTATIONS_ED.freehandGhost.setAttribute('stroke-linecap', 'round');
    ANNOTATIONS_ED.freehandGhost.setAttribute('stroke-linejoin', 'round');
    ANNOTATIONS_ED.freehandGhost.setAttribute('opacity', '0.9');
    document.getElementById('annotation-canvas-overlay')?.append(ANNOTATIONS_ED.freehandGhost);
  } else {
    ANNOTATIONS_ED.regionStart = point;
  }
  frame.setPointerCapture?.(event.pointerId);
  const ghost = document.getElementById('annotation-region-ghost');
  if (ghost && ANNOTATIONS_ED.drawMode === 'region') {
    ghost.style.display = 'block';
    ghost.style.left = '0px';
    ghost.style.top = '0px';
    ghost.style.width = '0px';
    ghost.style.height = '0px';
  }
  ANNOTATIONS_ED.regionGhost = ANNOTATIONS_ED.drawMode === 'region' ? ghost : null;
}

function handleAnnotationDrawPointerMove(event) {
  if (ANNOTATIONS_ED.directDrag) {
    moveAnnotationDirectDrag(event);
    return;
  }
  if (!ANNOTATIONS_ED.drawMode) return;
  const image = document.getElementById('annotation-canvas-image');
  if (!image) return;
  const point = annotationCanvasPoint(event);
  if (!point) return;
  if (ANNOTATIONS_ED.drawMode === 'freehand' && ANNOTATIONS_ED.freehandGhost) {
    const points = ANNOTATIONS_ED.freehandPoints;
    const previous = points[points.length - 1];
    if (!previous || Math.hypot(point.x - previous[0], point.y - previous[1]) >= 4) {
      points.push([Math.round(point.x), Math.round(point.y)]);
      if (points.length > 512) {
        ANNOTATIONS_ED.freehandPoints = limitAnnotationPathPoints(points);
      }
    }
    ANNOTATIONS_ED.freehandGhost.setAttribute('points', ANNOTATIONS_ED.freehandPoints.map(p => p.join(',')).join(' '));
    return;
  }
  const ghost = ANNOTATIONS_ED.regionGhost;
  if (ANNOTATIONS_ED.drawMode !== 'region' || !ANNOTATIONS_ED.regionStart || !ghost) return;
  const geometry = getProjectCanvasGeometry();
  const rect = image.getBoundingClientRect();
  const scaleX = rect.width / geometry.width;
  const scaleY = rect.height / geometry.height;
  const boxLeft = Math.min(ANNOTATIONS_ED.regionStart.x, point.x) * scaleX;
  const boxTop = Math.min(ANNOTATIONS_ED.regionStart.y, point.y) * scaleY;
  ghost.style.left = `${boxLeft}px`;
  ghost.style.top = `${boxTop}px`;
  ghost.style.width = `${Math.abs(point.x - ANNOTATIONS_ED.regionStart.x) * scaleX}px`;
  ghost.style.height = `${Math.abs(point.y - ANNOTATIONS_ED.regionStart.y) * scaleY}px`;
}

function snapAnnotationRepairToText(point) {
  const item = annotationSelectedItem();
  if (ANNOTATIONS_ED.repair?.annotationId !== item?.annotation_id || !item.anchor
    || !Number.isInteger(ANNOTATIONS_WS.layoutRevision) || ANNOTATIONS_WS.layoutRevision < 1) return false;
  const hits = (ANNOTATIONS_WS.candidates || []).filter(candidate =>
    candidate.token_id && candidate.text && candidate.polygon?.length === 4
    && AnnotationsCore.pointInPolygon(point, candidate.polygon));
  const granular = hits.filter(candidate => candidate.granularity !== 'line');
  // Text boxes may overlap; don't guess which one the user meant.
  const choices = granular.length ? granular : hits;
  if (choices.length !== 1) return false;
  const [candidate] = choices;
  return commitAnnotationRepair(AnnotationsCore.buildTextTarget({
    ...candidate, layout_revision: ANNOTATIONS_WS.layoutRevision,
  }, [candidate.polygon]));
}

function snapAnnotationRepairToBoxTokens(start, end) {
  const item = annotationSelectedItem();
  if (ANNOTATIONS_ED.repair?.annotationId !== item?.annotation_id || !item.anchor
    || !Number.isInteger(ANNOTATIONS_WS.layoutRevision) || ANNOTATIONS_WS.layoutRevision < 1) return false;
  const x1 = Math.min(start.x, end.x);
  const y1 = Math.min(start.y, end.y);
  const x2 = Math.max(start.x, end.x);
  const y2 = Math.max(start.y, end.y);
  const allCandidates = (ANNOTATIONS_WS.candidates || []).filter(candidate => {
    if (!candidate.token_id || !candidate.text || candidate.polygon?.length !== 4) return false;
    const bounds = AnnotationsCore.polygonBounds([candidate.polygon]);
    if (!bounds) return false;
    const cx = bounds.left + bounds.width / 2;
    const cy = bounds.top + bounds.height / 2;
    return cx >= x1 && cx <= x2 && cy >= y1 && cy <= y2;
  });
  if (!allCandidates.length) return false;
  const granular = allCandidates.filter(candidate => candidate.granularity !== 'line');
  const chosen = (granular.length ? granular : allCandidates).slice(0, 200);
  // Sort in reading order: row-first (tolerance 18px), then left-to-right.
  chosen.sort((a, b) => {
    const ba = AnnotationsCore.polygonBounds([a.polygon]);
    const bb = AnnotationsCore.polygonBounds([b.polygon]);
    const dy = (ba.top + ba.height / 2) - (bb.top + bb.height / 2);
    if (Math.abs(dy) > Math.max(12, Math.min(ba.height, bb.height) * 0.5)) return dy;
    return ba.left - bb.left;
  });
  const target = {
    kind: 'text',
    layout_revision: ANNOTATIONS_WS.layoutRevision,
    token_ids: chosen.map(c => c.token_id),
    polygons: chosen.map(c => c.polygon),
    quote: chosen.map(c => c.text).join(''),
    granularity: chosen.every(c => c.granularity === 'char') ? 'char' : (chosen[0].granularity || 'word'),
    mask_group_ids: [],
  };
  return commitAnnotationRepair(target);
}

function handleAnnotationDrawPointerUp(event) {
  if (ANNOTATIONS_ED.directDrag) {
    finishAnnotationDirectDrag(event);
    return;
  }
  if (!ANNOTATIONS_ED.drawMode) return;
  const image = document.getElementById('annotation-canvas-image');
  if (ANNOTATIONS_ED.drawMode === 'freehand') {
    const ghost = ANNOTATIONS_ED.freehandGhost;
    if (!ghost) return;
    ANNOTATIONS_ED.freehandGhost = null;
    const points = ANNOTATIONS_ED.freehandPoints;
    ANNOTATIONS_ED.freehandPoints = [];
    const finalPoint = annotationCanvasPoint(event);
    if (finalPoint) points.push([Math.round(finalPoint.x), Math.round(finalPoint.y)]);
    if (points.length < 2 || new Set(points.map(point => point.join(','))).size < 2) {
      ghost?.remove();
      return;
    }
    const existing = annotationFreehandGroupActive() ? annotationSelectedItem()?.target?.path_strokes?.length || 0 : 0;
    if (existing + ANNOTATIONS_ED.freehandStrokes.length >= 12) {
      ghost?.remove();
      showToast('每条最多 12 笔，请先完成绘制。');
      return;
    }
    ANNOTATIONS_ED.freehandStrokes.push(limitAnnotationPathPoints(points));
    if (ghost) ghost.dataset.pendingStroke = 'true';
    if (!ANNOTATIONS_ED.repair) finishAnnotationFreehand(false);
    return;
  }
  if (!ANNOTATIONS_ED.regionStart) return;
  const ghost = ANNOTATIONS_ED.regionGhost;
  if (ghost) ghost.style.display = 'none';
  ANNOTATIONS_ED.regionGhost = null;
  const start = ANNOTATIONS_ED.regionStart;
  ANNOTATIONS_ED.regionStart = null;
  if (!image) return;
  const geometry = getProjectCanvasGeometry();
  const point = annotationCanvasPoint(event);
  if (!point) return;
  const polygon = AnnotationsCore.rectangleToPolygon(start, point, geometry);
  if (!polygon) {
    if (ANNOTATIONS_ED.repair && snapAnnotationRepairToText(point)) return;
    if (ANNOTATIONS_ED.repair) {
      window.AnnotationTimeline?.error?.('没有找到唯一的文字位置，请拖出一个框。');
    } else {
      showToast('选区太小,请拖出更大的区域。');
    }
    return;
  }
  if (ANNOTATIONS_ED.repair && snapAnnotationRepairToBoxTokens(start, point)) return;
  addAnnotationRegion(polygon);
}

function handleAnnotationDrawPointerCancel() {
  ANNOTATIONS_ED.directDrag = null;
  document.querySelector?.('[data-direct-drag-preview]')?.remove();
  ANNOTATIONS_ED.freehandGhost?.remove();
  ANNOTATIONS_ED.freehandGhost = null;
  ANNOTATIONS_ED.freehandPoints = [];
  ANNOTATIONS_ED.regionStart = null;
  if (ANNOTATIONS_ED.regionGhost) ANNOTATIONS_ED.regionGhost.style.display = 'none';
  ANNOTATIONS_ED.regionGhost = null;
}

// The editor owns the waveform canvas; decoding is isolated in the audio
// calibration module. Passive mode leaves pointer handling to the timeline.
function attachAnnotationWaveform(audio, canvas, onUnavailable) {
  if (!canvas || !window.AnnotationAudioCalibration) return null;
  canvas.width = Math.max(800, Math.min(2400, Math.ceil(canvas.clientWidth * (window.devicePixelRatio || 1))));
  canvas.height = 70;
  return window.AnnotationAudioCalibration.attach({audio, canvas, passive:true, onUnavailable});
}

function renderAnnotationRange() {
  window.AnnotationTimeline?.render();
}

function applyAnnotationRange(item) {
  if (ANNOTATIONS_WS.pendingNarrationAnchor || !window.AnnotationTimeline) return true;
  return window.AnnotationTimeline.apply(item);
}

function addAnnotationRegion(polygon) {
  if (ANNOTATIONS_ED.repair) { commitAnnotationRepair(AnnotationsCore.buildRegionTarget(polygon)); return; }
  const defaults = ANNOTATIONS_WS.summary?.settings?.defaults || {};
  const item = {
    target: AnnotationsCore.buildRegionTarget(polygon),
    anchor: null,
    style: {
      type: document.getElementById('annotation-new-style')?.value || defaults.type || 'ellipse',
      color: document.getElementById('annotation-new-style')?.value === 'highlighter' ? '#F6CE46' : defaults.color || '#F46A38',
      opacity: document.getElementById('annotation-new-style')?.value === 'highlighter' ? 0.28 : Number(defaults.opacity ?? 0.85),
      width: Number(defaults.width || 5),
      padding: Number(defaults.padding ?? 8),
      seed: Math.floor(Math.random() * 2147483647),
    },
    timing: {
      trigger_mode: 'manual',
      offset_sec: 0,
      manual_start_sec: 0,
      draw_duration_sec: Number(defaults.draw_duration_sec || 0.6),
      hold_mode: defaults.hold_mode || 'slide_end',
      exit_duration_sec: defaults.exit_duration_sec != null ? Number(defaults.exit_duration_sec) : 0,
    },
  };
  if (!applyAnnotationRange(item)) return;
  pushAnnotationHistory();
  const localId = nextLocalAnnotationId();
  if (ANNOTATIONS_WS.pendingNarrationAnchor) {
    item.anchor = ANNOTATIONS_WS.pendingNarrationAnchor;
    item.timing = {...item.timing, trigger_mode: 'anchor_start'};
    delete item.timing.manual_start_sec;
  }
  const stored = { ...item, annotation_id: localId };
  ANNOTATIONS_WS.page.items.push(stored);
  // add 操作携带 local id(→ __local_id),保存前合并才能接住后续 update/delete
  queueAnnotationSave(AnnotationsCore.buildAddOperation(stored));
  const lastIndex = ANNOTATIONS_WS.page.items.length - 1;
  renderAnnotationItems();
  renderAnnotationOverlay();
  // 选中新条目(本地临时 id 在保存成功后被服务端 id 替换,此处选最后一项)
  selectAnnotationItem(ANNOTATIONS_WS.page.items[lastIndex].annotation_id);
  setAnnotationDrawMode(null);
  showToast('已添加勾画，可同步预览。');
}

// Each completed stroke is a recoverable edit. Further strokes update the
// same annotation until the group is closed; the save timer never splits it.
function finishAnnotationFreehand(explicit = false) {
  if (ANNOTATIONS_ED.repair && !explicit) return true;
  const pending = ANNOTATIONS_ED.freehandStrokes;
  if (pending.length) {
    const prior = annotationFreehandGroupActive() ? annotationSelectedItem() : null;
    const strokes = [...(prior?.target?.path_strokes || []), ...pending];
    ANNOTATIONS_ED.finishing = true;
    try {
      if (!addAnnotationFreehand(strokes.flat(), strokes, prior)) return false;
    } finally { ANNOTATIONS_ED.finishing = false; }
    ANNOTATIONS_ED.freehandStrokes = [];
    document.querySelectorAll('[data-pending-stroke]').forEach(node => node.remove());
    renderAnnotationItems();
    renderAnnotationOverlay();
    renderAnnotationItemEditor();
    renderAnnotationNarrationHighlights();
  }
  if (explicit && !ANNOTATIONS_ED.repair) setAnnotationDrawMode(null);
  return true;
}

function addAnnotationFreehand(points, pathStrokes = null, prior = null) {
  const xs = points.map(point => point[0]);
  const ys = points.map(point => point[1]);
  let left = Math.min(...xs);
  let top = Math.min(...ys);
  let right = Math.max(...xs);
  let bottom = Math.max(...ys);
  if (right - left < 1 && bottom - top < 1) {
    return;
  }
  const geometry = getProjectCanvasGeometry();
  if (right - left < 1) {
    if (right >= geometry.width) left = right - 1;
    else right = left + 1;
  }
  if (bottom - top < 1) {
    if (bottom >= geometry.height) top = bottom - 1;
    else bottom = top + 1;
  }
  const item = buildManualRegionItem([
    [left, top], [right, top], [right, bottom], [left, bottom],
  ]);
  if (pathStrokes) item.target.path_strokes = pathStrokes;
  else item.target.path_points = limitAnnotationPathPoints(points);
  if (ANNOTATIONS_ED.repair) return commitAnnotationRepair(item.target);
  if (prior) {
    if (prior.timing?.trigger_mode === 'manual' && prior.timing.time_reference === 'audio' && !applyAnnotationRange(item)) return false;
    pushAnnotationHistory();
    const target = {...item.target, mask_group_ids: prior.target.mask_group_ids || []};
    const timing = prior.timing?.hold_mode === 'duration' && item.timing.hold_mode === 'duration'
      ? {timing:item.timing} : {};
    queueAnnotationItemPatch(prior.annotation_id, {target, ...timing});
    return true;
  }
  if (!applyAnnotationRange(item)) return;
  pushAnnotationHistory();
  const localId = nextLocalAnnotationId();
  if (ANNOTATIONS_WS.pendingNarrationAnchor) {
    item.anchor = ANNOTATIONS_WS.pendingNarrationAnchor;
    item.timing = {...item.timing, trigger_mode: 'anchor_start'};
    delete item.timing.manual_start_sec;
  }
  const stored = { ...item, annotation_id: localId };
  ANNOTATIONS_WS.page.items.push(stored);
  ANNOTATIONS_WS.selectedAnnotationId = localId;
  ANNOTATIONS_WS.pendingNarrationAnchor = null;
  ANNOTATIONS_ED.groupId = localId;
  window.AnnotationTimeline?.clearDraft();
  queueAnnotationSave(AnnotationsCore.buildAddOperation(stored));
  return true;
}

function buildManualRegionItem(polygon) {
  const defaults = ANNOTATIONS_WS.summary?.settings?.defaults || {};
  return {
    target: { ...AnnotationsCore.buildRegionTarget(polygon), path_points: [] },
    anchor: null,
    style: {
      type: document.getElementById('annotation-new-style')?.value || defaults.type || 'ellipse',
      color: document.getElementById('annotation-new-style')?.value === 'highlighter' ? '#F6CE46' : defaults.color || '#F46A38',
      opacity: document.getElementById('annotation-new-style')?.value === 'highlighter' ? 0.28 : Number(defaults.opacity ?? 0.85),
      width: Number(defaults.width || 5),
      padding: Number(defaults.padding ?? 8),
      seed: Math.floor(Math.random() * 2147483647),
    },
    timing: {
      trigger_mode: 'manual',
      offset_sec: 0,
      manual_start_sec: 0,
      draw_duration_sec: Number(defaults.draw_duration_sec || 0.6),
      hold_mode: defaults.hold_mode || 'slide_end',
      exit_duration_sec: defaults.exit_duration_sec != null ? Number(defaults.exit_duration_sec) : 0,
    },
  };
}

// ------------------------------------------------------------ 讲稿关联

function annotationNarrationAnchorPicked(anchor) {
  const selectedId = ANNOTATIONS_WS.selectedAnnotationId;
  const item = (ANNOTATIONS_WS.page.items || []).find(entry => entry.annotation_id === selectedId);
  if (!item) {
    showToast('请先在列表或画布中选择要关联的标注,再到讲稿中选词。');
    return;
  }
  if (item.target?.kind === 'text' && !item.target?.token_ids?.length) {
    showToast('文字目标需要通过文字候选生成;区域标注可直接关联。');
    return;
  }
  pushAnnotationHistory();
  const index = ANNOTATIONS_WS.page.items.indexOf(item);
  const timing = { ...item.timing, trigger_mode: 'anchor_start' };
  delete timing.manual_start_sec;
  delete timing.manual_end_sec;
  delete timing.time_reference;
  delete timing.calibration_stale;
  const stored = { ...item, anchor, timing };
  if (String(item.annotation_id).startsWith('local_') && item.__deferredAdd) {
    // 首次提交:文字目标必须带锚点,直接随 add 落盘
    delete stored.__deferredAdd;
    ANNOTATIONS_WS.page.items[index] = stored;
    queueAnnotationSave(AnnotationsCore.buildAddOperation(stored));
  } else {
    ANNOTATIONS_WS.page.items[index] = stored;
    queueAnnotationSave(AnnotationsCore.buildUpdateOperation(item.annotation_id, { anchor, timing }));
  }
  renderAnnotationItems();
  renderAnnotationNarrationHighlights();
  showToast(`已关联讲稿:"${anchor.quote}"`);
}

// ------------------------------------------------------------ 属性编辑

function annotationSelectedItem() {
  return (ANNOTATIONS_WS.page.items || []).find(
    item => item.annotation_id === ANNOTATIONS_WS.selectedAnnotationId
  );
}

function renderAnnotationItemEditor() {
  ANNOTATIONS_ED.calibrationCleanup?.();
  ANNOTATIONS_ED.calibrationCleanup = null;
  const editor = document.getElementById('annotation-item-editor');
  if (!editor) return;
  const item = annotationSelectedItem();
  if (!item) {
    editor.style.display = 'none';
    editor.innerHTML = '';
    return;
  }
  const style = item.style || {};
  const timing = item.timing || {};
  const audioCue = annotationListeningCue(item);
  const onTrack = window.AnnotationTimeline?.rangeOf(item)?.editable === true;
  const wasOpen = editor.dataset?.owner === item.annotation_id && editor.querySelector('details')?.open;
  if (editor.dataset) editor.dataset.owner = item.annotation_id;
  const opacityPercent = AnnotationsCore.opacityToPercent(style.opacity);
  const isDisabled = item.status?.content === 'disabled';
  const canUseCurrentTime = !isDisabled && !item.__deferredAdd && !ANNOTATIONS_ED.repair;
  const useCurrentTime = `<button type="button" id="annotation-use-audio-time" class="secondary compact-action-btn"${canUseCurrentTime ? '' : ' disabled'}>以当前音频位置起笔</button>`;
  editor.style.display = 'block';
  editor.innerHTML = `
    ${ANNOTATIONS_ED.repair ? '<button type="button" id="annotation-cancel-repair" class="secondary compact-action-btn">取消重画</button>' : ''}
    <div class="annotation-quick-edit">
      <div class="annotation-actions annotation-audio-actions">
        <button type="button" id="annotation-listen-phrase" class="secondary compact-action-btn"${audioCue ? '' : ' disabled'}>试听关联词</button>
        ${useCurrentTime}
      </div>
      <div class="annotation-actions">
        <button type="button" id="annotation-repair-region" class="secondary compact-action-btn"${isDisabled ? ' disabled' : ''}>换位置</button>
        <button type="button" id="annotation-repair-freehand" class="secondary compact-action-btn"${isDisabled ? ' disabled' : ''}>重画笔迹</button>
      </div>
      <div class="annotation-actions">
        <label class="annotation-field">样式
          <select id="annotation-edit-style-type">
            <option value="ellipse"${style.type === 'ellipse' ? ' selected' : ''}>手写圈</option>
            <option value="underline"${style.type === 'underline' ? ' selected' : ''}>横线</option>
            <option value="highlighter"${style.type === 'highlighter' ? ' selected' : ''}>荧光笔</option>
          </select>
        </label>
        <label class="annotation-field">颜色
          <input type="color" id="annotation-edit-style-color" value="${escHtml(style.color || '#F46A38')}">
        </label>
      </div>
    </div>
    <details${wasOpen ? ' open' : ''}><summary>逐帧校准与笔迹参数</summary>
    <p class="annotation-manual-hint">用于重新关联讲稿、精确微调时间和笔迹参数。日常修改请直接使用上方操作。</p>
    <div class="annotation-actions">
      <button type="button" data-annotation-audio-frame="-1" class="secondary compact-action-btn">前一帧</button>
      <button type="button" data-annotation-audio-frame="1" class="secondary compact-action-btn">后一帧</button>
      <button type="button" id="annotation-audio-loop" class="secondary compact-action-btn">循环试听前后 1 秒</button>
      <button type="button" id="annotation-restore-auto" class="secondary compact-action-btn"${item.anchor ? '' : ' disabled'}>恢复讲稿定位</button>
    </div>
    <div${onTrack && !item.anchor && !timing.calibration_stale ? ' hidden' : ''}>
    <label class="annotation-field">出现方式
      <select id="annotation-edit-trigger-mode">
        <option value="manual"${timing.trigger_mode === 'manual' ? ' selected' : ''}>本页指定时间</option>
        <option value="anchor_start"${timing.trigger_mode === 'anchor_start' ? ' selected' : ''}${item.anchor ? '' : ' disabled'}>跟随讲稿关联</option>
      </select>
    </label>
    <label class="annotation-field annotation-manual-start${timing.trigger_mode === 'manual' && !onTrack ? '' : ' hidden'}">出现时间(${timing.time_reference === 'audio' ? '音频' : '页面'}秒)
      <input type="number" id="annotation-edit-timing-start" min="0" max="3600" step="0.001" value="${Number(timing.manual_start_sec || 0)}">
      ${timing.calibration_stale ? '<small role="alert">音频已变化：此时间仅供定位，请重新试听并记录起笔点。</small>' : ''}
      <small>${timing.time_reference === 'audio' ? '从音频文件起点计时（包含开头静音），系统自动加入播放延迟。' : '从页面出现开始计时，包含音频前的等待时间。'}</small>
    </label>
    <div class="annotation-field">
      <span>试听定位起笔点</span>
      <small>所选短语：${escHtml(item.anchor?.quote || '未关联讲稿')}。请定位第一个字开始发音的位置。</small>
      <small id="annotation-audio-cue" aria-live="polite">${audioCue ? `自动参考 ${audioCue.start.toFixed(3)} 秒（请试听核对）` : '没有可靠的自动参考，可手动试听定位。'}</small>
      <small>需要精确定位时，可逐帧微调或恢复 AI 的讲稿定位；日常直接使用上方「以当前音频位置起笔」。</small>
    </div>
    </div>
    <label class="annotation-field">关联画面内容组（高级）
      <select id="annotation-edit-mask-group">
        <option value="">自动按目标区域检查</option>
        ${(ANNOTATIONS_WS.page.mask_groups || []).map(group => `<option value="${escHtml(group.id)}"${item.target?.mask_group_ids?.includes(group.id) ? ' selected' : ''}>${escHtml(group.label)}</option>`).join('')}
      </select>
      <small>手绘线条未接触内容时，可指定对应内容组检查出现时机。</small>
    </label>
    <label class="annotation-field">笔迹浓度 <span id="annotation-edit-opacity-value">${opacityPercent}%</span>
      <input type="range" id="annotation-edit-style-opacity" min="0" max="100" step="5" value="${opacityPercent}">
    </label>
    <label class="annotation-field">粗细(px)
      <input type="number" id="annotation-edit-style-width" min="1" max="40" value="${Number(style.width || 5)}">
    </label>
    <label class="annotation-field">留白(px)
      <input type="number" id="annotation-edit-style-padding" min="0" max="80" value="${Number(style.padding ?? 8)}">
    </label>
    <div${onTrack ? ' hidden' : ''}>
    <label class="annotation-field">提前/延后(秒)
      <input type="number" id="annotation-edit-timing-offset" min="-5" max="5" step="0.05" value="${Number(timing.offset_sec || 0)}">
    </label>
    <label class="annotation-field">绘制时长(秒)
      <input type="number" id="annotation-edit-timing-draw" min="0.05" max="10" step="0.05" value="${Number(timing.draw_duration_sec || 0.6)}">
    </label>
    <label class="annotation-field">保留方式
      <select id="annotation-edit-timing-hold">
        <option value="slide_end"${(timing.hold_mode || 'slide_end') === 'slide_end' ? ' selected' : ''}>保留到本页结束（不消失）</option>
        <option value="beat_end"${timing.hold_mode === 'beat_end' ? ' selected' : ''}>到语块结束</option>
        <option value="duration"${timing.hold_mode === 'duration' ? ' selected' : ''}>固定时长</option>
      </select>
    </label>
    <label class="annotation-field hold-duration${timing.hold_mode === 'duration' ? '' : ' hidden'}">保留时长(秒)
      <input type="number" id="annotation-edit-timing-hold-duration" min="0.05" max="120" step="0.1" value="${Number(timing.hold_duration_sec || 3)}">
    </label>
    </div>
    <label class="annotation-field annotation-lock-field">
      <input type="checkbox" id="annotation-edit-locked"${item.protection?.locked ? ' checked' : ''}>
      锁定(防止 AI 重规划改写)
    </label>
    <div class="annotation-editor-actions">
      <button type="button" id="annotation-btn-toggle-disable" class="secondary compact-action-btn">${isDisabled ? '重新启用' : '禁用此条'}</button>

    </div>
    </details>
  `;
  bindAnnotationEditorEvents(item.annotation_id);
}

function queueAnnotationItemPatch(annotationId, patchOrCollector, { expectedImageHash } = {}) {
  const item = (ANNOTATIONS_WS.page.items || []).find(entry => entry.annotation_id === annotationId);
  if (!item) return;
  // patch 允许是对象或 (item) => patch 的收集函数(依赖编辑时条目现状)
  const patch = typeof patchOrCollector === 'function' ? patchOrCollector(item) : patchOrCollector;
  if (!patch || typeof patch !== 'object' || !Object.keys(patch).length) return;
  const index = ANNOTATIONS_WS.page.items.indexOf(item);
  const next = { ...item, ...patch };
  if (patch.status) next.status = {...item.status, ...patch.status};
  if (patch.protection) next.protection = {...item.protection, ...patch.protection};
  if (patch.target || patch.style) delete next.strokes;
  if ((patch.target || patch.timing || patch.style || patch.anchor) && item.status?.content === 'confirmed') {
    next.status = {...item.status, content:'draft'};
  }
  ANNOTATIONS_WS.page.items[index] = next;
  if (String(annotationId).startsWith('local_') && ANNOTATIONS_WS.page.items[index].__deferredAdd) {
    // 延迟提交的本地条目:仅更新本地状态,最终随 add 一并提交
  } else {
    const operation = AnnotationsCore.buildUpdateOperation(annotationId, patch);
    if (expectedImageHash) operation.expected_image_hash = expectedImageHash;
    queueAnnotationSave(operation);
  }
  renderAnnotationItems();
  renderAnnotationOverlay();
  renderAnnotationNarrationHighlights();
}

function flushAnnotationEditorEdits() {
  clearTimeout(ANNOTATIONS_ED.editorTimer);
  ANNOTATIONS_ED.editorTimer = null;
  const pending = ANNOTATIONS_ED.pendingEdit;
  ANNOTATIONS_ED.pendingEdit = null;
  if (!pending || pending.projectId !== ANNOTATIONS_WS.projectId
      || pending.slideId !== ANNOTATIONS_WS.page.slide_id) return;
  pushAnnotationHistory();
  queueAnnotationItemPatch(pending.annotationId, pending.patch);
}

function scheduleAnnotationStyleCommit(annotationId, collect) {
  const pending = ANNOTATIONS_ED.pendingEdit;
  if (pending && pending.annotationId !== annotationId) flushAnnotationEditorEdits();
  const item = ANNOTATIONS_WS.page.items.find(entry => entry.annotation_id === annotationId);
  if (!item) return;
  const previous = ANNOTATIONS_ED.pendingEdit;
  const patch = collect({...item, ...(previous?.patch || {})});
  ANNOTATIONS_ED.pendingEdit = {
    projectId: ANNOTATIONS_WS.projectId, slideId: ANNOTATIONS_WS.page.slide_id,
    annotationId, patch: {...(previous?.patch || {}), ...patch},
  };
  clearTimeout(ANNOTATIONS_ED.editorTimer);
  ANNOTATIONS_ED.editorTimer = setTimeout(flushAnnotationEditorEdits, 350);
}
window.flushAnnotationEditorEdits = flushAnnotationEditorEdits;

function annotationCueKey(anchor) {
  return JSON.stringify([anchor?.beat_id, anchor?.quote, anchor?.range]);
}

function annotationListeningCue(item) {
  const page = ANNOTATIONS_WS.page;
  const anchor = item?.anchor;
  const cue = page.audio_locator?.[item?.annotation_id];
  const key = annotationCueKey(anchor);
  if (cue && anchor && annotationCueKey(cue) === key
    && Number.isFinite(cue.start) && Number.isFinite(cue.end)) return cue;
  // Explicit word edits are scoped to this loaded audio revision and keyed by
  // anchor, not annotation ID; undo and redo can still resolve both anchors.
  return anchor ? page.editedWordCues?.get(key) || null : null;
}

function bindAnnotationEditorEvents(annotationId) {
  const editor = document.getElementById('annotation-item-editor');
  if (!editor) return;
  editor.querySelector('#annotation-repair-region')?.addEventListener('click', () => beginAnnotationRepair('region'));
  editor.querySelector('#annotation-repair-freehand')?.addEventListener('click', () => beginAnnotationRepair('freehand'));
  editor.querySelector('#annotation-cancel-repair')?.addEventListener('click', () => {
    cancelAnnotationRepair(); setAnnotationDrawMode(null); renderAnnotationItemEditor();
    showToast('已取消重画，原标注保留。');
  });
  // Reuse the page player. The advanced editor must not create a second clock.
  const calibration = document.getElementById('annotation-range')?.querySelector('audio');
  let loopRange = null;
  const cue = annotationListeningCue(annotationSelectedItem());
  const stopLoop = () => {loopRange = null; const button = editor.querySelector('#annotation-audio-loop'); if (button) button.textContent = '循环试听前后 1 秒';};
  const onPause = () => stopLoop();
  calibration?.addEventListener('pause', onPause);
  editor.querySelector('#annotation-listen-phrase')?.addEventListener('click', () => {
    if (!cue || !calibration || !Number.isFinite(calibration.duration)) return;
    stopLoop();
    loopRange = [Math.max(0, cue.start - .6), Math.min(calibration.duration, cue.end + .3)];
    calibration.currentTime = loopRange[0];
    editor.querySelector('#annotation-audio-loop').textContent = '停止循环试听';
    calibration.play().catch(error => showToast(error.message));
  });
  const cueChanged = () => {
    const char = cue?.characters?.find(char => calibration.currentTime >= char.start && calibration.currentTime < char.end);
    const label = editor.querySelector('#annotation-audio-cue');
    if (label && cue) label.textContent = char ? `自动参考正在讲：${char.text}（请听音核对）` : `自动参考 ${cue.start.toFixed(3)} 秒（请试听核对）`;
    if (loopRange && calibration.currentTime >= loopRange[1]) calibration.currentTime = loopRange[0];
  };
  calibration?.addEventListener('timeupdate', cueChanged);
  ANNOTATIONS_ED.calibrationCleanup = () => {
    calibration?.removeEventListener('timeupdate', cueChanged);
    calibration?.removeEventListener('pause', onPause);
  };
  editor.querySelectorAll('[data-annotation-audio-frame]').forEach(button => button.addEventListener('click', () => {
    if (!calibration || !Number.isFinite(calibration.duration)) return;
    calibration.pause(); stopLoop();
    const fps = ANNOTATION_PREVIEW?.prepared?.result?.timeline?.fps || 30;
    calibration.currentTime = Math.min(calibration.duration, Math.max(0,
      calibration.currentTime + Number(button.dataset.annotationAudioFrame) / fps));
  }));
  editor.querySelector('#annotation-audio-loop')?.addEventListener('click', event => {
    if (!calibration || !Number.isFinite(calibration.duration)) return;
    if (loopRange) {loopRange = null; calibration.pause(); event.target.textContent = '循环试听前后 1 秒'; return;}
    loopRange = [Math.max(0, calibration.currentTime - 1), Math.min(calibration.duration, calibration.currentTime + 1)];
    calibration.currentTime = loopRange[0]; event.target.textContent = '停止循环试听';
    calibration.play().catch(error => showToast(error.message));
  });
  editor.querySelector('#annotation-restore-auto')?.addEventListener('click', () => {
    const item = annotationSelectedItem();
    if (!item?.anchor) return;
    calibration?.pause(); loopRange = null;
    const timing = {...item.timing, trigger_mode: 'anchor_start', offset_sec: 0};
    delete timing.manual_start_sec; delete timing.manual_end_sec; delete timing.time_reference; delete timing.calibration_stale;
    pushAnnotationHistory(); queueAnnotationItemPatch(annotationId, {timing});
    renderAnnotationItemEditor();
  });

  editor.querySelector('#annotation-edit-mask-group')?.addEventListener('change', event => {
    pushAnnotationHistory();
    const item = annotationSelectedItem();
    if (item) queueAnnotationItemPatch(annotationId, {target: {...item.target, mask_group_ids: event.target.value ? [event.target.value] : []}});
  });
  editor.querySelector('#annotation-use-audio-time')?.addEventListener('click', () => {
    const audio = calibration;
    const item = annotationSelectedItem();
    if (item?.annotation_id !== annotationId || item.status?.content === 'disabled'
        || ANNOTATIONS_WS.switchingPage || ANNOTATIONS_ED.repair || ANNOTATIONS_WS.applying) return;
    if (ANNOTATIONS_WS.page.clockStale) {
      showToast('旁白已更新，请重新打开本页再调整时间。');
      return;
    }
    if (!audio || !Number.isFinite(audio.duration) || audio.readyState < 1 || window.AnnotationTimeline?.ready?.() === false) {
      showToast('请先加载并试听本页音频。');
      return;
    }
    audio.pause(); stopLoop();
    if (audio.currentTime >= audio.duration) {showToast('请定位到音频结束之前的发音起点。'); return;}
    flushAnnotationEditorEdits();
    if (!setAnnotationVideoStart(annotationId, audio.currentTime)) return;
    showToast(`已设置音频 ${audio.currentTime.toFixed(3)} 秒起笔，请预览确认。`);
  });
  const styleType = editor.querySelector('#annotation-edit-style-type');
  styleType?.addEventListener('change', () => {
    pushAnnotationHistory();
    queueAnnotationItemPatch(annotationId, item => ({ style: { ...item.style, type: styleType.value } }));
  });

  const color = editor.querySelector('#annotation-edit-style-color');
  color?.addEventListener('change', () => {
    scheduleAnnotationStyleCommit(annotationId, item => ({ style: { ...item.style, color: color.value.toUpperCase() } }));
  });

  const opacity = editor.querySelector('#annotation-edit-style-opacity');
  const opacityValue = editor.querySelector('#annotation-edit-opacity-value');
  opacity?.addEventListener('input', () => {
    if (opacityValue) opacityValue.textContent = `${opacity.value}%`;
  });
  opacity?.addEventListener('change', () => {
    pushAnnotationHistory();
    queueAnnotationItemPatch(annotationId, item => ({
      style: { ...item.style, opacity: AnnotationsCore.percentToOpacity(Number(opacity.value)) },
    }));
  });

  const numberFields = [
    ['#annotation-edit-style-width', 'width'],
    ['#annotation-edit-style-padding', 'padding'],
  ];
  numberFields.forEach(([selector, key]) => {
    const input = editor.querySelector(selector);
    input?.addEventListener('change', () => {
      const value = Math.min(Number(input.max), Math.max(Number(input.min), Math.round(Number(input.value))));
      input.value = String(value);
      scheduleAnnotationStyleCommit(annotationId, item => ({
        style: { ...item.style, [key]: value },
      }));
    });
  });

  const timingFields = [
    ['#annotation-edit-timing-offset', 'offset_sec', true],
    ['#annotation-edit-timing-draw', 'draw_duration_sec', true],
    ['#annotation-edit-timing-hold-duration', 'hold_duration_sec', true],
  ];
  timingFields.forEach(([selector, key, isFloat]) => {
    const input = editor.querySelector(selector);
    input?.addEventListener('change', () => {
      scheduleAnnotationStyleCommit(annotationId, item => {
        const timing = { ...item.timing };
        timing[key] = isFloat ? Number(input.value) : Math.round(Number(input.value) || 0);
        return { timing };
      });
    });
  });

  const triggerMode = editor.querySelector('#annotation-edit-trigger-mode');
  triggerMode?.addEventListener('change', () => {
    const item = annotationSelectedItem();
    if (!item) return;
    if (triggerMode.value === 'anchor_start' && !item.anchor) {
      showToast('请先在“讲稿关联”中选中要关联的短语。');
      triggerMode.value = 'manual';
      return;
    }
    pushAnnotationHistory();
    const timing = { ...item.timing, trigger_mode: triggerMode.value };
    if (triggerMode.value === 'manual') {
      timing.manual_start_sec = Number(item.timing.manual_start_sec || 0);
      timing.time_reference = 'slide';
      if (!item.anchor && timing.hold_mode === 'beat_end') {
        timing.hold_mode = 'slide_end';
        timing.exit_duration_sec = 0;
      }
    } else {
      delete timing.manual_start_sec;
      delete timing.manual_end_sec;
      delete timing.time_reference;
      delete timing.calibration_stale;
    }
    queueAnnotationItemPatch(annotationId, { timing });
    renderAnnotationItemEditor();
  });
  editor.querySelector('#annotation-edit-timing-start')?.addEventListener('change', event => {
    scheduleAnnotationStyleCommit(annotationId, item => ({
      timing: { ...item.timing, manual_start_sec: Math.max(0, Number(event.target.value) || 0), calibration_stale: false },
    }));
  });

  const hold = editor.querySelector('#annotation-edit-timing-hold');
  hold?.addEventListener('change', () => {
    const holdDurationField = editor.querySelector('.hold-duration');
    if (holdDurationField) holdDurationField.classList.toggle('hidden', hold.value !== 'duration');
    scheduleAnnotationStyleCommit(annotationId, item => {
      const timing = { ...item.timing, hold_mode: hold.value };
      if (hold.value === 'slide_end') {
        delete timing.hold_duration_sec;
        timing.exit_duration_sec = 0;
      } else {
        if (hold.value !== 'duration') delete timing.hold_duration_sec;
        else timing.hold_duration_sec = Number(editor.querySelector('#annotation-edit-timing-hold-duration')?.value || 3);
        if (!(Number(timing.exit_duration_sec) > 0)) timing.exit_duration_sec = 0.15;
      }
      return { timing };
    });
  });

  const locked = editor.querySelector('#annotation-edit-locked');
  locked?.addEventListener('change', () => {
    pushAnnotationHistory();
    queueAnnotationItemPatch(annotationId, item => ({
      protection: { locked: locked.checked },
    }));
  });

  editor.querySelector('#annotation-btn-toggle-disable')?.addEventListener('click', toggleAnnotationReviewIgnored);

}

function toggleAnnotationReviewIgnored() {
  const item = annotationSelectedItem();
  if (!item || item.__deferredAdd || ANNOTATIONS_WS.switchingPage || ANNOTATIONS_WS.applying
    || ANNOTATIONS_ED.repair || ANNOTATIONS_ED.freehandStrokes.length
    || window.AnnotationTimeline?.canLeave() === false) return false;
  window.AnnotationTimeline?.pause();
  flushAnnotationEditorEdits();
  const next = item.status?.content === 'disabled' ? 'draft' : 'disabled';
  pushAnnotationHistory();
  queueAnnotationItemPatch(item.annotation_id, {status: {content: next}});
  renderAnnotationItemEditor();
  return true;
}

function deleteAnnotationSelection() {
    const annotationId = ANNOTATIONS_WS.selectedAnnotationId;
    const item = annotationSelectedItem();
    if (!item) return;
    if (ANNOTATIONS_ED.repair || ANNOTATIONS_ED.freehandStrokes.length) return;
    flushAnnotationEditorEdits();
    pushAnnotationHistory();
    setAnnotationDrawMode(null);
    const before = ANNOTATIONS_WS.page.items;
    ANNOTATIONS_WS.page.items = before.filter(entry => entry.annotation_id !== annotationId);
    ANNOTATIONS_WS.selectedAnnotationId = null;
    window.AnnotationTimeline?.clearDraft();
    queueSyncAnnotationItems(before, ANNOTATIONS_WS.page.items);
    renderAnnotationItems();
    renderAnnotationOverlay();
    renderAnnotationNarrationHighlights();
    renderAnnotationItemEditor();
}

// ------------------------------------------------------------ 撤销/重做

function setAnnotationVideoStart(annotationId, audioTime) {
  const item = ANNOTATIONS_WS.page.items.find(item => item.annotation_id === annotationId);
  if (!item || !Number.isFinite(audioTime) || audioTime < 0) return false;
  const timing = {...item.timing, trigger_mode:'manual', manual_start_sec:audioTime, time_reference:'audio',
    offset_sec:0, calibration_stale:false};
  if (Number.isFinite(timing.manual_end_sec)) {
    timing.manual_end_sec = Number((audioTime + timing.draw_duration_sec).toFixed(6));
    const error = window.AnnotationTimeline?.problem({start:audioTime, end:timing.manual_end_sec,
      mode:'slide_end', editable:true}, item.target?.path_strokes?.length || 1);
    if (error) {showToast(error); return false;}
  }
  pushAnnotationHistory();
  queueAnnotationItemPatch(annotationId, {timing});
  renderAnnotationItemEditor();
  return true;
}
window.setAnnotationVideoStart = setAnnotationVideoStart;

function pushAnnotationHistory() {
  const slideId = ANNOTATIONS_WS.page.slide_id;
  if (!slideId) return;
  if (!ANNOTATIONS_WS.histories[slideId]) {
    ANNOTATIONS_WS.histories[slideId] = AnnotationsCore.createPageHistory();
  }
  // 快照只保留服务端已认可的结构字段;本地临时 id 的条目原样保留
  ANNOTATIONS_WS.histories[slideId].push(ANNOTATIONS_WS.page.items);
}

// 撤销未保存条目时撤下其排队/隔离中的 add 操作。返回是否确实撤下了排队项;
// false 表示 add 不在队列里(可能在飞或已保存),调用方应改为排队 delete。
function cancelPendingLocalAnnotationAdd(localId) {
  const pendingBefore = ANNOTATIONS_WS.pendingOps.length;
  const failedBefore = ANNOTATIONS_WS.failedOps.length;
  ANNOTATIONS_WS.pendingOps = ANNOTATIONS_WS.pendingOps.filter(
    op => !(op && op.op === 'add' && op.__local_id === localId)
  );
  ANNOTATIONS_WS.failedOps = ANNOTATIONS_WS.failedOps.filter(
    op => !(op && op.op === 'add' && op.__local_id === localId)
  );
  const removed = ANNOTATIONS_WS.pendingOps.length !== pendingBefore
    || ANNOTATIONS_WS.failedOps.length !== failedBefore;
  if (removed
    && !ANNOTATIONS_WS.pendingOps.length
    && !ANNOTATIONS_WS.failedOps.length
    && !ANNOTATIONS_WS.saveInFlight
    && !ANNOTATIONS_WS.conflict) {
    clearTimeout(ANNOTATIONS_WS.saveTimer);
    ANNOTATIONS_WS.saveTimer = null;
    renderAnnotationSaveStatus('idle');
  }
  return ANNOTATIONS_WS.pendingOps.length !== pendingBefore;
}

function queueSyncAnnotationItems(currentItems, targetItems) {
  const current = currentItems || [];
  const currentIds = new Set(current.map(item => item.annotation_id));
  const targetIds = new Set(targetItems.map(item => item.annotation_id));
  const operations = [];
  targetItems.forEach(item => {
    if (currentIds.has(item.annotation_id)) return;
    if (String(item.annotation_id).startsWith('local_')) {
      // 撤销/重做找回的未保存条目:重入队 add(__local_id 让保存前合并继续生效);
      // 入队即视为待保存,清除延迟标记,让后续撤销走"撤下 add"路径
      item.__deferredAdd = false;
      operations.push(AnnotationsCore.buildAddOperation(item));
    } else {
      // A queued delete has not reached the server: undo it without changing
      // the saved ID, confirmation or revision. An in-flight/completed delete
      // needs a fresh local ID, remapped once its compensating add is saved.
      let cancelled = false;
      for (const queue of [ANNOTATIONS_WS.pendingOps, ANNOTATIONS_WS.failedOps]) {
        for (let index = queue.length - 1; index >= 0; index -= 1) {
          if (queue[index].op === 'delete' && queue[index].annotation_id === item.annotation_id) {
            queue.splice(index, 1);
            cancelled = true;
          }
        }
      }
      if (!cancelled) {
        const previousId = item.annotation_id;
        item.annotation_id = nextLocalAnnotationId();
        ANNOTATIONS_WS.histories[ANNOTATIONS_WS.page.slide_id]?.remapIds(new Map([[previousId, item.annotation_id]]));
        operations.push(AnnotationsCore.buildAddOperation(item));
      }
    }
  });
  current.forEach(item => {
    if (targetIds.has(item.annotation_id)) return;
    if (String(item.annotation_id).startsWith('local_')) {
      // 延迟提交的本地条目(尚无 add 操作):仅从本地删除,不产生服务端操作
      if (item.__deferredAdd) return;
      // 该条目尚未保存:直接撤下排队/隔离中的 add;若 add 已在飞,
      // 落一个 delete 由 flush 成功后的 local id 重映射改写为服务端 id
      if (!cancelPendingLocalAnnotationAdd(item.annotation_id)) {
        operations.push(AnnotationsCore.buildDeleteOperation(item.annotation_id));
      }
    } else {
      operations.push(AnnotationsCore.buildDeleteOperation(item.annotation_id));
    }
  });
  targetItems.forEach(item => {
    if (currentIds.has(item.annotation_id)) {
      // 延迟提交的本地条目:状态只留在本地,最终随 add 一并提交
      if (String(item.annotation_id).startsWith('local_') && item.__deferredAdd) return;
      const before = current.find(entry => entry.annotation_id === item.annotation_id);
      const patch = {};
      if (JSON.stringify(before?.target) !== JSON.stringify(item.target)) patch.target = item.target;
      if (JSON.stringify(before?.anchor) !== JSON.stringify(item.anchor)) patch.anchor = item.anchor;
      if (JSON.stringify(before?.style) !== JSON.stringify(item.style)) patch.style = item.style;
      if (JSON.stringify(before?.timing) !== JSON.stringify(item.timing)) patch.timing = item.timing;
      if (before?.protection?.locked !== item?.protection?.locked) patch.protection = { locked: item.protection?.locked === true };
      const beforeContent = before?.status?.content === 'disabled' ? 'disabled' : 'draft';
      const afterContent = item?.status?.content === 'disabled' ? 'disabled' : 'draft';
      if (beforeContent !== afterContent) patch.status = { content: afterContent };
      if (Object.keys(patch).length) operations.push(AnnotationsCore.buildUpdateOperation(item.annotation_id, patch));
    }
  });
  if (operations.length) queueAnnotationSave(operations);
  else if (!ANNOTATIONS_WS.pendingOps.length && !ANNOTATIONS_WS.failedOps.length && !ANNOTATIONS_WS.saveInFlight) {
    clearTimeout(ANNOTATIONS_WS.saveTimer);
    ANNOTATIONS_WS.saveTimer = null;
    renderAnnotationSaveStatus('saved');
  }
}

function undoAnnotationEdit() {
  if (ANNOTATIONS_ED.freehandStrokes.length) {
    ANNOTATIONS_ED.freehandStrokes.pop();
    const paths = document.querySelectorAll('[data-pending-stroke]');
    paths[paths.length - 1]?.remove();
    window.AnnotationTimeline?.render();
    return;
  }
  cancelAnnotationRepair();
  flushAnnotationEditorEdits();
  setAnnotationDrawMode(null);
  window.AnnotationTimeline?.clearDraft();
  const slideId = ANNOTATIONS_WS.page.slide_id;
  const history = slideId && ANNOTATIONS_WS.histories[slideId];
  if (!history?.canUndo()) return;
  const restored = history.undo(ANNOTATIONS_WS.page.items);
  if (!restored) return;
  // 先以变更前的条目作为 diff 基准再替换,否则队列会把数组与自身比较,
  // 永远算出 0 个操作(撤销只改屏幕,下一次自动保存会静默回滚)。
  const before = ANNOTATIONS_WS.page.items;
  ANNOTATIONS_WS.page.items = restored;
  queueSyncAnnotationItems(before, restored);
  renderAnnotationItems();
  renderAnnotationOverlay();
  renderAnnotationNarrationHighlights();
  renderAnnotationItemEditor();
}

function redoAnnotationEdit() {
  cancelAnnotationRepair();
  flushAnnotationEditorEdits();
  setAnnotationDrawMode(null);
  window.AnnotationTimeline?.clearDraft();
  const slideId = ANNOTATIONS_WS.page.slide_id;
  const history = slideId && ANNOTATIONS_WS.histories[slideId];
  if (!history?.canRedo()) return;
  const restored = history.redo(ANNOTATIONS_WS.page.items);
  if (!restored) return;
  const before = ANNOTATIONS_WS.page.items;
  ANNOTATIONS_WS.page.items = restored;
  queueSyncAnnotationItems(before, restored);
  renderAnnotationItems();
  renderAnnotationOverlay();
  renderAnnotationNarrationHighlights();
  renderAnnotationItemEditor();
}

function ignoreSelectedAnnotationShortcut() {
  const button = document.getElementById('annotation-range-delete');
  if (!button || button.disabled) return false;
  button.click();
  return true;
}

function toggleAnnotationPlaybackShortcut() {
  const button = document.getElementById('annotation-range-play');
  if (!button || button.disabled) return false;
  button.click();
  return true;
}

function annotationEditorKeyboardHandler(event) {
  if (document.getElementById('annotation-sync-preview')?.open) return;
  const target = event.target;
  if (target instanceof HTMLElement && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || target.isContentEditable)) {
    return; // 输入控件内保留原生撤销与输入快捷键
  }
  const panel = document.getElementById('step-panel-10');
  if (!panel || panel.style.display === 'none') return;
  const key = String(event.key || '').toLowerCase();
  if ((event.ctrlKey || event.metaKey) && key === 'z') {
    event.preventDefault();
    if (event.shiftKey) redoAnnotationEdit();
    else undoAnnotationEdit();
    return;
  }
  if ((event.ctrlKey || event.metaKey) && !event.shiftKey && key === 'y') {
    event.preventDefault();
    redoAnnotationEdit();
    return;
  }
  if (!event.ctrlKey && !event.metaKey && !event.altKey && (event.key === 'Delete' || event.key === 'Backspace')) {
    if (target instanceof HTMLElement && ['BUTTON', 'A'].includes(target.tagName)) return;
    if (ignoreSelectedAnnotationShortcut()) event.preventDefault();
    return;
  }
  if (!event.ctrlKey && !event.metaKey && !event.altKey && (event.code === 'Space' || event.key === ' ')) {
    if (target instanceof HTMLElement && ['BUTTON', 'A', 'SUMMARY'].includes(target.tagName)) return;
    if (toggleAnnotationPlaybackShortcut()) event.preventDefault();
  }
}

// ------------------------------------------------------------ 桥接

window.remapAnnotationDrawing = map => {
  if (map.has(ANNOTATIONS_ED.groupId)) ANNOTATIONS_ED.groupId = map.get(ANNOTATIONS_ED.groupId);
  if (map.has(ANNOTATIONS_ED.pendingEdit?.annotationId)) ANNOTATIONS_ED.pendingEdit.annotationId = map.get(ANNOTATIONS_ED.pendingEdit.annotationId);
};
window.resetAnnotationDrawing = () => {
  ANNOTATIONS_ED.calibrationCleanup?.();
  ANNOTATIONS_ED.calibrationCleanup = null;
  clearTimeout(ANNOTATIONS_ED.editorTimer);
  ANNOTATIONS_ED.pendingEdit = null;
  ANNOTATIONS_ED.repair = null;
  ANNOTATIONS_ED.freehandStrokes = [];
  handleAnnotationDrawPointerCancel();
  document.querySelectorAll('[data-pending-stroke]').forEach(node => node.remove());
  setAnnotationDrawMode(null);
};
window.renderAnnotationOverlay = renderAnnotationOverlay;
window.renderAnnotationItemEditor = renderAnnotationItemEditor;
window.setAnnotationDrawMode = setAnnotationDrawMode;
window.setAnnotationRegionMode = enabled => setAnnotationDrawMode(enabled ? 'region' : null);
window.annotationNarrationAnchorPicked = annotationNarrationAnchorPicked;
window.undoAnnotationEdit = undoAnnotationEdit;
window.redoAnnotationEdit = redoAnnotationEdit;
window.annotationEditorKeyboardHandler = annotationEditorKeyboardHandler;
window.addAnnotationRegion = addAnnotationRegion;
window.previewAnnotationAnimation = previewAnnotationAnimation;
window.finishAnnotationFreehand = finishAnnotationFreehand;
window.cancelAnnotationRepair = cancelAnnotationRepair;
window.annotationRepairPending = () => Boolean(ANNOTATIONS_ED.repair);
window.handleAnnotationDrawPointerDown = handleAnnotationDrawPointerDown;
window.handleAnnotationDrawPointerMove = handleAnnotationDrawPointerMove;
window.handleAnnotationDrawPointerUp = handleAnnotationDrawPointerUp;
