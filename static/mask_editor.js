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

function updateBrushSize(value, shouldRedraw = true) {
  const size = Math.max(100, Math.min(200, Number(value) || 140));
  state.canvasState.brushSize = size;
  const input = document.getElementById('step5-brush-size');
  const label = document.getElementById('step5-brush-size-value');
  if (input) input.value = String(size);
  if (label) label.textContent = String(size);
  refreshMaskToolCursor();
  if (shouldRedraw) redrawCanvas();
}

function updateEraserSize(value, shouldRedraw = true) {
  const size = Math.max(100, Math.min(200, Number(value) || 100));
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
  ensureManualMask(maskBox, idx);
  state.canvasState.paintMode = true;
  state.canvasState.eraserMode = !!eraser;
  state.canvasState.paintingBoxIndex = idx;
  state.canvasState.selectedBoxIndex = idx;
  redrawCanvas();
  renderStep5BoxesForm();
  renderStep5NarrationPanel();
  showToast(eraser ? '橡皮已启用，在画面中拖动可擦除当前语块。' : '画笔已启用，在画面中拖动可补充当前语块。');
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
  invalidateStep5ExactPreview();
  state.canvasState.boxes.splice(idx, 1);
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
  // Fullscreen is already the enlarged editing surface. Keep it as a literal
  // 1:1 canvas: no focal transform, no inverse transform, and therefore no
  // possibility of a left/right centre drift.
  if (state.canvasState.maskFullscreen) {
    const rect = canvas.getBoundingClientRect();
    return {
      x: Math.max(0, Math.min(width, (event.clientX - rect.left) * width / Math.max(1, rect.width))),
      y: Math.max(0, Math.min(height, (event.clientY - rect.top) * height / Math.max(1, rect.height))),
    };
  }
  const stage = document.getElementById('step5-zoom-stage');
  const wrapper = document.getElementById('canvas-container');
  // getBoundingClientRect() describes the already transformed stage.  Reusing
  // that rectangle for input mapping works at 100%, but it makes the two sides
  // drift toward the centre after a focal-point zoom.  Map through the stage's
  // untransformed layout box and explicitly invert the scale instead.
  if (stage && wrapper && canvas && stage.contains(canvas)) {
    const stageWidth = Math.max(1, stage.offsetWidth);
    const stageHeight = Math.max(1, stage.offsetHeight);
    const canvasWidth = Math.max(1, canvas.offsetWidth);
    const canvasHeight = Math.max(1, canvas.offsetHeight);
    const wrapperRect = wrapper.getBoundingClientRect();
    const zoom = Math.max(1, Math.min(4, Number(state.canvasState.maskZoom || 1)));
    const originX = stageWidth * Math.max(0, Math.min(100, Number(state.canvasState.maskZoomOriginX || 50))) / 100;
    const originY = stageHeight * Math.max(0, Math.min(100, Number(state.canvasState.maskZoomOriginY || 50))) / 100;
    const stageLeft = wrapperRect.left + wrapper.clientLeft + stage.offsetLeft;
    const stageTop = wrapperRect.top + wrapper.clientTop + stage.offsetTop;
    const localStageX = (event.clientX - stageLeft - originX) / zoom + originX;
    const localStageY = (event.clientY - stageTop - originY) / zoom + originY;
    const localCanvasX = localStageX - canvas.offsetLeft;
    const localCanvasY = localStageY - canvas.offsetTop;
    return {
      x: Math.max(0, Math.min(width, localCanvasX * width / canvasWidth)),
      y: Math.max(0, Math.min(height, localCanvasY * height / canvasHeight)),
    };
  }
  const rect = canvas.getBoundingClientRect();
  return window.PPTFlow?.mapClientPointToCanvas
    ? window.PPTFlow.mapClientPointToCanvas(event.clientX, event.clientY, rect, width, height)
    : {
        x: Math.max(0, Math.min(width, (event.clientX - rect.left) * width / Math.max(1, rect.width))),
        y: Math.max(0, Math.min(height, (event.clientY - rect.top) * height / Math.max(1, rect.height))),
      };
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
  if (state.canvasState.smartSelect.active) {
    handleSmartPointerDown(event, canvas);
    return;
  }
  if (!state.canvasState.paintMode || state.canvasState.paintingBoxIndex < 0) return;
  if (event.button !== undefined && event.button !== 0) return;
  event.preventDefault();
  updateMaskToolCursor(event);
  const idx = state.canvasState.paintingBoxIndex;
  const box = state.canvasState.boxes[idx];
  if (!box) return;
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
  updateMaskToolCursor(event);
  if (state.canvasState.smartSelect.active && state.canvasState.smartSelect.draggingBox) {
    handleSmartPointerMove(event, canvas);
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
  if (state.canvasState.smartSelect.active && state.canvasState.smartSelect.draggingBox) {
    handleSmartPointerUp(event, canvas);
    return;
  }
  if (!state.canvasState.isPainting) return;
  state.canvasState.isPainting = false;
  state.canvasState.currentStroke = null;
  if (pendingMaskRedrawFrame) {
    cancelAnimationFrame(pendingMaskRedrawFrame);
    pendingMaskRedrawFrame = 0;
  }
  invalidateStep5ExactPreview();
  if (canvas.hasPointerCapture?.(event.pointerId)) canvas.releasePointerCapture?.(event.pointerId);
  updateMaskBoxFromManualMask(state.canvasState.paintingBoxIndex);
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

function applyMaskCanvasZoom(canvas = document.getElementById('step5-canvas')) {
  const bg = document.getElementById('step5-bg-img');
  const stage = document.getElementById('step5-zoom-stage');
  if (!canvas || !bg || !stage) return;
  const fullscreen = !!state.canvasState.maskFullscreen;
  const zoom = fullscreen ? 1 : Math.max(1, Math.min(4, Number(state.canvasState.maskZoom || 1)));
  state.canvasState.maskZoom = zoom;
  const originX = Math.max(0, Math.min(100, Number(state.canvasState.maskZoomOriginX || 50)));
  const originY = Math.max(0, Math.min(100, Number(state.canvasState.maskZoomOriginY || 50)));
  const origin = `${originX}% ${originY}%`;
  // Keep the source image and drawing surface in one transformed layer. Scaling
  // these siblings independently eventually produces different visual and input
  // coordinate spaces after changing focal points or entering full-screen mode.
  syncMaskCanvasViewport(canvas);
  stage.style.transform = zoom === 1 ? 'none' : `scale(${zoom})`;
  stage.style.transformOrigin = origin;
  [bg, canvas].forEach(el => {
    el.style.transform = '';
    el.style.transformOrigin = '';
  });
}

function handleMaskCanvasWheel(e, canvas) {
  if (!e.ctrlKey) return;
  e.preventDefault();
  e.stopPropagation();
  // The fullscreen layout itself is the magnifier. Disable nested Ctrl+wheel
  // transforms there so display and drawing never enter different spaces.
  if (state.canvasState.maskFullscreen) return;
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  // Derive the focal point in the stable project drawing space rather than
  // in a previously transformed DOM rectangle. This keeps consecutive zooms
  // anchored to the cursor and prevents the annotation layer from drifting.
  const point = getCanvasCoords(e, canvas);
  const { width, height } = maskCanvasGeometry();
  state.canvasState.maskZoomOriginX = (point.x / width) * 100;
  state.canvasState.maskZoomOriginY = (point.y / height) * 100;
  const current = Number(state.canvasState.maskZoom || 1);
  const factor = e.deltaY < 0 ? 1.12 : 1 / 1.12;
  state.canvasState.maskZoom = Math.max(1, Math.min(4, current * factor));
  applyMaskCanvasZoom(canvas);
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

function maskPixelBounds(item) {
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
  if (maxX < minX || maxY < minY) return null;
  const { width: canvasWidth, height: canvasHeight } = maskCanvasGeometry();
  return {
    x: Math.max(0, minX),
    y: Math.max(0, minY),
    w: Math.min(canvasWidth, maxX + 1) - Math.max(0, minX),
    h: Math.min(canvasHeight, maxY + 1) - Math.max(0, minY),
  };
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
      drawManualMaskStrokes(ctx, item, idx, options);
    });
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
    const result = await API.post(
      `/api/projects/${project.id}/steps/5/slides/${slide.slide_id}/smart-selection`,
      body,
      { signal: request.signal, silent: true }
    );
    if (!ownsResult()) return;
    const idx = state.canvasState.boxes.indexOf(box);
    if (result?.rle) {
      const mask = ensureManualMask(box, idx);
      mask.rle = result.rle;
      // An interactive selection belongs to the person, even without strokes.
      mask.source = 'manual_smart_selection';
      updateMaskBoxFromManualMask(idx);
      invalidateStep5ExactPreview();
      cancelSmartSelection();
      selectStep5MaskBox(idx);
      scheduleStep5Autosave();
      const engineName = result.engine === 'sam3' ? 'SAM 3.1' : result.engine === 'sam2' ? 'SAM 2' : '智能分割';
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

