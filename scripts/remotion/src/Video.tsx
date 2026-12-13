import React from 'react';
import {AnnotationOverlay} from './AnnotationOverlay';
import {
  AbsoluteFill,
  Audio,
  Img,
  Sequence,
  interpolate,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';

type LayerBox = {
  x: number;
  y: number;
  w: number;
  h: number;
};

export type SceneLayer = {
  id: string;
  type: 'png';
  asset: string;
  cutout_asset?: string;
  role?:
    | 'background'
    | 'title'
    | 'subtitle'
    | 'content_body'
    | 'diagram'
    | 'annotation'
    | 'summary'
    | 'decoration'
    | 'full_slide'
    | 'cover_layer'
    | 'fog_layer'
    | 'reveal_crop';
  target_group_id?: string;
  visible_text?: string;
  animation_role?: string;
  content_index?: number;
  box: LayerBox;
  z_index: number;
};

export type Scene = {
  slide_id: string;
  canvas: {
    width: number;
    height: number;
    background: string;
    background_asset?: string;
  };
  layers: SceneLayer[];
};

export type TimelineSegment = {
  boundary_before?: string;
  id: string;
  start: number;
  end: number;
  text: string;
  words?: Array<{
    text: string;
    start: number;
    end: number;
  }>;
};

export type AnimationAction =
  | 'fade_in'
  | 'fade_up'
  | 'soft_zoom_in'
  | 'slide_in_left'
  | 'highlight'
  | 'cover_fade_out'
  | 'cover_wipe_left_to_right'
  | 'cover_wipe_right_to_left'
  | 'cover_wipe_top_to_bottom'
  | 'cover_wipe_bottom_to_top'
  | 'fog_diagonal_erase'
  | 'wipe_left_to_right'
  | 'wipe_right_to_left'
  | 'wipe_top_to_bottom'
  | 'wipe_bottom_to_top'
  | 'scratch_reveal'
  | 'brush_wipe_left_to_right'
  | 'crop_fade_up'
  | 'crop_slide_in_left'
  | 'crop_soft_zoom_in'
  | 'sticker_pop'
  | 'stamp_in'
  | 'paper_drop';

export type AnimationEvent = {
  id?: string;
  at: number;
  target: string;
  target_group_id?: string;
  action: AnimationAction;
  duration: number;
  easing?: string;
  params?: Record<string, unknown>;
};

export type Slide = {
  slide_id: string;
  duration_sec: number;
  start_sec: number;
  start_frame?: number;
  frame_count?: number;
  scene: Scene;
  audio_file?: string;
  audio_timeline?: {
    audio_start_sec?: number;
    segments: TimelineSegment[];
  };
  animation_timeline?: {
    events: AnimationEvent[];
  };
  // 勾画标注(可选模块):已解析的事件层;旧 props 缺字段 → 空覆盖层
  annotation_timeline?: {
    schema_version?: number;
    resolver_version?: string;
    events?: {
      annotation_id: string;
      start_sec: number;
      draw_end_sec: number;
      hold_end_sec: number;
      exit_end_sec: number;
      style: {
        type: string;
        color: string;
        opacity: number;
        width: number;
        padding: number;
        seed: number;
      };
      strokes: Array<
        | { kind: 'polyline'; points: [number, number][] }
        | { kind: 'rect'; x: number; y: number; width: number; height: number }
      >;
    }[];
    needs_review?: unknown;
  };
};

export type AudioMixConfig = {
  sfx_enabled?: boolean;
  sfx_volume?: number;
  scratch_sfx_asset?: string;
  pen_sfx_asset?: string;
  bgm_enabled?: boolean;
  bgm_volume?: number;
  bgm_duck_volume?: number;
  bgm_asset?: string;
  scratch_pen_enabled?: boolean;
  transition_type?: 'crossfade' | 'none';
  transition_sec?: number;
};

export type ArticleVideoProps = {
  fps?: number;
  width?: number;
  height?: number;
  total_duration_sec: number;
  total_duration_frames?: number;
  subtitle_style?: SubtitleStyle;
  audio_mix?: AudioMixConfig;
  slides: Slide[];
};

export type SubtitleStyle = {
  enabled?: boolean;
  font_key?: string;
  font_family?: string;
  font_size?: number;
  font_weight?: number;
  bottom?: number;
  horizontal_margin?: number;
  color?: string;
  // 方案 B：TikTok 式整页分页 + 逐字高亮
  highlight_color?: string;
  paging_window_ms?: number;
  token_highlight?: boolean;
  max_lines?: number;
  line_height?: number;
};

const SUBTITLE_GAP_HOLD_SEC = 0.35;

const hasReadableSubtitleText = (text: string): boolean => /[0-9A-Za-z\u3400-\u9fff]/.test(text);

// ============================================================================
// 方案 B：TikTok 式整页分页 + 逐字高亮
//
// 这里自研了一个与 @remotion/captions.createTikTokStyleCaptions 等价的实现，
// 对中文做了优化（官方实现依赖前导空格检测句子边界，中文不友好）。
//
// 数据流：
//   audio_timeline.segments[]（句子级）
//     ↓ buildCaptionPages
//   CaptionPage[]（每页含完整文本 + tokens[] 时间戳）
//     ↓ pageAtTime / highlightedTokenCount
//   当前帧应显示的 page 与高亮 token 数
//
// 同一句子的所有 token 永远在同一页，从根本上避免"句子中途被切断"。
// ============================================================================

type CaptionToken = {
  text: string;
  fromMs: number;
  toMs: number;
  estimated?: boolean;
};

type CaptionPage = {
  text: string;
  startMs: number;
  durationMs: number;
  tokens: CaptionToken[];
};

// 句子级 segment → 字级 token
// - 中文按字切（每字一 token）
// - 拉丁/数字按词切
// - 标点单独成 token，权重 0（不占时间）
// - 空白单独成 token，权重 0
const splitSentenceToTokens = (
  text: string,
  startMs: number,
  endMs: number,
): CaptionToken[] => {
  const durationMs = Math.max(0, endMs - startMs);
  const pieces = text.match(/[\u4e00-\u9fff]|[+\-−]?\d+(?:[.,:：/\-]\d+)*(?:[%％‰℃]|万元|亿元|厘米|毫米|千米|kg|cm|mm|km|°C|(?![A-Za-z0-9]))|[A-Za-z0-9]+|\s+|[^\s\u4e00-\u9fffA-Za-z0-9]/g) || [text];
  // 权重：CJK=1，拉丁词=字母数，标点=0.3（让标点有微小时长以稳定显示），空白=0
  const weights = pieces.map((piece) => {
    if (/\s/.test(piece)) return 0;
    if (/[\u4e00-\u9fff]/.test(piece)) return 1;
    if (/[A-Za-z0-9]/.test(piece)) return piece.length;
    return 0.3;
  });
  const total = weights.reduce((a, b) => a + b, 0);
  if (total <= 0) {
    // 整句无可见字符时，全部时间挂在第一个 piece 上
    return pieces.map((piece) => ({text: piece, fromMs: startMs, toMs: endMs}));
  }
  let cursor = startMs;
  return pieces.map((piece, i) => {
    const dur = (durationMs * weights[i]) / total;
    const token: CaptionToken = {
      text: piece,
      estimated: true,
      fromMs: cursor,
      toMs: cursor + dur,
    };
    cursor += dur;
    return token;
  });
};

const subtitleTextUnits = (text: string): number => Array.from(text).reduce((total, character) => {
  if (/\s/.test(character)) return total + 0.35;
  if (/[MWmw]/.test(character)) return total + 1;
  if (/[A-Z]/.test(character)) return total + 0.8;
  if (/[a-z0-9]/.test(character)) return total + 0.62;
  return total + 1;
}, 0);

const segmentToTokens = (segment: TimelineSegment): CaptionToken[] => {
  if (Array.isArray(segment.words) && segment.words.length > 0) {
    const measured: CaptionToken[] = [];
    for (const w of segment.words) {
      if (!w || typeof w.text !== 'string' || !w.text) continue;
      const fromMs = Number(w.start) * 1000;
      const toMs = Number(w.end) * 1000;
      if (!Number.isFinite(fromMs) || !Number.isFinite(toMs)) continue;
      measured.push({text: w.text, fromMs, toMs: Math.max(fromMs, toMs)});
    }
    if (measured.length > 0) {
      // Word providers may report every digit and separator separately.
      const text = measured.map((token) => token.text).join('');
      const insideNumber = new Set<number>();
      for (const match of text.matchAll(/[+\-−]?\d+(?:[.,:：/\-]\d+)*(?:[%％‰℃]|万元|亿元|厘米|毫米|千米|kg|cm|mm|km|°C)?/g)) {
        const start = match.index ?? 0;
        for (let i = 1; i < match[0].length; i++) insideNumber.add(start + i);
      }
      const grouped: CaptionToken[] = [];
      let offset = 0;
      for (const token of measured) {
        const last = grouped[grouped.length - 1];
        if (last && insideNumber.has(offset)) {
          last.text += token.text;
          last.toMs = Math.max(last.toMs, token.toMs);
        } else {
          grouped.push({...token});
        }
        offset += token.text.length;
      }
      return grouped;
    }
  }
  return splitSentenceToTokens(segment.text, segment.start * 1000, segment.end * 1000);
};

const splitSegmentForCapacity = (
  segment: TimelineSegment,
  maxTextUnits: number,
): TimelineSegment[] => {
  if (subtitleTextUnits(segment.text) <= maxTextUnits) return [segment];
  const tokens = segmentToTokens(segment).flatMap((token) => {
    const units = subtitleTextUnits(token.text);
    if (units <= maxTextUnits) return [token];
    const chars = Array.from(token.text);
    const duration = token.toMs - token.fromMs;
    return chars.map((text, index) => ({
      ...token, text,
      fromMs: token.fromMs + duration * index / chars.length,
      toMs: token.fromMs + duration * (index + 1) / chars.length,
    }));
  });
  const chunks: TimelineSegment[] = [];
  let chunkTokens: CaptionToken[] = [];
  let chunkUnits = 0;
  const flush = () => {
    if (chunkTokens.length === 0) return;
    chunks.push({
      id: `${segment.id}_page_${chunks.length + 1}`,
      boundary_before: chunks.length === 0 ? segment.boundary_before : undefined,
      start: chunkTokens[0].fromMs / 1000,
      end: chunkTokens[chunkTokens.length - 1].toMs / 1000,
      text: chunkTokens.map((token) => token.text).join(''),
      words: Array.isArray(segment.words) && segment.words.length > 0
        ? chunkTokens.map((token) => ({
            text: token.text,
            start: token.fromMs / 1000,
            end: token.toMs / 1000,
          }))
        : undefined,
    });
    chunkTokens = [];
    chunkUnits = 0;
  };
  let remaining = tokens.reduce((sum, t) => sum + subtitleTextUnits(t.text), 0);
  tokens.forEach((token) => {
    const units = subtitleTextUnits(token.text);
    if (chunkTokens.length > 0 && chunkUnits + units > maxTextUnits) {
      // Move whole tokens to a short final page, keeping their timestamps.
      let split = chunkTokens.length;
      if (remaining <= 3 && maxTextUnits >= 8) {
        let left = chunkUnits;
        let best = Infinity;
        for (let i = split - 1; i > 0; i--) {
          left -= subtitleTextUnits(chunkTokens[i].text);
          const right = chunkUnits + remaining - left;
          if (right > maxTextUnits || left < 3) break;
          if (right < 3 || /^[，。！？；：、,.!?]/.test(chunkTokens[i].text)) continue;
          const natural = /[，。！？；：、,\s]$/.test(chunkTokens[i - 1].text);
          const cost = Math.abs(left - right) - (natural ? 4 : 0);
          if (cost < best) {split = i; best = cost;}
        }
      }
      const moved = chunkTokens.splice(split);
      flush();
      chunkTokens = moved;
      chunkUnits = subtitleTextUnits(moved.map((t) => t.text).join(''));
    }
    remaining -= units;
    chunkTokens.push(token);
    chunkUnits += units;
  });
  flush();
  return chunks;
};

// 把句子级 segments 转成分页 CaptionPage[]
// 按可用空间、持续时间和句间间隔分页；超长单句按 token 时间比例安全拆页。
const buildCaptionPages = (
  segments: TimelineSegment[],
  pagingWindowMs: number,
  tokenize: boolean,
  maxTextUnits = 72,
  maxPageDurationMs = 6500,
): CaptionPage[] => {
  const readable = segments
    .filter((segment) => hasReadableSubtitleText(segment.text || ''))
    .flatMap((segment) => splitSegmentForCapacity(segment, maxTextUnits));
  if (readable.length === 0) return [];

  const pages: CaptionPage[] = [];
  let currentTokens: CaptionToken[] = [];
  let currentStartMs = 0;
  let currentEndMs = 0;
  let currentText = '';

  const flush = () => {
    if (currentTokens.length === 0) return;
    pages.push({
      text: currentText,
      startMs: currentStartMs,
      durationMs: currentEndMs - currentStartMs,
      tokens: currentTokens,
    });
    currentTokens = [];
    currentText = '';
    currentEndMs = 0;
  };

  readable.forEach((segment, index) => {
    const segStartMs = segment.start * 1000;
    const segEndMs = segment.end * 1000;
    const gapMs = currentTokens.length > 0 ? segStartMs - currentEndMs : 0;
    const needsLatinSpace = /[A-Za-z0-9]$/.test(currentText) && /^[A-Za-z0-9]/.test(segment.text);
    const needsClausePauseSpace = currentTokens.length > 0 && gapMs >= 60 && !/[，。！？；：、\s]$/.test(currentText);
    const separator = segment.boundary_before || (needsLatinSpace || needsClausePauseSpace ? ' ' : '');
    const combinedText = `${currentText}${separator}${segment.text}`;
    const shouldStartNewPage = currentTokens.length > 0 && (
      segStartMs - currentEndMs > pagingWindowMs
      || subtitleTextUnits(combinedText) > maxTextUnits
      || segEndMs - currentStartMs > maxPageDurationMs
    );
    if (shouldStartNewPage) {
      flush();
    }
    if (currentTokens.length === 0) {
      currentStartMs = segStartMs;
    }
    const currentSeparator = currentTokens.length ? separator : '';
    if (currentSeparator) {
      currentTokens.push({text: currentSeparator, fromMs: segStartMs, toMs: segStartMs});
    }
    if (tokenize) {
      const tokens = segmentToTokens(segment);
      currentTokens.push(...tokens);
    } else {
      // 不切 token：整句作为一个 token
      currentTokens.push({text: segment.text, fromMs: segStartMs, toMs: segEndMs});
    }
    currentText += `${currentSeparator}${segment.text}`;
    currentEndMs = Math.max(currentEndMs, segEndMs);
    if (index === readable.length - 1) {
      flush();
    }
  });

  return pages;
};

// 找当前时间所在的 page（找不到时回退到上一个，gap ≤ 350ms 内仍显示）
const pageAtTime = (pages: CaptionPage[], audioSeconds: number): CaptionPage | undefined => {
  if (audioSeconds < 0 || pages.length === 0) return undefined;
  const ms = audioSeconds * 1000;
  let previous: CaptionPage | undefined;
  for (const page of pages) {
    if (ms >= page.startMs && ms < page.startMs + page.durationMs) {
      return page;
    }
    if (page.startMs + page.durationMs <= ms) {
      previous = page;
      continue;
    }
    if (page.startMs > ms) {
      return previous && ms - (previous.startMs + previous.durationMs) <= SUBTITLE_GAP_HOLD_SEC * 1000
        ? previous
        : undefined;
    }
  }
  return previous && ms - (previous.startMs + previous.durationMs) <= SUBTITLE_GAP_HOLD_SEC * 1000
    ? previous
    : undefined;
};

// 计算当前 page 应高亮的 token 数量（已朗读的 token）
const highlightedTokenCount = (page: CaptionPage, audioSeconds: number): number => {
  const ms = audioSeconds * 1000;
  let count = 0;
  for (const token of page.tokens) {
    if (ms >= token.toMs - 1) {
      // token 已读完
      count++;
    } else if (ms >= token.fromMs) {
      // token 正在读：算作高亮（让用户看到正在朗读的词进入高亮状态）
      count++;
      break;
    } else {
      break;
    }
  }
  return count;
};

// 旧逻辑保留作为 fallback（无 segments 时使用）
const subtitleAtTime = (segments: TimelineSegment[], audioSeconds: number): TimelineSegment | undefined => {
  if (audioSeconds < 0) {
    return undefined;
  }
  const readable = segments.filter((segment) => hasReadableSubtitleText(segment.text || ''));
  let previous: TimelineSegment | undefined;
  for (const segment of readable) {
    if (audioSeconds >= segment.start && audioSeconds < segment.end) {
      return segment;
    }
    if (segment.end <= audioSeconds) {
      previous = segment;
      continue;
    }
    if (segment.start > audioSeconds) {
      return previous && audioSeconds - previous.end <= SUBTITLE_GAP_HOLD_SEC ? previous : undefined;
    }
  }
  return previous && audioSeconds - previous.end <= SUBTITLE_GAP_HOLD_SEC ? previous : undefined;
};

const subtitleFontFamily = (fontKey?: string, configuredFamily?: string, fontWeight?: number): string => {
  const key = fontKey || 'noto_sans_sc';
  const configured = configuredFamily ? `"${configuredFamily}", ` : '';
  const sansFallback = '"Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", Arial, sans-serif';
  const serifFallback = '"Noto Serif CJK SC", SimSun, "Songti SC", serif';
  const handwrittenFallback = '"Microsoft YaHei", KaiTi, cursive';
  const families: Record<string, string> = {
    noto_sans_sc: `${configured}${sansFallback}`,
    noto_serif_sc: `${configured}"Noto Serif SC", ${serifFallback}`,
    ma_shan_zheng: `${configured}"Ma Shan Zheng", ${handwrittenFallback}`,
    zcool_xiaowei: `${configured}"ZCOOL XiaoWei", ${serifFallback}`,
    zcool_qingke: `${configured}"ZCOOL QingKe HuangYou", ${sansFallback}`,
    zcool_kuaile: `${configured}"ZCOOL KuaiLe", ${sansFallback}`,
    long_cang: `${configured}"Long Cang", ${handwrittenFallback}`,
    liu_jian_mao_cao: `${configured}"Liu Jian Mao Cao", ${handwrittenFallback}`,
    zhi_mang_xing: `${configured}"Zhi Mang Xing", ${handwrittenFallback}`,
    lxgw_marker_gothic: `${configured}"LXGW Marker Gothic", ${sansFallback}`,
    lxgw_wenkai_tc: `${configured}"LXGW WenKai TC", "Microsoft JhengHei", ${sansFallback}`,
    lxgw_wenkai: `${configured}"LXGW WenKai", KaiTi, ${sansFallback}`,
    noto_sans_tc: `${configured}"Noto Sans TC", "Microsoft JhengHei", ${sansFallback}`,
    noto_serif_tc: `${configured}"Noto Serif TC", MingLiU, serif`,
  };
  return families[key] || `${configured}${sansFallback}`;
};

const toAssetSrc = (value?: string): string | undefined => {
  if (!value) {
    return undefined;
  }
  const normalized = value.replace(/\\/g, '/');
  if (normalized.startsWith('file:///') || normalized.startsWith('http://') || normalized.startsWith('https://')) {
    return normalized;
  }
  if (/^[A-Za-z]:\//.test(normalized)) {
    return `file:///${normalized}`;
  }
  return staticFile(normalized);
};

const getEvents = (events: AnimationEvent[] | undefined, id: string): AnimationEvent[] => {
  return (events ?? []).filter((event) => event.target === id).sort((a, b) => a.at - b.at);
};

const eventProgress = (frame: number, fps: number, event: AnimationEvent): number => {
  const start = event.at * fps;
  const duration = Math.max(1, event.duration * fps);
  return interpolate(frame, [start, start + duration], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
};

const numericParam = (event: AnimationEvent, key: string, fallback: number): number => {
  const value = event.params?.[key];
  return typeof value === 'number' ? value : fallback;
};

const maskGradient = (angle: number, progress: number, feather: number): string => {
  const sweep = -35 + progress * 170;
  return `linear-gradient(${angle}deg, transparent ${sweep - feather}%, transparent ${sweep}%, black ${sweep + feather}%)`;
};

const revealMaskGradient = (angle: number, progress: number, feather: number): string => {
  const sweep = -feather + progress * (100 + feather * 2);
  return `linear-gradient(${angle}deg, black ${sweep - feather}%, black ${sweep}%, transparent ${sweep + feather}%)`;
};

type DiagonalBrushGeometry = {
  pathD: string;
  points: Array<[number, number]>;
  segLengths: number[];
  totalLength: number;
  strokeWidth: number;
};

// Build a 45-degree diagonal zig-zag brush path strictly covering [0..w, 0..h].
// Each pass lies on a 45-degree line (x + y = d), alternating down-left and up-right
// so the brush only sweeps across the element's tight bounding box—never the whole slide.
const buildDiagonalBrushPath = (w: number, h: number): DiagonalBrushGeometry => {
  const safeW = Math.max(16, w);
  const safeH = Math.max(16, h);
  const span = safeW + safeH;
  // 3 calm, wide 45-deg diagonal sweeps (down-left, up-right, down-left) so the
  // chunky marker stays clearly readable to the human eye instead of flickering.
  const numPasses = 3;
  const strokeWidth = Math.ceil((span / numPasses) * 0.94);
  const capPad = strokeWidth * 0.26;
  const pts: Array<[number, number]> = [];

  for (let i = 0; i < numPasses; i++) {
    const frac = (i + 0.5) / numPasses;
    const d = frac * span;
    // Intersection of 45-deg line x + y = d with [0..safeW] x [0..safeH]
    const ax = Math.min(safeW, d);
    const ay = Math.max(0, d - safeW);
    const bx = Math.max(0, d - safeH);
    const by = Math.min(safeH, d);
    // Extend slightly along the 45-deg direction (-1/sqrt2, +1/sqrt2) to cover corners cleanly
    const ext = capPad * 0.7071;
    const pTopRight: [number, number] = [ax + ext, ay - ext];
    const pBotLeft: [number, number] = [bx - ext, by + ext];
    if (i % 2 === 0) {
      pts.push(pTopRight, pBotLeft);
    } else {
      pts.push(pBotLeft, pTopRight);
    }
  }

  const segLengths: number[] = [];
  let totalLength = 0;
  for (let i = 1; i < pts.length; i++) {
    const dx = pts[i][0] - pts[i - 1][0];
    const dy = pts[i][1] - pts[i - 1][1];
    const len = Math.hypot(dx, dy);
    segLengths.push(len);
    totalLength += len;
  }

  const pathD = pts
    .map(([x, y], idx) => `${idx === 0 ? 'M' : 'L'} ${x.toFixed(1)} ${y.toFixed(1)}`)
    .join(' ');

  return {
    pathD,
    points: pts,
    segLengths,
    totalLength: Math.max(1, totalLength),
    strokeWidth,
  };
};

const samplePolylineAtProgress = (
  geom: DiagonalBrushGeometry,
  progress: number,
): {x: number; y: number; dx: number; dy: number} => {
  const clamped = Math.max(0, Math.min(1, progress));
  let dist = clamped * geom.totalLength;
  for (let i = 0; i < geom.segLengths.length; i++) {
    const segLen = geom.segLengths[i];
    if (dist <= segLen || i === geom.segLengths.length - 1) {
      const t = segLen > 0 ? Math.max(0, Math.min(1, dist / segLen)) : 0;
      const [x0, y0] = geom.points[i];
      const [x1, y1] = geom.points[i + 1];
      return {
        x: x0 + (x1 - x0) * t,
        y: y0 + (y1 - y0) * t,
        dx: x1 - x0,
        dy: y1 - y0,
      };
    }
    dist -= segLen;
  }
  const last = geom.points[geom.points.length - 1] ?? [0, 0];
  return {x: last[0], y: last[1], dx: -1, dy: 1};
};

const scratchProgressEased = (progress: number): number => {
  if (progress <= 0) return 0;
  if (progress >= 1) return 1;
  // Steady linear hand speed so the marker never accelerates into a mid-frame blur
  return progress;
};

const ScratchPenTip: React.FC<{
  layer: SceneLayer;
  events?: AnimationEvent[];
}> = ({layer, events}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const geom = React.useMemo(
    () => buildDiagonalBrushPath(layer.box.w, layer.box.h),
    [layer.box.w, layer.box.h],
  );
  const scratchEvent = getEvents(events, layer.id).find((event) => event.action === 'scratch_reveal');
  if (!scratchEvent) {
    return null;
  }
  const rawProgress = eventProgress(frame, fps, scratchEvent);
  if (rawProgress <= 0.01 || rawProgress >= 0.99) {
    return null;
  }
  const progress = scratchProgressEased(rawProgress);
  const sample = samplePolylineAtProgress(geom, progress);
  // Clamp pen tip softly near the element bounds so it never drifts off-canvas
  const tipX = layer.box.x + Math.max(-16, Math.min(layer.box.w + 16, sample.x));
  const tipY = layer.box.y + Math.max(-16, Math.min(layer.box.h + 16, sample.y));

  const fadeOpacity = Math.min(
    1,
    rawProgress < 0.07 ? rawProgress / 0.07 : 1,
    rawProgress > 0.91 ? (0.99 - rawProgress) / 0.08 : 1,
  );
  // Subtle natural wrist tilt depending on whether sweeping down-left or up-right
  const goingDownLeft = sample.dx < 0;
  const wristTilt = goingDownLeft ? -6 : 6;
  const liftOffset = rawProgress > 0.91 ? ((rawProgress - 0.91) / 0.08) * -18 : 0;

  return (
    <div
      style={{
        position: 'absolute',
        left: tipX,
        top: tipY,
        width: 136,
        height: 136,
        // Anchor chisel felt tip at SVG coordinate (12, 124) directly on (tipX, tipY)
        transform: `translate(-12px, ${(-124 + liftOffset).toFixed(1)}px) rotate(${wristTilt}deg)`,
        transformOrigin: '12px 124px',
        opacity: Math.max(0, Math.min(1, fadeOpacity)),
        zIndex: 9500,
        pointerEvents: 'none',
        filter: 'drop-shadow(0 6px 10px rgba(30, 41, 59, 0.22))',
      }}
    >
      {/* Hand-drawn chunky marker / highlighter pen matching whiteboard illustration style */}
      <svg width="136" height="136" viewBox="0 0 136 136" fill="none">
        {/* Soft translucent highlighter touch glow right under the chisel tip */}
        <ellipse cx="14" cy="123" rx="14" ry="8" transform="rotate(-45 14 123)" fill="rgba(253, 224, 71, 0.55)" />
        {/* Chisel felt nib */}
        <path
          d="M9 127 L17 109 L27 119 L14 128 Z"
          fill="#F59E0B"
          stroke="#1E293B"
          strokeWidth="3.2"
          strokeLinejoin="round"
        />
        {/* Tapered neck */}
        <path
          d="M17 109 L30 91 L45 106 L27 119 Z"
          fill="#FFF7ED"
          stroke="#1E293B"
          strokeWidth="3.2"
          strokeLinejoin="round"
        />
        {/* Accent collar ring */}
        <path
          d="M30 91 L38 81 L55 98 L45 106 Z"
          fill="#F46A38"
          stroke="#1E293B"
          strokeWidth="3.2"
          strokeLinejoin="round"
        />
        {/* Chunky rounded marker barrel */}
        <path
          d="M38 81 L94 25 C101 18 112 18 118 24 C124 30 124 41 117 48 L55 98 Z"
          fill="#FFFBF5"
          stroke="#1E293B"
          strokeWidth="3.5"
          strokeLinejoin="round"
        />
        {/* Warm orange stripe band on barrel */}
        <path
          d="M52 74 L92 34 L103 45 L63 85 Z"
          fill="#F46A38"
          stroke="#1E293B"
          strokeWidth="2.8"
          strokeLinejoin="round"
        />
        {/* End cap */}
        <path
          d="M98 21 C104 16 113 17 118 22 C123 27 124 36 119 42 L111 49 L91 29 Z"
          fill="#F46A38"
          stroke="#1E293B"
          strokeWidth="3.2"
          strokeLinejoin="round"
        />
        {/* Hand-drawn highlight line along barrel */}
        <path d="M58 68 L90 36" stroke="rgba(255,255,255,0.7)" strokeWidth="3" strokeLinecap="round" />
      </svg>
    </div>
  );
};

const computeDuckedBgmVolume = (
  frame: number,
  fps: number,
  speechIntervals: Array<[number, number]>,
  normalVolume: number,
  duckVolume: number,
): number => {
  const t = frame / fps;
  const rampSec = 0.25;
  let duckFactor = 0;
  for (const [start, end] of speechIntervals) {
    if (t >= start && t <= end) {
      duckFactor = 1;
      break;
    }
    if (t >= start - rampSec && t < start) {
      duckFactor = Math.max(duckFactor, (t - (start - rampSec)) / rampSec);
    } else if (t > end && t <= end + rampSec) {
      duckFactor = Math.max(duckFactor, (end + rampSec - t) / rampSec);
    }
  }
  return normalVolume + (duckVolume - normalVolume) * duckFactor;
};

const revealStyle = (
  frame: number,
  fps: number,
  events: AnimationEvent[],
  base: React.CSSProperties
): React.CSSProperties => {
  const revealEvent = events.find((event) =>
    [
      'cover_fade_out',
      'cover_wipe_left_to_right',
      'cover_wipe_right_to_left',
      'cover_wipe_top_to_bottom',
      'cover_wipe_bottom_to_top',
      'fog_diagonal_erase',
      'wipe_left_to_right',
      'wipe_right_to_left',
      'wipe_top_to_bottom',
      'wipe_bottom_to_top',
      'scratch_reveal',
      'brush_wipe_left_to_right',
    ].includes(event.action)
  );
  if (!revealEvent) {
    return base;
  }

  const progress = eventProgress(frame, fps, revealEvent);
  if (revealEvent.action === 'cover_fade_out') {
    return {...base, opacity: 1 - progress};
  }

  if (revealEvent.action === 'cover_wipe_left_to_right') {
    return {
      ...base,
      clipPath: `inset(0 0 0 ${progress * 100}%)`,
    };
  }

  if (revealEvent.action === 'cover_wipe_right_to_left') {
    return {
      ...base,
      clipPath: `inset(0 ${progress * 100}% 0 0)`,
    };
  }

  if (revealEvent.action === 'cover_wipe_top_to_bottom') {
    return {
      ...base,
      clipPath: `inset(${progress * 100}% 0 0 0)`,
    };
  }

  if (revealEvent.action === 'cover_wipe_bottom_to_top') {
    return {
      ...base,
      clipPath: `inset(0 0 ${progress * 100}% 0)`,
    };
  }

  if (revealEvent.action === 'wipe_left_to_right') {
    return {
      ...base,
      clipPath: `inset(0 ${100 - progress * 100}% 0 0)`,
    };
  }

  if (revealEvent.action === 'wipe_right_to_left') {
    return {
      ...base,
      clipPath: `inset(0 0 0 ${100 - progress * 100}%)`,
    };
  }

  if (revealEvent.action === 'wipe_top_to_bottom') {
    return {
      ...base,
      clipPath: `inset(0 0 ${100 - progress * 100}% 0)`,
    };
  }

  if (revealEvent.action === 'wipe_bottom_to_top') {
    return {
      ...base,
      clipPath: `inset(${100 - progress * 100}% 0 0 0)`,
    };
  }

  const feather = numericParam(revealEvent, 'feather', 16);
  const isContentReveal =
    revealEvent.action === 'scratch_reveal' || revealEvent.action === 'brush_wipe_left_to_right';
  if (isContentReveal) {
    if (progress <= 0) {
      return {...base, opacity: 0};
    }
    if (progress >= 1) {
      return base;
    }
    const angle =
      revealEvent.action === 'brush_wipe_left_to_right'
        ? 90
        : numericParam(revealEvent, 'angle', 100);
    const effectiveProgress =
      revealEvent.action === 'scratch_reveal' ? scratchProgressEased(progress) : progress;
    const maskImage = revealMaskGradient(angle, effectiveProgress, feather);
    return {
      ...base,
      WebkitMaskImage: maskImage,
      maskImage,
    } as React.CSSProperties;
  }
  const angle = numericParam(revealEvent, 'angle', 135);
  const maskImage = maskGradient(angle, progress, feather);
  return {
    ...base,
    WebkitMaskImage: maskImage,
    maskImage,
  } as React.CSSProperties;
};

const animatedStyle = (
  frame: number,
  fps: number,
  events: AnimationEvent[],
  base: React.CSSProperties
): React.CSSProperties => {
  if (events.length === 0) {
    return base;
  }

  let style: React.CSSProperties = revealStyle(frame, fps, events, base);
  const entryEvent = events.find((event) =>
    [
      'fade_in',
      'fade_up',
      'soft_zoom_in',
      'slide_in_left',
      'crop_fade_up',
      'crop_slide_in_left',
      'crop_soft_zoom_in',
      'sticker_pop',
      'stamp_in',
      'paper_drop',
    ].includes(event.action)
  );

  if (entryEvent) {
    const start = entryEvent.at * fps;
    const progress = eventProgress(frame, fps, entryEvent);
    const springProgress = spring({
      frame: Math.max(0, frame - start),
      fps,
      config: {damping: 18, stiffness: 110, mass: 0.8},
    });

    if (entryEvent.action === 'crop_fade_up') {
      const eased = 1 - Math.pow(1 - progress, 3);
      style = {
        ...style,
        opacity: eased,
        transform: progress >= 1 ? undefined : `translateY(${((1 - eased) * 10).toFixed(2)}px)`,
      };
    } else if (entryEvent.action === 'fade_up') {
      style = {...style, opacity: progress, transform: `translateY(${(1 - springProgress) * 24}px)`};
    } else if (entryEvent.action === 'slide_in_left' || entryEvent.action === 'crop_slide_in_left') {
      style = {...style, opacity: progress, transform: `translateX(${(1 - springProgress) * -28}px)`};
    } else if (entryEvent.action === 'soft_zoom_in' || entryEvent.action === 'crop_soft_zoom_in') {
      style = {...style, opacity: progress, transform: `scale(${0.97 + springProgress * 0.03})`};
    } else if (entryEvent.action === 'sticker_pop') {
      const rotation = numericParam(entryEvent, 'rotation', -4);
      const settleRem = Math.max(0, 1 - springProgress);
      style = {
        ...style,
        opacity: progress,
        transformOrigin: '50% 50%',
        transform: `scale(${0.72 + springProgress * 0.28}) rotate(${rotation * settleRem}deg)`,
        ...(settleRem > 0.01
          ? {filter: `drop-shadow(0 ${10 * settleRem}px ${14 * settleRem}px rgba(0,0,0,0.22))`}
          : {}),
      };
    } else if (entryEvent.action === 'stamp_in') {
      const rotation = numericParam(entryEvent, 'rotation', 2);
      style = {
        ...style,
        opacity: progress,
        transformOrigin: '50% 50%',
        transform: `scale(${1.55 - springProgress * 0.55}) rotate(${rotation * (1 - springProgress)}deg)`,
      };
    } else if (entryEvent.action === 'paper_drop') {
      const rotation = numericParam(entryEvent, 'rotation', -3);
      const settleRem = Math.max(0, 1 - springProgress);
      style = {
        ...style,
        opacity: progress,
        transformOrigin: '50% 20%',
        transform: `translateY(${settleRem * -48}px) rotate(${rotation * settleRem}deg)`,
        ...(settleRem > 0.01
          ? {filter: `drop-shadow(0 ${8 * settleRem}px ${12 * settleRem}px rgba(0,0,0,0.18))`}
          : {}),
      };
    } else {
      style = {...style, opacity: progress};
    }
  }

  const highlightEvents = events.filter((event) => event.action === 'highlight');
  if (highlightEvents.length === 0) {
    return style;
  }

  const glow = Math.max(
    ...highlightEvents.map((event) => {
      const start = event.at * fps;
      const duration = Math.max(1, event.duration * fps);
      return interpolate(frame, [start, start + duration * 0.5, start + duration], [0, 1, 0], {
        extrapolateLeft: 'clamp',
        extrapolateRight: 'clamp',
      });
    })
  );
  if (glow <= 0.01) {
    return style;
  }
  return {
    ...style,
    filter: `drop-shadow(0 0 ${18 * glow}px rgba(249,214,92,${0.38 * glow}))`,
  };
};

const LayerView: React.FC<{
  layer: SceneLayer;
  events?: AnimationEvent[];
  scratchPenEnabled?: boolean;
}> = ({layer, events, scratchPenEnabled = false}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const layerEvents = getEvents(events, layer.id);
  const scratchEvent = scratchPenEnabled
    ? layerEvents.find((event) => event.action === 'scratch_reveal')
    : undefined;
  const brushGeom = React.useMemo(
    () => (scratchEvent ? buildDiagonalBrushPath(layer.box.w, layer.box.h) : null),
    [scratchEvent, layer.box.w, layer.box.h],
  );

  const base: React.CSSProperties = {
    position: 'absolute',
    left: layer.box.x,
    top: layer.box.y,
    width: layer.box.w,
    height: layer.box.h,
    zIndex: layer.z_index,
    overflow: 'hidden',
  };

  if (scratchEvent && brushGeom) {
    const rawProgress = eventProgress(frame, fps, scratchEvent);
    if (rawProgress <= 0) {
      return null;
    }
    if (rawProgress < 1) {
      const progress = scratchProgressEased(rawProgress);
      const safeId = layer.id.replace(/[^a-zA-Z0-9_-]/g, '_');
      const maskId = `scratch_mask_${safeId}`;
      const roughId = `scratch_rough_${safeId}`;
      const dashOffset = brushGeom.totalLength * (1 - progress);
      return (
        <div style={base}>
          <svg
            width={layer.box.w}
            height={layer.box.h}
            style={{position: 'absolute', left: 0, top: 0, pointerEvents: 'none'}}
          >
            <defs>
              <filter id={roughId} x="-15%" y="-15%" width="130%" height="130%">
                <feTurbulence
                  type="fractalNoise"
                  baseFrequency="0.032"
                  numOctaves="3"
                  seed="7"
                  result="noise"
                />
                <feDisplacementMap
                  in="SourceGraphic"
                  in2="noise"
                  scale="16"
                  xChannelSelector="R"
                  yChannelSelector="G"
                />
              </filter>
              <mask
                id={maskId}
                maskUnits="userSpaceOnUse"
                x="0"
                y="0"
                width={layer.box.w}
                height={layer.box.h}
              >
                <rect x="0" y="0" width={layer.box.w} height={layer.box.h} fill="black" />
                <path
                  d={brushGeom.pathD}
                  fill="none"
                  stroke="white"
                  strokeWidth={brushGeom.strokeWidth}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeDasharray={brushGeom.totalLength}
                  strokeDashoffset={dashOffset}
                  filter={`url(#${roughId})`}
                />
              </mask>
            </defs>
          </svg>
          <div
            style={{
              width: layer.box.w,
              height: layer.box.h,
              WebkitMaskImage: `url(#${maskId})`,
              maskImage: `url(#${maskId})`,
              WebkitMaskRepeat: 'no-repeat',
              maskRepeat: 'no-repeat',
            }}
          >
            <Img
              src={toAssetSrc(layer.asset) ?? ''}
              style={{
                width: layer.box.w,
                height: layer.box.h,
                objectFit: 'contain',
              }}
            />
          </div>
        </div>
      );
    }
    // Completed scratch_reveal (progress >= 1): render clean unmasked layer
    return (
      <Img
        src={toAssetSrc(layer.asset) ?? ''}
        style={{
          ...base,
          objectFit: 'contain',
        }}
      />
    );
  }

  // Without a pen tip, revealStyle still controls when the layer becomes visible.
  const style = animatedStyle(frame, fps, layerEvents, base);

  return (
    <Img
      src={toAssetSrc(layer.asset) ?? ''}
      style={{
        ...style,
        width: layer.box.w,
        height: layer.box.h,
        objectFit: 'contain',
      }}
    />
  );
};

const SubtitleView: React.FC<{
  page: CaptionPage;
  highlightCount: number;
  subtitleStyle?: SubtitleStyle;
  fontFamily: string;
}> = ({page, highlightCount, subtitleStyle, fontFamily}) => {
  const baseColor = subtitleStyle?.color ?? '#000000';
  const highlightColor = subtitleStyle?.highlight_color ?? '#000000';
  const fontSize = subtitleStyle?.font_size ?? 40;
  const baseFontWeight = subtitleStyle?.font_weight ?? 400;
  const maxLines = subtitleStyle?.max_lines ?? 1;
  const lineHeight = subtitleStyle?.line_height ?? 1.4;
  const horizontalMargin = subtitleStyle?.horizontal_margin ?? 110;
  const bottom = subtitleStyle?.bottom ?? 0;
  const enableHighlight = subtitleStyle?.token_highlight !== false;
  const highlightFontWeight = Math.min(700, baseFontWeight + 100);
  const sameHighlightColor = baseColor.trim().toLowerCase() === highlightColor.trim().toLowerCase();

  return (
    <div
      style={{
        position: 'absolute',
        left: horizontalMargin,
        right: horizontalMargin,
        bottom,
        zIndex: 10000,
        // 给 maxLines 行预留空间，避免内容居中导致位置抖动
        minHeight: Math.ceil(fontSize * lineHeight) * maxLines,
        display: 'block',
        justifyContent: 'center',
        boxSizing: 'border-box',
        padding: bottom === 0 ? '0 24px 14px' : '0 24px',
        color: baseColor,
        background: 'transparent',
        fontSize,
        fontWeight: baseFontWeight,
        lineHeight,
        textAlign: 'center',
        textShadow: '0 0 8px rgba(254, 253, 249, 0.92), 0 1px 2px rgba(254, 253, 249, 0.85)',
        // 分页器已按可用宽度和行数控量，这里不再裁切文字。
        whiteSpace: 'pre-wrap',
        wordBreak: maxLines > 1 ? 'normal' : 'keep-all',
        overflowWrap: 'normal',
        fontFamily,
        overflow: 'visible',
      }}
    >
      {page.tokens.map((token, i) => {
        const isHighlighted = enableHighlight && i < highlightCount;
        const tokenOpacity = !enableHighlight
          ? 1
          : isHighlighted
            ? 1
            : sameHighlightColor
              ? (token.estimated ? 0.75 : 0.38)
              : 0.72;
        return (
          <span
            key={i}
            style={{
              color: isHighlighted ? highlightColor : baseColor,
              fontWeight: isHighlighted ? highlightFontWeight : baseFontWeight,
              opacity: tokenOpacity,
            }}
          >
            {token.text}
          </span>
        );
      })}
    </div>
  );
};

const SlideView: React.FC<{
  slide: Slide;
  subtitleStyle?: SubtitleStyle;
  audioMix?: AudioMixConfig;
  slideIndex: number;
  totalSlides: number;
  baseDurationFrames: number;
  overlapInFrames: number;
  overlapOutFrames: number;
}> = ({slide, subtitleStyle, audioMix, slideIndex, totalSlides, baseDurationFrames, overlapInFrames, overlapOutFrames}) => {
  const segments = slide.audio_timeline?.segments ?? [];
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const seconds = frame / fps;
  const audioStartSec = slide.audio_timeline?.audio_start_sec ?? 0;
  const audioSeconds = seconds - audioStartSec;

  // True overlapping cross-dissolve: outgoing slide holds full opacity until
  // baseDurationFrames and fades out underneath the incoming slide, eliminating
  // the blank flash-to-white gap between consecutive slides.
  const isOutgoingTail = overlapOutFrames > 0 && frame >= baseDurationFrames;
  let slideOpacity = 1;
  if (slideIndex > 0 && overlapInFrames > 1 && frame < overlapInFrames) {
    slideOpacity = Math.min(
      slideOpacity,
      interpolate(frame, [0, overlapInFrames], [0, 1], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'}),
    );
  }
  // Subtle SFX events (only when explicitly enabled) & scratch-pen gate
  const sfxEnabled = audioMix?.sfx_enabled === true;
  const sfxVolume = audioMix?.sfx_volume ?? 0.22;
  const scratchPenEnabled = audioMix?.scratch_pen_enabled === true;
  const scratchSfxSrc = sfxEnabled && scratchPenEnabled ? toAssetSrc(audioMix?.scratch_sfx_asset) : undefined;
  const penSfxSrc = sfxEnabled ? toAssetSrc(audioMix?.pen_sfx_asset) : undefined;
  const scratchSfxEvents = React.useMemo(
    () =>
      (slide.animation_timeline?.events ?? []).filter(
        (ev) => ev.action === 'scratch_reveal' || ev.action === 'brush_wipe_left_to_right',
      ),
    [slide.animation_timeline?.events],
  );
  const penSfxEvents = React.useMemo(
    () => slide.annotation_timeline?.events ?? [],
    [slide.annotation_timeline?.events],
  );

  // 方案 B：用 page + token 高亮替代单 segment 显示
  const tokenize = subtitleStyle?.token_highlight !== false;
  const pagingWindowMs = subtitleStyle?.paging_window_ms ?? 1300;
  const subtitleFontSize = subtitleStyle?.font_size ?? 40;
  const subtitleMaxLines = subtitleStyle?.max_lines ?? 1;
  const subtitleHorizontalMargin = subtitleStyle?.horizontal_margin ?? 110;
  const {width: canvasWidth, height: canvasHeight} = useVideoConfig();
  const isPortraitCanvas = canvasHeight > canvasWidth;
  // Account for bold token-highlight width growth and narrow 9:16 portrait margins
  // so keep-all CJK lines never clip at the right edge.
  const subtitleSafePad = isPortraitCanvas ? 80 : 56;
  const subtitleCharWidthFactor = isPortraitCanvas ? 1.18 : 1.08;
  const subtitleTextCapacity = Math.max(
    1,
    Math.floor((canvasWidth - subtitleHorizontalMargin * 2 - subtitleSafePad) / (subtitleFontSize * subtitleCharWidthFactor)) * subtitleMaxLines,
  );
  const pages = React.useMemo(
    () => buildCaptionPages(segments, pagingWindowMs, tokenize, subtitleTextCapacity),
    [segments, pagingWindowMs, tokenize, subtitleTextCapacity],
  );
  const activePage = pageAtTime(pages, audioSeconds);
  const highlightCount = activePage ? highlightedTokenCount(activePage, audioSeconds) : 0;

  // Fallback：无 segments 或 buildCaptionPages 返回空时回到旧逻辑
  const fallbackSubtitle = pages.length === 0 ? subtitleAtTime(segments, audioSeconds) : undefined;

  const background = toAssetSrc(slide.scene.canvas.background_asset);
  const layers = slide.scene.layers ?? [];
  const subtitleFont = subtitleFontFamily(
    subtitleStyle?.font_key,
    subtitleStyle?.font_family,
    subtitleStyle?.font_weight,
  );
  const horizontalMargin = subtitleStyle?.horizontal_margin ?? 110;
  const fallbackColor = subtitleStyle?.color ?? '#000000';
  const fallbackFontSize = subtitleStyle?.font_size ?? 40;
  const fallbackFontWeight = subtitleStyle?.font_weight ?? 400;
  const fallbackLineHeight = subtitleStyle?.line_height ?? 1.4;
  const fallbackMaxLines = subtitleStyle?.max_lines ?? 1;
  const subtitlesEnabled = subtitleStyle?.enabled !== false;

  return (
    <AbsoluteFill style={{background: slide.scene.canvas.background || '#FEFDF9', opacity: slideOpacity}}>
      <AbsoluteFill>
        {background ? <Img src={background} style={{position: 'absolute', inset: 0, width: '100%', height: '100%', objectFit: 'cover'}} /> : null}
        {layers
          .slice()
          .sort((a, b) => a.z_index - b.z_index)
          .map((layer) => (
            <LayerView
              key={layer.id}
              layer={layer}
              events={slide.animation_timeline?.events}
              scratchPenEnabled={scratchPenEnabled}
            />
          ))}
        {scratchPenEnabled
          ? layers.map((layer) => (
              <ScratchPenTip key={`tip_${layer.id}`} layer={layer} events={slide.animation_timeline?.events} />
            ))
          : null}
        {/* 勾画标注层:背景与正文/Reveal 之上、数字人/字幕之下(交接 7.3) */}
        <AnnotationOverlay timeline={slide.annotation_timeline} />
      </AbsoluteFill>
      {subtitlesEnabled && !isOutgoingTail && activePage ? (
        <SubtitleView
          page={activePage}
          highlightCount={highlightCount}
          subtitleStyle={subtitleStyle}
          fontFamily={subtitleFont}
        />
      ) : subtitlesEnabled && !isOutgoingTail && fallbackSubtitle ? (
        <div
          style={{
            position: 'absolute',
            left: horizontalMargin,
            right: horizontalMargin,
            bottom: subtitleStyle?.bottom ?? 0,
            zIndex: 10000,
            minHeight: Math.ceil(fallbackFontSize * fallbackLineHeight) * fallbackMaxLines,
            display: '-webkit-box',
            WebkitBoxOrient: 'vertical',
            WebkitLineClamp: fallbackMaxLines,
            justifyContent: 'center',
            boxSizing: 'border-box',
            padding: '0 24px',
            color: fallbackColor,
            background: 'transparent',
            fontSize: fallbackFontSize,
            fontWeight: fallbackFontWeight,
            lineHeight: fallbackLineHeight,
            textAlign: 'center',
            whiteSpace: 'pre-wrap',
            wordBreak: fallbackMaxLines > 1 ? 'normal' : 'keep-all',
            overflowWrap: 'normal',
            fontFamily: subtitleFont,
            overflow: 'hidden',
          }}
        >
          {fallbackSubtitle.text}
        </div>
      ) : null}
      {slide.audio_file ? (
        <Sequence from={Math.max(0, Math.round(audioStartSec * fps))}>
          <Audio src={toAssetSrc(slide.audio_file) ?? ''} />
        </Sequence>
      ) : null}
      {scratchSfxSrc
        ? scratchSfxEvents.map((ev, idx) => {
            const fromFrame = Math.max(0, Math.round(ev.at * fps));
            const durFrames = Math.max(1, Math.round(Math.min(ev.duration || 1.8, 2.4) * fps));
            return (
              <Sequence key={`sfx_scratch_${ev.target}_${idx}`} from={fromFrame} durationInFrames={durFrames}>
                <Audio src={scratchSfxSrc} volume={sfxVolume} />
              </Sequence>
            );
          })
        : null}
      {penSfxSrc
        ? penSfxEvents.map((ev, idx) => {
            const fromFrame = Math.max(0, Math.round(ev.start_sec * fps));
            const drawDur = Math.max(0.25, (ev.draw_end_sec ?? ev.start_sec + 0.5) - ev.start_sec);
            const durFrames = Math.max(1, Math.round(Math.min(drawDur, 0.8) * fps));
            return (
              <Sequence key={`sfx_pen_${ev.annotation_id}_${idx}`} from={fromFrame} durationInFrames={durFrames}>
                <Audio src={penSfxSrc} volume={sfxVolume * 0.85} />
              </Sequence>
            );
          })
        : null}
    </AbsoluteFill>
  );
};

export const ArticleVideo: React.FC<ArticleVideoProps> = ({slides, subtitle_style, audio_mix}) => {
  const {fps, durationInFrames: totalFrames} = useVideoConfig();
  const startFrames = slides.map((slide) => slide.start_frame ?? Math.round(slide.start_sec * fps));
  const bgmSrc = audio_mix?.bgm_enabled ? toAssetSrc(audio_mix?.bgm_asset) : undefined;
  const bgmVolume = audio_mix?.bgm_volume ?? 0.14;
  const bgmDuckVolume = audio_mix?.bgm_duck_volume ?? 0.045;
  const speechIntervals = React.useMemo(() => {
    const intervals: Array<[number, number]> = [];
    for (const slide of slides) {
      const slideStart = (slide.start_frame ?? Math.round((slide.start_sec || 0) * fps)) / fps;
      const audioOffset = Math.round((slide.audio_timeline?.audio_start_sec ?? 0) * fps) / fps;
      const segs = slide.audio_timeline?.segments ?? [];
      if (segs.length > 0) {
        for (const seg of segs) {
          intervals.push([slideStart + audioOffset + seg.start, slideStart + audioOffset + seg.end]);
        }
      } else if (slide.audio_file) {
        intervals.push([slideStart + audioOffset, slideStart + Math.max(0, slide.duration_sec - 0.3)]);
      }
    }
    return intervals;
  }, [slides, fps]);

  const transitionEnabled = slides.length > 1 && audio_mix?.transition_type !== 'none';
  const transitionSec = audio_mix?.transition_sec ?? 0.35;
  const rawTransitionFrames = transitionEnabled ? Math.max(0, Math.round(transitionSec * fps)) : 0;

  return (
    <AbsoluteFill style={{background: slides[0]?.scene?.canvas?.background || '#FEFDF9'}}>
      {slides.map((slide, index) => {
        const from = startFrames[index];
        const baseDurationFrames = slide.frame_count ?? (
          index < slides.length - 1
            ? Math.max(1, startFrames[index + 1] - from)
            : Math.max(1, totalFrames - from)
        );
        const nextBaseFrames =
          index < slides.length - 1
            ? index + 1 < slides.length - 1
              ? Math.max(1, startFrames[index + 2] - startFrames[index + 1])
              : Math.max(1, totalFrames - startFrames[index + 1])
            : 0;
        const overlapOutFrames =
          index < slides.length - 1
            ? Math.min(rawTransitionFrames, Math.floor(baseDurationFrames / 3), Math.floor(nextBaseFrames / 3))
            : 0;
        const prevBaseFrames = index > 0 ? Math.max(1, startFrames[index] - startFrames[index - 1]) : 0;
        const overlapInFrames =
          index > 0
            ? Math.min(rawTransitionFrames, Math.floor(baseDurationFrames / 3), Math.floor(prevBaseFrames / 3))
            : 0;
        return (
          <Sequence
            key={slide.slide_id}
            from={from}
            durationInFrames={baseDurationFrames + overlapOutFrames}
          >
            <SlideView
              slide={slide}
              subtitleStyle={subtitle_style}
              audioMix={audio_mix}
              slideIndex={index}
              totalSlides={slides.length}
              baseDurationFrames={baseDurationFrames}
              overlapInFrames={overlapInFrames}
              overlapOutFrames={overlapOutFrames}
            />
          </Sequence>
        );
      })}
      {bgmSrc ? (
        <Audio
          src={bgmSrc}
          loop
          volume={(f) => computeDuckedBgmVolume(f, fps, speechIntervals, bgmVolume, bgmDuckVolume)}
        />
      ) : null}
    </AbsoluteFill>
  );
};
