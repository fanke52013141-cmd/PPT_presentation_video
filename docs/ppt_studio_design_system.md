---
name: "PPT Studio — Bright Sunny Butter & Crisp White"
description: "Unifies PPT Studio's bright, cheerful sunny butter yellow (明媚鹅黄) focal accent with crisp pure-white and neutral-gray surfaces, rounded Material Symbols icons, deep charcoal ink legibility, and minimal green completion dots."
---

## Overview

For binding interactions and review steps, see [DESIGN.md](DESIGN.md) and
[UI page specifications](ui-spec.md). The current app uses the light palette;
the exported dark token examples below do not establish a dark-mode requirement.

PPT Studio is a desktop AI courseware and micro-lecture video studio where educators and creators turn articles, topics, or slides into short-video series and micro-courses.

The visual direction adopts **明媚鹅黄 · 纯净白底 (Bright Sunny Butter & Crisp White)**: pure white and ultra-clean warm-white surfaces (`#FFFFFF`, `#FCFCF9`, `#FDFBF3`), crisp charcoal ink (`#1E1E1C`), bright sunny butter yellow (`#FFE066` primary pills, `#F5C518` accents/progress bars, `#FFF6CC` soft active tints) as the single unmistakable focal color, and minimal muted green (`#2F7A4D`) reserved strictly for completion checkmarks, paired with `Material Symbols Rounded` for friendly, approachable iconography.

## Colors

The palette pairs crisp pure white and neutral-gray surfaces (`#FFFFFF`, `#FCFCF9`, `#FDFBF3`, `#E8E7E0`) with PPT Studio's Bright Sunny Butter primary accent (`#FFE066` / `#F5C518`) and deep charcoal-ink text (`#1E1E1C`). Every foreground `on-*` role is calibrated for WCAG AA contrast.

Use pale warm ivory (`#FDFBF3`) for subtle surfaces, including narration audio players. In AI Mask, show selection controls in a non-modal dialog so the canvas remains available for adding points and drawing boxes.

- **Primary (Bright Sunny Butter):** Cheerful `#FFE066` sunny butter pill with `#1E1E1C` charcoal text (`primary-container` / `on-primary-container`) reserved **exclusively** for the workflow's **"进入下一步"** progression CTA (`进入分镜规划`, `进入图片生成`, `进入AI标注`, `进入旁白与音频`, `进入勾画标注`, `进入数字人讲解`, `进入作品输出`, `生成 MP4`), the home CTA (`新建视频`), and modal confirm actions (`保存设置`), paired with `#F5C518` (`accent`) for bright progress bars and `#FFF6CC` (`tertiary-container` / `surface-variant`) tints for active workflow steps.
- Home video cards use `#F5C518` for in-progress segments and readable `#946200` counts; completed counts and segments use `#2F7A4D`. Unfilled tracks stay neutral. The sidebar’s 全部视频 is a transparent navigation row when inactive; any current marker is a single light tint.
- **Secondary (Crisp White & Neutral Gray):** Used for all other toolbar, sidebar, and action buttons (`一键生成视频`, `批量生成`, `AI 语义分块`, `生成视频`, `AI Mask 标注设置`, `生图设置`, etc. via `bg-light-surface-container-lowest` with `border-light-outline-variant`) so nothing competes with the single "进入下一步" sunny yellow focal button.
- **Tertiary (Minimal Completion Green):** Reserved strictly for `已完成` checkmarks and status dots.

```yaml
colors:
  accent: "#F5C518"
  brand-cyan: "#FFE066"
  brand-blue: "#F5C518"
  success: "#2F7A4D"
  warning: "#D97706"
  light:
    primary: "#946200"
    on-primary: "#FFFFFF"
    primary-container: "#FFE066"
    on-primary-container: "#1E1E1C"
    secondary: "#666660"
    on-secondary: "#FFFFFF"
    secondary-container: "#FDFBF3"
    on-secondary-container: "#1E1E1C"
    tertiary: "#2F7A4D"
    on-tertiary: "#FFFFFF"
    tertiary-container: "#FFF6CC"
    on-tertiary-container: "#1E1E1C"
    error: "#DC2626"
    on-error: "#FFFFFF"
    error-container: "#FEE2E2"
    on-error-container: "#991B1B"
    background: "#FFFFFF"
    on-background: "#1E1E1C"
    surface: "#FCFCF9"
    surface-dim: "#E8E7E0"
    surface-bright: "#FFFFFF"
    surface-container-lowest: "#FFFFFF"
    surface-container-low: "#FDFBF3"
    surface-container: "#FDFBF3"
    surface-container-high: "#EAEAE3"
    surface-container-highest: "#E2E2DA"
    on-surface: "#1E1E1C"
    surface-variant: "#FFF6CC"
    on-surface-variant: "#666660"
    outline: "#8C8C84"
    outline-variant: "#E8E7E0"
    inverse-surface: "#1E1E1C"
    inverse-on-surface: "#FFFFFF"
    inverse-primary: "#FFE066"
  dark:
    primary: "#94CCFF"
    on-primary: "#003352"
    primary-container: "#0369A1"
    on-primary-container: "#CBE4FF"
    secondary: "#BEC6E0"
    on-secondary: "#283044"
    secondary-container: "#3F465C"
    on-secondary-container: "#ADB4CE"
    tertiary: "#62DF7D"
    on-tertiary: "#003914"
    tertiary-container: "#1CA64D"
    on-tertiary-container: "#00270C"
    error: "#FFB4AB"
    on-error: "#690005"
    error-container: "#93000A"
    on-error-container: "#FFDAD6"
    background: "#101415"
    on-background: "#E0E3E5"
    surface: "#101415"
    surface-dim: "#101415"
    surface-bright: "#363A3B"
    surface-container-lowest: "#0B0F10"
    surface-container-low: "#191C1E"
    surface-container: "#1D2022"
    surface-container-high: "#272A2C"
    surface-container-highest: "#323537"
    on-surface: "#E0E3E5"
    surface-variant: "#334155"
    on-surface-variant: "#CBD5E1"
    outline: "#94A3B8"
    outline-variant: "#334155"
    inverse-surface: "#E0E3E5"
    inverse-on-surface: "#1E293B"
    inverse-primary: "#006399"
```

## Typography

Typography pairs **DM Sans** for Latin numerals and UI rhythm with **Noto Sans SC** for crisp Simplified Chinese legibility, alongside **JetBrains Mono** for slide indices, semantic IDs, timestamps, and progress counters (`tabular-nums`).

```yaml
typography:
  display-lg:
    fontFamily: "DM Sans"
    fontSize: 36px
    fontWeight: 700
    lineHeight: 44px
    letterSpacing: -0.5px
  display-lg-mobile:
    fontFamily: "DM Sans"
    fontSize: 28px
    fontWeight: 700
    lineHeight: 36px
    letterSpacing: -0.25px
  headline-lg:
    fontFamily: "DM Sans"
    fontSize: 24px
    fontWeight: 700
    lineHeight: 32px
    letterSpacing: -0.25px
  headline-md:
    fontFamily: "DM Sans"
    fontSize: 20px
    fontWeight: 600
    lineHeight: 28px
    letterSpacing: -0.15px
  headline-sm:
    fontFamily: "DM Sans"
    fontSize: 16px
    fontWeight: 600
    lineHeight: 24px
    letterSpacing: 0px
  title-lg:
    fontFamily: "DM Sans"
    fontSize: 16px
    fontWeight: 600
    lineHeight: 24px
    letterSpacing: 0px
  title-md:
    fontFamily: "DM Sans"
    fontSize: 14px
    fontWeight: 600
    lineHeight: 20px
    letterSpacing: 0px
  title-sm:
    fontFamily: "DM Sans"
    fontSize: 13px
    fontWeight: 600
    lineHeight: 18px
    letterSpacing: 0px
  body-lg:
    fontFamily: "Noto Sans SC"
    fontSize: 15px
    fontWeight: 400
    lineHeight: 24px
    letterSpacing: 0px
  body-md:
    fontFamily: "Noto Sans SC"
    fontSize: 14px
    fontWeight: 400
    lineHeight: 22px
    letterSpacing: 0px
  body-sm:
    fontFamily: "Noto Sans SC"
    fontSize: 12px
    fontWeight: 400
    lineHeight: 18px
    letterSpacing: 0px
  label-lg:
    fontFamily: "DM Sans"
    fontSize: 14px
    fontWeight: 500
    lineHeight: 20px
    letterSpacing: 0px
  label-md:
    fontFamily: "DM Sans"
    fontSize: 13px
    fontWeight: 500
    lineHeight: 18px
    letterSpacing: 0px
  label-sm:
    fontFamily: "DM Sans"
    fontSize: 12px
    fontWeight: 500
    lineHeight: 16px
    letterSpacing: 0.1px
  mono-sm:
    fontFamily: "JetBrains Mono"
    fontSize: 12px
    fontWeight: 500
    lineHeight: 16px
    letterSpacing: 0px
```

## Layout & Spacing

The desktop studio shell uses a **sticky viewport-fitted layout** (`min-h-screen`) with a `240px` workflow rail (`256px` library rail on desktop), a `56px` global top bar, and a structured main workspace. The white outlined secondary `一键生成视频` action is pinned in the workflow rail footer, and dense toolbars keep the current primary action and feedback visible when secondary groups wrap.

```yaml
spacing:
  gutter-xs: 4px
  gutter-sm: 8px
  gutter-md: 16px
  gutter-lg: 24px
  gutter-xl: 32px
  section: 40px
  page-margin: 24px
```

## Elevation & Depth

Hierarchy relies on **tonal surface layering** (`surface` → `surface-container-low` → `surface-container-lowest`) paired with crisp `1px` hairline outlines (`outline-variant`). Use flat borders for cards, controls, menus, and dialogs. Indicate selection and keyboard focus through border color, a visible outline, or an active surface tint.

## Shapes

Soft, friendly Studio geometry gives the workspace a light, approachable feel: `12px` (`DEFAULT`) for buttons, inputs, and sidebar items; `16px` (`md`) for content cards and slide previews; `20px` (`lg`) for modals and primary canvas frames; and `9999px` (`full`) for primary action pills, status pills, and step badges.

```yaml
rounded:
  sm: 8px
  DEFAULT: 12px
  md: 16px
  lg: 20px
  xl: 24px
  full: 9999px
```

## Motion & Micro-interaction

Motion is crisp and purposeful. Hover and selection transitions complete within `120ms` (`state-change`), while panel and modal entrances decelerate smoothly over `220ms` (`surface-enter`). Only `transform`, `opacity`, and color properties animate.

```yaml
motion:
  state-change:
    duration: 120ms
    delay: 0ms
    timingFunction: ease-out
  surface-enter:
    duration: 220ms
    delay: 0ms
    timingFunction: cubic-bezier(0.2, 0, 0, 1)
  surface-exit:
    duration: 150ms
    delay: 0ms
    timingFunction: cubic-bezier(0.3, 0, 1, 1)
```

## Voice & Content Strategy

- **Tone of voice:** Direct, studio-grade, and reassuring in Simplified Chinese (`zh-CN`). Keep all existing functional labels intact (`分镜规划`, `AI Mask 标注`, `一键生成视频`, `进入图片生成`).
- **Labeling:** Use concise verb-object labels for actions (`生成演讲稿`, `内容可视化`, `进入旁白与音频`), and `tabular-nums` for all slide numbers (`第 1 页`), progress fractions (`5/7`), and slider values (`300`, `140`).
- **Empty & status states:** Pair every status color with a clear dot/icon and text label (`已完成`, `进行中`, `未完成`) so status is never conveyed by color alone.

## Components

Component implementations live as individual HTML sticker sheet files in
`components/`. Each file contains the canonical, styled HTML components with
`<!-- COMPONENT: name -->` comment markers. Read each file before use.

- **Badge** → `@components/badge.html` — `badge-numeric`, `badge-dot`
- **Button** → `@components/button.html` — `button-primary`, `button-icon`, `button-with-icon`
- **Card** → `@components/card.html` — `card-elevated`, `card-action`, `card-interactive`, `card-interactive-2`
- **Tabs** → `@components/tabs.html` — `tabs-horizontal`, `tabs-with-icon`
- **Typography** → `@components/typography.html` — `typography-display`, `typography-body`, `typography-label`

## Workspace controls

Use the workspace heading, action and footer sizes in [ui-spec.md](ui-spec.md).
The one-click rail action is secondary, not yellow. The active configuration tab uses a light yellow fill and a readable brown outline.
Keep the select chevron pinned at the trailing edge (12px, compact 8px). Dialog chrome stays fixed and genuinely scrolling content has a visible affordance. See [DESIGN.md](DESIGN.md) for focus, overlay, scroll, and trigger behavior.

Group speed and generation on the left of the output row, download and deletion on the right. Use a two-row action grid in the selection dialog, with cancel and generate on the final row. Keep the audio interval selector above the annotation list.
