// Step 5 Canvas painting, mask preview, animation preview, draft persistence, and confirmation.
// Workspace state/render helpers live in mask_workspace.js; shared modal/API utilities live in ui_foundation.js / workflow_state.js / api_client.js.

function maskCanvasGeometry() {
  return typeof getProjectCanvasGeometry === 'function'
    ? getProjectCanvasGeometry()
    : { width: 1920, height: 1080, aspectRatio: '16 / 9' };
}

function syncMaskCanvasDimensions(canvas) {
  if (!canvas) return maskCanvasGeometry();
  const geometry = maskCanvasGeometry();
  if (canvas.width !== geometry.width) canvas.width = geometry.width;
  if (canvas.height !== geometry.height) canvas.height = geometry.height;
  const container = document.getElementById('canvas-container');
  if (container) {
    container.style.aspectRatio = geometry.aspectRatio;
    container.style.setProperty('--project-aspect-ratio', geometry.aspectRatio);
    container.style.setProperty('--project-aspect-ratio-scale', String(geometry.width / geometry.height));
  }
  const animationCanvas = document.getElementById('animation-preview-canvas');
  if (animationCanvas) {
    animationCanvas.width = geometry.width;
    animationCanvas.height = geometry.height;
    animationCanvas.closest('.animation-preview-stage')?.style.setProperty('aspect-ratio', geometry.aspectRatio);
  }
  return geometry;
}

const STEP5_HISTORY_LIMIT = 60;
const step5MaskHistoryBySlide = new Map();

function currentStep5HistoryBucket() {
  const slideId = String(getCurrentManifestSlide()?.slide_id || state.activeSlideIndex || 'default');
  if (!step5MaskHistoryBySlide.has(slideId)) {
    step5MaskHistoryBySlide.set(slideId, { past: [], future: [] });
  }
  return step5MaskHistoryBySlide.get(slideId);
}

function cloneStep5BoxesSnapshot(boxes) {
  return JSON.parse(JSON.stringify(Array.isArray(boxes) ? boxes : []));
}

function updateStep5UndoRedoButtons() {
  const bucket = currentStep5HistoryBucket();
  const undoBtn = document.getElementById('step5-btn-undo');
  const redoBtn = document.getElementById('step5-btn-redo');
  if (undoBtn) undoBtn.disabled = !bucket.past.length;
  if (redoBtn) redoBtn.disabled = !bucket.future.length;
}

function pushStep5MaskHistory() {
  const bucket = currentStep5HistoryBucket();
  bucket.past.push(cloneStep5BoxesSnapshot(state.canvasState.boxes));
  if (bucket.past.length > STEP5_HISTORY_LIMIT) bucket.past.shift();
  bucket.future = [];
  updateStep5UndoRedoButtons();
}

function applyStep5MaskHistorySnapshot(snapshot) {
  state.canvasState.boxes = cloneStep5BoxesSnapshot(snapshot);
  if (state.canvasState.selectedBoxIndex >= state.canvasState.boxes.length) {
    state.canvasState.selectedBoxIndex = state.canvasState.boxes.length - 1;
  }
  if (state.canvasState.paintingBoxIndex >= state.canvasState.boxes.length) {
    stopMaskPaint();
  }
  invalidateStep5ExactPreview();
  redrawCanvas();
  renderStep5BoxesForm();
  renderStep5NarrationPanel();
  scheduleStep5Autosave();
  updateStep5UndoRedoButtons();
}

function undoStep5Mask() {
  const bucket = currentStep5HistoryBucket();
  if (!bucket.past.length) return false;
  bucket.future.push(cloneStep5BoxesSnapshot(state.canvasState.boxes));
  const previous = bucket.past.pop();
  applyStep5MaskHistorySnapshot(previous);
  return true;
}

function redoStep5Mask() {
  const bucket = currentStep5HistoryBucket();
  if (!bucket.future.length) return false;
  bucket.past.push(cloneStep5BoxesSnapshot(state.canvasState.boxes));
  const next = bucket.future.pop();
  applyStep5MaskHistorySnapshot(next);
  return true;
}

function resetStep5MaskHistory() {
  step5MaskHistoryBySlide.clear();
  updateStep5UndoRedoButtons();
}

const step5Pan = {
  panX: 0,
  panY: 0,
  spaceDown: false,
  isPanning: false,
  startClientX: 0,
  startClientY: 0,
  startPanX: 0,
  startPanY: 0,
};

// Stage 2: zero-GPU object-level editing, exclusive painting, solo inspection,
// and inline reveal preview (kept module-local to respect workflow_state.js size budget).
let step5Elements = [];
let step5ElementsSlideId = '';
let step5HoveredElement = null;
let step5Marquee = null;
let step5ExclusivePaint = true;
let step5SoloBoxIndex = -1;
let step5InlineRevealState = null;

function mergeRowIntervals(intervals) {
  if (!intervals.length) return [];
  intervals.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const merged = [intervals[0].slice()];
  for (let i = 1; i < intervals.length; i += 1) {
    const prev = merged[merged.length - 1];
    const cur = intervals[i];
    if (cur[0] <= prev[1]) {
      if (cur[1] > prev[1]) prev[1] = cur[1];
    } else {
      merged.push(cur.slice());
    }
  }
  return merged;
}

function groupRunsByRow(runs) {
  const byRow = new Map();
  for (let i = 0; i < (runs || []).length; i += 1) {
    const r = runs[i];
    const y = Number(r?.[0]);
    const x1 = Number(r?.[1]);
    const x2 = Number(r?.[2]);
    if (!Number.isFinite(y) || !Number.isFinite(x1) || !Number.isFinite(x2) || x2 <= x1) continue;
    let list = byRow.get(y);
    if (!list) {
      list = [];
      byRow.set(y, list);
    }
    list.push([x1, x2]);
  }
  return byRow;
}

function flattenRowMap(byRow) {
  const ys = Array.from(byRow.keys()).sort((a, b) => a - b);
  const out = [];
  for (let i = 0; i < ys.length; i += 1) {
    const y = ys[i];
    const merged = mergeRowIntervals(byRow.get(y));
    for (let j = 0; j < merged.length; j += 1) {
      if (merged[j][1] > merged[j][0]) out.push([y, merged[j][0], merged[j][1]]);
    }
  }
  return out;
}

function unionRleRuns(runsA, runsB) {
  const byRow = groupRunsByRow(runsA);
  for (let i = 0; i < (runsB || []).length; i += 1) {
    const r = runsB[i];
    const y = Number(r?.[0]);
    const x1 = Number(r?.[1]);
    const x2 = Number(r?.[2]);
    if (!Number.isFinite(y) || !Number.isFinite(x1) || !Number.isFinite(x2) || x2 <= x1) continue;
    let list = byRow.get(y);
    if (!list) {
      list = [];
      byRow.set(y, list);
    }
    list.push([x1, x2]);
  }
  return flattenRowMap(byRow);
}

function subtractRleRuns(runsA, runsB) {
  if (!runsA?.length || !runsB?.length) return Array.isArray(runsA) ? runsA.slice() : [];
  const subByRow = groupRunsByRow(runsB);
  const out = [];
  for (let i = 0; i < runsA.length; i += 1) {
    const r = runsA[i];
    const y = Number(r?.[0]);
    const x1 = Number(r?.[1]);
    const x2 = Number(r?.[2]);
    if (!Number.isFinite(y) || !Number.isFinite(x1) || !Number.isFinite(x2) || x2 <= x1) continue;
    const cuts = subByRow.get(y);
    if (!cuts) {
      out.push([y, x1, x2]);
      continue;
    }
    const mergedCuts = mergeRowIntervals(cuts);
    let cursor = x1;
    for (let j = 0; j < mergedCuts.length; j += 1) {
      const [cx1, cx2] = mergedCuts[j];
      if (cx2 <= cursor) continue;
      if (cx1 >= x2) break;
      if (cx1 > cursor) out.push([y, cursor, Math.min(cx1, x2)]);
      cursor = Math.max(cursor, cx2);
      if (cursor >= x2) break;
    }
    if (cursor < x2) out.push([y, cursor, x2]);
  }
  return out;
}

function rleRunsContainPoint(runs, px, py) {
  const ry = Math.round(py);
  const rx = Math.round(px);
  for (let i = 0; i < (runs || []).length; i += 1) {
    const r = runs[i];
    if (Math.abs(Number(r?.[0]) - ry) <= 1 && rx >= Number(r?.[1]) - 1 && rx <= Number(r?.[2]) + 1) {
      return true;
    }
  }
  return false;
}

function ensureBoxRle(box, idx) {
  const mask = ensureManualMask(box, idx);
  const { width, height } = maskCanvasGeometry();
  if (!mask.rle || !Array.isArray(mask.rle.runs)) {
    mask.rle = { encoding: 'row_runs_v1', width, height, runs: [] };
  }
  return mask;
}

function ownerBoxIndexForPoint(point) {
  const boxes = state.canvasState.boxes || [];
  for (let i = boxes.length - 1; i >= 0; i -= 1) {
    const box = boxes[i];
    const b = maskPixelBounds(box);
    if (!b || point.x < b.x || point.x > b.x + b.w || point.y < b.y || point.y > b.y + b.h) continue;
    const runs = box.manual_mask?.rle?.runs || [];
    if (runs.length && rleRunsContainPoint(runs, point.x, point.y)) return i;
    if ((box.manual_mask?.strokes || []).length) return i;
  }
  return -1;
}

function ownerBoxIndexForElement(element) {
  if (!element?.box) return -1;
  const cx = element.box.x + element.box.w / 2;
  const cy = element.box.y + element.box.h / 2;
  const byCenter = ownerBoxIndexForPoint({ x: cx, y: cy });
  if (byCenter >= 0) return byCenter;
  const sampleRun = element.mask_rle?.runs?.[Math.floor((element.mask_rle?.runs?.length || 0) / 2)];
  if (sampleRun) {
    return ownerBoxIndexForPoint({ x: (sampleRun[1] + sampleRun[2]) / 2, y: sampleRun[0] });
  }
  return -1;
}

function elementAtCanvasPoint(point) {
  if (!step5Elements.length || !point) return null;
  let exactHit = null;
  let exactArea = Infinity;
  let bboxHit = null;
  let bboxArea = Infinity;
  for (let i = 0; i < step5Elements.length; i += 1) {
    const el = step5Elements[i];
    const b = el?.box;
    if (!b) continue;
    if (point.x < b.x - 4 || point.x > b.x + b.w + 4 || point.y < b.y - 4 || point.y > b.y + b.h + 4) continue;
    const area = Math.max(1, b.w * b.h);
    if (rleRunsContainPoint(el.mask_rle?.runs, point.x, point.y) && area < exactArea) {
      exactHit = el;
      exactArea = area;
    } else if (area < bboxArea) {
      bboxHit = el;
      bboxArea = area;
    }
  }
  return exactHit || bboxHit;
}

function updateStep5ElementTooltip(element, event) {
  const tip = document.getElementById('step5-element-tooltip');
  const wrapper = document.getElementById('canvas-container');
  if (!tip || !wrapper) return;
  if (!element || !event || state.canvasState.paintMode || state.canvasState.smartSelect?.active) {
    tip.hidden = true;
    return;
  }
  const ownerIdx = ownerBoxIndexForElement(element);
  const selectedIdx = state.canvasState.selectedBoxIndex;
  const ownerText = ownerIdx >= 0 ? `语块 ${ownerIdx + 1}` : '未归属';
  const actionHint = selectedIdx >= 0
    ? (ownerIdx === selectedIdx ? 'Alt+点击可从当前语块移除' : `点击转入语块 ${selectedIdx + 1}`)
    : '点击选中所属语块';
  tip.textContent = `${element.element_id || '元素'} · ${ownerText} · ${actionHint}`;
  const rect = wrapper.getBoundingClientRect();
  tip.style.left = `${Math.min(Math.max(8, event.clientX - rect.left + 12), Math.max(8, rect.width - 240))}px`;
  tip.style.top = `${Math.max(8, event.clientY - rect.top - 32)}px`;
  tip.hidden = false;
}

async function loadStep5SlideElements(slideId) {
  const projectId = state.currentProject?.id;
  step5Elements = [];
  step5ElementsSlideId = String(slideId || '');
  step5HoveredElement = null;
  if (!projectId || !slideId || typeof API?.getOptional !== 'function') return [];
  try {
    const res = await API.getOptional(
      `/api/projects/${encodeURIComponent(projectId)}/steps/5/slides/${encodeURIComponent(slideId)}/elements`,
      { silent: true },
    );
    if (state.currentProject?.id !== projectId || getCurrentManifestSlide()?.slide_id !== slideId) {
      return [];
    }
    if (res?.success && Array.isArray(res.elements)) {
      step5Elements = res.elements;
      step5ElementsSlideId = String(slideId);
      redrawCanvas({ updateDiagnostics: false });
      return step5Elements;
    }
  } catch (e) {}
  return [];
}

function transferMaskElement(element, targetIdx, { removeOnly = false, recordHistory = true } = {}) {
  const boxes = state.canvasState.boxes || [];
  const targetBox = boxes[targetIdx];
  const runs = element?.mask_rle?.runs;
  if (!targetBox || !Array.isArray(runs) || !runs.length) return false;
  if (recordHistory) pushStep5MaskHistory();
  const targetMask = ensureBoxRle(targetBox, targetIdx);
  if (removeOnly) {
    targetMask.rle.runs = subtractRleRuns(targetMask.rle.runs, runs);
    targetMask.source = 'manual_object_transfer';
    updateMaskBoxFromManualMask(targetIdx);
  } else {
    targetMask.rle.runs = unionRleRuns(targetMask.rle.runs, runs);
    targetMask.source = 'manual_object_transfer';
    for (let i = 0; i < boxes.length; i += 1) {
      if (i === targetIdx) continue;
      const other = boxes[i];
      if (!other?.manual_mask?.rle?.runs?.length) continue;
      const beforeLen = other.manual_mask.rle.runs.length;
      other.manual_mask.rle.runs = subtractRleRuns(other.manual_mask.rle.runs, runs);
      if (other.manual_mask.rle.runs.length !== beforeLen) {
        other.manual_mask.source = 'manual_object_transfer';
        updateMaskBoxFromManualMask(i);
      }
    }
    updateMaskBoxFromManualMask(targetIdx);
  }
  window.clearResolvedAiMaskIssuesForBox?.(targetBox, getCurrentManifestSlide()?.slide_id);
  if (recordHistory) {
    invalidateStep5ExactPreview();
    redrawCanvas();
    renderStep5BoxesForm();
    scheduleStep5Autosave();
    showToast(removeOnly ? `已从语块 ${targetIdx + 1} 移除元素` : `已将元素转入语块 ${targetIdx + 1}（无重叠）`, 2200);
  }
  return true;
}

function transferMaskElementsInRect(rect, targetIdx, { removeOnly = false } = {}) {
  const boxes = state.canvasState.boxes || [];
  if (!boxes[targetIdx] || !step5Elements.length || !rect) return 0;
  const x1 = Math.min(rect.x1, rect.x2);
  const y1 = Math.min(rect.y1, rect.y2);
  const x2 = Math.max(rect.x1, rect.x2);
  const y2 = Math.max(rect.y1, rect.y2);
  const matched = step5Elements.filter(el => {
    const b = el?.box;
    if (!b) return false;
    const cx = b.x + b.w / 2;
    const cy = b.y + b.h / 2;
    if (cx >= x1 && cx <= x2 && cy >= y1 && cy <= y2) return true;
    const ix = Math.max(0, Math.min(x2, b.x + b.w) - Math.max(x1, b.x));
    const iy = Math.max(0, Math.min(y2, b.y + b.h) - Math.max(y1, b.y));
    return (ix * iy) >= 0.5 * Math.max(1, b.w * b.h);
  });
  if (!matched.length) return 0;
  pushStep5MaskHistory();
  matched.forEach(el => transferMaskElement(el, targetIdx, { removeOnly, recordHistory: false }));
  invalidateStep5ExactPreview();
  redrawCanvas();
  renderStep5BoxesForm();
  scheduleStep5Autosave();
  showToast(
    removeOnly
      ? `已从语块 ${targetIdx + 1} 批量移除 ${matched.length} 个元素`
      : `已将 ${matched.length} 个元素转入语块 ${targetIdx + 1}（已自动扣除原归属）`,
    2600,
  );
  return matched.length;
}

function subtractStrokeFromOtherBoxes(activeIdx, stroke) {
  if (!step5ExclusivePaint || !stroke || isEraseStroke(stroke) || !Array.isArray(stroke.points) || !stroke.points.length) return;
  const radius = Math.max(4, Number(stroke.size || state.canvasState.brushSize || 36) / 2);
  let sx1 = Infinity;
  let sy1 = Infinity;
  let sx2 = -Infinity;
  let sy2 = -Infinity;
  stroke.points.forEach(pt => {
    if (pt.x - radius < sx1) sx1 = pt.x - radius;
    if (pt.y - radius < sy1) sy1 = pt.y - radius;
    if (pt.x + radius > sx2) sx2 = pt.x + radius;
    if (pt.y + radius > sy2) sy2 = pt.y + radius;
  });
  const eraseClone = {
    color: stroke.color || '#000000',
    size: stroke.size,
    mode: 'erase',
    eraser: true,
    points: stroke.points.map(pt => ({ x: pt.x, y: pt.y })),
  };
  (state.canvasState.boxes || []).forEach((other, idx) => {
    if (idx === activeIdx) return;
    if (!hasPaintStroke(other)) return;
    const b = maskPixelBounds(other);
    if (!b) return;
    if (sx2 < b.x || sx1 > b.x + b.w || sy2 < b.y || sy1 > b.y + b.h) return;
    ensureManualMask(other, idx).strokes.push(JSON.parse(JSON.stringify(eraseClone)));
    updateMaskBoxFromManualMask(idx);
  });
}

function toggleStep5ExclusivePaint() {
  step5ExclusivePaint = !step5ExclusivePaint;
  const btn = document.getElementById('step5-btn-exclusive-paint');
  if (btn) {
    btn.classList.toggle('active', step5ExclusivePaint);
    btn.setAttribute('aria-pressed', String(step5ExclusivePaint));
  }
  showToast(step5ExclusivePaint ? '互斥涂抹已开启：涂抹会自动从相邻语块扣除重叠像素。' : '互斥涂抹已关闭：可自由叠加涂抹。', 2600);
}

function toggleSoloMaskBox(idx) {
  step5SoloBoxIndex = step5SoloBoxIndex === idx ? -1 : idx;
  if (step5SoloBoxIndex >= 0) state.canvasState.selectedBoxIndex = step5SoloBoxIndex;
  redrawCanvas();
  renderStep5BoxesForm();
}

function resetStep5SoloMode() {
  step5SoloBoxIndex = -1;
}

function drawMaskGroupBadges(ctx) {
  const boxes = state.canvasState.boxes || [];
  if (!boxes.length) return;
  ctx.save();
  ctx.font = '700 22px "DM Sans", system-ui, sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  boxes.forEach((box, idx) => {
    if (step5SoloBoxIndex >= 0 && step5SoloBoxIndex !== idx) return;
    if (!hasPaintStroke(box)) return;
    const b = maskPixelBounds(box);
    if (!b) return;
    const color = getBoxColor(box, idx);
    const isSelected = idx === state.canvasState.selectedBoxIndex;
    const bx = Math.max(22, Math.min(ctx.canvas.width - 22, b.x + 20));
    const by = Math.max(22, Math.min(ctx.canvas.height - 22, b.y + 20));
    const r = isSelected ? 19 : 16;
    ctx.beginPath();
    ctx.arc(bx, by, r, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.lineWidth = isSelected ? 4 : 2.5;
    ctx.strokeStyle = isSelected ? '#1E1E1C' : '#FFFFFF';
    ctx.stroke();
    ctx.fillStyle = '#FFFFFF';
    ctx.fillText(String(idx + 1), bx, by + 1);
  });
  ctx.restore();
}

function stopStep5InlineReveal() {
  if (!step5InlineRevealState) return;
  if (step5InlineRevealState.rafId) cancelAnimationFrame(step5InlineRevealState.rafId);
  if (step5InlineRevealState.timeoutId) clearTimeout(step5InlineRevealState.timeoutId);
  if (step5InlineRevealState.audio) {
    try { step5InlineRevealState.audio.pause(); } catch (e) {}
  }
  step5InlineRevealState = null;
  const btn = document.getElementById('step5-btn-inline-preview');
  if (btn) {
    btn.classList.remove('active');
    btn.textContent = '揭示预览';
  }
  redrawCanvas({ updateDiagnostics: false });
}

function playStep5InlineReveal() {
  if (step5InlineRevealState) {
    stopStep5InlineReveal();
    return;
  }
  const items = (state.canvasState.boxes || []).filter(hasPaintStroke);
  if (!items.length || !step5SourceCanvas) {
    showToast('当前页尚无有效 Mask 语块可供揭示预览。');
    return;
  }
  stopMaskPaint();
  const canvas = document.getElementById('step5-canvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const layers = items.map(item => ({
    item,
    reveal: normalizeMaskReveal(item.reveal || manifestData?.animation_defaults?.reveal),
    ...buildMaskAnimationLayers(item),
  }));
  const btn = document.getElementById('step5-btn-inline-preview');
  if (btn) {
    btn.classList.add('active');
    btn.textContent = '停止预览';
  }
  const startedAt = performance.now();
  const staggerMs = 550;
  const maxDurationMs = Math.max(...layers.map(l => Math.max(350, (l.reveal?.duration || 0.5) * 1000)));
  const totalMs = maxDurationMs + staggerMs * Math.max(0, layers.length - 1) + 450;
  const runState = { rafId: 0, timeoutId: 0, audio: null };
  const slide = getCurrentManifestSlide();
  if (state.currentProject?.id && slide?.slide_id && typeof Audio === 'function') {
    const audio = new Audio(`/api/projects/${encodeURIComponent(state.currentProject.id)}/slides/${encodeURIComponent(slide.slide_id)}/audio`);
    audio.play().catch(() => {});
    runState.audio = audio;
  }
  step5InlineRevealState = runState;
  const tick = now => {
    if (step5InlineRevealState !== runState) return;
    const elapsed = now - startedAt;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = step3VideoBackground || '#FEFDF9';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    layers.forEach((entry, idx) => {
      const local = elapsed - idx * staggerMs;
      if (local <= 0) return;
      const dur = Math.max(350, (entry.reveal?.duration || 0.5) * 1000);
      entry.progress = Math.max(0, Math.min(1, local / dur));
      drawMaskAnimationPreview(ctx, entry);
    });
    if (elapsed < totalMs) {
      runState.rafId = requestAnimationFrame(tick);
    } else {
      runState.timeoutId = setTimeout(() => stopStep5InlineReveal(), 400);
    }
  };
  runState.rafId = requestAnimationFrame(tick);
}

function cpuSmartSelectFromElements(smart) {
  if (!step5Elements.length) return null;
  const { width, height } = maskCanvasGeometry();
  const selected = [];
  const hasBox = !!(smart.bbox && (smart.bbox.x2 - smart.bbox.x1) >= 4 && (smart.bbox.y2 - smart.bbox.y1) >= 4);
  for (let i = 0; i < step5Elements.length; i += 1) {
    const el = step5Elements[i];
    const b = el?.box;
    if (!b || !el?.mask_rle?.runs?.length) continue;
    const excluded = (smart.negative || []).some(pt => rleRunsContainPoint(el.mask_rle.runs, pt.x, pt.y));
    if (excluded) continue;
    let included = (smart.positive || []).some(pt => rleRunsContainPoint(el.mask_rle.runs, pt.x, pt.y));
    if (!included && hasBox) {
      const cx = b.x + b.w / 2;
      const cy = b.y + b.h / 2;
      included = cx >= smart.bbox.x1 && cx <= smart.bbox.x2 && cy >= smart.bbox.y1 && cy <= smart.bbox.y2;
    }
    if (included) selected.push(el);
  }
  if (!selected.length) return null;
  let mergedRuns = [];
  selected.forEach(el => {
    mergedRuns = unionRleRuns(mergedRuns, el.mask_rle.runs);
  });
  const pixelCount = mergedRuns.reduce((sum, r) => sum + Math.max(0, r[2] - r[1]), 0);
  return {
    engine: 'cpu_elements',
    pixel_count: pixelCount,
    rle: { encoding: 'row_runs_v1', width, height, runs: mergedRuns },
  };
}

function updateBrushSize(value, shouldRedraw = true) {
  const size = Math.max(8, Math.min(200, Number(value) || 36));
  state.canvasState.brushSize = size;
  const input = document.getElementById('step5-brush-size');
  const label = document.getElementById('step5-brush-size-value');
  if (input) input.value = String(size);
  if (label) label.textContent = String(size);
  refreshMaskToolCursor();
  if (shouldRedraw) redrawCanvas();
}

function updateEraserSize(value, shouldRedraw = true) {
  const size = Math.max(8, Math.min(200, Number(value) || 40));
  state.canvasState.eraserSize = size;
  const input = document.getElementById('step5-eraser-size');
  const label = document.getElementById('step5-eraser-size-value');
  if (input) input.value = String(size);
  if (label) label.textContent = String(size);
  refreshMaskToolCursor();
  if (shouldRedraw) redrawCanvas();
}

function startMaskTool(idx, eraser) {
  const maskBox = state.canvasState.boxes[idx];
  if (!maskBox) return;
  if (
    state.canvasState.paintMode
    && state.canvasState.paintingBoxIndex === idx
    && !!state.canvasState.eraserMode === !!eraser
  ) {
    stopMaskPaint();
    return;
  }
  ensureManualMask(maskBox, idx);
  state.canvasState.paintMode = true;
  state.canvasState.eraserMode = !!eraser;
  state.canvasState.paintingBoxIndex = idx;
  state.canvasState.selectedBoxIndex = idx;
  redrawCanvas();
  renderStep5BoxesForm();
  renderStep5NarrationPanel();
  showToast(eraser ? '橡皮已启用，拖动擦除；再次点击或按 Esc 退出。' : '画笔已启用，拖动补充；再次点击或按 Esc 退出。');
}

function startMaskPaint(idx) {
  startMaskTool(idx, false);
}

function startMaskErase(idx) {
  startMaskTool(idx, true);
}

function stopMaskPaint() {
  state.canvasState.paintMode = false;
  state.canvasState.eraserMode = false;
  state.canvasState.paintingBoxIndex = -1;
  state.canvasState.isPainting = false;
  state.canvasState.currentStroke = null;
  hideMaskToolCursor();
  redrawCanvas();
  renderStep5BoxesForm();
}

function createCurrentSlideBlock() {
  pushStep5MaskHistory();
  invalidateStep5ExactPreview();
  const idx = state.canvasState.boxes.length;
  state.canvasState.boxes.push({
    group_id: `manual_group_${Date.now().toString(36)}_${idx + 1}`,
    role: 'content_body',
    text_label: `语块 ${idx + 1}`,
    narration_beat_id: '',
    narration_beat_ids: [],
    narration_fragments: [],
    spoken_text: '',
    manual_mask: { source: 'manual', color: getMaskColor(idx), strokes: [] },
    reveal: normalizeMaskReveal({ type: 'crop_fade_up' }),
    box: (() => {
      const { width, height } = maskCanvasGeometry();
      return [Math.round(width * 0.45), Math.round(height * 0.43), Math.round(width * 0.55), Math.round(height * 0.57)];
    })()
  });
  startMaskPaint(idx);
  scheduleStep5Autosave();
}

function clearCurrentSlideMaskAnnotations() {
  if (!state.canvasState.boxes.length) return;
  showCustomConfirm(
    '清除当前页标注',
    '将清除当前 Slide 的 AI Mask 与手动修正，其他页面不受影响。',
    () => {
      pushStep5MaskHistory();
      invalidateStep5ExactPreview();
      state.canvasState.boxes = [];
      stopMaskPaint();
      saveStep5CurrentState();
      renderStep5BoxesForm();
      renderStep5NarrationPanel();
      scheduleStep5Autosave();
    }
  );
}

window.deleteMaskBox = function(idx) {
  const removed = state.canvasState.boxes[idx];
  pushStep5MaskHistory();
  invalidateStep5ExactPreview();
  state.canvasState.boxes.splice(idx, 1);
  if (removed) window.clearResolvedAiMaskIssuesForBox?.(removed, getCurrentManifestSlide()?.slide_id);
  if (state.canvasState.paintingBoxIndex === idx) {
    stopMaskPaint();
  } else if (state.canvasState.paintingBoxIndex > idx) {
    state.canvasState.paintingBoxIndex -= 1;
  }
  state.canvasState.selectedBoxIndex = -1;
  redrawCanvas();
  renderStep5BoxesForm();
  renderStep5NarrationPanel();
  scheduleStep5Autosave();
};

function updateMaskBoxFromManualMask(idx) {
  const maskBox = state.canvasState.boxes[idx];
  if (!maskBox) return;
  const manualMask = ensureManualMask(maskBox, idx);
  const bounds = maskPixelBounds(maskBox);
  if (!bounds) {
    manualMask.bounds = null;
    return;
  }
  const x1 = bounds.x;
  const y1 = bounds.y;
  const x2 = bounds.x + bounds.w;
  const y2 = bounds.y + bounds.h;
  if (x2 - x1 < 4 || y2 - y1 < 4) return;
  maskBox.box = [x1, y1, x2, y2];
  manualMask.bounds = {
    x: Math.round(x1),
    y: Math.round(y1),
    w: Math.round(x2 - x1),
    h: Math.round(y2 - y1)
  };
}

function getCanvasCoords(event, canvas) {
  const { width, height } = maskCanvasGeometry();
  const rect = canvas.getBoundingClientRect();
  if (rect.width > 0 && rect.height > 0) {
    return window.PPTFlow?.mapClientPointToCanvas
      ? window.PPTFlow.mapClientPointToCanvas(event.clientX, event.clientY, rect, width, height)
      : {
          x: Math.max(0, Math.min(width, (event.clientX - rect.left) * width / Math.max(1, rect.width))),
          y: Math.max(0, Math.min(height, (event.clientY - rect.top) * height / Math.max(1, rect.height))),
        };
  }
  return { x: 0, y: 0 };
}

// The image may be letterboxed by object-fit: contain. The editable Canvas
// must occupy that exact visible project rectangle, never the larger wrapper.
function syncMaskCanvasViewport(canvas = document.getElementById('step5-canvas')) {
  const stage = document.getElementById('step5-zoom-stage');
  const image = document.getElementById('step5-bg-img');
  if (!canvas || !stage || !image) return;
  const stageWidth = Math.max(1, stage.offsetWidth);
  const stageHeight = Math.max(1, stage.offsetHeight);
  const imageRatio = image.naturalWidth > 0 && image.naturalHeight > 0
    ? image.naturalWidth / image.naturalHeight
    : maskCanvasGeometry().width / maskCanvasGeometry().height;
  const stageRatio = stageWidth / stageHeight;
  let width = stageWidth;
  let height = stageHeight;
  let left = 0;
  let top = 0;
  if (stageRatio > imageRatio) {
    width = stageHeight * imageRatio;
    left = (stageWidth - width) / 2;
  } else if (stageRatio < imageRatio) {
    height = stageWidth / imageRatio;
    top = (stageHeight - height) / 2;
  }
  const px = value => `${Math.round(value * 1000) / 1000}px`;
  canvas.style.left = px(left);
  canvas.style.top = px(top);
  canvas.style.width = px(width);
  canvas.style.height = px(height);
}

function hideMaskToolCursor() {
  const cursor = document.getElementById('step5-tool-cursor');
  if (cursor) cursor.classList.remove('visible');
}

function refreshMaskToolCursor() {
  const cursor = document.getElementById('step5-tool-cursor');
  const canvas = document.getElementById('step5-canvas');
  const wrapper = document.getElementById('canvas-container');
  if (!cursor || !canvas || !wrapper || !state.canvasState.paintMode) {
    hideMaskToolCursor();
    return;
  }
  const clientX = Number(cursor.dataset.clientX);
  const clientY = Number(cursor.dataset.clientY);
  if (!Number.isFinite(clientX) || !Number.isFinite(clientY)) return;
  const canvasRect = canvas.getBoundingClientRect();
  const wrapperRect = wrapper.getBoundingClientRect();
  const toolSize = state.canvasState.eraserMode ? state.canvasState.eraserSize : state.canvasState.brushSize;
  const { width, height } = maskCanvasGeometry();
  const displayScale = Math.min(canvasRect.width / width, canvasRect.height / height);
  const displaySize = Math.max(8, toolSize * displayScale);
  cursor.style.width = `${displaySize}px`;
  cursor.style.height = `${displaySize}px`;
  cursor.style.left = `${clientX - wrapperRect.left}px`;
  cursor.style.top = `${clientY - wrapperRect.top}px`;
  cursor.classList.add('visible');
}

function updateMaskToolCursor(event) {
  const cursor = document.getElementById('step5-tool-cursor');
  if (!cursor) return;
  cursor.dataset.clientX = String(event.clientX);
  cursor.dataset.clientY = String(event.clientY);
  refreshMaskToolCursor();
}

function beginMaskStroke(event, canvas) {
  if (event.button === 1 || (step5Pan.spaceDown && event.button === 0)) {
    event.preventDefault();
    step5Pan.isPanning = true;
    step5Pan.startClientX = event.clientX;
    step5Pan.startClientY = event.clientY;
    step5Pan.startPanX = step5Pan.panX;
    step5Pan.startPanY = step5Pan.panY;
    canvas.classList.add('panning');
    canvas.setPointerCapture?.(event.pointerId);
    return;
  }
  if (state.canvasState.smartSelect.active) {
    handleSmartPointerDown(event, canvas);
    return;
  }
  if (!state.canvasState.paintMode || state.canvasState.paintingBoxIndex < 0) {
    if (event.button !== undefined && event.button !== 0) return;
    if (step5InlineRevealState) {
      stopStep5InlineReveal();
      return;
    }
    const point = getCanvasCoords(event, canvas);
    step5Marquee = {
      startX: point.x,
      startY: point.y,
      curX: point.x,
      curY: point.y,
      altKey: !!event.altKey,
      dragging: false,
    };
    canvas.setPointerCapture?.(event.pointerId);
    return;
  }
  if (event.button !== undefined && event.button !== 0) return;
  event.preventDefault();
  updateMaskToolCursor(event);
  const idx = state.canvasState.paintingBoxIndex;
  const box = state.canvasState.boxes[idx];
  if (!box) return;
  pushStep5MaskHistory();
  const point = getCanvasCoords(event, canvas);
  const stroke = {
    color: getBoxColor(box, idx),
    size: state.canvasState.eraserMode ? state.canvasState.eraserSize : state.canvasState.brushSize,
    mode: state.canvasState.eraserMode ? 'erase' : 'paint',
    eraser: !!state.canvasState.eraserMode,
    points: [{ x: Math.round(point.x), y: Math.round(point.y) }]
  };
  ensureManualMask(box, idx).strokes.push(stroke);
  state.canvasState.isPainting = true;
  state.canvasState.currentStroke = stroke;
  canvas.setPointerCapture?.(event.pointerId);
  scheduleLiveMaskRedraw();
}

let pendingMaskRedrawFrame = 0;

function scheduleLiveMaskRedraw() {
  if (pendingMaskRedrawFrame) return;
  pendingMaskRedrawFrame = requestAnimationFrame(() => {
    pendingMaskRedrawFrame = 0;
    redrawCanvas({ liveStroke: true, updateDiagnostics: false });
  });
}

function continueMaskStroke(event, canvas) {
  if (step5Pan.isPanning) {
    event.preventDefault();
    step5Pan.panX = step5Pan.startPanX + (event.clientX - step5Pan.startClientX);
    step5Pan.panY = step5Pan.startPanY + (event.clientY - step5Pan.startClientY);
    applyMaskCanvasZoom(canvas);
    return;
  }
  updateMaskToolCursor(event);
  if (state.canvasState.smartSelect.active && state.canvasState.smartSelect.draggingBox) {
    handleSmartPointerMove(event, canvas);
    return;
  }
  if (step5Marquee) {
    const point = getCanvasCoords(event, canvas);
    step5Marquee.curX = point.x;
    step5Marquee.curY = point.y;
    if (Math.hypot(point.x - step5Marquee.startX, point.y - step5Marquee.startY) >= 6) {
      step5Marquee.dragging = true;
    }
    redrawCanvas({ updateDiagnostics: false });
    return;
  }
  if (!state.canvasState.isPainting && !state.canvasState.paintMode && !state.canvasState.smartSelect.active) {
    const point = getCanvasCoords(event, canvas);
    const hovered = elementAtCanvasPoint(point);
    if (hovered !== step5HoveredElement) {
      step5HoveredElement = hovered;
      redrawCanvas({ updateDiagnostics: false });
    }
    updateStep5ElementTooltip(hovered, event);
    return;
  }
  if (!state.canvasState.isPainting || !state.canvasState.currentStroke) return;
  event.preventDefault();
  const points = state.canvasState.currentStroke.points;
  const samples = typeof event.getCoalescedEvents === 'function'
    ? event.getCoalescedEvents()
    : [event];
  let changed = false;
  samples.forEach(sample => {
    const point = getCanvasCoords(sample, canvas);
    const last = points[points.length - 1];
    if (!last || Math.hypot(point.x - last.x, point.y - last.y) >= 2) {
      points.push({ x: Math.round(point.x), y: Math.round(point.y) });
      changed = true;
    }
  });
  if (changed) scheduleLiveMaskRedraw();
}

function finishMaskStroke(event, canvas) {
  if (step5Pan.isPanning) {
    step5Pan.isPanning = false;
    canvas.classList.remove('panning');
    if (canvas.hasPointerCapture?.(event.pointerId)) canvas.releasePointerCapture?.(event.pointerId);
    return;
  }
  if (state.canvasState.smartSelect.active && state.canvasState.smartSelect.draggingBox) {
    handleSmartPointerUp(event, canvas);
    return;
  }
  if (step5Marquee) {
    const marquee = step5Marquee;
    step5Marquee = null;
    if (canvas.hasPointerCapture?.(event.pointerId)) canvas.releasePointerCapture?.(event.pointerId);
    const point = getCanvasCoords(event, canvas);
    const selectedIdx = state.canvasState.selectedBoxIndex;
    if (marquee.dragging && selectedIdx >= 0) {
      transferMaskElementsInRect(
        { x1: marquee.startX, y1: marquee.startY, x2: point.x, y2: point.y },
        selectedIdx,
        { removeOnly: marquee.altKey },
      );
      return;
    }
    const clickedElement = elementAtCanvasPoint(point);
    if (selectedIdx >= 0 && clickedElement) {
      const ownerIdx = ownerBoxIndexForElement(clickedElement);
      if (marquee.altKey || ownerIdx !== selectedIdx) {
        transferMaskElement(clickedElement, selectedIdx, { removeOnly: marquee.altKey });
        return;
      }
    }
    const hitBoxIdx = ownerBoxIndexForPoint(point);
    if (hitBoxIdx >= 0) {
      selectStep5MaskBox(hitBoxIdx, true);
    }
    redrawCanvas({ updateDiagnostics: false });
    return;
  }
  if (!state.canvasState.isPainting) return;
  const finishedStroke = state.canvasState.currentStroke;
  state.canvasState.isPainting = false;
  state.canvasState.currentStroke = null;
  if (pendingMaskRedrawFrame) {
    cancelAnimationFrame(pendingMaskRedrawFrame);
    pendingMaskRedrawFrame = 0;
  }
  invalidateStep5ExactPreview();
  if (canvas.hasPointerCapture?.(event.pointerId)) canvas.releasePointerCapture?.(event.pointerId);
  const editedIdx = state.canvasState.paintingBoxIndex;
  subtractStrokeFromOtherBoxes(editedIdx, finishedStroke);
  updateMaskBoxFromManualMask(editedIdx);
  const editedBox = state.canvasState.boxes[editedIdx];
  if (editedBox) window.clearResolvedAiMaskIssuesForBox?.(editedBox, getCurrentManifestSlide()?.slide_id);
  redrawCanvas();
  renderStep5BoxesForm();
  scheduleStep5Autosave();
  updateMaskToolCursor(event);
}

// AI provides the base mask; pointer tools add reversible manual corrections.
function initCanvasEvents() {
  const canvas = document.getElementById('step5-canvas');
  const wrapper = document.getElementById('canvas-container');

  const newCanvas = canvas.cloneNode(true);
  canvas.parentNode.replaceChild(newCanvas, canvas);
  newCanvas.addEventListener('pointerdown', (event) => beginMaskStroke(event, newCanvas));
  newCanvas.addEventListener('pointermove', (event) => continueMaskStroke(event, newCanvas));
  newCanvas.addEventListener('pointerup', (event) => finishMaskStroke(event, newCanvas));
  newCanvas.addEventListener('pointercancel', (event) => finishMaskStroke(event, newCanvas));
  newCanvas.addEventListener('pointerenter', updateMaskToolCursor);
  newCanvas.addEventListener('pointerleave', () => {
    if (!state.canvasState.isPainting) hideMaskToolCursor();
    if (step5HoveredElement) {
      step5HoveredElement = null;
      updateStep5ElementTooltip(null, null);
      redrawCanvas({ updateDiagnostics: false });
    }
  });
  newCanvas.addEventListener('wheel', (e) => handleMaskCanvasWheel(e, newCanvas), { passive: false });
  newCanvas.addEventListener('contextmenu', (event) => {
    if (state.canvasState.smartSelect.active) event.preventDefault();
  });
  if (wrapper) {
    wrapper.onwheel = (e) => handleMaskCanvasWheel(e, newCanvas);
  }
  if (!window.__step5CanvasViewportResizeBound) {
    window.__step5CanvasViewportResizeBound = true;
    window.addEventListener('resize', () => {
      const activeCanvas = document.getElementById('step5-canvas');
      syncMaskCanvasViewport(activeCanvas);
      refreshMaskToolCursor();
    });
  }
  syncMaskCanvasViewport(newCanvas);
  applyMaskCanvasZoom(newCanvas);
}

function clampStep5Pan(stage, zoom) {
  if (!stage || zoom <= 1) {
    step5Pan.panX = 0;
    step5Pan.panY = 0;
    return;
  }
  const w = Math.max(1, stage.offsetWidth || 1);
  const h = Math.max(1, stage.offsetHeight || 1);
  const minX = -w * (zoom - 0.35);
  const maxX = w * 0.35;
  const minY = -h * (zoom - 0.35);
  const maxY = h * 0.35;
  step5Pan.panX = Math.max(minX, Math.min(maxX, step5Pan.panX));
  step5Pan.panY = Math.max(minY, Math.min(maxY, step5Pan.panY));
}

function applyMaskCanvasZoom(canvas = document.getElementById('step5-canvas')) {
  const bg = document.getElementById('step5-bg-img');
  const stage = document.getElementById('step5-zoom-stage');
  if (!canvas || !bg || !stage) return;
  const zoom = Math.max(1, Math.min(5, Number(state.canvasState.maskZoom || 1)));
  state.canvasState.maskZoom = zoom;
  syncMaskCanvasViewport(canvas);
  clampStep5Pan(stage, zoom);
  state.canvasState.maskPanX = step5Pan.panX;
  state.canvasState.maskPanY = step5Pan.panY;
  // Single translate + scale layer anchored at (0, 0) guarantees zero
  // focal-point drift in both normal and fullscreen editing modes.
  stage.style.transformOrigin = '0 0';
  stage.style.transform = (zoom === 1 && !step5Pan.panX && !step5Pan.panY)
    ? 'none'
    : `translate(${Math.round(step5Pan.panX * 100) / 100}px, ${Math.round(step5Pan.panY * 100) / 100}px) scale(${zoom})`;
  [bg, canvas].forEach(el => {
    el.style.transform = '';
    el.style.transformOrigin = '';
  });
  const resetBtn = document.getElementById('step5-btn-zoom-reset');
  if (resetBtn) resetBtn.textContent = `${Math.round(zoom * 100)}%`;
  refreshMaskToolCursor();
}

function zoomStep5AroundClientPoint(nextZoom, clientX, clientY, canvas = document.getElementById('step5-canvas')) {
  const stage = document.getElementById('step5-zoom-stage');
  const wrapper = document.getElementById('canvas-container');
  if (!stage || !wrapper || !canvas) return;
  const oldZoom = Math.max(1, Math.min(5, Number(state.canvasState.maskZoom || 1)));
  const clamped = Math.max(1, Math.min(5, Number(nextZoom || 1)));
  const wrapperRect = wrapper.getBoundingClientRect();
  const stageBaseLeft = wrapperRect.left + wrapper.clientLeft + stage.offsetLeft;
  const stageBaseTop = wrapperRect.top + wrapper.clientTop + stage.offsetTop;
  const anchorX = Number.isFinite(clientX) ? clientX : stageBaseLeft + (stage.offsetWidth || 1) / 2;
  const anchorY = Number.isFinite(clientY) ? clientY : stageBaseTop + (stage.offsetHeight || 1) / 2;
  const localStageX = (anchorX - stageBaseLeft - step5Pan.panX) / oldZoom;
  const localStageY = (anchorY - stageBaseTop - step5Pan.panY) / oldZoom;
  state.canvasState.maskZoom = clamped;
  if (clamped <= 1) {
    step5Pan.panX = 0;
    step5Pan.panY = 0;
  } else {
    step5Pan.panX = anchorX - stageBaseLeft - localStageX * clamped;
    step5Pan.panY = anchorY - stageBaseTop - localStageY * clamped;
  }
  applyMaskCanvasZoom(canvas);
}

function step5ZoomBy(factor) {
  const current = Math.max(1, Number(state.canvasState.maskZoom || 1));
  zoomStep5AroundClientPoint(current * Number(factor || 1), NaN, NaN);
}

function resetStep5Zoom() {
  state.canvasState.maskZoom = 1;
  step5Pan.panX = 0;
  step5Pan.panY = 0;
  applyMaskCanvasZoom();
}

function handleMaskCanvasWheel(e, canvas) {
  if (!e.ctrlKey) return;
  e.preventDefault();
  e.stopPropagation();
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const current = Number(state.canvasState.maskZoom || 1);
  const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
  zoomStep5AroundClientPoint(current * factor, e.clientX, e.clientY, canvas);
}

function maskEditorKeyboardHandler(event) {
  const panel = document.getElementById('step-panel-5');
  if (!panel || panel.style.display === 'none') return;
  if (document.querySelector('dialog[open]:not(#step5-smart-bar), .ppt-select-menu-list:popover-open')) return;
  if ([...document.querySelectorAll('.modal-overlay')].some(overlay => overlay.getClientRects?.().length > 0)) return;
  const target = event.target;
  if (target instanceof HTMLElement && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || target.isContentEditable)) {
    return;
  }
  const key = String(event.key || '').toLowerCase();
  if (event.key === 'Escape') {
    if (state.canvasState.smartSelect?.active) {
      event.preventDefault();
      cancelSmartSelection();
      return;
    }
    if (state.canvasState.paintMode) {
      event.preventDefault();
      stopMaskPaint();
      return;
    }
    return;
  }
  if ((event.ctrlKey || event.metaKey) && key === 'z') {
    event.preventDefault();
    if (event.shiftKey) redoStep5Mask();
    else undoStep5Mask();
    return;
  }
  if ((event.ctrlKey || event.metaKey) && !event.shiftKey && key === 'y') {
    event.preventDefault();
    redoStep5Mask();
    return;
  }
  if (!event.ctrlKey && !event.metaKey && !event.altKey && (event.key === '[' || event.key === ']')) {
    event.preventDefault();
    const delta = event.key === '[' ? -8 : 8;
    if (state.canvasState.eraserMode) updateEraserSize((state.canvasState.eraserSize || 40) + delta);
    else updateBrushSize((state.canvasState.brushSize || 36) + delta);
    return;
  }
  if (!event.ctrlKey && !event.metaKey && !event.altKey && (event.code === 'Space' || event.key === ' ')) {
    if (target instanceof HTMLElement && ['BUTTON', 'A', 'SUMMARY'].includes(target.tagName)) return;
    if (Number(state.canvasState.maskZoom || 1) > 1 || state.canvasState.paintMode) {
      event.preventDefault();
    }
    step5Pan.spaceDown = true;
    document.getElementById('step5-canvas')?.classList.add('pan-ready');
  }
}

function maskEditorKeyupHandler(event) {
  if (event.code === 'Space' || event.key === ' ') {
    step5Pan.spaceDown = false;
    document.getElementById('step5-canvas')?.classList.remove('pan-ready');
  }
}

function handleGlobalMaskWheel(e) {
  if (state.currentStep !== 5 || !e.ctrlKey) return;
  const wrapper = document.getElementById('canvas-container');
  const canvas = document.getElementById('step5-canvas');
  if (!wrapper || !canvas) return;
  const rect = wrapper.getBoundingClientRect();
  if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) {
    return;
  }
  handleMaskCanvasWheel(e, canvas);
}

function createStep5OffscreenCanvas() {
  const canvas = document.createElement('canvas');
  const { width, height } = maskCanvasGeometry();
  canvas.width = width;
  canvas.height = height;
  return canvas;
}

const maskDisplayLayerCache = new WeakMap();

function maskDisplaySignature(item) {
  const runs = item.manual_mask?.rle?.runs || [];
  const firstRun = runs[0] || [];
  const lastRun = runs[runs.length - 1] || [];
  const strokes = item.manual_mask?.strokes || [];
  const strokeSignature = strokes.map(stroke => {
    const points = stroke?.points || [];
    const last = points[points.length - 1] || {};
    return `${stroke?.mode || ''}:${stroke?.eraser ? 1 : 0}:${stroke?.size || 0}:${points.length}:${last.x || 0}:${last.y || 0}`;
  }).join('|');
  return `${runs.length}:${firstRun.join(',')}:${lastRun.join(',')}:${strokeSignature}`;
}

function buildMaskDisplayLayer(item, idx, options = {}) {
  const isSelected = idx === state.canvasState.selectedBoxIndex;
  const color = getBoxColor(item, idx);
  const liveStroke = options.liveStroke === true && isSelected;
  const signature = `${maskDisplaySignature(item)}:${color}:${isSelected ? 1 : 0}:${liveStroke ? 1 : 0}`;
  const cached = maskDisplayLayerCache.get(item);
  if (cached?.signature === signature) return cached.layer;

  const maskLayer = rasterizeManualMask(item);
  const displayLayer = createStep5OffscreenCanvas();
  const displayCtx = displayLayer.getContext('2d');
  displayCtx.fillStyle = hexToRgba(color, isSelected ? 0.68 : 0.55);
  displayCtx.fillRect(0, 0, displayLayer.width, displayLayer.height);
  displayCtx.globalCompositeOperation = 'destination-in';
  displayCtx.drawImage(maskLayer, 0, 0);
  displayCtx.globalCompositeOperation = 'source-over';

  maskDisplayLayerCache.set(item, { signature, layer: displayLayer });
  return displayLayer;
}

function rasterizeManualMask(item) {
  const maskLayer = createStep5OffscreenCanvas();
  const maskCtx = maskLayer.getContext('2d');
  const exactRuns = item.manual_mask?.rle?.runs || [];
  if (exactRuns.length) {
    maskCtx.fillStyle = 'rgba(0,0,0,1)';
    exactRuns.forEach(run => {
      const [y, x1, x2] = run.map(Number);
      if (Number.isFinite(y) && Number.isFinite(x1) && Number.isFinite(x2) && x2 > x1) {
        maskCtx.fillRect(x1, y, x2 - x1, 1);
      }
    });
  }
  const strokes = item.manual_mask?.strokes || [];
  maskCtx.lineCap = 'round';
  maskCtx.lineJoin = 'round';

  strokes.forEach(stroke => {
    const points = stroke.points || [];
    if (!points.length) return;
    const erase = isEraseStroke(stroke);
    const width = Number(stroke.size || (erase ? state.canvasState.eraserSize : state.canvasState.brushSize));
    const radius = Math.max(1, width / 2);

    maskCtx.save();
    maskCtx.globalCompositeOperation = erase ? 'destination-out' : 'source-over';
    maskCtx.strokeStyle = 'rgba(0,0,0,1)';
    maskCtx.fillStyle = 'rgba(0,0,0,1)';
    maskCtx.lineWidth = width;
    maskCtx.beginPath();
    maskCtx.moveTo(points[0].x, points[0].y);
    points.slice(1).forEach(point => maskCtx.lineTo(point.x, point.y));
    if (points.length === 1) {
      const point = points[0];
      maskCtx.arc(point.x, point.y, radius, 0, Math.PI * 2);
      maskCtx.fill();
      maskCtx.restore();
      return;
    }
    maskCtx.stroke();
    points.forEach(point => {
      maskCtx.beginPath();
      maskCtx.arc(point.x, point.y, radius, 0, Math.PI * 2);
      maskCtx.fill();
    });
    maskCtx.restore();
  });
  return maskLayer;
}

const maskBoundsCache = new WeakMap();

function maskPixelBounds(item) {
  if (!item || typeof item !== 'object') return null;
  const signature = maskDisplaySignature(item);
  const cached = maskBoundsCache.get(item);
  if (cached && cached.signature === signature) {
    return cached.bounds ? { ...cached.bounds } : null;
  }
  const { width: canvasWidth, height: canvasHeight } = maskCanvasGeometry();
  const strokes = item.manual_mask?.strokes || [];
  const exactRuns = item.manual_mask?.rle?.runs || [];
  // O(runs) fast path when there are no manual paint/erase strokes: avoids
  // rasterizing and scanning 2.07M pixels per group on every slide switch.
  if (!strokes.length) {
    if (!exactRuns.length) {
      maskBoundsCache.set(item, { signature, bounds: null });
      return null;
    }
    let minX = canvasWidth;
    let minY = canvasHeight;
    let maxX = -1;
    let maxY = -1;
    for (let i = 0; i < exactRuns.length; i += 1) {
      const run = exactRuns[i];
      const y = Number(run?.[0]);
      const x1 = Number(run?.[1]);
      const x2 = Number(run?.[2]);
      if (!Number.isFinite(y) || !Number.isFinite(x1) || !Number.isFinite(x2) || x2 <= x1) continue;
      if (x1 < minX) minX = x1;
      if (x2 - 1 > maxX) maxX = x2 - 1;
      if (y < minY) minY = y;
      if (y > maxY) maxY = y;
    }
    const result = (maxX < minX || maxY < minY)
      ? null
      : {
          x: Math.max(0, minX),
          y: Math.max(0, minY),
          w: Math.min(canvasWidth, maxX + 1) - Math.max(0, minX),
          h: Math.min(canvasHeight, maxY + 1) - Math.max(0, minY),
        };
    maskBoundsCache.set(item, { signature, bounds: result });
    return result ? { ...result } : null;
  }
  const maskLayer = rasterizeManualMask(item);
  const ctx = maskLayer.getContext('2d', { willReadFrequently: true });
  const { data, width, height } = ctx.getImageData(0, 0, maskLayer.width, maskLayer.height);
  let minX = width;
  let minY = height;
  let maxX = -1;
  let maxY = -1;
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      if (data[(y * width + x) * 4 + 3] === 0) continue;
      if (x < minX) minX = x;
      if (y < minY) minY = y;
      if (x > maxX) maxX = x;
      if (y > maxY) maxY = y;
    }
  }
  const result = (maxX < minX || maxY < minY)
    ? null
    : {
        x: Math.max(0, minX),
        y: Math.max(0, minY),
        w: Math.min(canvasWidth, maxX + 1) - Math.max(0, minX),
        h: Math.min(canvasHeight, maxY + 1) - Math.max(0, minY),
      };
  maskBoundsCache.set(item, { signature, bounds: result });
  return result ? { ...result } : null;
}

function maskBoxBounds(item) {
  const { width, height } = maskCanvasGeometry();
  const values = Array.isArray(item?.box) ? item.box.map(Number) : [0, 0, width, height];
  const x1 = Math.max(0, Math.min(values[0] || 0, values[2] || 0));
  const y1 = Math.max(0, Math.min(values[1] || 0, values[3] || 0));
  const x2 = Math.min(width, Math.max(values[0] || 0, values[2] || 0));
  const y2 = Math.min(height, Math.max(values[1] || 0, values[3] || 0));
  return { x: x1, y: y1, w: Math.max(1, x2 - x1), h: Math.max(1, y2 - y1) };
}

function buildMaskAnimationLayers(item) {
  const maskLayer = rasterizeManualMask(item);
  const contentLayer = createStep5OffscreenCanvas();
  const contentCtx = contentLayer.getContext('2d');
  contentCtx.drawImage(step5SourceCanvas, 0, 0);
  contentCtx.globalCompositeOperation = 'destination-in';
  contentCtx.drawImage(maskLayer, 0, 0);

  const coverLayer = createStep5OffscreenCanvas();
  const coverCtx = coverLayer.getContext('2d');
  coverCtx.fillStyle = step3VideoBackground || '#FEFDF9';
  coverCtx.fillRect(0, 0, coverLayer.width, coverLayer.height);
  coverCtx.globalCompositeOperation = 'destination-in';
  coverCtx.drawImage(maskLayer, 0, 0);
  return { contentLayer, coverLayer };
}

function easeOutBack(progress) {
  const c1 = 1.70158;
  const c3 = c1 + 1;
  const value = Math.max(0, Math.min(1, progress)) - 1;
  return 1 + c3 * value * value * value + c1 * value * value;
}

function drawMaskAnimationPreview(ctx, preview) {
  const { item, reveal, progress, contentLayer, coverLayer } = preview;
  const box = maskBoxBounds(item);
  const action = reveal.type;
  const eased = Math.max(0, Math.min(1, progress));

  ctx.drawImage(coverLayer, 0, 0);
  ctx.save();

  if (action === 'wipe_left_to_right') {
    ctx.beginPath();
    ctx.rect(box.x, box.y, box.w * eased, box.h);
    ctx.clip();
    ctx.drawImage(contentLayer, 0, 0);
  } else if (action === 'scratch_reveal' || action === 'brush_wipe_left_to_right') {
    const edgeX = box.x + box.w * eased;
    const roughness = action === 'scratch_reveal' ? 24 : 12;
    ctx.beginPath();
    ctx.moveTo(box.x, box.y);
    for (let y = box.y; y <= box.y + box.h; y += 18) {
      const wave = Math.sin(y * 0.075) * roughness + Math.sin(y * 0.19) * roughness * 0.35;
      ctx.lineTo(Math.min(box.x + box.w, edgeX + wave), y);
    }
    ctx.lineTo(box.x, box.y + box.h);
    ctx.closePath();
    ctx.clip();
    ctx.drawImage(contentLayer, 0, 0);
  } else if (action === 'crop_fade_up') {
    ctx.globalAlpha = eased;
    ctx.drawImage(contentLayer, 0, 0);
  } else {
    const cx = box.x + box.w / 2;
    const cy = box.y + box.h / 2;
    let scale = 1;
    let translateX = 0;
    let translateY = 0;
    let rotation = 0;
    let alpha = eased;
    if (action === 'crop_slide_in_left') {
      translateX = -(1 - eased) * Math.min(90, box.w * 0.25);
    } else if (action === 'crop_soft_zoom_in') {
      scale = 0.82 + eased * 0.18;
    } else if (action === 'sticker_pop') {
      const springProgress = easeOutBack(eased);
      scale = 0.65 + springProgress * 0.35;
      rotation = Number(reveal.rotation ?? -4) * (1 - eased);
    } else if (action === 'stamp_in') {
      const springProgress = easeOutBack(eased);
      scale = 1.55 - springProgress * 0.55;
      rotation = Number(reveal.rotation ?? 2) * (1 - eased);
    } else if (action === 'paper_drop') {
      translateY = -(1 - easeOutBack(eased)) * 80;
      rotation = Number(reveal.rotation ?? -3) * (1 - eased);
    }
    ctx.globalAlpha = alpha;
    ctx.translate(cx + translateX, cy + translateY);
    ctx.rotate(rotation * Math.PI / 180);
    ctx.scale(scale, scale);
    ctx.translate(-cx, -cy);
    ctx.drawImage(contentLayer, 0, 0);
  }
  ctx.restore();
}

function stopMaskAnimationPreview() {
  const preview = state.canvasState.animationPreview;
  if (preview?.rafId) {
    cancelAnimationFrame(preview.rafId);
    clearTimeout(preview.rafId);
  }
  state.canvasState.animationPreview = null;
}

function readGlobalAnimationSettingsForm() {
  const type = document.getElementById('animation-setting-type').value || 'wipe_left_to_right';
  return normalizeMaskReveal({
    ...revealPreset(type),
    duration: Math.max(
      0.2,
      Math.min(3, Number(document.getElementById('animation-setting-duration').value) || DEFAULT_REVEAL_DURATION_SEC),
    ),
  });
}

function populateGlobalAnimationSettingsForm(reveal) {
  const normalized = normalizeMaskReveal(reveal);
  document.getElementById('animation-setting-type').value = normalized.type;
  document.getElementById('animation-setting-duration').value = String(normalized.duration);
  document.getElementById('animation-setting-duration-value').textContent = Number(normalized.duration).toFixed(2);
}

function stopAnimationModalPreview() {
  if (state.canvasState.animationModalPreviewRaf) {
    cancelAnimationFrame(state.canvasState.animationModalPreviewRaf);
    clearTimeout(state.canvasState.animationModalPreviewRaf);
  }
  state.canvasState.animationModalPreviewRaf = null;
}

function drawAnimationModalBase() {
  const canvas = document.getElementById('animation-preview-canvas');
  const empty = document.getElementById('animation-preview-empty');
  if (!canvas) return false;
  syncMaskCanvasDimensions(document.getElementById('step5-canvas'));
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = step3VideoBackground || '#FEFDF9';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  if (!step5SourceCanvas) {
    if (empty) empty.style.display = 'flex';
    return false;
  }
  ctx.drawImage(step5SourceCanvas, 0, 0);
  const hasMasks = state.canvasState.boxes.some(hasPaintStroke);
  if (empty) empty.style.display = hasMasks ? 'none' : 'flex';
  return hasMasks;
}

function openAnimationSettingsModal() {
  if (!manifestData?.slides?.length) return;
  const select = document.getElementById('animation-setting-type');
  select.innerHTML = MASK_ANIMATION_PRESETS.map(preset =>
    `<option value="${preset.value}">${preset.label}</option>`
  ).join('');
  const reveal = manifestData.animation_defaults?.reveal
    || state.canvasState.boxes.find(Boolean)?.reveal
    || revealPreset('crop_fade_up');
  populateGlobalAnimationSettingsForm(reveal);
  document.getElementById('modal-animation-settings').style.display = 'flex';
  requestAnimationFrame(() => drawAnimationModalBase());
}

function closeAnimationSettingsModal() {
  stopAnimationModalPreview();
  document.getElementById('modal-animation-settings').style.display = 'none';
}

function previewGlobalAnimationSettings() {
  const canvas = document.getElementById('animation-preview-canvas');
  if (!canvas || !drawAnimationModalBase()) {
    showToast('请先在当前页为至少一个语块涂抹 Mask。');
    return;
  }
  stopAnimationModalPreview();
  const ctx = canvas.getContext('2d');
  const reveal = readGlobalAnimationSettingsForm();
  const items = state.canvasState.boxes.filter(hasPaintStroke);
  const previews = items.map(item => ({
    item,
    reveal,
    ...buildMaskAnimationLayers(item),
  }));
  const startedAt = performance.now();
  const staggerMs = Math.min(280, Math.max(110, reveal.duration * 240));
  const durationMs = Math.max(400, reveal.duration * 1000);
  const totalMs = durationMs + staggerMs * Math.max(0, previews.length - 1);
  const tick = now => {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = step3VideoBackground || '#FEFDF9';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(step5SourceCanvas, 0, 0);
    previews.forEach((preview, index) => {
      const localElapsed = now - startedAt - index * staggerMs;
      preview.progress = Math.max(0, Math.min(1, localElapsed / durationMs));
      drawMaskAnimationPreview(ctx, preview);
    });
    if (now - startedAt < totalMs) {
      state.canvasState.animationModalPreviewRaf = requestAnimationFrame(tick);
    } else {
      state.canvasState.animationModalPreviewRaf = setTimeout(() => drawAnimationModalBase(), 650);
    }
  };
  state.canvasState.animationModalPreviewRaf = requestAnimationFrame(tick);
}

function resetGlobalAnimationSettings() {
  populateGlobalAnimationSettingsForm(revealPreset('crop_fade_up'));
  previewGlobalAnimationSettings();
}

async function saveGlobalAnimationSettings() {
  const reveal = applyGlobalMaskReveal(readGlobalAnimationSettingsForm(), { save: false });
  saveStep5CurrentState();
  scheduleStep5Autosave();
  if (!(await flushStep5PendingEdits())) return;
  closeAnimationSettingsModal();
  showToast(`已将“${revealPreset(reveal.type).label}”应用到全部 Slide 的全部语块。`);
}

function rebuildStep5SourceCache(image) {
  const source = createStep5OffscreenCanvas();
  const sourceCtx = source.getContext('2d');
  sourceCtx.drawImage(image, 0, 0, source.width, source.height);
  step5SourceCanvas = source;

}

function invalidateStep5ExactPreview() {
  state.canvasState.exactPreviewImage = null;
  state.canvasState.exactPreviewSlideId = '';
  if (state.canvasState.maskPreviewMode === 'final') {
    state.canvasState.maskPreviewMode = 'mask';
  }
  window.dispatchEvent(new CustomEvent('step5-mask-preview-invalidated'));
}

function setStep5MaskPreviewMode(mode, previewUrl = '', slideId = '') {
  const normalized = ['source', 'mask', 'final'].includes(mode) ? mode : 'mask';
  if (normalized !== 'final') {
    state.canvasState.maskPreviewMode = normalized;
    redrawCanvas();
    window.dispatchEvent(new CustomEvent('step5-mask-preview-mode', { detail: { mode: normalized } }));
    return Promise.resolve(true);
  }
  if (!previewUrl) return Promise.resolve(false);
  return new Promise(resolve => {
    const image = new Image();
    image.onload = () => {
      state.canvasState.exactPreviewImage = image;
      state.canvasState.exactPreviewSlideId = String(slideId || '');
      state.canvasState.maskPreviewMode = 'final';
      redrawCanvas();
      window.dispatchEvent(new CustomEvent('step5-mask-preview-mode', { detail: { mode: 'final' } }));
      resolve(true);
    };
    image.onerror = () => {
      showToast('精确 Mask 预览图片加载失败，请重试。', 5000);
      resolve(false);
    };
    image.src = previewUrl;
  });
}

function drawManualMaskStrokes(ctx, item, idx, options = {}) {
  const strokes = item.manual_mask?.strokes || [];
  const exactRuns = item.manual_mask?.rle?.runs || [];
  if (!strokes.length && !exactRuns.length) return;
  ctx.drawImage(buildMaskDisplayLayer(item, idx, options), 0, 0);
}

function redrawCanvas(options = {}) {
  const canvas = document.getElementById('step5-canvas');
  syncMaskCanvasDimensions(canvas);
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = step3VideoBackground;
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  canvas.classList.toggle('painting', state.canvasState.paintMode && !state.canvasState.eraserMode);
  canvas.classList.toggle('erasing', state.canvasState.paintMode && state.canvasState.eraserMode);

  if (!step5SourceCanvas) {
    return;
  }

  const currentSlideId = String(getCurrentManifestSlide()?.slide_id || '');
  if (
    state.canvasState.maskPreviewMode === 'final'
    && state.canvasState.exactPreviewImage
    && state.canvasState.exactPreviewSlideId === currentSlideId
  ) {
    ctx.drawImage(state.canvasState.exactPreviewImage, 0, 0, canvas.width, canvas.height);
    return;
  }
  ctx.drawImage(step5SourceCanvas, 0, 0);
  if (state.canvasState.maskPreviewMode === 'source') {
    return;
  }
  const preview = options.animationPreview || state.canvasState.animationPreview;
  if (preview) {
    drawMaskAnimationPreview(ctx, preview);
  } else {
    state.canvasState.boxes.forEach((item, idx) => {
      if (step5SoloBoxIndex >= 0 && step5SoloBoxIndex !== idx) return;
      drawManualMaskStrokes(ctx, item, idx, options);
    });
    if (step5HoveredElement?.box && !state.canvasState.paintMode && !state.canvasState.smartSelect?.active) {
      const hb = step5HoveredElement.box;
      ctx.save();
      ctx.strokeStyle = '#946200';
      ctx.lineWidth = 3;
      ctx.setLineDash([8, 4]);
      ctx.strokeRect(hb.x, hb.y, hb.w, hb.h);
      ctx.restore();
    }
    if (step5Marquee?.dragging) {
      const mx = Math.min(step5Marquee.startX, step5Marquee.curX);
      const my = Math.min(step5Marquee.startY, step5Marquee.curY);
      const mw = Math.abs(step5Marquee.curX - step5Marquee.startX);
      const mh = Math.abs(step5Marquee.curY - step5Marquee.startY);
      ctx.save();
      ctx.fillStyle = 'rgba(245, 197, 24, 0.16)';
      ctx.fillRect(mx, my, mw, mh);
      ctx.strokeStyle = '#946200';
      ctx.lineWidth = 3;
      ctx.setLineDash([10, 5]);
      ctx.strokeRect(mx, my, mw, mh);
      ctx.restore();
    }
    drawMaskGroupBadges(ctx);
  }
  renderSmartPoints(ctx);
}

function saveStep5CurrentState() {
  const slide = manifestData.slides[state.activeSlideIndex];
  syncMaskBoxesToSlide(slide, state.canvasState.boxes);
}

function boxHasAiPaint(box) {
  const manualMask = box?.manual_mask;
  const strokes = Array.isArray(manualMask?.strokes) ? manualMask.strokes : [];
  const hasExactMask = Array.isArray(manualMask?.rle?.runs) && manualMask.rle.runs.length > 0;
  if (!hasExactMask && !strokes.some(stroke => stroke && !stroke.eraser && stroke.mode !== 'erase' && Array.isArray(stroke.points) && stroke.points.length)) return false;
  return String(manualMask?.source || '').startsWith('ai_auto_mask')
    || ['ai_matched_needs_review', 'ai_review_required'].includes(String(box?.review_status || ''))
    || !!box?.auto_mask
    || !!box?.ai_match;
}

function focusFirstAiMaskResult() {
  if (!manifestData?.slides?.length) return false;
  for (let slideIndex = 0; slideIndex < manifestData.slides.length; slideIndex += 1) {
    const boxes = getSlideMaskBoxes(manifestData.slides[slideIndex]);
    const boxIndex = boxes.findIndex(boxHasAiPaint);
    if (boxIndex < 0) continue;
    state.activeSlideIndex = slideIndex;
    renderStep5Workspace();
    setTimeout(() => {
      state.canvasState.selectedBoxIndex = boxIndex;
      selectStep5MaskBox(boxIndex, false);
      redrawCanvas({ updateDiagnostics: false });
    }, 80);
    return true;
  }
  redrawCanvas({ updateDiagnostics: false });
  return false;
}

function updateStep5DraftStatus(text) {
  const el = document.getElementById('step5-draft-status');
  if (el) el.innerText = text || '';
}

function hasStep5PendingEdits() {
  return (state.step5SavedRevision || 0) < (state.step5DraftRevision || 0)
    || Boolean(state.step5AutoSaveTimer || state.step5AutoSavePromise);
}

function maskManifestPayload() {
  return { ...JSON.parse(JSON.stringify(manifestData)), expected_manifest_sha256: manifestVersion };
}

function scheduleStep5Autosave() {
  if (!manifestData?.slides?.length) return;
  state.step5DraftRevision = (state.step5DraftRevision || 0) + 1;
  updateStep5DraftStatus('自动保存中...');
  clearTimeout(state.step5AutoSaveTimer);
  state.step5AutoSaveTimer = setTimeout(() => {
    state.step5AutoSaveTimer = null;
    void flushStep5PendingEdits();
  }, 700);
}

async function saveStep5Draft() {
  const projectId = state.currentProject?.id;
  const scope = manifestData;
  const ownsDraft = () => projectId && manifestProjectId === projectId
    && state.currentProject?.id === projectId && manifestData === scope;
  if (!ownsDraft() || !scope?.slides?.length) {
    return { success: false, reason: 'stale_or_empty_step5_manifest' };
  }
  while (state.step5AutoSavePromise && ownsDraft()) {
    await state.step5AutoSavePromise;
  }
  if (!ownsDraft()) return { success: false, reason: 'stale_step5_manifest' };
  saveStep5CurrentState();
  const revision = state.step5DraftRevision || 0;
  const payload = maskManifestPayload();
  state.step5AutoSaveInFlight = true;
  const savePromise = (async () => {
    try {
      const res = await API.put(`/api/projects/${projectId}/steps/5/draft`, payload, { silent: true });
      if (res.success && ownsDraft()) {
        manifestVersion = res.manifest_sha256;
        state.step5SavedRevision = revision;
        if ((state.step5DraftRevision || 0) === revision) updateStep5DraftStatus('已自动保存');
      }
      return res;
    } catch (error) {
      if (ownsDraft()) {
        updateStep5DraftStatus(error.status === 409 ? 'Mask 版本冲突，已保留您的修改' : '保存失败，已保留您的修改');
        if (error.status === 409) showToast(error.message);
      }
      return { success: false, reason: error?.message };
    }
  })();
  state.step5AutoSavePromise = savePromise;
  try {
    return await savePromise;
  } finally {
    if (state.step5AutoSavePromise === savePromise) {
      state.step5AutoSaveInFlight = false;
      state.step5AutoSavePromise = null;
    }
  }
}

async function flushStep5PendingEdits() {
  while (hasStep5PendingEdits()) {
    if (state.step5AutoSavePromise) {
      if (!(await state.step5AutoSavePromise)?.success) return false;
    } else if (!(await flushStep5Draft())?.success) {
      return false;
    }
  }
  return true;
}

async function flushStep5Draft() {
  if (state.step5AutoSaveTimer) {
    clearTimeout(state.step5AutoSaveTimer);
    state.step5AutoSaveTimer = null;
  }
  if (!manifestData?.slides?.length) return { success: false, reason: 'no_step5_manifest' };
  return saveStep5Draft();
}

let step5SemanticOperation = null;

async function runStep5SemanticBlocks() {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  const currentSlide = getCurrentManifestSlide();
  if (state.canvasState.semanticLoading || state.canvasState.confirmingMasks
    || !projectId || !currentSlide?.slide_id) return false;
  const ownsWorkspace = () => isCurrentWorkspaceProject(projectId, sessionVersion);
  const operation = step5SemanticOperation = {};
  state.canvasState.semanticLoading = true;
  updateStep5SemanticButton();
  updateStep5ConfirmButton();
  showToast(`正在为 ${currentSlide.slide_id} 识别语义块，不会自动绘制 Mask…`);

  try {
    if (!(await flushStep5PendingEdits()) || !ownsWorkspace()) return false;
    const res = await API.post(`/api/projects/${projectId}/steps/5/semantic-blocks`, {
      slide_id: currentSlide.slide_id, expected_manifest_sha256: manifestVersion,
    });
    if (!ownsWorkspace()) return false;
    if (!res?.success) {
      showToast(`语义分块失败：${res?.message || res?.detail || '请稍后重试'}`);
      return false;
    }
    showToast(res.message || '已用分镜合约生成语义分块');
    return await loadStep5Data();
  } catch (error) {
    // The API client has already reported HTTP and timeout errors. The click
    // listener doesn't await this action; consume the rejection here once.
    if (ownsWorkspace()) console.warn('Mask semantic blocks failed:', error);
    return false;
  } finally {
    if (step5SemanticOperation === operation && state.currentProject?.id === projectId) {
      step5SemanticOperation = null;
      state.canvasState.semanticLoading = false;
      updateStep5SemanticButton();
      updateStep5ConfirmButton();
    }
  }
}

let step5ConfirmOperation = null;

function step5ReviewDecision(scope) {
  const pages = scope.slides;
  const report = scope.ai_mask_annotation || {};
  const issues = report.review_issues || [];
  const fallback = report.fallback_slide_ids || report.quota_wait_timeout_slide_ids || [];
  const empty = pages.flatMap((slide, index) => (slide.groups || []).some(group =>
    !group.is_static && !group.is_static_header && !group.ai_static_header && hasPaintStroke(group)
  ) ? [] : [index]);
  const numbers = empty.slice(0, 5).map(i => i + 1).join('、');
  const warnings = [
    empty.length ? `第 ${numbers}${empty.length > 5 ? ' 等' : ''} 页没有有效标注，将整页显示，不会逐步揭示。` : '',
    fallback.length ? `${fallback.length} 页由本地规则初标，未获视觉模型确认。` : '',
    issues.length ? `上次 AI 标注提示 ${issues.length} 个问题，请确认已复核。` :
      (['failed', 'needs_review'].includes(report.quality_status) ? '上次 AI 标注未完全通过，请确认已复核。' : ''),
  ].filter(Boolean);
  return {
    warnings,
    wholePage: empty.length > 0,
    first: empty.length ? pages[empty[0]] : (issues[0] || (fallback.length ? {slide_id: fallback[0]} : null)),
  };
}

async function saveStep5Masks() {
  const projectId = state.currentProject?.id;
  const sessionVersion = workspaceNavigationVersion;
  const scope = manifestData;
  if (!projectId || !scope?.slides?.length
    || state.canvasState.confirmingMasks || state.canvasState.semanticLoading) return false;
  const operation = { projectId, sessionVersion, scope };
  step5ConfirmOperation = operation;
  const ownsWorkspace = () => step5ConfirmOperation === operation
    && isCurrentWorkspaceProject(projectId, sessionVersion) && manifestData === scope;
  state.canvasState.confirmingMasks = true;
  updateStep5ConfirmButton('处理中：正在保存当前标注草稿...');
  updateStep5SemanticButton();
  let failureMessage = '';
  try {
    saveStep5CurrentState();
    const decision = step5ReviewDecision(scope);
    const recheck = decision.warnings.length > 0;
    if (state.currentProject?.audio_confirmed === true) {
      decision.warnings.push('已确认音频和已有成片会保留。如果画面有变化，需要重新输出视频。');
    }
    if (decision.warnings.length) {
      const choice = await new Promise(resolve => {
        showCustomConfirm(
          recheck ? '确认按当前标注继续？' : '重新确认 Mask 并构建画面？',
          decision.warnings.join(' '),
          () => resolve(true),
          () => resolve(false),
          recheck ? {
            confirm: decision.wholePage ? '未标页整页显示并继续' : '已复核，继续',
            cancel: decision.wholePage ? '返回补标' : '返回复核',
          } : {},
        );
      });
      if (!ownsWorkspace()) return false;
      if (!choice) {
        if (decision.first) window.focusAiMaskIssue?.(decision.first);
        return false;
      }
    }
    if (!(await flushStep5PendingEdits()) || !ownsWorkspace()) {
      failureMessage = '草稿尚未保存，当前修改已保留。';
      return false;
    }
    saveStep5CurrentState();
    const payload = maskManifestPayload();
    payload.slides.forEach(slide => { slide.status = 'completed'; });
    updateStep5ConfirmButton('处理中：正在确认全部标注并构建切层...');
    const res = await API.put(`/api/projects/${projectId}/steps/5/result`, payload, { silent: true });
    if (!ownsWorkspace()) return false;
    if (!res.success) throw new Error(res.error || res.message || '请检查 Mask 数据后重试');
    showToast('全部标注已确认，切层构建完成');
    manifestVersion = res.manifest_sha256;
    manifestData.slides.forEach(slide => { slide.status = 'completed'; });
    renderStep5Workspace();
    refreshCurrentProjectStatus(5).catch(() => {});
    return true;
  } catch (error) {
    if (ownsWorkspace()) {
      failureMessage = `确认失败：${error.message || '请检查 Mask 数据后重试'}`;
      showToast(failureMessage, 7000);
    }
    return false;
  } finally {
    if (step5ConfirmOperation === operation) {
      step5ConfirmOperation = null;
      state.canvasState.confirmingMasks = false;
      updateStep5SemanticButton();
      updateStep5ConfirmButton(failureMessage);
    }
  }
}

window.saveStep5Draft = saveStep5Draft;
window.saveStep5CurrentState = saveStep5CurrentState;
window.focusFirstAiMaskResult = focusFirstAiMaskResult;
window.setStep5MaskPreviewMode = setStep5MaskPreviewMode;
window.hasStep5PendingEdits = hasStep5PendingEdits;
window.pushStep5MaskHistory = pushStep5MaskHistory;
window.undoStep5Mask = undoStep5Mask;
window.redoStep5Mask = redoStep5Mask;
window.updateStep5UndoRedoButtons = updateStep5UndoRedoButtons;
window.resetStep5MaskHistory = resetStep5MaskHistory;
window.step5ZoomBy = step5ZoomBy;
window.resetStep5Zoom = resetStep5Zoom;
window.maskEditorKeyboardHandler = maskEditorKeyboardHandler;
window.maskEditorKeyupHandler = maskEditorKeyupHandler;
window.loadStep5SlideElements = loadStep5SlideElements;
window.transferMaskElement = transferMaskElement;
window.transferMaskElementsInRect = transferMaskElementsInRect;
window.toggleStep5ExclusivePaint = toggleStep5ExclusivePaint;
window.toggleSoloMaskBox = toggleSoloMaskBox;
window.resetStep5SoloMode = resetStep5SoloMode;
window.playStep5InlineReveal = playStep5InlineReveal;
window.stopStep5InlineReveal = stopStep5InlineReveal;
window.getStep5SoloBoxIndex = () => step5SoloBoxIndex;
window.PPTStudio = Object.assign(window.PPTStudio || {}, {
  getCurrentProject: () => state.currentProject,
  flushStep5Draft,
  flushStep5PendingEdits,
  getMaskManifestVersion: () => manifestVersion,
});

// ---------------------------------------------------------------------------
// 智能选区（SAM 3.1 / SAM 2：支持点提示、拖拽框选与概念词提示）
// ---------------------------------------------------------------------------

function smartSelectState() {
  return state.canvasState.smartSelect;
}

function startSmartSelection(idx) {
  const box = state.canvasState.boxes[idx];
  if (!box) return;
  cancelSmartSelection();
  state.canvasState.isPainting = false;
  state.canvasState.paintMode = false;
  state.canvasState.eraserMode = false;
  state.canvasState.paintingBoxIndex = -1;
  state.canvasState.smartSelect = {
    active: true,
    boxIndex: idx,
    positive: [],
    negative: [],
    negativeMode: false,
    boxMode: false,
    bbox: null,
    draggingBox: false,
    dragStart: null,
    textPrompt: '',
    loading: false,
  };
  selectStep5MaskBox(idx);
  ensureSmartActionBar();
  redrawCanvas();
  showToast('点击要保留的区域。按 Alt 点击或右键标记要排除的位置，也可拖拽框选', 4800);
}

function cancelSmartSelection() {
  const smart = smartSelectState();
  if (!smart?.active && !smart?.loading) return;
  smart.request?.abort();
  smart.request = null;
  smart.active = false;
  smart.boxIndex = -1;
  smart.positive = [];
  smart.negative = [];
  smart.negativeMode = false;
  smart.boxMode = false;
  smart.bbox = null;
  smart.draggingBox = false;
  smart.dragStart = null;
  smart.textPrompt = '';
  smart.loading = false;
  const conceptInput = document.getElementById('step5-smart-concept');
  if (conceptInput) conceptInput.value = '';
  removeSmartActionBar();
  redrawCanvas();
}

function handleSmartPointerDown(event, canvas) {
  event.preventDefault();
  const smart = smartSelectState();
  if (smart.loading) return;
  const isNegative = event.button === 2 || event.altKey || smart.negativeMode;
  const point = getCanvasCoords(event, canvas);
  const rounded = { x: Math.round(point.x), y: Math.round(point.y) };
  if (smart.boxMode && !isNegative && event.button === 0) {
    smart.draggingBox = true;
    smart.dragStart = rounded;
    smart.bbox = { x1: rounded.x, y1: rounded.y, x2: rounded.x, y2: rounded.y };
    canvas.setPointerCapture?.(event.pointerId);
    redrawCanvas();
    return;
  }
  if (isNegative) smart.negative.push(rounded);
  else smart.positive.push(rounded);
  updateSmartActionBar();
  redrawCanvas();
}

function handleSmartPointerMove(event, canvas) {
  const smart = smartSelectState();
  if (!smart.draggingBox || !smart.dragStart) return;
  event.preventDefault();
  const point = getCanvasCoords(event, canvas);
  const rx = Math.round(point.x);
  const ry = Math.round(point.y);
  smart.bbox = {
    x1: Math.min(smart.dragStart.x, rx),
    y1: Math.min(smart.dragStart.y, ry),
    x2: Math.max(smart.dragStart.x, rx),
    y2: Math.max(smart.dragStart.y, ry),
  };
  redrawCanvas();
}

function handleSmartPointerUp(event, canvas) {
  const smart = smartSelectState();
  if (!smart.draggingBox) return;
  smart.draggingBox = false;
  if (canvas.hasPointerCapture?.(event.pointerId)) canvas.releasePointerCapture?.(event.pointerId);
  if (smart.bbox && (smart.bbox.x2 - smart.bbox.x1 < 6 || smart.bbox.y2 - smart.bbox.y1 < 6)) {
    smart.bbox = null;
  }
  smart.dragStart = null;
  updateSmartActionBar();
  redrawCanvas();
}

function clearSmartPoints() {
  const smart = smartSelectState();
  smart.positive = [];
  smart.negative = [];
  smart.bbox = null;
  smart.draggingBox = false;
  smart.dragStart = null;
  smart.textPrompt = '';
  const conceptInput = document.getElementById('step5-smart-concept');
  if (conceptInput) conceptInput.value = '';
  updateSmartActionBar();
  redrawCanvas();
}

function toggleSmartNegative() {
  const smart = smartSelectState();
  smart.negativeMode = !smart.negativeMode;
  if (smart.negativeMode) smart.boxMode = false;
  updateSmartActionBar();
}

function toggleSmartBoxMode() {
  const smart = smartSelectState();
  smart.boxMode = !smart.boxMode;
  if (smart.boxMode) smart.negativeMode = false;
  updateSmartActionBar();
}

async function generateSmartSelection() {
  const smart = smartSelectState();
  const conceptInput = document.getElementById('step5-smart-concept');
  if (conceptInput) smart.textPrompt = String(conceptInput.value || '').trim();
  const hasBox = !!(smart.bbox && (smart.bbox.x2 - smart.bbox.x1) >= 4 && (smart.bbox.y2 - smart.bbox.y1) >= 4);
  if (!smart.positive.length && !hasBox && !smart.textPrompt) {
    showToast('请至少放置正点、拖拽框选区域或输入概念提示词', 4800);
    return;
  }
  const project = state.currentProject;
  const slide = getCurrentManifestSlide();
  if (!project?.id || !slide?.slide_id) {
    showToast('当前项目或页面信息缺失', 4800);
    return;
  }
  const sessionVersion = workspaceNavigationVersion;
  const box = state.canvasState.boxes[smart.boxIndex];
  if (!box) return;
  const request = new AbortController();
  smart.request = request;
  const ownsResult = () => (
    isCurrentWorkspaceProject(project.id, sessionVersion)
    && getCurrentManifestSlide() === slide
    && smartSelectState() === smart
    && smart.request === request
    && state.canvasState.boxes.includes(box)
  );
  smart.loading = true;
  updateSmartActionBar();
  try {
    const body = {
      positive: smart.positive,
      negative: smart.negative,
    };
    if (hasBox) {
      body.bbox = [smart.bbox.x1, smart.bbox.y1, smart.bbox.x2, smart.bbox.y2];
    }
    if (smart.textPrompt) {
      body.text_prompt = smart.textPrompt;
    }
    let result = null;
    try {
      result = await API.post(
        `/api/projects/${project.id}/steps/5/slides/${slide.slide_id}/smart-selection`,
        body,
        { signal: request.signal, silent: true }
      );
    } catch (apiError) {
      if (!ownsResult()) return;
      const cpuFallback = cpuSmartSelectFromElements(smart);
      if (cpuFallback) {
        result = cpuFallback;
      } else {
        throw apiError;
      }
    }
    if (!ownsResult()) return;
    const idx = state.canvasState.boxes.indexOf(box);
    if (result?.rle) {
      pushStep5MaskHistory();
      const applyMode = document.getElementById('step5-smart-mode')?.value || 'replace';
      const mask = ensureBoxRle(box, idx);
      if (applyMode === 'add') {
        mask.rle.runs = unionRleRuns(mask.rle.runs, result.rle.runs || []);
      } else if (applyMode === 'subtract') {
        mask.rle.runs = subtractRleRuns(mask.rle.runs, result.rle.runs || []);
      } else {
        mask.rle = result.rle;
        mask.strokes = [];
      }
      // An interactive selection belongs to the person, even without strokes.
      mask.source = 'manual_smart_selection';
      updateMaskBoxFromManualMask(idx);
      window.clearResolvedAiMaskIssuesForBox?.(box, slide.slide_id);
      invalidateStep5ExactPreview();
      cancelSmartSelection();
      selectStep5MaskBox(idx);
      scheduleStep5Autosave();
      const engineName = result.engine === 'sam3'
        ? 'SAM 3.1'
        : result.engine === 'sam2'
          ? 'SAM 2'
          : result.engine === 'cpu_elements'
            ? '本地元素分割'
            : '智能分割';
      showToast(`智能选区完成（${engineName}），约 ${result.pixel_count} 像素`, 2500);
    } else {
      smart.loading = false;
      updateSmartActionBar();
      showToast('选区数据异常，请重试', 4800);
    }
  } catch (error) {
    if (!ownsResult()) return;
    showToast(error?.message || '智能选区失败，请确认 GPU 机器 ComfyUI 已启动', 4800);
  } finally {
    if (smartSelectState() === smart && smart.request === request) {
      smart.request = null;
      smart.loading = false;
      updateSmartActionBar();
    }
  }
}

function renderSmartPoints(ctx) {
  const smart = smartSelectState();
  if (!smart.active) return;
  if (smart.bbox && (smart.bbox.x2 > smart.bbox.x1) && (smart.bbox.y2 > smart.bbox.y1)) {
    const { x1, y1, x2, y2 } = smart.bbox;
    ctx.save();
    ctx.fillStyle = 'rgba(238, 93, 54, 0.12)';
    ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
    ctx.strokeStyle = '#ee5d36';
    ctx.lineWidth = 3;
    ctx.setLineDash([10, 6]);
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    ctx.setLineDash([]);
    ctx.fillStyle = '#ee5d36';
    [[x1, y1], [x2, y1], [x1, y2], [x2, y2]].forEach(([cx, cy]) => {
      ctx.fillRect(cx - 5, cy - 5, 10, 10);
    });
    ctx.restore();
  }
  const drawOne = (point, positive) => {
    ctx.beginPath();
    ctx.arc(point.x, point.y, 12, 0, Math.PI * 2);
    ctx.fillStyle = positive ? 'rgba(255,255,255,0.92)' : 'rgba(40,40,40,0.92)';
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = positive ? '#e84a5f' : '#ffffff';
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(point.x - 6, point.y);
    ctx.lineTo(point.x + 6, point.y);
    ctx.moveTo(point.x, point.y - 6);
    ctx.lineTo(point.x, point.y + 6);
    ctx.stroke();
  };
  smart.positive.forEach(point => drawOne(point, true));
  smart.negative.forEach(point => drawOne(point, false));
}

function ensureSmartActionBar() {
  const bar = document.getElementById('step5-smart-bar');
  if (bar) {
    const sidebar = document.querySelector('#step-panel-5 .workspace-right');
    const heading = sidebar?.querySelector('.step5-side-header');
    if (heading && bar.parentElement !== sidebar) heading.after(bar);
    if (!bar.open) bar.show();
    updateSmartActionBar();
    if (bar.dataset.bound) return;
    document.getElementById('step5-smart-box-mode')?.addEventListener('click', toggleSmartBoxMode);
    document.getElementById('step5-smart-negative')?.addEventListener('click', toggleSmartNegative);
    document.getElementById('step5-smart-clear')?.addEventListener('click', clearSmartPoints);
    document.getElementById('step5-smart-generate')?.addEventListener('click', generateSmartSelection);
    document.getElementById('step5-smart-cancel')?.addEventListener('click', cancelSmartSelection);
    document.getElementById('step5-smart-concept')?.addEventListener('input', (event) => {
      smartSelectState().textPrompt = String(event.target.value || '').trim();
    });
    bar.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || smartSelectState().loading) return;
      event.preventDefault();
      cancelSmartSelection();
    });
    bar.dataset.bound = '1';
    return;
  }
  updateSmartActionBar();
}

function removeSmartActionBar() {
  const bar = document.getElementById('step5-smart-bar');
  if (bar?.open) bar.close();
}

function updateSmartActionBar() {
  const smart = smartSelectState();
  const bar = document.getElementById('step5-smart-bar');
  if (!bar) return;
  const title = document.getElementById('step5-smart-title');
  if (title) title.textContent = Number.isInteger(smart.boxIndex) && smart.boxIndex >= 0
    ? '智能选区 · 语块 ' + (smart.boxIndex + 1) : '智能选区';
  const count = document.getElementById('step5-smart-count');
  const boxTag = smart.bbox ? ' · 已框选' : '';
  if (count) count.textContent = `保留点 ${smart.positive.length} · 排除点 ${smart.negative.length}${boxTag}`;
  const boxButton = document.getElementById('step5-smart-box-mode');
  if (boxButton) {
    boxButton.classList.toggle('active', !!smart.boxMode);
    boxButton.setAttribute('aria-pressed', String(!!smart.boxMode));
  }
  const negativeButton = document.getElementById('step5-smart-negative');
  if (negativeButton) {
    negativeButton.classList.toggle('active', smart.negativeMode);
    negativeButton.setAttribute('aria-pressed', String(!!smart.negativeMode));
  }
  const generateButton = document.getElementById('step5-smart-generate');
  if (generateButton) {
    generateButton.disabled = smart.loading;
    generateButton.textContent = smart.loading ? '生成中…' : '生成选区';
  }
  [
    boxButton,
    negativeButton,
    document.getElementById('step5-smart-clear'),
    document.getElementById('step5-smart-cancel'),
    document.getElementById('step5-smart-concept'),
  ].forEach(el => { if (el) el.disabled = smart.loading; });
}

window.startSmartSelection = startSmartSelection;
window.cancelSmartSelection = cancelSmartSelection;

