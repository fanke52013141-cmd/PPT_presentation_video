"""Optional Chromium integration probe for the real local PPT Studio.

Launch the app with an isolated database, then set PPT_UI_URL (loopback),
PPT_UI_CHROME (optional Chromium binary) and run this file with a Python
environment that has playwright. No model services or saves are requested.
"""
from pathlib import Path
from urllib.parse import urlparse
import os,json
from playwright.sync_api import sync_playwright,expect
URL=os.environ.get('PPT_UI_URL','http://127.0.0.1:8000').rstrip('/')
if urlparse(URL).hostname not in {'127.0.0.1','localhost','::1'}:
    raise ValueError('Probe requires the local PPT Studio')
CHROME=os.environ.get('PPT_UI_CHROME')
OUT=Path(os.environ.get('PPT_UI_EVIDENCE','scratch/common-controls')).resolve()
OUT.mkdir(parents=True,exist_ok=True)

def trigger(page,sel):
    l=page.locator(sel).locator('..').locator('.ppt-select-menu-trigger')
    l.wait_for(state='visible')
    l.scroll_into_view_if_needed()
    return l

def inspect_menu(p,s,name):
    t=trigger(p,s)
    expect(t).to_be_enabled(timeout=6500)
    bb=t.bounding_box()
    p.mouse.click(bb['x']+bb['width']/2,bb['y']+bb['height']/2)
    expect(t).to_have_attribute('aria-expanded','true',timeout=1800)
    menu=p.locator('#'+t.get_attribute('aria-controls'))
    expect(menu).to_be_visible()
    m=menu.bounding_box()
    opts=menu.locator('[role=option]:not(:disabled)')
    geometry=t.evaluate("""t=>{const a=t.querySelector('.ppt-select-menu-label').getBoundingClientRect()
      , b=t.querySelector('.ppt-select-menu-chevron').getBoundingClientRect(), c=t.getBoundingClientRect()
      ;return {left:a.x-c.x,right:c.right-b.right,align:getComputedStyle(t).display,background:getComputedStyle(t).backgroundColor}}""")
    stats=menu.evaluate("m=>({h:m.clientHeight,scroll:m.scrollHeight,top:m.scrollTop,host:m.parentElement.id,place:m.dataset.placement,open:m.matches(':popover-open'),track:getComputedStyle(m).scrollbarWidth})")
    print(name,geometry,stats,m,[o.text_content().strip() for o in opts.all()],flush=True)
    p.screenshot(path=OUT/(name+'.png'))
    assert 5<=geometry['left']<=16 and 5<=geometry['right']<=16 and geometry['align']=='grid' and geometry['background']=='rgb(255, 255, 255)'
    assert m['y']>=7 and m['y']+m['height']<=p.viewport_size['height']-7
    assert opts.evaluate_all("""items=>items.every(
      e=>e.querySelector('span').scrollWidth <= e.querySelector('span').clientWidth + 1)""")
    scroll_before=menu.evaluate("m=>m.scrollTop")
    p.mouse.move(m['x']+m['width']-20,m['y']+m['height']/2)
    p.mouse.wheel(0,900)
    p.wait_for_timeout(180)
    assert menu.evaluate("m=>m.scrollTop")>=scroll_before
    last=opts.last
    last_box=last.bounding_box()
    value=last.evaluate('(item)=>document.querySelector('+json.dumps(s)+').options[Number(item.dataset.optionIndex)].value')
    x,y=last_box['x']+last_box['width']-25,last_box['y']+last_box['height']/2
    assert last.evaluate('(e,xy)=>e.contains(document.elementFromPoint(...xy))',[x,y]),(name,last_box,m,last.text_content())
    p.screenshot(path=OUT/(name+'-last.png'))
    p.mouse.click(x,y)
    assert p.locator(s).input_value()==value
    expect(t).to_have_attribute('aria-expanded','false')
    p.keyboard.press('ArrowDown')
    expect(t).to_have_attribute('aria-expanded','true')
    p.keyboard.press('Home')
    expect(opts.first).to_be_focused()
    if opts.count()>1:
        p.keyboard.press('ArrowDown')
        expect(opts.nth(1)).to_be_focused()
        p.keyboard.press('ArrowUp')
        expect(opts.first).to_be_focused()
    p.keyboard.press('End')
    expect(opts.last).to_be_focused()
    p.keyboard.press('Enter')
    expect(t).to_have_attribute('aria-expanded','false')
    expect(t).to_be_focused()
    assert p.locator(s).input_value()==value
    t.press('ArrowDown')
    expect(t).to_have_attribute('aria-expanded','true')
    p.keyboard.press('Escape')
    expect(t).to_have_attribute('aria-expanded','false')
    expect(t).to_be_focused()
    assert not p.locator('.ppt-select-menu-popover:not([hidden])').count()

def run(b,w,h,fallback):
    ctx=b.new_context(viewport={'width':w,'height':h})
    if fallback:
        ctx.add_init_script("Object.defineProperty(HTMLElement.prototype, 'showPopover', {value: undefined, configurable: true});")
    ctx.route('**/*',lambda r:r.continue_() if r.request.url.startswith(URL+'/') and r.request.method=='GET' else r.abort())
    p=ctx.new_page()
    p.on('pageerror',lambda e:print('JS error',e,flush=True))
    p.set_default_timeout(3500)
    p.goto(URL, timeout=15000)
    p.locator('#btn-open-creation-config-management').click()
    p.locator('#creation-config-tab-output').click()
    suffix='-'+str(w)+('-fallback' if fallback else '')
    for s,kind in [
        ('[data-creation-config-subtitle="font_key"]','C09'),
        ('#creation-config-mask-default-reveal','C10b'),
        ('#creation-config-scratch-pen-mode','C11b'),
        ('#creation-config-transition-type','C12b'),
        ('#creation-config-render-acceleration','C13b'),
    ]:
        inspect_menu(p,s,kind+suffix)
    p.locator('#btn-creation-config-management-close').click()
    p.locator('#btn-open-model-management').click()
    p.locator('[data-model-kind=image]').click()
    inspect_menu(p,'#model-form-image-max-references','M05'+suffix)
    p.locator('#btn-model-management-close-icon').click()
    ctx.close()

def test_native_dialog_and_repaint(b, fallback):
    ctx=b.new_context(viewport={'width':1024,'height':650})
    if fallback:
        ctx.add_init_script("Object.defineProperty(HTMLElement.prototype, 'showPopover', {value: undefined, configurable: true});")
    ctx.route('**/*',lambda r:r.continue_() if r.request.url.startswith(URL+'/') and r.request.method=='GET' else r.abort())
    p=ctx.new_page()
    p.set_default_timeout(3500)
    p.goto(URL,wait_until='domcontentloaded',timeout=15000)
    p.evaluate("""() => {
      const dialog = document.createElement('dialog');
      dialog.id = 'probe-dialog';
      dialog.className = 'modal-content';
      dialog.style.cssText = 'width:300px;height:170px;overflow:hidden;';
      dialog.innerHTML = '<div id="probe-clipper" style="overflow:hidden;height:38px">'
        + '<select aria-label="测试下拉" id="probe-select">'
        + '<optgroup label="允许选择"><option selected>短</option>'
        + '<option>这是需要完整显示一整行的公选王遴选测试字体选项名称</option></optgroup>'
        + '<optgroup label="停用组" disabled><option>停用选项</option></optgroup>'
        + '<option>最后选项</option></select></div><button type="button" id="probe-next">下一控件</button>'
        + '<select id="probe-native" data-select-menu-native="true"><option>OS</option></select>'
        + '<select id="probe-aria-hidden" aria-hidden="true" style="display:none"><option>hidden</option></select>';
      document.body.append(dialog);
      dialog.showModal();
    }""")
    t=trigger(p,'#probe-select')
    assert p.locator('#probe-aria-hidden').evaluate("e=>!e.closest('.ppt-select-menu')")
    assert p.locator('#probe-native').evaluate("e=>!e.closest('.ppt-select-menu')")
    list_id=t.get_attribute('aria-controls')
    assert p.locator('#'+list_id).count()==1, 'aria-controls must resolve even when closed'
    t.press('ArrowDown')
    m=p.locator('#'+list_id)
    expect(m).to_be_visible()
    assert m.evaluate("m=>m.parentElement===document.querySelector('#probe-dialog')")
    assert m.evaluate("m=>m.matches(':popover-open')") is not fallback
    expect(m.locator('[role=group]')).to_have_count(2)
    expect(m.get_by_role('option',name='停用选项')).to_be_disabled()
    p.keyboard.press('End')
    last=m.get_by_role('option',name='最后选项')
    expect(last).to_be_focused()
    assert last.evaluate("e=>{const r=e.getBoundingClientRect(); return e.contains(document.elementFromPoint(r.right-12,r.y+r.height/2))}"), 'native dialog clipped its last option'
    p.screenshot(path=OUT/('native-dialog-fallback.png' if fallback else 'native-dialog-popover.png'))
    p.keyboard.press('Escape')
    expect(m).to_be_hidden()
    assert p.locator('#probe-dialog').evaluate('d=>d.open')
    expect(t).to_be_focused()
    t.press('ArrowDown')
    p.keyboard.press('Tab')
    expect(m).to_be_hidden()
    expect(p.locator('#probe-next')).to_be_focused()
    t.press('ArrowDown')
    p.locator('#probe-clipper').evaluate("e=>e.setAttribute('aria-hidden','true')")
    expect(m).to_be_hidden()
    p.locator('#probe-clipper').evaluate("e=>e.removeAttribute('aria-hidden')")
    t.press('ArrowDown')
    p.locator('#probe-select').evaluate('s=>s.disabled=true')
    expect(m).to_be_hidden()
    expect(t).to_be_disabled()
    p.locator('#probe-select').evaluate('s=>s.disabled=false')
    expect(t).to_be_enabled()
    t.press('ArrowDown')
    p.locator('#probe-select').evaluate('s=>s.hidden=true')
    expect(m).to_be_hidden()
    expect(t).to_be_hidden()
    p.locator('#probe-select').evaluate('s=>s.hidden=false')
    expect(t).to_be_visible()
    t.press('ArrowDown')
    p.locator('#probe-clipper').evaluate("""node=>{
      node.innerHTML='<select id="probe-select"><option>重绘结果</option><option>另一项</option></select>';
    }""")
    expect(m).to_have_count(0)
    t2=trigger(p,'#probe-select')
    assert t2.get_attribute('aria-controls')!=list_id
    t2.press('ArrowDown')
    p.locator('#probe-dialog').evaluate('d=>d.close()')
    expect(p.locator('.ppt-select-menu-popover:not([hidden])')).to_have_count(0)
    ctx.close()


def test_grouped_endpoints(b):
    ctx=b.new_context(viewport={'width':1024,'height':650})
    ctx.route('**/*',lambda r:r.continue_() if r.request.url.startswith(URL+'/') and r.request.method=='GET' else r.abort())
    p=ctx.new_page()
    p.goto(URL,wait_until='domcontentloaded',timeout=15000)
    p.evaluate("""() => {
      const holder = document.createElement('div');
      holder.style.cssText = 'position:fixed;top:310px;left:80px;width:260px;z-index:10000';
      holder.innerHTML = '<select id="probe-blueprint" aria-label="蓝图"><option>自动匹配</option>'
        + [4, 3, 3, 2].map((n, k) => '<optgroup label="蓝图组 ' + (k + 1) + '">'
          + Array.from({length:n}, (_, i) => '<option>示例 ' + (k + 1) + '-' + (i + 1) + '</option>').join('')
          + '</optgroup>').join('') + '</select>';
      document.body.append(holder);
    }""")
    t=trigger(p,'#probe-blueprint')
    t.click()
    m=p.locator('#'+t.get_attribute('aria-controls'))
    expect(m).to_be_visible()
    assert m.locator('[role=option]').count()==13
    assert m.locator('[role=group]').count()==4
    assert m.evaluate("e=>getComputedStyle(e).scrollbarColor") not in ('','auto')
    box=m.bounding_box()
    p.mouse.move(box['x']+box['width']-32,box['y']+box['height']/2)
    for direction in (-1000,1000):
        p.mouse.wheel(0,direction)
        p.wait_for_timeout(210)
        edge=m.evaluate("""e=>{
          const r=e.getBoundingClientRect(), t=r.top+e.clientTop, b=t+e.clientHeight;
          const partial=[...e.querySelectorAll('[role=option],.ppt-select-menu-group-label')].filter(n=>{
            const k=n.getBoundingClientRect();
            return k.top < b-1 && k.bottom > t+1 && (k.top < t-1 || k.bottom > b+1);
          });
          return {overflow:e.scrollHeight-e.clientHeight,offset:e.scrollTop,partial:partial.map(el=>el.textContent)};
        }""")
        assert edge['overflow']>0 and not edge['partial'],edge
        expected=edge['overflow'] if direction>0 else 0
        assert abs(edge['offset']-expected)<=1,edge
    ctx.close()



def test_dropdown_contract(b, *, without_css=False):
    """Exercise the same plain selects used by dynamically rendered player rows."""
    ctx = b.new_context(viewport={'width': 1024, 'height': 650})

    def local_only(route):
        req = route.request
        # style.css imports an optional webfont. Keep the mock offline; an
        # aborted @import also fails the enclosing <link> in the second realm.
        if req.resource_type == 'stylesheet' and urlparse(req.url).hostname == 'fonts.googleapis.com':
            return route.fulfill(content_type='text/css', body='/* offline */')
        if (req.method != 'GET' or not req.url.startswith(URL + '/')
                or without_css and 'ui_component_contract.css' in req.url):
            return route.abort()
        return route.continue_()

    ctx.route('**/*', local_only)
    p = ctx.new_page()
    p.set_default_timeout(4000)
    p.goto(URL, wait_until='load', timeout=15000)
    p.evaluate("""() => {
        const host = document.createElement('div');
        host.id = 'contract-host';
        host.style.cssText = 'position:fixed;top:110px;left:240px;width:406px;background:white;z-index:11000';
        host.innerHTML = '<label for="contract-mode">口型质量</label>'
          + '<select id="contract-mode"><option>极速（12 步）</option><option>细致（30 步，生成较慢）</option></select>'
          + '<div data-select-menu-compact style="width:88px"><select id="contract-rate" aria-label="播放倍速">'
          + '<option>100%</option><option disabled>120%</option>'
          + '<optgroup label="隐藏组" style="display:none"><option>不可用</option></optgroup>'
          + '<option>200%</option></select></div>';
        document.body.append(host);
        const rate = host.querySelector('#contract-rate');
        window.contractEvents = [];
        for (const kind of ['input', 'change']) rate.addEventListener(kind, e => contractEvents.push(e.type));
    }""")
    mode = trigger(p, '#contract-mode')
    glyph = mode.locator('.ppt-select-menu-chevron')

    def measure(control):
        return control.evaluate("""button=>{
          const box=button.getBoundingClientRect(), label=button.querySelector('.ppt-select-menu-label'),
            text=label.getBoundingClientRect(), arrow=button.querySelector('.ppt-select-menu-chevron').getBoundingClientRect();
          return {left:text.left-box.left,right:box.right-arrow.right,space:arrow.left-text.right,
                  height:box.height,clipped:label.scrollWidth>label.clientWidth};
        }""")

    before = measure(mode)
    assert abs(before['left'] - 13) <= 1 and abs(before['right'] - 13) <= 1, before
    x = glyph.bounding_box()['x']
    mode.press('Enter')
    p.keyboard.press('End')
    p.keyboard.press('Enter')
    expect(mode).to_have_text('细致（30 步，生成较慢）')
    assert abs(x - glyph.bounding_box()['x']) < 1
    if without_css:
        ctx.close()
        return

    p.locator('label[for=contract-mode]').click()
    expect(mode).to_have_attribute('aria-expanded', 'true')
    p.keyboard.press('Escape')
    expect(mode).to_be_focused()
    rate = p.locator('#contract-rate')
    t = trigger(p, '#contract-rate')
    compact = measure(t)
    assert compact == dict(left=9, right=9, space=6, height=32, clipped=False), compact
    t.press('ArrowDown')
    menu = p.locator('#' + t.get_attribute('aria-controls'))
    expect(menu.get_by_role('option')).to_have_count(3)
    indent = menu.evaluate("""m => m.querySelector('.ppt-select-menu-option-label').getBoundingClientRect().left
                              - m.getBoundingClientRect().left""")
    assert abs(indent - compact['left']) <= 1
    p.keyboard.press('ArrowDown')
    expect(menu.get_by_role('option', name='200%')).to_be_focused()
    assert not p.evaluate('contractEvents')
    p.keyboard.press('Space')
    expect(rate).to_have_value('200%')
    assert not measure(t)['clipped']
    t.click()
    p.keyboard.press('Enter')  # Reselect the same value without writing twice.
    assert p.evaluate('contractEvents') == ['input', 'change']
    t.click()
    rate.evaluate('r => r.multiple = true')
    expect(menu).to_have_count(0)
    expect(rate).to_be_visible()
    assert rate.evaluate('r => r.tabIndex') == 0
    rate.evaluate('r => r.multiple = false')
    t = trigger(p, '#contract-rate')
    # Reuse the same source after a move; preserve listeners and remove orphan
    # buttons/popovers, even when a row is rebuilt with replaceWith.
    t.click()
    rate.evaluate("""r => {
        const target = document.createElement('div');
        r.closest('#contract-host').append(target);
        target.append(r);
        refreshPptSelectMenus();
    }""")
    expect(p.locator('#contract-host .ppt-select-menu-trigger')).to_have_count(2)
    expect(p.locator('.ppt-select-menu-popover:not([hidden])')).to_have_count(0)
    rate.evaluate("""r => {
        const row = r.parentElement.cloneNode(true);
        row.querySelector('select').id = 'contract-copy';
        r.closest('#contract-host').append(row);
        refreshPptSelectMenus();
    }""")
    copy = trigger(p, '#contract-copy')
    assert copy.get_attribute('aria-controls') != trigger(p, '#contract-rate').get_attribute('aria-controls')
    copy.click()
    p.keyboard.press('Escape')
    p.evaluate("""() => {
        const host = document.getElementById('contract-host');
        releasePptSelectMenus(host);
        if (host.querySelector('.ppt-select-menu')) throw new Error('stale menu after release');
        refreshPptSelectMenus();
        refreshPptSelectMenus();
    }""")
    expect(p.locator('#contract-host .ppt-select-menu-trigger')).to_have_count(3)
    t = trigger(p, '#contract-rate')
    t.click()
    p.keyboard.press('Home')
    p.keyboard.press('Enter')
    expect(rate).to_have_value('100%')
    assert p.evaluate('contractEvents') == ['input', 'change'] * 2
    # A second same-origin JS realm exercises the adoption path without
    # requiring a device/OS document-PiP implementation.
    p.evaluate("""async () => {
        const frame = document.createElement('iframe');
        frame.id = 'contract-window';
        frame.style.cssText = 'position:fixed;left:0;top:0;width:900px;height:600px;z-index:12000';
        document.body.append(frame);
        const child = frame.contentDocument;
        const sources = document.querySelectorAll('link[rel=stylesheet][href*=".css"], script[src*="select_menus.js"]');
        await Promise.all([...sources].filter(e => (e.src || e.href).startsWith(location.origin + '/')).map(e =>
          new Promise((resolve, reject) => {
            const n = child.createElement(e.localName);
            if (e.src) n.src = e.src;
            else { n.rel = 'stylesheet'; n.href = e.href; }
            n.onload = resolve;
            n.onerror = () => reject(new Error('missing shared asset: ' + (e.src || e.href)));
            child.head.append(n);
          })));
        const host = document.getElementById('contract-host');
        releasePptSelectMenus(host);
        child.body.append(host);
        frame.contentWindow.initPptSelectMenus();
        frame.contentWindow.refreshPptSelectMenus();
    }""")
    child = p.frame_locator('#contract-window')
    child_rate = child.locator('[data-select-menu-for=contract-rate] .ppt-select-menu-trigger')
    child_rate.click(timeout=12000)
    p.keyboard.press('End')
    p.keyboard.press('Enter')
    expect(child_rate).to_have_text('200%')
    p.evaluate("""() => {
        const frame = document.getElementById('contract-window');
        const host = frame.contentDocument.getElementById('contract-host');
        frame.contentWindow.releasePptSelectMenus(host);
        document.body.append(host);
        refreshPptSelectMenus();
        frame.remove();
    }""")
    expect(rate).to_have_value('200%')
    assert p.evaluate('contractEvents') == ['input', 'change'] * 3
    t = trigger(p, '#contract-rate')
    t.press('ArrowDown')
    p.keyboard.press('Escape')
    expect(t).to_be_focused()
    assert t.evaluate("b => getComputedStyle(b).outlineStyle === 'none' && getComputedStyle(b).boxShadow === 'none'")
    p.emulate_media(forced_colors='active')
    assert t.evaluate("b => getComputedStyle(b).outlineStyle === 'solid'")
    ctx.close()


if __name__ == '__main__':
    with sync_playwright() as pw:
        args={'headless':True,'args':['--no-sandbox','--disable-dev-shm-usage'],
              'ignore_default_args':['--hide-scrollbars']}
        if CHROME:
            args['executable_path']=CHROME
        b=pw.chromium.launch(**args)
        for w,h,fb in [(1366,768,False),(1024,650,False),(1024,650,True)]:
            run(b,w,h,fb)
        for fallback in (False, True):
            test_native_dialog_and_repaint(b,fallback)
        test_grouped_endpoints(b)
        test_dropdown_contract(b)
        test_dropdown_contract(b, without_css=True)
        b.close()
    print('Passed: actual wheel + last-row clicks, keyboard, both viewport sizes, modal persistence, native fallback, dynamic redraw, compact menus, source reuse and theme fallback.')
