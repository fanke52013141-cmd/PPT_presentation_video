// Real Chromium regression checks. API calls are mocked; no live projects or providers are touched.
// Run with playwright available on NODE_PATH (the Codex bundled runtime supplies it).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { chromium } = require('playwright');
const root = path.resolve(__dirname, '..', 'static');

async function main() {
  const server = http.createServer((req, res) => {
    const relative = decodeURIComponent(new URL(req.url, 'http://localhost').pathname).replace(/^\/+/, '') || 'index.html';
    const target = path.resolve(root, relative);
    if (!target.startsWith(root + path.sep) || !fs.existsSync(target) || !fs.statSync(target).isFile()) {
      res.writeHead(404).end(); return;
    }
    const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png' };
    res.setHeader('Content-Type', types[path.extname(target)] || 'application/octet-stream');
    res.end(fs.readFileSync(target));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true, executablePath: process.env.PPT_STUDIO_TEST_BROWSER || chromium.executablePath() });
    const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, reducedMotion: 'reduce' });
    const errors = [];
    const storyboardWrites = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.hostname !== '127.0.0.1') return route.abort();
      if (url.pathname === '/fixture-cover.svg') {
        return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90"/>' });
      }
      if (url.pathname === '/api/courses/tree') {
        const emptyProjects = Array.from({ length: 12 }, (_, index) => ({ id: `empty-${index}`, name: `空项目 ${index} ${'完整的视频标题'.repeat(12)}`, step_status: { 1: 'completed' } }));
        return route.fulfill({ json: { courses: [{ id: 'course-empty', name: '空课程', chapters: [{ id: 'chapter-empty', name: '空章节', projects: [] }] }], standalone_projects: [
          { id: 'generated', name: '已生成项目', step_status: { 8: 'completed' } }, ...emptyProjects,
        ] } });
      }
      if (url.pathname === '/api/projects/generated/steps/3/images') {
        return route.fulfill({ json: { images: [{ exists: true, url: '/fixture-cover.svg' }] } });
      }
      if (url.pathname === '/api/projects/fixture-project/steps/3/visual-settings' && route.request().method() === 'PUT') {
        const payload = route.request().postDataJSON();
        storyboardWrites.push(payload);
        return route.fulfill({ json: { ...payload, diagram_layouts: [] } });
      }
      if (url.pathname === '/api/accounts') return route.fulfill({ json: { accounts: [{ id: 'default', name: '默认账号' }] } });
      if (url.pathname === '/api/accounts/current') return route.fulfill({ json: { account: { id: 'default', default_creation_config: { package_id: 'fixture-package' } } } });
      if (url.pathname === '/api/creation-configs') return route.fulfill({ json: { packages: [{ id: 'fixture-package', name: '默认创作配置' }] } });
      if (url.pathname.endsWith('/storyboard-background')) {
        return route.fulfill({ json: { success: true, background: { mode: 'solid', solid_color: '#FFFFFF' } } });
      }
      if (!url.pathname.startsWith('/api/')) return route.continue();
      const response = { success: true, projects: [], accounts: [], packages: [], configs: [], models: [], settings: {}, active: false };
      await route.fulfill({ json: response });
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/index.html`);
    const covers = page.locator('.stitch-video-preview');
    await covers.filter({ has: page.locator('.stitch-card-cover') }).waitFor();
    const emptyCovers = await covers.evaluateAll(nodes => nodes.filter(node => !node.classList.contains('has-generated-cover')).map(node => {
      const cover = getComputedStyle(node);
      const pattern = getComputedStyle(node.querySelector('.stitch-video-pattern'));
      return { color: cover.color, background: cover.backgroundImage, display: pattern.display, dots: pattern.backgroundImage, spacing: pattern.backgroundSize };
    }));
    assert.equal(new Set(emptyCovers.map(cover => cover.color)).size, 6);
    assert.equal(new Set(emptyCovers.map(cover => cover.background)).size, 6);
    for (const cover of emptyCovers) {
      assert.notEqual(cover.display, 'none');
      assert.match(cover.dots, /^radial-gradient/);
      assert.equal(cover.spacing, '12px 12px');
    }
    const generatedCover = page.locator('.stitch-video-preview.has-generated-cover');
    assert.equal(await generatedCover.locator('.stitch-video-pattern').evaluate(node => getComputedStyle(node).display), 'none');
    assert.equal(await generatedCover.evaluate(node => getComputedStyle(node).aspectRatio), '16 / 9');
    for (const [width, columns] of [[390, 1], [800, 2], [1024, 3], [1280, 6], [1707, 6], [1920, 6]]) {
      await page.setViewportSize({ width, height: 960 });
      await page.waitForFunction(expectedWidth => document.querySelector('.app-header').offsetWidth === expectedWidth, width);
      const grid = page.locator('#home-library-video-results');
      assert.equal(await grid.evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length), columns);
      const search = await page.locator('.stitch-search-input').boundingBox();
      assert.ok(search.x >= 0 && search.x + search.width <= width, `search should fit at ${width}px`);
      const header = await page.locator('.app-header').boundingBox();
      assert.equal(header.width, width);
      const headerActions = page.locator('.app-header-actions button:visible');
      assert.ok(await headerActions.count() >= 7, 'the existing controls must be visible');
      for (const action of await headerActions.all()) {
        const bounds = await action.boundingBox();
        const id = await action.getAttribute('id');
        assert.ok(bounds && bounds.width > 0 && bounds.height > 0, `${id} must have a visible hit target at ${width}px`);
        assert.ok(bounds.x >= header.x && bounds.x + bounds.width <= header.x + header.width + 0.5,
          `${id} must fit horizontally at ${width}px`);
        assert.ok(bounds.y >= header.y && bounds.y + bounds.height <= header.y + header.height + 0.5,
          `${id} must fit vertically at ${width}px`);
      }
      if (width < 640) {
        assert.equal(search.width, (await grid.boundingBox()).width);
        assert.ok(search.width > width - 64, 'the stacked search field should fill the content area');
      }
    }
    await page.setViewportSize({ width: 1707, height: 781 });
    const longTitle = page.locator('.stitch-video-name').filter({ hasText: '空项目 0 ' });
    const titleState = await longTitle.evaluate(node => {
      const style = getComputedStyle(node);
      return { title: node.title, text: node.textContent, lines: node.clientHeight / parseFloat(style.lineHeight),
        clamp: style.webkitLineClamp, hasMoreContent: node.scrollHeight > node.clientHeight };
    });
    assert.equal(titleState.title, titleState.text);
    assert.equal(titleState.clamp, '2');
    assert.ok(titleState.lines >= 1 && titleState.lines <= 2.05);
    assert.equal(titleState.hasMoreContent, true);
    const createCard = page.locator('.stitch-new-video-card');
    const projectCard = page.locator('.stitch-video-card').first();
    const completeSegment = projectCard.locator('.stitch-progress-segment.is-complete').first();
    const incompleteSegment = page.locator('.stitch-video-card').nth(1).locator('.stitch-progress-segment.is-complete').first();
    assert.equal(await completeSegment.evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(47, 122, 77)');
    assert.equal(await incompleteSegment.evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(245, 197, 24)');
    const moreButton = projectCard.locator('.stitch-video-more');
    await projectCard.hover();
    await moreButton.hover();
    assert.equal(await moreButton.evaluate(node => getComputedStyle(node).backgroundColor), 'rgba(0, 0, 0, 0)');
    const coverBounds = await generatedCover.boundingBox();
    const moreBounds = await moreButton.boundingBox();
    assert.ok(moreBounds.y - coverBounds.y <= 4);
    assert.ok(coverBounds.x + coverBounds.width - moreBounds.x - moreBounds.width <= 4);
    const populatedHeight = (await projectCard.boundingBox()).height;
    const populatedWidth = (await projectCard.boundingBox()).width;
    const populatedCreate = await createCard.boundingBox();
    assert.ok(Math.abs(populatedCreate.width - populatedWidth) < 1);
    assert.ok(Math.abs(populatedCreate.height - populatedHeight) < 1);
    await page.getByRole('button', { name: '筛选课程：空课程' }).click();
    assert.equal(await page.locator('.stitch-video-card').count(), 0);
    const emptyCreate = await createCard.boundingBox();
    // The empty route must keep a full-sized grid target. It need not reserve
    // two lines for a long project name when there are no neighboring cards.
    assert.ok(Math.abs(emptyCreate.width - populatedWidth) < 1);
    assert.ok(emptyCreate.height >= emptyCreate.width * 9 / 16 + 60);
    assert.equal(await page.locator('.stitch-chapter-node').evaluate(node => getComputedStyle(node, '::before').content), 'none');
    await page.locator('.stitch-all-videos-selector').click();
    for (const id of ['btn-create-account', 'btn-edit-current-account']) {
      assert.ok((await page.locator(`#${id} svg`).boundingBox()).width > 0);
    }
    for (const id of ['btn-open-creation-config-management', 'btn-open-model-management', 'btn-open-agent', 'btn-config-export', 'btn-config-import']) {
      assert.equal(await page.locator(`#${id}`).evaluate(node => getComputedStyle(node).borderTopLeftRadius), '12px');
    }
    await page.locator('#btn-open-model-management').click();
    const modelModal = page.locator('#modal-model-management');
    const leftCard = modelModal.locator('.model-library-section');
    const rightCard = modelModal.locator('.model-setup-card');
    await page.waitForFunction(() => getComputedStyle(document.querySelector('#modal-model-management .config-editor-scroll')).paddingTop === '16px');
    const close = modelModal.getByRole('button', { name: '关闭', exact: true });
    assert.equal(await close.evaluate(node => getComputedStyle(node, '::before').content), 'none');
    assert.equal(await close.evaluate(node => getComputedStyle(node, '::after').content), 'none');
    const modelCloseBounds = await close.boundingBox();
    const modelGlyphBounds = await close.locator('svg').boundingBox();
    assert.ok(Math.abs(modelCloseBounds.x + modelCloseBounds.width / 2 - modelGlyphBounds.x - modelGlyphBounds.width / 2) < 0.5);
    assert.ok(Math.abs(modelCloseBounds.y + modelCloseBounds.height / 2 - modelGlyphBounds.y - modelGlyphBounds.height / 2) < 0.5);
    for (const kind of ['text', 'image', 'tts']) {
      await modelModal.locator(`[data-model-kind="${kind}"]`).click();
      assert.equal(await modelModal.locator('#model-setup-description').count(), 0);
      const left = await leftCard.boundingBox();
      const right = await rightCard.boundingBox();
      const heading = await modelModal.locator('.prompt-title-row').boundingBox();
      const scroller = modelModal.locator('.config-editor-scroll');
      assert.ok(Math.abs(right.x - left.x - left.width - 24) < 1);
      assert.ok(Math.abs(left.y - heading.y - heading.height - 16) < 1);
      assert.equal(await scroller.evaluate(node => getComputedStyle(node).paddingBottom), '16px');
    }
    await modelModal.getByRole('tab', { name: '图片模型' }).click();
    const protocol = modelModal.locator('[data-select-menu-for="model-form-protocol"] .ppt-select-menu-trigger');
    await protocol.click();
    assert.equal(await protocol.getAttribute('aria-expanded'), 'true');
    assert.equal(await protocol.evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(255, 255, 255)');
    const protocolFontSize = await protocol.evaluate(node => parseFloat(getComputedStyle(node).fontSize));
    assert.ok(protocolFontSize >= 12 && protocolFontSize <= 13, 'D03 requires a readable form label size');
    await modelModal.getByRole('listbox').getByRole('option', { name: 'OpenRouter' }).click();
    assert.equal(await protocol.getAttribute('aria-expanded'), 'false');
    assert.equal(await modelModal.locator('#model-form-protocol').inputValue(), 'openrouter');
    await close.click();
    const allVideos = page.locator('.stitch-all-videos-wrap');
    assert.equal(await allVideos.evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(253, 251, 243)');
    const allVideosBounds = await allVideos.boundingBox();
    const sidebarBounds = await page.locator('.stitch-sidebar-body').boundingBox();
    const curriculumBounds = await page.locator('.stitch-curriculum-group').boundingBox();
    assert.equal(allVideosBounds.y - sidebarBounds.y, curriculumBounds.y - allVideosBounds.y - allVideosBounds.height);
    const originalSize = page.viewportSize();
    const accountMenu = page.locator('#account-picker-menu');
    for (const [width, height] of [[originalSize.width, originalSize.height], [1366, 768], [1024, 650], [520, 640], [390, 680]]) {
      await page.setViewportSize({ width, height });
      await page.locator('#account-picker-trigger').click();
      const menuBox = await accountMenu.boundingBox();
      const switcherBox = await page.locator('.account-switcher').boundingBox();
      assert.ok(Math.abs(menuBox.x - switcherBox.x) < 0.5, 'align the left edge of the entire account group');
      assert.ok(Math.abs(menuBox.width - switcherBox.width) < 0.5, 'include the add and edit actions in the menu width');
      if (width > 520) assert.ok(menuBox.width <= 320.5, 'keep the desktop account group compact');
      assert.ok(menuBox.x >= 8 && menuBox.x + menuBox.width <= width - 8);
      assert.equal(await accountMenu.locator('.account-picker-row').evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(253, 251, 243)');
      await page.locator('#account-picker-trigger').click();
    }
    await page.setViewportSize(originalSize);

    await page.locator('#btn-open-creation-config-management').click();
    const config = page.locator('#modal-creation-config-management');
    const configPanel = config.locator('.modal-content');
    await configPanel.evaluate(node => Promise.allSettled(node.getAnimations().map(animation => animation.finished)));
    const panelBeforeScroll = await configPanel.boundingBox();
    const configClose = config.getByRole('button', { name: '关闭', exact: true });
    const closeBox = await configClose.boundingBox();
    const iconBox = await configClose.locator('svg').boundingBox();
    assert.equal(iconBox.x + iconBox.width / 2, closeBox.x + closeBox.width / 2);
    assert.equal(iconBox.y + iconBox.height / 2, closeBox.y + closeBox.height / 2);
    assert.equal(await config.locator('.creation-config-binding-field small').count(), 0);
    await page.evaluate(() => document.documentElement.classList.add('icons-msr'));
    const packageActions = config.locator('.creation-config-package-card .cc-icon-action');
    assert.equal(await packageActions.count(), 3);
    for (const action of await packageActions.all()) {
      await action.hover();
      assert.equal((await action.locator('svg').boundingBox()).width, 14);
    }
    const configTabHeights = () => config.getByRole('tab').evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().height));
    assert.deepEqual(await configTabHeights(), [32, 32, 32, 32]);
    const packageNameBounds = await config.locator('#creation-config-package-name').boundingBox();
    const packageCardBounds = await config.locator('.creation-config-package-card').boundingBox();
    assert.ok(packageNameBounds.height >= 36 && Math.abs(packageNameBounds.height - packageCardBounds.height) <= 3);
    assert.equal(await config.locator('#creation-config-package-name').isEditable(), true);
    await config.getByRole('tab', { name: '视觉与风格' }).click();
    assert.equal(await config.locator('.creation-config-policy-card small, .creation-config-image-style-copy small').count(), 0);
    await config.getByRole('tab', { name: '输出与交付' }).click();
    for (const selector of ['.creation-config-layout-mode-row', '.creation-config-layout-density-row']) {
      const options = await config.locator(selector).locator('label').evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().top));
      assert.equal(options.length, 2);
      assert.equal(options[0], options[1]);
    }
    const subtitleGrid = config.locator('.creation-config-subtitle-grid');
    const subtitleControls = await subtitleGrid.locator('label > :is(input, .ppt-select-menu)').evaluateAll(nodes => nodes.map(node => {
      const { y, height } = node.getBoundingClientRect();
      return [y, height];
    }));
    assert.equal(subtitleControls.length, 10);
    assert.ok(subtitleControls.every(([, height]) => height === 36));
    assert.deepEqual([...new Set(subtitleControls.map(([y]) => y))].map(y => subtitleControls.filter(([top]) => top === y).length), [5, 5]);
    const pauseRows = await config.locator('.creation-config-pause-item').evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().top));
    assert.deepEqual([...new Set(pauseRows)].map(y => pauseRows.filter(top => top === y).length), [4, 4]);
    await config.getByRole('tab', { name: '提示词工程' }).click();
    assert.deepEqual(await configTabHeights(), [32, 32, 32, 32]);
    assert.equal(await config.locator('details.creation-config-prompt-card, .creation-config-prompt-card textarea[readonly]').count(), 0);
    assert.equal(await config.locator('.creation-config-prompt-heading').first().getByRole('button', { name: '恢复默认' }).count(), 1);
    assert.ok(await config.locator('.creation-config-prompt-card textarea').first().isEditable());
    const scroll = config.locator('#creation-config-editor-scroll');
    const tabs = config.getByRole('tablist');
    const tabsBox = await tabs.boundingBox();
    const scrollBox = await scroll.boundingBox();
    assert.ok(scrollBox.y > tabsBox.y + tabsBox.height);
    assert.deepEqual(await configPanel.boundingBox(), panelBeforeScroll);
    await scroll.evaluate(node => { node.scrollTop = node.scrollHeight; });
    assert.ok(await scroll.evaluate(node => node.scrollTop > 0));
    assert.deepEqual(await tabs.boundingBox(), tabsBox);
    await config.getByRole('tab', { name: '基础与模型' }).click();
    assert.equal(await scroll.evaluate(node => node.scrollTop), 0);
    await configClose.click();
    await page.setViewportSize({ width: 1440, height: 960 });
    const librarySearch = page.locator('.stitch-search-input');
    await librarySearch.focus();
    await page.waitForFunction(() => getComputedStyle(document.activeElement).borderTopColor === 'rgb(148, 98, 0)');
    await page.getByRole('button', { name: '批量管理' }).click();
    const bulkCard = page.locator('.stitch-video-card[data-bulk-project-id="empty-0"]');
    await bulkCard.click();
    assert.equal(await bulkCard.getAttribute('aria-checked'), 'true');
    await page.waitForFunction(() => getComputedStyle(document.querySelector('.is-bulk-selected .library-bulk-card-check')).color === 'rgb(30, 30, 28)');
    assert.equal(await bulkCard.locator('.stitch-video-pattern').evaluate(node => getComputedStyle(node).display), 'block');
    await page.locator('.library-bulk-manage').click();
    await page.evaluate(() => {
      document.body.classList.add('workspace-open');
      document.getElementById('page-home').style.display = 'none';
      document.getElementById('page-workspace').style.display = 'flex';
      document.getElementById('btn-back-home').hidden = false;
      state.currentProject = { id: 'fixture-project', ai_mode: 'manual', current_step: 3, step_status: {} };
      applyProjectAiMode('manual');
      document.querySelectorAll('.step-panel').forEach(node => { node.style.display = 'none'; });
      document.getElementById('step-panel-3').style.display = 'block';
      state.slides = [];
      resetStep3ProjectState();
      renderStep3Grid();
    });
    assert.deepEqual(await page.locator('.app-header-actions > :visible').evaluateAll(nodes => nodes.map(node => node.id)), ['btn-open-creation-config-management', 'btn-back-home']);
    await page.evaluate(() => { state.currentStep = 2; applyProjectAiMode('manual'); });
    assert.deepEqual(await page.locator('.app-header-actions > :visible').evaluateAll(nodes => nodes.map(node => node.id)), ['btn-open-creation-config-management', 'ai-mode-segment', 'btn-back-home']);
    const modeSwitch = await page.locator('#ai-mode-segment').boundingBox();
    const backHome = await page.locator('#btn-back-home').boundingBox();
    assert.equal(modeSwitch.height, backHome.height);
    assert.equal(modeSwitch.y, backHome.y);
    assert.ok(modeSwitch.x + modeSwitch.width < backHome.x);
    await page.evaluate(() => {
      document.getElementById('step-panel-3').style.display = 'none';
      document.getElementById('step-panel-2').style.display = 'block';
      syncStep2LayoutModeControl('classic_ppt', [], 'standard');
      syncStep2SlideTitleToggle(true);
    });
    const settingsButton = page.getByRole('button', { name: '分镜设置' });
    const storyboardSettings = page.getByRole('dialog', { name: '分镜设置' });
    await settingsButton.click();
    await storyboardSettings.getByRole('radio', { name: '开放画布' }).check();
    await storyboardSettings.getByRole('button', { name: '取消' }).click();
    assert.equal(storyboardWrites.length, 0);
    await settingsButton.click();
    assert.equal(await storyboardSettings.getByRole('radio', { name: '经典 PPT' }).isChecked(), true);
    await storyboardSettings.getByRole('radio', { name: '开放画布' }).check();
    await storyboardSettings.getByRole('radio', { name: '高密度' }).check();
    await storyboardSettings.getByRole('radio', { name: '否', exact: true }).check();
    await storyboardSettings.getByRole('button', { name: '保存设置' }).click();
    await storyboardSettings.waitFor({ state: 'hidden' });
    assert.deepEqual(storyboardWrites, [{ layout: { mode: 'open_canvas', density: 'dense' }, slide_title: { enabled: false } }]);
    await settingsButton.click();
    for (const name of ['开放画布', '高密度', '否']) {
      assert.equal(await storyboardSettings.getByRole('radio', { name, exact: true }).isChecked(), true);
    }
    await page.keyboard.press('Escape');
    await storyboardSettings.waitFor({ state: 'hidden' });
    await page.evaluate(() => {
      document.getElementById('step-panel-2').style.display = 'none';
      document.getElementById('step-panel-3').style.display = 'block';
    });
    await page.evaluate(() => { state.currentStep = 3; applyProjectAiMode('manual'); });
    await page.evaluate(() => {
      const panel = document.getElementById('step-panel-5');
      panel.style.display = 'block';
      state.canvasState.boxes = [
        { box: [20, 20, 80, 50], manual_mask: { rle: { runs: [[20, 20, 80]] } } },
        { box: [90, 20, 150, 50] },
        { box: [160, 20, 220, 50] },
      ];
      state.canvasState.selectedBoxIndex = 1;
      renderStep5BoxesForm();
      panel.style.display = 'none';
      state.canvasState.boxes = [];
      state.canvasState.selectedBoxIndex = -1;
    });
    assert.equal(await page.locator('#step-panel-5 .step5-side-header').evaluate(node => getComputedStyle(node).borderBottomWidth), '0px');
    assert.deepEqual(await page.locator('.mask-block-head').evaluateAll(nodes => nodes.map(node => getComputedStyle(node).backgroundColor)), [
      'rgb(47, 122, 77)', 'rgb(255, 224, 102)', 'color(srgb 0.992235 0.930118 0.818824)',
    ]);
    // The compact fullscreen canvas must not sit over the Mask inspector.
    const maskViewport = page.viewportSize();
    await page.setViewportSize({ width: 1024, height: 650 });
    await page.evaluate(() => {
      document.getElementById('step-panel-3').style.display = 'none';
      document.getElementById('step-panel-5').style.display = 'block';
    });
    await page.locator('#step5-btn-fullscreen').click();
    assert.ok(await page.locator('#step5-boxes-list').evaluate(node => {
      const { x, y, width, height } = node.getBoundingClientRect();
      return document.body.classList.contains('step5-fullscreen-mode')
        && node.contains(document.elementFromPoint(x + width / 2, y + height / 2));
    }));
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !document.body.classList.contains('step5-fullscreen-mode'));
    await page.evaluate(() => {
      document.getElementById('step-panel-5').style.display = 'none';
      document.getElementById('step-panel-3').style.display = 'block';
    });
    await page.setViewportSize(maskViewport);
    // p02–p08 and p10 share the same exported workspace and titlebar geometry.
    const headerLayout = await page.locator('.app-header').evaluate(node => {
      const style = getComputedStyle(node);
      return [style.height, style.paddingLeft, style.gap];
    });
    assert.deepEqual(headerLayout, ['36px', '24px', '16px']);
    const stepHeaderLayouts = await page.locator('#workspace-main').evaluate(workspace => {
      const panels = [...workspace.querySelectorAll(':scope > .step-panel')];
      const displays = panels.map(panel => panel.style.display);
      const layouts = panels.map(panel => {
        panels.forEach(candidate => { candidate.style.display = candidate === panel ? 'block' : 'none'; });
        const header = panel.querySelector('.workflow-titlebar, .annotation-header') || panel.querySelector('.workflow-header');
        const style = getComputedStyle(header);
        const offset = header.getBoundingClientRect().x - workspace.getBoundingClientRect().x;
        const sticky = header.closest('.step2-sticky-header') || header;
        const surface = sticky.parentElement;
        const annotationMissing = surface.querySelector('#annotation-missing-state');
        const previousMissingDisplay = annotationMissing?.style.display;
        if (annotationMissing) annotationMissing.style.display = 'block';
        const spacer = document.createElement('div');
        spacer.style.height = '1600px';
        surface.append(spacer);
        const next = [...surface.children].slice([...surface.children].indexOf(sticky) + 1)
          .find(node => getComputedStyle(node).display !== 'none');
        workspace.scrollTop = 0;
        const start = header.getBoundingClientRect().top - workspace.getBoundingClientRect().top;
        const gap = next.getBoundingClientRect().top - header.getBoundingClientRect().bottom;
        workspace.scrollTop = 110;
        const scrolled = workspace.scrollTop;
        const end = header.getBoundingClientRect().top - workspace.getBoundingClientRect().top;
        workspace.scrollTop = 0;
        spacer.remove();
        if (annotationMissing) annotationMissing.style.display = previousMissingDisplay;
        return [panel.id, { padding: style.padding, radius: style.borderRadius, color: style.backgroundColor, offset, start, gap, scrolled, end }];
      });
      panels.forEach((panel, index) => { panel.style.display = displays[index]; });
      return layouts;
    });
    assert.equal(stepHeaderLayouts.length, 8);
    for (const [step, layout] of stepHeaderLayouts) {
      assert.deepEqual(layout, { padding: step === 'step-panel-6' ? '5px 12px' : '6px 12px', radius: '16px', color: 'rgb(255, 255, 255)', offset: 10, start: 8, gap: 8, scrolled: 110, end: 8 }, step);
    }
    const imageGrid = page.locator('#step3-images-grid');
    assert.equal(await imageGrid.evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length), 4);
    await page.evaluate(() => {
      step3ImageOrder = [{ slide_id: 'style-check', exists: false }];
      renderStep3Grid();
    });
    const generateImage = page.locator('#step3-images-grid .step3-ai-action');
    assert.equal(await generateImage.evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(255, 255, 255)');
    assert.equal(await generateImage.evaluate(node => getComputedStyle(node).height), '28px');
    await page.evaluate(() => {
      resetStep3ProjectState();
      renderStep3Grid();
    });
    for (const id of ['step3-btn-background-settings', 'step3-btn-delete-all-images', 'step3-btn-image-style-panel']) {
      assert.equal(await page.locator(`#${id}`).count(), 1);
      assert.equal(await page.locator(`#${id}`).evaluate(node => node.parentElement.classList.contains('workflow-toolbar')), true);
    }
    // Saving an A modal after switching to B must issue no background writes.
    await page.evaluate(() => {
      window.backgroundWrites = [];
      window.backgroundOriginalPut = API.put;
      API.put = async (url, body) => {
        window.backgroundWrites.push({ url, body });
        return { background: {} };
      };
      state.currentProject = { id: 'project-A' };
    });
    await page.locator('#step3-btn-background-settings').click();
    await page.waitForFunction(() => document.getElementById('modal-storyboard-background')?.dataset.projectId === 'project-A');
    await page.locator('#btn-storyboard-bg-save:enabled').waitFor();
    await page.evaluate(() => { state.currentProject = { id: 'project-B' }; });
    await page.locator('#btn-storyboard-bg-save').click();
    assert.equal(await page.evaluate(() => window.backgroundWrites.length), 0);
    await page.locator('#step3-btn-background-settings').click();
    await page.waitForFunction(() => document.getElementById('modal-storyboard-background')?.dataset.projectId === 'project-B');
    await page.locator('#btn-storyboard-bg-save:enabled').waitFor();
    await page.locator('#btn-storyboard-bg-save').click();
    await page.locator('#modal-storyboard-background').waitFor({state:'hidden'});
    const backgroundWrites = await page.evaluate(() => window.backgroundWrites);
    assert.equal(backgroundWrites.length, 1, 'background fields are saved in one request');
    assert.equal(backgroundWrites[0].url, '/api/projects/project-B/storyboard-background');
    assert.deepEqual(Object.keys(backgroundWrites[0].body).sort(), ['image_fit', 'mode', 'solid_color']);
    await page.evaluate(() => {
      API.put = window.backgroundOriginalPut;
      state.currentProject = { id: 'fixture-project', ai_mode: 'manual', current_step: 3, step_status: {} };
    });
    assert.match(await page.locator('#step3-images-grid').innerText(), /请先完成第 2 步/);
    await page.evaluate(async () => {
      const original = API.getOptional;
      API.getOptional = async () => ({ success: false });
      await loadStep3Data();
      API.getOptional = original;
    });
    assert.match(await page.locator('#step3-images-grid').innerText(), /返回分镜规划/);
    await page.evaluate(async () => {
      state.slides = [{ slide_id: 's1', main_title: '标题' }];
      const original = API.get;
      API.get = async () => { throw new Error('测试网络中断'); };
      await loadStep3Data();
      API.get = original;
    });
    assert.match(await page.locator('#step3-images-grid').innerText(), /测试网络中断/);
    assert.equal(await page.getByRole('button', { name: '重新加载', exact: true }).count(), 1);

    await page.evaluate(() => {
      window.navigationCalls = [];
      navigateToStepForReview = step => window.navigationCalls.push(step);
    });
    const firstStep = page.locator('.step-item').first();
    await firstStep.focus();
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('Enter');
    assert.deepEqual(await page.evaluate(() => window.navigationCalls), [2]);

    await page.evaluate(() => {
      document.getElementById('step-panel-3').style.display = 'none';
      document.getElementById('step-panel-2').style.display = 'block';
      state.slides = [{ slide_id: 's1', main_title: '', narration_text: '' }];
      state.activeSlideIndex = 0;
      renderStep2Workspace();
      showStep2ValidationError('第 1 页标题不能为空', 0, 'title');
    });
    assert.equal(await page.locator('#step2-slide-title-input').getAttribute('aria-invalid'), 'true');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'step2-slide-title-input');
    await page.locator('#step2-slide-title-input').fill('修正后的标题');
    assert.equal(await page.locator('#step2-slide-title-input').getAttribute('aria-invalid'), null);

    const opener = page.locator('#step2-btn-add-slide');
    await opener.focus();
    await page.evaluate(() => { window.decision = confirmAction('测试确认', '删除需要确认'); });
    await page.waitForFunction(() => document.activeElement.id === 'btn-confirm-no');
    const confirmLayout = await page.locator('#modal-confirm .confirm-modal').evaluate(dialog => {
      const sectionStyles = [...dialog.children].map(child => getComputedStyle(child).padding);
      return [getComputedStyle(dialog).width, ...sectionStyles];
    });
    assert.deepEqual(confirmLayout, ['448px', '16px 24px', '16px 24px', '16px 24px']);
    await page.keyboard.press('Shift+Tab');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'btn-confirm-close');
    await page.keyboard.press('Shift+Tab');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'btn-confirm-yes');
    await page.keyboard.press('Tab');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'btn-confirm-close');
    await page.keyboard.press('Tab');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'btn-confirm-no');
    await page.keyboard.press('Escape');
    assert.equal(await page.evaluate(() => window.decision), false);
    await page.waitForFunction(() => document.activeElement.id === 'step2-btn-add-slide');
    assert.equal(await page.locator('#page-workspace').evaluate(node => node.inert), false);

    await page.evaluate(() => {
      window.decisions = [confirmAction('第一项', '第一项'), confirmAction('第二项', '第二项')];
    });
    await page.waitForFunction(() => document.getElementById('confirm-title').textContent === '第一项');
    await page.locator('#btn-confirm-yes').click();
    await page.waitForFunction(() => document.getElementById('confirm-title').textContent === '第二项');
    assert.equal(await page.locator('#btn-confirm-yes').isEnabled(), true);
    await page.locator('#btn-confirm-close').click();
    assert.deepEqual(await page.evaluate(() => Promise.all(window.decisions)), [true, false]);

    await page.evaluate(() => { window.nameInput = requestTextInput('模板名称', '名称', ''); });
    await page.getByRole('button', { name: '保存', exact: true }).last().click();
    assert.match(await page.locator('.modal-overlay:visible').innerText(), /名称不能为空/);
    await page.keyboard.press('Escape');
    assert.equal(await page.evaluate(() => window.nameInput), null);
    assert.equal(errors.filter(message => /insertBefore|NotFoundError/.test(message)).length, 0);
    // Actual multi-character controls reuse OCR IDs and preserve an unbound
    // draft. Job cancellation remains pending until a terminal server state.
    await page.evaluate(() => {
      document.querySelectorAll('.step-panel').forEach(node => { node.style.display = 'none'; });
      document.getElementById('step-panel-10').style.display = 'block';
      state.currentProject = {id: 'fixture-project', step_status: {}};
      state.currentStep = 10;
      ANNOTATIONS_WS.projectId = 'fixture-project';
      ANNOTATIONS_WS.page = {slide_id: 's1', revision: 0, items: [], imageHash: 'fixture-image', narration: {beats: [{beat_id: 'b1', spoken_text: '重点词'}]}};
      renderAnnotationMissingState();
      ANNOTATIONS_WS.candidates = ['重', '点', '词'].map((text, i) => ({
        text, token_id: `t${i}`, line_id: 'l', granularity: 'char',
        polygon: [[100 + i * 30, 100], [125 + i * 30, 100], [125 + i * 30, 140], [100 + i * 30, 140]],
      }));
      renderAnnotationNarration();
      ANNOTATIONS_WS.candidates.push({ text: '很长的一行文字'.repeat(10), token_id: 'long', granularity: 'line' });
      renderAnnotationCandidates();
    });
    const linkTitle = page.locator('#annotation-link-title');
    const annotationLayout = () => page.evaluate(() => ['#annotation-canvas-frame', '#annotation-range', '#annotation-link-title'].map(selector => {
      const { x, width } = document.querySelector(selector).getBoundingClientRect();
      return [x, width];
    }));
    const initialViewport = page.viewportSize();
    for (const [width, height] of [[1366, 768], [1024, 650], [390, 844]]) {
      await page.setViewportSize({ width, height });
      await page.waitForFunction(({width, height}) => window.innerWidth === width && window.innerHeight === height, {width, height});
      // Chromium recalculates dynamic viewport units at the next render after resize.
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      const closed = await annotationLayout();
      await linkTitle.click();
      assert.deepEqual(await annotationLayout(), closed, `opening the script must not shift the canvas at ${width}px`);
      assert.ok(await page.locator('#annotation-candidates').evaluate(node => node.clientWidth > 0 && node.scrollWidth <= node.clientWidth));
      await linkTitle.press('Enter');
      assert.equal(await linkTitle.evaluate(node => node.parentElement.open), false);
      assert.deepEqual(await annotationLayout(), closed);
    }
    await page.setViewportSize(initialViewport);
    await linkTitle.click();
    await page.locator('#annotation-candidate-multi').click();
    await page.locator('[data-token-id="t0"]').click();
    await page.locator('[data-token-id="t2"]').click({modifiers: ['Shift']});
    assert.match(await page.locator('#annotation-candidate-add').innerText(), /3/);
    await page.locator('#annotation-candidate-add').click();
    assert.deepEqual(await page.evaluate(() => ANNOTATIONS_WS.page.items[0].target.token_ids), ['t0', 't1', 't2']);
    await page.evaluate(() => {
      ANNOTATIONS_WS.activeJob = {projectId: 'fixture-project', jobId: 'job-ui', operation: 'plan', startedAt: Date.now() - 5000};
      window.cancelWrites = [];
      API.post = async url => { window.cancelWrites.push(url); return {cancelled: true}; };
      renderAnnotationJobProgress('plan', 'job-ui', 'running', 5);
    });
    assert.match(await page.locator('#annotation-job-status').innerText(), /已用时/);
    await page.locator('#annotation-btn-cancel-job').click();
    assert.match(await page.locator('#annotation-job-status').innerText(), /正在取消/);
    assert.equal(await page.evaluate(() => window.cancelWrites[0]), '/api/projects/fixture-project/annotations/jobs/job-ui/cancel');
    await page.evaluate(() => { ANNOTATIONS_WS.activeJob = null; renderAnnotationJobProgress('plan', 'job-ui', 'cancelled', 5); });
    assert.equal(await page.locator('#annotation-btn-cancel-job').isVisible(), false);
    if (errors.length) throw new Error(`Browser errors: ${errors.join('\n')}`);
    console.log('workspace UX Chromium checks passed');
  } finally {
    await browser?.close();
    await new Promise(resolve => server.close(resolve));
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
