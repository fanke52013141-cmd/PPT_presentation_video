// Shared video tools; native and composition previews keep their playback engines.
(function(){
  const audioNodes = new WeakMap();
  let audioContext;
  async function amplify(media, amount){
    audioContext ||= new AudioContext();
    await audioContext.resume();
    for(const node of media){
      let gain = audioNodes.get(node);
      if(!gain){const source=audioContext.createMediaElementSource(node);gain=audioContext.createGain();source.connect(gain);gain.connect(audioContext.destination);audioNodes.set(node,gain);}
      gain.gain.value=amount;
    }
  }
  // Document PiP moves the host across documents. Preserve its select values
  // and change handlers; mount the presentation in the window owning the player.
  // Native video.requestPictureInPicture() does not move any of these controls.
  async function movePlayerToPip(host, pip) {
    document.querySelectorAll('style, link[rel=stylesheet]').forEach(style =>
      pip.document.head.append(style.cloneNode(true)));
    const menuSource = document.querySelector('script[src*="select_menus.js"]');
    if (menuSource && window.releasePptSelectMenus) {
      const script = pip.document.createElement('script');
      script.src = menuSource.src;
      try {
        await new Promise((resolve, reject) => {
          script.onload = resolve;
          script.onerror = () => reject(new Error('播放工具加载失败，请重试'));
          pip.document.head.append(script);
        });
      } catch (error) {
        pip.close();
        throw error;
      }
    }
    if (pip.closed) return;
    if (!host.isConnected) { pip.close(); return; }
    const marker = document.createComment('player');
    host.before(marker);
    window.releasePptSelectMenus?.(host);
    pip.document.body.style.margin = '0';
    pip.document.body.append(host);
    pip.refreshPptSelectMenus?.();
    pip.addEventListener('pagehide', () => {
      pip.releasePptSelectMenus?.(host);
      marker.replaceWith(host);
      window.refreshPptSelectMenus?.();
    }, {once: true});
  }

  window.attachVideoTools=function(host, adapter){
    if(!host) return;
    if(host.querySelector(':scope > .shared-video-tools')) return;
    const tools=document.createElement('div');tools.className='shared-video-tools';
    tools.innerHTML = `
      <label class="player-rate-control">倍速
        <select aria-label="播放倍速">
          <option value="0.5">0.5×</option><option value="1" selected>1×</option>
          <option value="1.25">1.25×</option><option value="1.5">1.5×</option><option value="2">2×</option>
        </select>
      </label>
      <label class="player-volume-control">音量增强
        <select aria-label="音量增强">
          <option value="1">100%</option><option value="1.5">150%</option><option value="2">200%</option>
        </select>
      </label>
      <button type="button">全屏</button><button type="button">画中画</button>`;
    const feedback = document.createElement('span');
    feedback.className = 'player-tool-feedback';
    feedback.setAttribute('role', 'status');
    feedback.hidden = true;
    tools.append(feedback);
    const notice = text => {
      feedback.textContent = text || '';
      feedback.hidden = !text;
    };
    const selects=tools.querySelectorAll('select');
    selects[0].onchange=()=>adapter.rate(Number(selects[0].value));
    selects[1].onchange=()=> {
      notice('');
      amplify(adapter.media(),Number(selects[1].value)).catch(() => notice('音量增强不可用，请检查浏览器的音频权限。'));
    };
    const buttons=tools.querySelectorAll('button');
    const syncFullscreen = () => {
      const current = host.ownerDocument;
      const active = current.fullscreenElement === host;
      buttons[0].textContent = active ? '退出全屏' : '全屏';
      buttons[0].disabled = !active && (!current.fullscreenEnabled || !host.requestFullscreen);
      buttons[0].title = buttons[0].disabled ? '当前浏览器不支持全屏' : '';
    };
    host.onfullscreenchange = syncFullscreen;
    syncFullscreen();
    buttons[0].onclick = async () => {
      notice('');
      const current = host.ownerDocument;
      try {
        if (current.fullscreenElement === host) await current.exitFullscreen();
        else await host.requestFullscreen();
      } catch {
        notice('全屏切换失败，请检查浏览器权限。');
      }
    };
    if (!window.documentPictureInPicture && (!document.pictureInPictureEnabled || host.querySelector('#annotation-player-root'))) {
      buttons[1].disabled = true;
      buttons[1].title = '当前浏览器不支持此预览的画中画';
    }
    buttons[1].onclick=async()=>{
      try{
        notice('');
        const video=adapter.media().find(n=>n.tagName==='VIDEO');
        if(video&&document.pictureInPictureEnabled){
          if (document.pictureInPictureElement === video) await document.exitPictureInPicture();
          else await video.requestPictureInPicture();
          return;
        }
        if(!window.documentPictureInPicture){notice('当前浏览器不支持此预览的画中画');return;}
        const pip=await window.documentPictureInPicture.requestWindow({width:800,height:500});
        await movePlayerToPip(host, pip);
      }catch(e){notice('画中画不可用，请检查浏览器权限。');}
    };
    if(adapter.download){const link=document.createElement('a');link.textContent='下载视频';link.href=adapter.download;link.download='video.mp4';tools.append(link);}
    host.append(tools);
    window.refreshPptSelectMenus?.();
  };
  function attachOutputPlaybackSettings(host, adapter) {
    const settings = document.createElement('details');
    settings.className = 'output-playback-settings';
    settings.innerHTML = `
      <summary aria-label="播放设置" title="播放设置">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
          <path d="M4 7h16M4 17h16"/>
          <circle cx="9" cy="7" r="2.5" fill="var(--sb-surface, white)"/>
          <circle cx="15" cy="17" r="2.5" fill="var(--sb-surface, white)"/>
        </svg>
      </summary>
      <div class="output-playback-options">
        <label>倍速
          <select data-select-menu-native="true" aria-label="播放倍速">
            <option value="0.5">0.5×</option><option value="1" selected>1×</option>
            <option value="1.25">1.25×</option><option value="1.5">1.5×</option><option value="2">2×</option>
          </select>
        </label>
        <label>音量增强
          <select data-select-menu-native="true" aria-label="音量增强">
            <option value="1">100%</option><option value="1.5">150%</option><option value="2">200%</option>
          </select>
        </label>
        <span role="status"></span>
      </div>`;
    const [rate, volume] = settings.querySelectorAll('select');
    const feedback = settings.querySelector('[role="status"]');
    rate.addEventListener('change', () => adapter.rate(Number(rate.value)));
    volume.addEventListener('change', async () => {
      feedback.textContent = '';
      try {
        await amplify(adapter.media(), Number(volume.value));
      } catch {
        feedback.textContent = '音量增强不可用，请检查浏览器权限。';
      }
    });
    settings.addEventListener('focusout', event => {
      if (!settings.contains(event.relatedTarget)) settings.open = false;
    });
    settings.addEventListener('keydown', event => {
      if (event.key === 'Escape' && settings.open) {
        settings.open = false;
        settings.querySelector('summary').focus();
      }
    });
    host.append(settings);
  }

  const outputObserved = new WeakSet();
  let playerLoading;
  function loadOutputPlayer() {
    if (window.OutputVideoPlayer) return Promise.resolve();
    if (!playerLoading) playerLoading = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = '/annotation_player.bundle.js?v=20261007.4';
      script.onload = resolve;
      script.onerror = () => {playerLoading = null; reject(new Error('播放器加载失败，请刷新重试'));};
      document.head.appendChild(script);
    });
    return playerLoading;
  }
  function fitOutputPreview(host, video) {
    if (!host.isConnected) return;
    const fallbackRatio = Number(document.documentElement.style.getPropertyValue('--project-aspect-ratio-scale')) || 16 / 9;
    const ratio = video.videoWidth && video.videoHeight ? video.videoWidth / video.videoHeight : fallbackRatio;
    host.dataset.previewOrientation = ratio < 1 ? 'portrait' : 'landscape';
    host.style.setProperty('--output-aspect-ratio', ratio);
    const actionsHeight = host.closest('.step8-video-card')?.querySelector('.step8-video-actions')?.offsetHeight || 48;
    const firstPreview = host.closest('.step8-video-list')?.querySelector('.video-preview-box') || host;
    const workspace = host.closest("#workspace-main");
    const previewTop = Math.max(140, firstPreview.getBoundingClientRect().top + (workspace?.scrollTop || 0));
    const fullscreen = document.fullscreenElement === host;
    const height = fullscreen
      ? Math.max(120, window.innerHeight - 32)
      // Keep the card footer and workspace padding inside the viewport as well.
      : Math.max(120, Math.min(520, window.innerHeight - previewTop - actionsHeight - 72));
    host.style.setProperty('--output-preview-height', `${height}px`);
    host.style.setProperty('--output-preview-width', `${Math.min(host.clientWidth, height * ratio)}px`);
  }
  function fitOutputPreviews() {
    document.querySelectorAll('.step8-video-list .video-preview-box').forEach(host => {
      const video = host.querySelector(':scope > video');
      if (video) fitOutputPreview(host, video);
    });
  }
  window.addEventListener('resize', fitOutputPreviews);
  document.addEventListener('fullscreenchange', fitOutputPreviews);
  function decorate(){
    window.OutputVideoPlayer?.cleanup();
    document.querySelectorAll('.step8-video-list video').forEach(video=>{
      if (video.closest('.output-composition-player') || outputObserved.has(video)) return;
      outputObserved.add(video);
      const host=video.parentElement;
      host.classList.add('shared-video-player');
      video.controls=true;
      const sizeObserver = new ResizeObserver(() => fitOutputPreview(host, video));
      sizeObserver.observe(host.closest('.step8-video-card').querySelector('.step8-video-actions'));
      sizeObserver.observe(host.closest('.step8-video-card').querySelector('.step8-video-card-head'));
      const detachObserver = new MutationObserver(() => {
        if (!host.isConnected) { sizeObserver.disconnect(); detachObserver.disconnect(); }
      });
      detachObserver.observe(document.getElementById('step8-video-list'), {childList:true});
      requestAnimationFrame(() => fitOutputPreview(host, video));
      const showMetadata = () => {
        const metadata = host.closest('.step8-video-card').querySelector('.step8-video-metadata');
        if (!metadata || !video.videoWidth || !Number.isFinite(video.duration)) return;
        const seconds = Math.floor(video.duration);
        const duration = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
        metadata.textContent = `${video.videoWidth} × ${video.videoHeight} · ${duration}`;
        metadata.hidden = false;
      };
      const fallbackTools = () => attachOutputPlaybackSettings(host, {
        rate: value => { video.playbackRate = value; },
        media: () => [video],
      });
      const mount = async () => {
        if (video.dataset.outputPlayer || !Number.isFinite(video.duration) || video.duration <= 0) return;
        video.dataset.outputPlayer='loading';
        try {
          await loadOutputPlayer();
          if (!video.isConnected) return;
          const node=document.createElement('div');node.className='output-composition-player';
          video.pause();video.hidden=true;video.style.display='none';
          host.insertBefore(node,video);
          const adapter=window.OutputVideoPlayer.mount(node,video.currentSrc||video.src,video.duration,video.videoWidth||1920,video.videoHeight||1080);
          // Preview controls affect playback only. The output card's separate
          // export selector is used when generating a new speed-variant file.
          attachOutputPlaybackSettings(host, {
            rate: value => adapter.rate(value),
            media: () => [...node.querySelectorAll('video, audio')],
          });
          video.dataset.outputPlayer='ready';
          requestAnimationFrame(() => fitOutputPreview(host, video));
        } catch(error) {
          delete video.dataset.outputPlayer;
          host.querySelector(':scope > .output-composition-player')?.remove();
          video.hidden = false; video.style.removeProperty('display');
          fallbackTools();
          showToast(error.message);
        }
      };
      video.addEventListener('loadedmetadata', showMetadata, { once: true });
      video.addEventListener('loadedmetadata',mount,{once:true});
      showMetadata();
      mount();
    });
  }
  document.addEventListener('DOMContentLoaded',()=>{decorate();new MutationObserver(decorate).observe(document.body,{childList:true,subtree:true});});
})();
