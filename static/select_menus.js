// Native single-value selects remain the form/state source. The enhanced
// interface uses an anchored listbox that can escape scroll and stacking clips.
(function () {
  'use strict';

  const menus = new Map();
  const COMPACT = '.step2-layout-mode-control, .step8-speed-control, .annotation-tool-inline, .shared-video-tools, [data-select-menu-compact]';
  const EDGE = 8, GAP = 6, MAX_HEIGHT = 320;
  let active = null, serial = 0, refreshQueued = false, positionQueued = false, initialized = false;

  function explicitlyHidden(node) {
    return node.hidden || node.classList.contains('hidden') || node.getAttribute('aria-hidden') === 'true'
      || node.style.display === 'none' || node.style.visibility === 'hidden';
  }

  function eligible(select) {
    // Player controls can move to/from a same-origin document PiP window.
    // An adopted HTMLSelectElement may belong to the other JS realm.
    return select?.localName === 'select' && select.ownerDocument === document && select.isConnected
      && !select.multiple && select.size <= 1 && select.dataset.selectMenuNative !== 'true'
      && !select.classList.contains('creation-config-native-select')
      && !select.classList.contains('account-select-native');
  }

  function optionLabel(option) {
    return option ? option.label.trim() : '';
  }

  function controlLabel(select) {
    const aria = select.getAttribute('aria-label');
    if (aria) return aria;
    const labelled = (select.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
      .map(id => document.getElementById(id)?.textContent?.trim()).filter(Boolean).join(' ');
    if (labelled) return labelled;
    return [...(select.labels || [])].map(label => {
      const copy = label.cloneNode(true);
      copy.querySelectorAll('.ppt-select-menu, select, input, textarea, button').forEach(node => node.remove());
      return copy.textContent.trim();
    }).filter(Boolean).join(' ');
  }

  function viewport() {
    const view = window.visualViewport;
    return {
      left: view?.offsetLeft || 0, top: view?.offsetTop || 0,
      width: view?.width || document.documentElement.clientWidth,
      height: view?.height || window.innerHeight,
    };
  }

  function queuePosition() {
    if (!active || positionQueued) return;
    positionQueued = true;
    window.requestAnimationFrame(() => {
      positionQueued = false;
      active?.position();
    });
  }

  function restoreSource(select) {
    const tabIndex = select.dataset.pptSelectSource;
    if (tabIndex) select.setAttribute('tabindex', tabIndex);
    else select.removeAttribute('tabindex');
    delete select.dataset.pptSelectSource;
  }

  function decorate(select) {
    if (!eligible(select) || menus.has(select) || explicitlyHidden(select)) return;
    // A copied form row contains markup, not the listeners or unique IDs.
    // Recover its source before attaching the new menu.
    if (select.hasAttribute('data-ppt-select-source')) {
      restoreSource(select);
      if (select.parentElement?.classList.contains('ppt-select-menu')) select.parentElement.replaceWith(select);
    }
    const wrapper = document.createElement('div');
    wrapper.className = 'ppt-select-menu';
    wrapper.dataset.selectMenuFor = select.id || 'anonymous';
    const trigger = document.createElement('button');
    trigger.type = 'button';
    trigger.className = 'ppt-select-menu-trigger';
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-expanded', 'false');
    const label = document.createElement('span');
    label.className = 'ppt-select-menu-label';
    const chevron = document.createElement('span');
    chevron.className = 'ppt-select-menu-chevron';
    chevron.setAttribute('aria-hidden', 'true');
    trigger.append(label, chevron);

    const list = document.createElement('div');
    list.className = 'ppt-select-menu-list ppt-select-menu-popover';
    list.id = 'ppt-select-options-' + ++serial;
    list.setAttribute('role', 'listbox');
    list.hidden = true;
    trigger.setAttribute('aria-controls', list.id);

    // 'data-select-menu-native' is reserved for a deliberate opt-out.
    select.dataset.pptSelectSource = select.getAttribute('tabindex') || '';
    trigger.tabIndex = select.tabIndex;
    select.tabIndex = -1;
    select.before(wrapper);
    wrapper.append(select, trigger, list);
    let lastSignature = '', nativePopover = false, naturalWidth = null, typeAhead = '', lastType = 0;
    const resizeObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(queuePosition) : null;

    const onSourceChanged = () => menu.sync();
    const onLabelClick = event => {
      // A label forwards a click to its original control, hidden below us.
      event.preventDefault();
      if (!trigger.disabled) menu.open();
    };
    const menu = {
      wrapper, trigger, list,
      dispose() {
        this.close();
        menus.delete(select);
        select.removeEventListener('click', onLabelClick);
        select.removeEventListener('input', onSourceChanged);
        select.removeEventListener('change', onSourceChanged);
        restoreSource(select);
        trigger.remove();
        list.remove();
        // Preserve replacements, including a select replaced in place.
        wrapper.replaceWith(...wrapper.childNodes);
      },
      options() {
        return [...list.querySelectorAll('button[role=option]:not(:disabled)')];
      },
      visible() {
        return wrapper.isConnected && select.parentNode === wrapper && trigger.parentNode === wrapper
          && !wrapper.hidden && !trigger.disabled
          && !wrapper.closest('[hidden], [aria-hidden="true"], [inert], dialog:not([open])')
          && trigger.getClientRects().length > 0 && getComputedStyle(trigger).visibility === 'visible';
      },
      close(restoreFocus = false) {
        if (active !== this) return;
        active = null;
        resizeObserver?.disconnect();
        if (nativePopover && list.matches(':popover-open')) list.hidePopover();
        list.hidden = true;
        wrapper.append(list);
        trigger.setAttribute('aria-expanded', 'false');
        typeAhead = '';
        if (restoreFocus && this.visible()) trigger.focus({ preventScroll: true });
      },
      position() {
        if (active !== this) return;
        if (!this.visible()) return this.close();
        const box = trigger.getBoundingClientRect();
        const vp = viewport();
        const right = vp.left + vp.width, bottom = vp.top + vp.height;
        if (box.bottom <= vp.top || box.top >= bottom || box.right <= vp.left || box.left >= right) return this.close();

        // Close if scrolling keeps the anchor in the viewport but covers it
        // behind a sticky header/footer or clips it out of its own scroll area.
        const x = Math.max(vp.left, Math.min(right - 1, box.left + box.width / 2));
        const y = Math.max(vp.top, Math.min(bottom - 1, box.top + box.height / 2));
        const hit = document.elementFromPoint(x, y);
        if (hit && !trigger.contains(hit) && !list.contains(hit)) return this.close();

        if (naturalWidth === null) {
          list.style.width = 'max-content';
          list.style.maxWidth = 'none';
          naturalWidth = list.getBoundingClientRect().width;
        }
        // Retain room for a platform scrollbar as well as full-width text.
        const down = Math.max(0, bottom - EDGE - box.bottom - GAP);
        const up = Math.max(0, box.top - GAP - vp.top - EDGE);
        const scrollReserve = list.scrollHeight + 2 > Math.min(MAX_HEIGHT, Math.max(up, down)) ? 16 : 0;
        const width = Math.min(Math.max(0, vp.width - EDGE * 2), Math.max(box.width, naturalWidth + scrollReserve));
        const left = Math.max(vp.left + EDGE, Math.min(box.left, right - EDGE - width));
        list.style.width = width + 'px';
        list.style.maxWidth = 'none';
        list.style.left = left + 'px';

        const preferredHeight = Math.min(MAX_HEIGHT, list.scrollHeight + 2);
        const openBelow = down >= preferredHeight || down >= up;
        const room = openBelow ? down : up;
        if (room < 36) return this.close();
        const heightLimit = Math.min(MAX_HEIGHT, room);
        list.style.maxHeight = heightLimit + 'px';
        list.dataset.scrollable = String(list.scrollHeight > list.clientHeight + 1);
        // Find the largest shared row boundary from both ends, including
        // optgroup headings and wrapped rows. Briefly seeing an edge during a
        // wheel gesture is fine; the true top and bottom shouldn't cut text.
        if (list.dataset.scrollable === 'true') {
          const rows = [...list.querySelectorAll('.ppt-select-menu-option, .ppt-select-menu-group-label')];
          const rects = rows.map(row => row.getBoundingClientRect());
          if (rects.length > 1) {
            const start = rects[0].top, end = rects[rects.length - 1].bottom;
            const style = getComputedStyle(list);
            const frameHeight = list.offsetHeight - list.clientHeight
              + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
            const floor = Math.max(frameHeight + 32, heightLimit - 64);
            const endHeights = rects.map(rect => end - rect.top + frameHeight);
            const aligned = rects.map(rect => rect.bottom - start + frameHeight).reverse()
              .find(height => height <= heightLimit && height >= floor
                && endHeights.some(other => Math.abs(height - other) < 1.1));
            if (aligned) list.style.maxHeight = aligned + 'px';
          }
        }
        list.style.top = (openBelow ? box.bottom + GAP : box.top - GAP - list.getBoundingClientRect().height) + 'px';
        list.dataset.placement = openBelow ? 'bottom' : 'top';
      },
      focusOption(item) {
        if (!item) return;
        item.focus({ preventScroll: true });
        const frame = list.getBoundingClientRect(), box = item.getBoundingClientRect();
        const top = frame.top + list.clientTop, bottom = top + list.clientHeight;
        if (box.top < top) list.scrollTop -= top - box.top;
        else if (box.bottom > bottom) list.scrollTop += box.bottom - bottom;
      },
      open(fromEnd = false) {
        this.sync();
        if (!this.visible()) return;
        active?.close();
        // Native dialogs are top-layer boundaries. Keep the popup inside the
        // active dialog's focus scope even though it itself enters top layer.
        // An opt-in disclosure keeps the portalled list in its own focus scope.
        const scope = trigger.closest('dialog[open], .modal-overlay, details[data-select-menu-scope]');
        const fullscreen = document.fullscreenElement;
        const host = fullscreen?.contains(trigger) && !fullscreen.contains(scope)
          ? fullscreen : scope || document.body;
        list.hidden = false;
        list.style.top = '0px';
        list.style.left = '0px';
        list.style.maxHeight = MAX_HEIGHT + 'px';
        nativePopover = typeof list.showPopover === 'function';
        if (nativePopover) list.setAttribute('popover', 'manual');
        host.append(list);
        if (nativePopover) {
          try { list.showPopover(); } catch {
            list.removeAttribute('popover');
            nativePopover = false;
          }
        }
        active = this;
        trigger.setAttribute('aria-expanded', 'true');
        list.scrollTop = 0;
        naturalWidth = null;
        this.position();
        if (active !== this) return;
        const options = this.options();
        const choice = options.find(item => item.getAttribute('aria-selected') === 'true')
          || (fromEnd ? options[options.length - 1] : options[0]);
        if (choice) this.focusOption(choice);
        else list.focus({ preventScroll: true });
        resizeObserver?.observe(trigger);
      },
      choose(index) {
        const option = select.options[index];
        if (active !== this || !eligible(select) || select.matches(':disabled') || explicitlyHidden(select)) return this.close();
        if (!option || option.disabled || option.parentElement?.disabled || explicitlyHidden(option)
          || explicitlyHidden(option.parentElement)) return;
        if (select.selectedIndex === index) return this.close(true);
        const sourceId = select.id;
        select.selectedIndex = index;
        this.close(true);
        select.dispatchEvent(new Event('input', { bubbles: true }));
        select.dispatchEvent(new Event('change', { bubbles: true }));
        this.sync();
        // Several editors rebuild their choice row on change. Restore focus
        // to its replacement only if the app has not focused another control.
        if (sourceId && !trigger.isConnected && document.activeElement === document.body) {
          const source = document.getElementById(sourceId);
          decorate(source);
          const replacement = source?.parentElement?.querySelector(':scope > .ppt-select-menu-trigger');
          if (replacement?.getClientRects().length && !replacement.disabled) replacement.focus({ preventScroll: true });
        }
      },
      sync() {
        const compact = !!select.closest(COMPACT);
        if (wrapper.hasAttribute('data-compact') !== compact) {
          wrapper.toggleAttribute('data-compact', compact);
          list.toggleAttribute('data-compact', compact);
          naturalWidth = null;
          queuePosition();
        }
        const hidden = explicitlyHidden(select);
        if (wrapper.hidden !== hidden) wrapper.hidden = hidden;
        const disabled = select.matches(':disabled');
        if (trigger.disabled !== disabled) trigger.disabled = disabled;
        if (active === this && !this.visible()) this.close();
        const selected = optionLabel(select.selectedOptions[0]) || '请选择';
        if (label.textContent !== selected) label.textContent = selected;
        if (trigger.title !== selected) trigger.title = selected;
        const name = controlLabel(select);
        const accessibleName = name ? name + '：' + selected : selected;
        if (trigger.getAttribute('aria-label') !== accessibleName) trigger.setAttribute('aria-label', accessibleName);
        if (list.getAttribute('aria-label') !== (name || '选项')) list.setAttribute('aria-label', name || '选项');
        const signature = JSON.stringify([...select.options].map(option => [
          option.value, optionLabel(option), option.index, option.selected, option.disabled,
          explicitlyHidden(option), option.parentElement?.label,
          option.parentElement?.disabled, explicitlyHidden(option.parentElement),
        ]));
        if (signature === lastSignature) return;
        lastSignature = signature;
        naturalWidth = null;
        const focusedIndex = list.contains(document.activeElement) ? document.activeElement.dataset.optionIndex : null;
        const fragment = document.createDocumentFragment();
        function renderOption(option, root) {
          if (explicitlyHidden(option)) return;
          const item = document.createElement('button');
          item.type = 'button';
          item.className = 'ppt-select-menu-option';
          item.tabIndex = -1;
          item.dataset.optionIndex = option.index;
          item.disabled = option.disabled || Boolean(option.parentElement?.disabled);
          item.setAttribute('role', 'option');
          item.setAttribute('aria-selected', String(option.selected));
          const text = document.createElement('span');
          text.className = 'ppt-select-menu-option-label';
          text.textContent = optionLabel(option);
          item.append(text);
          root.append(item);
        }
        for (const child of select.children) {
          if (child.localName === 'optgroup' && !explicitlyHidden(child)) {
            const group = document.createElement('div');
            group.className = 'ppt-select-menu-group';
            group.setAttribute('role', 'group');
            group.setAttribute('aria-label', child.label);
            const title = document.createElement('div');
            title.className = 'ppt-select-menu-group-label';
            title.setAttribute('aria-hidden', 'true');
            title.textContent = child.label;
            group.append(title);
            for (const option of child.children) if (option.localName === 'option') renderOption(option, group);
            if (group.children.length > 1) fragment.append(group);
          } else if (child.localName === 'option') renderOption(child, fragment);
        }
        if (!fragment.childElementCount) {
          const empty = document.createElement('div');
          empty.className = 'ppt-select-menu-empty';
          empty.setAttribute('role', 'option');
          empty.setAttribute('aria-disabled', 'true');
          empty.textContent = '暂无选项';
          fragment.append(empty);
        }
        list.replaceChildren(fragment);
        if (active === this) {
          this.position();
          if (active !== this) return;
          const options = this.options();
          const next = options.find(item => item.dataset.optionIndex === focusedIndex)
            || options.find(item => item.getAttribute('aria-selected') === 'true') || options[0];
          if (next) this.focusOption(next);
          else list.focus({ preventScroll: true });
        }
      },
    };
    list.tabIndex = -1;
    trigger.addEventListener('click', () => {
      if (active === menu) menu.close();
      else menu.open();
    });
    trigger.addEventListener('keydown', event => {
      if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
      event.preventDefault();
      event.stopPropagation();
      menu.open(event.key === 'ArrowUp');
    });
    list.addEventListener('click', event => {
      const item = event.target.closest('button[role=option]');
      if (item && !item.disabled) menu.choose(Number(item.dataset.optionIndex));
    });
    list.addEventListener('wheel', event => {
      if (list.scrollHeight <= list.clientHeight + 1) event.preventDefault();
    }, { passive: false });
    list.addEventListener('keydown', event => {
      const options = menu.options();
      const current = options.indexOf(document.activeElement);
      const key = event.key;
      if (key === 'Enter' || key === ' ') {
        event.preventDefault();
        event.stopPropagation();
        if (current >= 0) menu.choose(Number(options[current].dataset.optionIndex));
        return;
      }
      let next;
      if (key === 'Home') next = options[0];
      else if (key === 'End') next = options[options.length - 1];
      else if (key === 'ArrowDown') next = options[Math.min(current + 1, options.length - 1)];
      else if (key === 'ArrowUp') next = options[Math.max(0, current - 1)];
      else if (key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey && !event.isComposing) {
        const now = Date.now(), character = key.toLocaleLowerCase();
        typeAhead = now - lastType > 500 || typeAhead === character ? character : typeAhead + character;
        lastType = now;
        const ordered = [...options.slice(current + 1), ...options.slice(0, current + 1)];
        next = ordered.find(item => item.textContent.trim().toLocaleLowerCase().startsWith(typeAhead));
      } else return;
      event.preventDefault();
      event.stopPropagation();
      menu.focusOption(next);
    });
    select.addEventListener('click', onLabelClick);
    select.addEventListener('input', onSourceChanged);
    select.addEventListener('change', onSourceChanged);
    menus.set(select, menu);
    menu.sync();
  }

  function refresh() {
    refreshQueued = false;
    menus.forEach((menu, select) => {
      if (!eligible(select) || select.parentNode !== menu.wrapper || menu.trigger.parentNode !== menu.wrapper) {
        menu.dispose();
      } else menu.sync();
    });
    document.querySelectorAll('select').forEach(decorate);
  }

  function release(host) {
    menus.forEach((menu, select) => {
      if (host?.contains(select)) menu.dispose();
    });
  }

  function scheduleRefresh() {
    if (refreshQueued) return;
    refreshQueued = true;
    window.requestAnimationFrame(refresh);
  }

  function init() {
    if (initialized) return;
    initialized = true;
    refresh();
    const dismissOutside = event => {
      if (active && !active.wrapper.contains(event.target) && !active.list.contains(event.target)) active.close();
    };
    document.addEventListener('pointerdown', dismissOutside, true);
    document.addEventListener('focusin', dismissOutside);
    // Runs before the application's document-level modal trap. Escape first
    // dismisses the list; Tab starts from the trigger's original form order.
    window.addEventListener('keydown', event => {
      if (!active || !active.list.contains(event.target) && !active.wrapper.contains(event.target)) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        active.close(true);
      } else if (event.key === 'Tab') active.close(true);
    }, true);
    document.addEventListener('close', queuePosition, true);
    document.addEventListener('fullscreenchange', () => active?.close());
    document.addEventListener('reset', scheduleRefresh, true);
    document.addEventListener('scroll', event => {
      if (!active?.list.contains(event.target)) queuePosition();
    }, true);
    window.addEventListener('resize', queuePosition);
    window.visualViewport?.addEventListener('resize', queuePosition);
    window.visualViewport?.addEventListener('scroll', queuePosition);
    new MutationObserver(records => {
      const sourceSelector = 'select, option, optgroup, fieldset';
      let refreshNeeded = false, repositionNeeded = false;
      for (const record of records) {
        const target = record.target.nodeType === 1 ? record.target : record.target.parentElement;
        if (target?.closest('.ppt-select-menu-popover')) continue;
        if (target?.matches(sourceSelector) || (active && target?.contains(active.wrapper))) {
          refreshNeeded = true;
          repositionNeeded = true;
        } else if (record.type === 'childList' && [...record.addedNodes, ...record.removedNodes].some(node =>
          node.nodeType === 1 && (node.matches('select, .ppt-select-menu') || node.querySelector('select')))) {
          refreshNeeded = true;
        }
      }
      if (refreshNeeded) scheduleRefresh();
      if (repositionNeeded) queuePosition();
    }).observe(document.body, {
      childList: true, subtree: true, characterData: true, attributes: true,
      attributeFilter: ['disabled', 'selected', 'multiple', 'size', 'data-select-menu-native', 'data-select-menu-compact', 'hidden', 'aria-hidden', 'inert', 'open', 'class', 'style', 'label', 'value'],
    });
    // Some legacy modules assign select.value without dispatching change.
    window.setInterval(scheduleRefresh, 500);
  }

  window.initPptSelectMenus = init;
  window.refreshPptSelectMenus = refresh;
  window.releasePptSelectMenus = release;
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
  else init();
})();
