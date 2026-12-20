// Step 6: a read-only index over the current page. Numbers, filters and pins
// never enter an annotation, the video player, an undo record or a save.
window.AnnotationReview = (() => {
  'use strict';
  const el = name => document.getElementById('annotation-' + name);
  const items = () => ANNOTATIONS_WS.page.items || [];
  const enabled = item => item.status?.content !== 'disabled';
  const selected = () => ANNOTATIONS_WS.selectedAnnotationId;
  const serial = index => String(index + 1).padStart(2, '0');
  let owner, pendingOnly = false;
  // Acknowledgements are not saved annotations. Keep them per page for this
  // browser session only, and never carry them onto changed ink or media.
  const reviewedPages = new Map();
  const reviewKey = () => JSON.stringify([ANNOTATIONS_WS.projectId, ANNOTATIONS_WS.page.slide_id]);

  function reviewFingerprint(item) {
    const { imageHash, audio_hash, narration } = ANNOTATIONS_WS.page;
    const beat = narration?.beats?.find(row => row.beat_id === item?.anchor?.beat_id);
    const cue = item?.anchor && typeof annotationListeningCue === 'function'
      ? annotationListeningCue(item) : null;
    return JSON.stringify([imageHash, audio_hash, beat?.spoken_text, cue?.start, cue?.end,
      item?.target, item?.anchor, item?.style, item?.timing, item?.status, item?.review_issues]);
  }

  function isReviewed(item) {
    return reviewedPages.get(reviewKey())?.get(item?.annotation_id) === reviewFingerprint(item);
  }

  function storeReviewStamp(item) {
    const key = reviewKey();
    const current = reviewedPages.get(key) || new Map();
    current.set(item.annotation_id, reviewFingerprint(item));
    reviewedPages.delete(key);
    reviewedPages.set(key, current);
    if (reviewedPages.size > 64) reviewedPages.delete(reviewedPages.keys().next().value);
  }

  function discardChangedReviewStamps() {
    const stamps = reviewedPages.get(reviewKey());
    if (!stamps) return;
    const byId = new Map(items().map(item => [item.annotation_id, item]));
    for (const [id, stamp] of stamps) {
      const item = byId.get(id);
      if (!item || reviewFingerprint(item) !== stamp) stamps.delete(id);
    }
  }

  function reviewItems() {
    return items().filter(item => enabled(item) && reasonsFor(item).length);
  }

  function blockingItems() {
    return items().filter(item => enabled(item) && blockingReasons(item).length);
  }

  function canAccept(item) {
    return Boolean(item && enabled(item) && !blockingReasons(item).length && reviewableReasons(item).length);
  }

  function readyToConfirm() {
    if (blockingItems().length) return false;
    const reviewable = items().filter(canAccept);
    return reviewable.length > 0 && reviewable.every(isReviewed);
  }

  // Keep the original list order even with disabled entries and when filtered.
  function numberFor(id) {
    const index = items().findIndex(item => item.annotation_id === id);
    return index < 0 ? '' : serial(index);
  }

  const issueLabels = {
    ambiguous: '有多个相近位置，请核对画面',
    ocr_low_confidence: '文字识别不确定，请对照原图',
    ocr_text_uncertain: '画面有未识别的字，请对照原图',
    multi_fragment: '目标跨行或不连续，请核对范围',
    screen_narration_mismatch: '画面与讲稿用词不同，请核对',
    small_text_target: '文字较小，请核对边界',
  };

  function blockingReasons(item) {
    if (!item || !enabled(item)) return [];
    const {status = {}, timing = {}} = item;
    const reasons = [];
    const imageHash = ANNOTATIONS_WS.page.imageHash;
    if (status.spatial === 'stale' || (imageHash && item.inputs?.image_hash && item.inputs.image_hash !== imageHash)) {
      reasons.push('画面已变，请换位置或重画');
    }
    if (timing.calibration_stale) {
      reasons.push('旁白已变，请重新试听并定位');
    } else if (status.temporal === 'stale' && timing.trigger_mode === 'anchor_start'
        && item.anchor && !annotationListeningCue(item)) {
      // Older builds may have confirmed a quote at a reused text offset.
      reasons.push('讲稿已变，请重新关联触发词');
    } else if (status.content !== 'confirmed') {
      const missing = typeof annotationTriggerMissing === 'function' ? annotationTriggerMissing(item) :
        !item.anchor && !(timing.trigger_mode === 'manual' && Number.isFinite(timing.manual_start_sec));
      if (missing) reasons.push('请关联讲稿或指定起笔时间');
      else if (timing.trigger_mode !== 'manual' && item.anchor && !annotationListeningCue(item)) {
        const temporal = {failed: '定位失败，请试听后指定时间',
          sentence_fallback: '仅定位到整句，请试听起笔'};
        reasons.push(temporal[status.temporal] || '未定位到词，请试听后指定时间');
      }
    }
    return [...new Set(reasons)];
  }

  function reviewableReasons(item) {
    if (!item || !enabled(item)) return [];
    const {status = {}, target = {}} = item;
    const imageHash = ANNOTATIONS_WS.page.imageHash;
    if (status.spatial === 'stale' || (imageHash && item.inputs?.image_hash && item.inputs.image_hash !== imageHash)) {
      return [];
    }
    if (status.content === 'confirmed') return [];
    const reasons = [];
    // Accepted OCR warnings can stay on a confirmed item. Do not count
    // them as new problems until an edit invalidates that confirmation.
    for (const issue of item.review_issues || []) {
      const label = Object.hasOwn(issueLabels, issue?.code) && issueLabels[issue.code];
      reasons.push(label || (typeof issue?.message === 'string' && issue.message.trim()) || '请核对勾画范围');
    }
    if (target.granularity === 'line') reasons.push('仅识别到整行，请核对范围');
    if (status.spatial === 'needs_review' && !reasons.length) reasons.push('请核对勾画范围');
    return [...new Set(reasons)];
  }

  function reasonsFor(item) {
    if (!item || !enabled(item)) return [];
    return [...new Set([...blockingReasons(item), ...reviewableReasons(item)])];
  }

  function describe(item) {
    const spoken = item.anchor?.quote;
    const target = item.target?.quote;
    const hand = item.target?.path_strokes?.length || item.target?.path_points?.length;
    const action = hand ? '手绘笔迹' : ({underline:'划线', highlighter:'高亮', ellipse:'圈出'})[item.style?.type] || '标出';
    const mark = action === '圈出' ? '画圈' : action;
    const where = target ? action + '「' + target + '」' : hand || spoken ? mark : '框选 · ' + mark;
    return spoken && spoken !== target ? '讲到「' + spoken + '」→ ' + where : where;
  }

  function select(id) {
    if (!id || ANNOTATIONS_WS.switchingPage || !items().some(item => item.annotation_id === id)) return;
    // This path owns any pending edit, repair, or invalid time range.
    selectAnnotationItem(id);
  }

  // Called only at the end of a successful, explicit selection. Neither save
  // responses nor repeated paints should jump or restart the audio.
  function onSelect(id) {
    if (!id || selected() !== id) return;
    const item = items().find(entry => entry.annotation_id === id);
    if (!item) return;
    const timeline = window.AnnotationTimeline;
    timeline?.revealCanvasItem?.(item);
    const range = timeline?.rangeOf?.(item);
    if (Number.isFinite(range?.start)) timeline.seek?.(range.start);
    else timeline?.pause();
  }

  function navigate(direction) {
    const list = items().filter(item => enabled(item) && (!pendingOnly || (!(canAccept(item) && isReviewed(item)) && reasonsFor(item).length)));
    if (!list.length) return;
    const at = list.findIndex(item => item.annotation_id === selected());
    const next = at === -1 ? (direction > 0 ? 0 : list.length - 1) : (at + list.length + direction) % list.length;
    select(list[next].annotation_id);
  }

  function acceptAndContinue() {
    const item = items().find(entry => entry.annotation_id === selected());
    if (!canAccept(item) || window.AnnotationTimeline?.canLeave?.() === false) return;
    storeReviewStamp(item);
    const pending = reviewItems().filter(entry => !(canAccept(entry) && isReviewed(entry)));
    const next = pending.find(entry => entry.annotation_id !== item.annotation_id) || pending[0];
    if (next) select(next.annotation_id);
    render();
    window.updateAnnotationConfirmButton?.();
    if (!next) {
      const apply = el('btn-confirm-page');
      (apply && !apply.disabled ? apply : el('review-all'))?.focus({preventScroll:true});
    }
  }

  function filter(value) {
    if (value === pendingOnly) return;
    if (value) {
      const first = items().find(item => reasonsFor(item).length && !(canAccept(item) && isReviewed(item)));
      if (!first) return;
      const currentItem = items().find(item => item.annotation_id === selected());
      const currentPending = Boolean(currentItem && reasonsFor(currentItem).length
        && !(canAccept(currentItem) && isReviewed(currentItem)));
      if (!currentPending) {
        select(first.annotation_id);
        if (selected() !== first.annotation_id) return; // Existing leave gate blocked the change.
      }
    }
    pendingOnly = value;
    render();
  }

  function mount(root, pins) {
    root.innerHTML = `
      <div class="annotation-review-nav" role="group" aria-label="筛选和切换勾画">
        <button type="button" id="annotation-review-all" class="secondary compact-action-btn"></button>
        <button type="button" id="annotation-review-pending" class="secondary compact-action-btn"></button>
        <button type="button" id="annotation-review-prev" class="secondary compact-action-btn" title="上一处" aria-label="上一处">
          <svg aria-hidden="true" viewBox="0 0 16 16"><path d="M10 3 5 8l5 5"/></svg>
        </button>
        <button type="button" id="annotation-review-next" class="secondary compact-action-btn" title="下一处" aria-label="下一处">
          <svg aria-hidden="true" viewBox="0 0 16 16"><path d="m6 3 5 5-5 5"/></svg>
        </button>
        <button type="button" id="annotation-review-accept" class="secondary compact-action-btn">确认这处并继续</button>
      </div>
      <div id="annotation-review-list" role="group" aria-label="逐笔检查"></div>
      <div id="annotation-review-status" class="annotation-sr-only" role="status"></div>`;
    el('review-all').onclick = () => filter(false);
    el('review-pending').onclick = () => filter(true);
    el('review-prev').onclick = () => navigate(-1);
    el('review-next').onclick = () => navigate(1);
    el('review-accept').onclick = acceptAndContinue;
    for (const host of [pins, el('review-list')]) {
      host.addEventListener('click', event => select(event.target.closest('button')?.dataset.annotationId));
    }
    pins.setAttribute('role', 'group');
    pins.setAttribute('aria-label', '画布勾画编号，仅编辑时显示');
    new ResizeObserver(placePins).observe(pins);
    const toggle = document.createElement('button');
    toggle.id = 'annotation-review-toggle';
    toggle.className = 'secondary compact-action-btn';
    toggle.type = 'button';
    toggle.setAttribute('aria-controls', pins.id);
    toggle.setAttribute('aria-label', '显示勾画编号');
    toggle.innerHTML = '<svg aria-hidden="true" viewBox="0 0 20 20"><path d="M1.5 10Q10 -3.5 18.5 10Q10 23.5 1.5 10Z"/><circle cx="10" cy="10" r="2.7"/><path class="annotation-eye-slash" d="m3 3 14 14"/></svg><span>编号</span>';
    const show = visible => {
      pins.hidden = !visible;
      toggle.setAttribute('aria-pressed', String(visible));
      toggle.title = visible ? '隐藏勾画编号（编号不会出现在视频中）' : '显示勾画编号';
    };
    show(true);
    toggle.onclick = () => show(pins.hidden);
    el('canvas-title')?.after(toggle);

    const redraw = el('range-redraw');
    if (redraw) {
      const region = document.createElement('button');
      region.id = 'annotation-review-region';
      region.className = 'secondary compact-action-btn';
      region.type = 'button';
      region.textContent = '换位置';
      region.title = '点选画面文字，或拖动重新框选范围';
      region.onclick = () => {
        if (window.AnnotationTimeline?.canLeave() === false) return;
        beginAnnotationRepair('region');
      };
      redraw.before(region);
      // The original timeline owns enablement, including async audio loading.
      const sync = () => { region.disabled = redraw.disabled; };
      new MutationObserver(sync).observe(redraw, {attributes:true, attributeFilter:['disabled']});
      sync();
    }
  }

  // Place controls in CSS pixels outside their text if possible; avoid text
  // clipping and avoid covering a neighbouring pin when regions are close.
  function placePins() {
    const host = el('review-pins');
    if (!host?.clientWidth || !host.clientHeight || !host.children.length) return;
    const canvas = getProjectCanvasGeometry();
    const width = host.clientWidth, height = host.clientHeight;
    const placed = [];
    const radius = 13;
    for (const pin of host.children) {
      const item = items().find(value => value.annotation_id === pin.dataset.annotationId);
      const bounds = AnnotationsCore.polygonBounds(item?.target?.polygons);
      if (!bounds) continue;
      const x = bounds.left / canvas.width * width, y = bounds.top / canvas.height * height;
      const right = x + bounds.width / canvas.width * width, bottom = y + bounds.height / canvas.height * height;
      const gap = radius + 3;
      const mid = (y + bottom) / 2;
      const spots = [[x - gap, mid], [right + gap, mid], [right, y - gap], [x, bottom + gap], [x, y - gap], [right, bottom + gap]];
      const inside = ([a,b]) => a >= radius && a <= width - radius && b >= radius && b <= height - radius;
      const free = ([a,b]) => placed.every(([u,v]) => Math.hypot(u - a, v - b) >= radius * 2);
      const clamp = ([a,b]) => [Math.max(radius, Math.min(a, width - radius)), Math.max(radius, Math.min(b, height - radius))];
      let point = spots.find(p => inside(p) && free(p)) || spots.map(clamp).find(free);
      // Coincident / tightly grouped marks still need independent hit areas.
      for (let step = 1; !point && step <= placed.length; step++) {
        const distance = step * 2 * radius;
        point = spots.flatMap(([a, b]) => [[a, b - distance], [a, b + distance],
          [a - distance, b], [a + distance, b]]).map(clamp).find(free);
      }
      point ||= clamp(spots[0]);
      placed.push(point);
      pin.style.left = point[0] + 'px';
      pin.style.top = point[1] + 'px';
    }
  }

  function buildControl(item, number, reasons, pin) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = pin ? 'annotation-review-pin' : 'annotation-review-row';
    button.dataset.annotationId = item.annotation_id;
    button.dataset.needsReview = String(reasons.length > 0);
    button.setAttribute('aria-pressed', String(item.annotation_id === selected()));
    const title = describe(item);
    const range = window.AnnotationTimeline?.rangeOf?.(item);
    const start = Number.isFinite(range?.start) ? range.start.toFixed(2) + ' 秒' : '待定位';
    const reason = reasons.join('；') || (canAccept(item) && isReviewed(item) ? '已核对，待应用' : '');
    button.title = [number, title, start, reason].filter(Boolean).join(' · ');
    button.setAttribute('aria-label', button.title);
    if (pin) button.textContent = number;
    else {
      button.innerHTML = '<span class="annotation-review-number"></span><span class="annotation-review-title"></span><span class="annotation-review-time"></span>';
      button.children[0].textContent = number;
      button.children[1].textContent = title;
      button.children[2].textContent = start;
      if (reason) {
        const note = document.createElement('span');
        note.className = 'annotation-review-reason';
        note.textContent = reason;
        button.append(note);
      }
    }
    return button;
  }

  function render() {
    const root = el('review'), pins = el('review-pins');
    if (!root || !pins) return;
    if (!el('review-list')) mount(root, pins);
    const list = el('review-list');
    discardChangedReviewStamps();
    const rows = items().map((item, index) => ({item, number:serial(index), reasons:canAccept(item) && isReviewed(item) ? [] : reasonsFor(item)})).filter(row => enabled(row.item));
    const needs = rows.filter(row => row.reasons.length);
    const current = rows.find(row => row.item.annotation_id === selected());
    if (owner !== ANNOTATIONS_WS.page || !needs.length || (selected() && !current?.reasons.length)) pendingOnly = false;
    if (owner !== ANNOTATIONS_WS.page) list.scrollTop = 0;
    owner = ANNOTATIONS_WS.page;
    const visible = pendingOnly ? needs : rows;
    root.hidden = !rows.length;
    const all = el('review-all'), pending = el('review-pending');
    all.textContent = '全部 ' + rows.length;
    pending.textContent = '待核对 ' + needs.length;
    all.setAttribute('aria-pressed', String(!pendingOnly));
    pending.setAttribute('aria-pressed', String(pendingOnly));
    pending.disabled = !needs.length;
    el('review-prev').disabled = el('review-next').disabled = visible.length < 2 && !!current;
    const accept = el('review-accept');
    const selectedReview = current?.item && canAccept(current.item) && !isReviewed(current.item) ? current.item : null;
    accept.hidden = !selectedReview;
    accept.disabled = !selectedReview;
    accept.textContent = needs.length > 1 ? '确认这处并继续' : '确认这一处';

    const active = document.activeElement;
    const focusHost = [list, pins].find(host => host.contains(active));
    const nextRows = document.createDocumentFragment(), nextPins = document.createDocumentFragment();
    for (const {item, number, reasons} of visible) {
      nextRows.append(buildControl(item, number, reasons, false));
      if (item.target?.polygons?.length) nextPins.append(buildControl(item, number, reasons, true));
    }
    list.replaceChildren(nextRows);
    pins.replaceChildren(nextPins);
    const toggle = el('review-toggle');
    if (toggle) toggle.hidden = !pins.childElementCount;
    placePins();
    const activeRow = list.querySelector('[aria-pressed="true"]');
    const status = el('review-status');
    const text = activeRow?.title || '';
    if (status.textContent !== text) status.textContent = text;
    if (activeRow) {
      // Only scroll the short list. scrollIntoView would also move the canvas.
      const top = activeRow.getBoundingClientRect().top - list.getBoundingClientRect().top;
      if (top < 0 || activeRow.offsetHeight > list.clientHeight) list.scrollTop += top;
      else if (top + activeRow.offsetHeight > list.clientHeight) list.scrollTop += top + activeRow.offsetHeight - list.clientHeight;
    }
    if (focusHost) {
      const restored = Array.from(focusHost.children).find(button => button.dataset.annotationId === active.dataset.annotationId);
      (restored || all).focus({preventScroll:true});
    }
  }

  return {render, select, numberFor, reasonsFor, blockingReasons, reviewableReasons, blockingItems, canAccept, onSelect, readyToConfirm,
    acceptedIds: () => items().filter(item => canAccept(item) && isReviewed(item)).map(item => item.annotation_id)};
})();
