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
      ;return {left:a.x-c.x,right:c.right-b.right,align:getComputedStyle(t).display}}""")
    stats=menu.evaluate("m=>({h:m.clientHeight,scroll:m.scrollHeight,top:m.scrollTop,host:m.parentElement.id,place:m.dataset.placement,open:m.matches(':popover-open'),track:getComputedStyle(m).scrollbarWidth})")
    print(name,geometry,stats,m,[o.text_content().strip() for o in opts.all()],flush=True)
    p.screenshot(path=OUT/(name+'.png'))
    assert 5<=geometry['left']<=16 and 5<=geometry['right']<=16 and geometry['align']=='grid'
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
    p.goto(URL)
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
    p.goto(URL,wait_until='domcontentloaded')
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
    p.goto(URL,wait_until='domcontentloaded')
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
        b.close()
    print('Passed: actual wheel + last-row clicks, keyboard, both viewport sizes, modal persistence, native fallback, and dynamic redraw.')
