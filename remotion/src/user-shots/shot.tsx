import React from 'react';
import { AbsoluteFill, Easing, Img, Series, interpolate, random, spring, staticFile, useCurrentFrame, useVideoConfig } from 'remotion';
import { TransitionSeries, blurSlide, crossZoom, linearTiming } from '@remotion/transitions';
import { fade } from '@remotion/transitions/fade';
import { slide } from '@remotion/transitions/slide';
import { wipe } from '@remotion/transitions/wipe';
import { E, lerp, seg } from '@dg/motion';
import { TOKENS } from '@dg/tokens';


// ─────────────────────────────────────────────────────────────────────────────
// 设计系统（29 件）。约定：每个组件收 { t, ...props }，t 是这一镜的进度 0~1。
// 尺寸一律按 width/height 取比例，不写死像素。
// ─────────────────────────────────────────────────────────────────────────────

const INK = '#EAFBFF';
const MUTED = '#8FA3B8';

const clamp01 = (x: number) => Math.max(0, Math.min(1, x));
const at = (t: number, start: number, dur = 0.28) => clamp01((t - start) / dur);
const easeOut = (x: number) => 1 - Math.pow(1 - x, 3);

/** 比例参数兜底。**这是"模型传错单位"的保险**：
 *  它会把 `y`（0~1 的比例）传成像素（`height * 0.72` = 1382），于是
 *  `height * (1 - y)` 变成 −265 万，那个 `<rect>` 直接不渲染、画面缺一块，
 *  而 lint 与渲染都返回正常——只有翻浏览器控制台才看得到。
 *  规则：是数且在 0~1 之间就用，否则退回默认值（**不猜单位**，猜错更糟）。 */
const R = (v: any, d = 0.5): number => {
  const n = typeof v === 'number' && isFinite(v) ? v : d;
  return n < 0 || n > 1 ? d : n;
};
/** 计数参数兜底：正数、取整、夹上限（模型会传 0 或 9999）。 */
const N = (v: any, d = 5, hi = 40): number => {
  const n = typeof v === 'number' && isFinite(v) ? Math.round(v) : d;
  return Math.max(1, Math.min(hi, n));
};
/** 缩放倍率兜底：夹在 0.7~1.4。**不能过 `R()`**——`R` 只认 0~1，
 *  而缩放倍率天然在 1 附近（1.0 不推、1.1 推近 10%），过 `R` 会被当成非法值退回默认。 */
const S = (v: any, d = 1): number => {
  const n = typeof v === 'number' && isFinite(v) ? v : d;
  return Math.max(0.7, Math.min(1.4, n));
};

/** 把一个颜色往白里提 k（0~1）。**这是"画面不发死黑"的保险**：
 *  模型经常把 `hue` 传成 `#0a0c12` 这类近黑值，直接用的话整帧就是一片黑。 */
const lift = (hex: string, k = 0.5): string => {
  const s = String(hex || '').replace('#', '');
  if (!/^[0-9a-fA-F]{3}$|^[0-9a-fA-F]{6}$/.test(s)) return hex;
  const n = s.length === 3 ? s.split('').map((c) => c + c).join('') : s;
  const r = parseInt(n.slice(0, 2), 16);
  const g = parseInt(n.slice(2, 4), 16);
  const b = parseInt(n.slice(4, 6), 16);
  const f = (v: number) => Math.round(v + (255 - v) * k);
  return `rgb(${f(r)},${f(g)},${f(b)})`;
};

/** 满幅背景：底色 + 顶部光晕 + 底部色带 + 暗角。**任何一镜都应该先铺它**，
 *  否则边缘会露黑边、整帧发死黑（实测：只画主体不铺底，抽帧出来一片黑）。 */
const Backdrop = ({ hue = '#22D3EE', glow = 0.8, t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const pulse = 0.88 + 0.12 * Math.sin(t * Math.PI * 2);
  const g = R(glow, 0.8);
  const lit = lift(hue, 0.42);
  const deep = lift(hue, 0.12);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <defs>
        <radialGradient id="bd" cx="50%" cy="16%" r="78%">
          <stop offset="0%" stopColor={lit} stopOpacity={0.62 * g * pulse} />
          <stop offset="45%" stopColor={deep} stopOpacity={0.30} />
          <stop offset="100%" stopColor="#0a0c12" stopOpacity={1} />
        </radialGradient>
        <linearGradient id="bd2" x1="0" y1="1" x2="0" y2="0">
          <stop offset="0%" stopColor={lit} stopOpacity={0.26} />
          <stop offset="60%" stopColor={lit} stopOpacity={0} />
        </linearGradient>
      </defs>
      <rect x={0} y={0} width={width} height={height} fill="#0a0c12" />
      <rect x={0} y={0} width={width} height={height} fill="url(#bd)" />
      <rect x={0} y={0} width={width} height={height} fill="url(#bd2)" />
    </svg>
  );
};

/** 逐行字幕：从下往上滑入，可给一个词上色。位置按画面比例给。
 *  `size` 是**占画面宽度的比例**，内部夹在 0.03~0.14——模型会传 0.72 这种值（把比例
 *  当成 0~1 的任意刻度），不夹的话一个字就顶满整屏、还被裁掉（实测踩过）。 */
const Caption = ({ text = '', t = 1, start = 0.05, size = 0.072, color = INK,
                   x = 0.5, y = 0.84, align = 'center', weight = 700 }: any) => {
  const { width } = useVideoConfig();
  const p = easeOut(at(t, start, 0.3));
  const cx = R(x, 0.5);
  const cy = R(y, 0.84);
  const fs = width * Math.min(0.14, Math.max(0.03, R(size, 0.072)));
  if (!text) return null;
  return (
    <div style={{
      position: 'absolute', left: width * (cx - 0.44), width: width * 0.88,
      top: `calc(${cy * 100}% - ${fs * 0.6}px)`,
      textAlign: align, fontFamily: TOKENS.fontStack, fontWeight: weight,
      fontSize: fs, lineHeight: 1.28, color,
      opacity: p, transform: `translateY(${(1 - p) * 26}px)`,
      textShadow: '0 6px 28px rgba(0,0,0,0.85)',
    }}>{text}</div>
  );
};

/** 章节号 + 标题：大号数字打底，标题逐字拉开。用来切段落。 */
const ChapterTitle = ({ index = '01', title = '', t = 1, hue = '#FF6B2C' }: any) => {
  const { width, height } = useVideoConfig();
  const p = easeOut(at(t, 0.02, 0.34));
  const q = easeOut(at(t, 0.16, 0.34));
  return (
    <>
      <div style={{
        position: 'absolute', left: width * 0.1, top: height * 0.34,
        fontFamily: TOKENS.fontStack, fontSize: width * 0.30, fontWeight: 800,
        color: hue, opacity: 0.20 * p, lineHeight: 1,
      }}>{index}</div>
      <div style={{
        position: 'absolute', left: width * 0.1, top: height * 0.52, width: width * 0.8,
        fontFamily: TOKENS.fontStack, fontSize: width * 0.085, fontWeight: 700,
        color: INK, letterSpacing: `${(1 - q) * 14}px`, opacity: q,
      }}>{title}</div>
      <div style={{
        position: 'absolute', left: width * 0.1, top: height * 0.615,
        width: Math.max(0, width * 0.22 * p), height: 4,
        backgroundImage: `linear-gradient(${hue}, ${hue})`,
      }} />
    </>
  );
};

/** 数据卡：一个数字 + 一行说明，从下方弹入。数字可以带单位。 */
const StatCard = ({ value = '', label = '', t = 1, start = 0.1, hue = '#22D3EE',
                    x = 0.5, y = 0.42 }: any) => {
  const { width } = useVideoConfig();
  const p = easeOut(at(t, start, 0.3));
  const cardW = width * 0.62;
  const cx = R(x, 0.5);
  const cy = R(y, 0.42);
  return (
    <div style={{
      position: 'absolute', left: width * cx - cardW / 2, top: `${cy * 100}%`,
      width: cardW, padding: width * 0.05,
      backgroundImage: 'linear-gradient(rgba(12,18,26,0.82), rgba(12,18,26,0.82))',
      border: `2px solid ${hue}`, borderRadius: width * 0.028,
      opacity: p, transform: `translateY(${(1 - p) * 40}px) scale(${0.94 + 0.06 * p})`,
      fontFamily: TOKENS.fontStack, textAlign: 'center',
      boxShadow: `0 18px 60px ${hue}44`,
    }}>
      <div style={{ fontSize: width * 0.13, fontWeight: 800, color: hue, lineHeight: 1.1 }}>{value}</div>
      <div style={{ fontSize: width * 0.036, color: MUTED, marginTop: width * 0.018 }}>{label}</div>
    </div>
  );
};

/** 柱状图：一排柱子按顺序长出来，可标数值。 */
const BarChart = ({ values = [0.4, 0.7, 0.5], labels = [], t = 1, start = 0.08,
                    hue = '#FF6B2C', x = 0.5, y = 0.62, w = 0.78, h = 0.3 }: any) => {
  const { width, height } = useVideoConfig();
  const vals: number[] = Array.isArray(values) && values.length ? values : [0.4, 0.7, 0.5];
  const n = Math.max(1, vals.length);
  const cx = R(x, 0.5);
  const cy = R(y, 0.62);
  const cw = R(w, 0.78);
  const chh = R(h, 0.3);
  const gap = (width * cw) / n;
  const barW = gap * 0.56;
  const maxV = Math.max(0.0001, ...vals.map((v: number) => Math.abs(Number(v) || 0)));
  const baseY = height * (cy + chh);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <line x1={width * (cx - cw / 2)} y1={baseY} x2={width * (cx + cw / 2)} y2={baseY}
            stroke={MUTED} strokeWidth={2} opacity={0.5} />
      {vals.map((v: number, i: number) => {
        const p = easeOut(at(t, start + i * 0.06, 0.26));
        const bh = Math.max(0, (Math.abs(Number(v) || 0) / maxV) * height * chh * p);
        const bx = width * (cx - cw / 2) + gap * i + (gap - barW) / 2;
        return (
          <g key={i}>
            <rect x={bx} y={baseY - bh} width={barW} height={bh} rx={6}
                  fill={i % 2 === 0 ? hue : '#FFC93C'} opacity={0.92} />
            {labels[i] ? (
              <text x={bx + barW / 2} y={baseY + 34} textAnchor="middle"
                    fontFamily={TOKENS.fontStack} fontSize={width * 0.028} fill={MUTED}>
                {labels[i]}
              </text>
            ) : null}
          </g>
        );
      })}
    </svg>
  );
};

/** 环绕图：中心一个主体，外圈若干点按轨道转。讲"围绕/层级/轨道"用它。 */
const OrbitDiagram = ({ count = 5, t = 1, start = 0.06, hue = '#22D3EE',
                        x = 0.5, y = 0.46, r = 0.22 }: any) => {
  const { width, height } = useVideoConfig();
  const cnt = N(count, 5, 16);
  const cx = width * R(x, 0.5);
  const cy = height * R(y, 0.46);
  const orbR = width * R(r, 0.22);
  const p = easeOut(at(t, start, 0.3));
  const spin = t * Math.PI * 1.6;
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <circle cx={cx} cy={cy} r={orbR} fill="none" stroke={hue} strokeWidth={2}
              opacity={0.28 * p} strokeDasharray="10 12" />
      <circle cx={cx} cy={cy} r={width * 0.075} fill={hue} opacity={0.95 * p} />
      <circle cx={cx} cy={cy} r={width * 0.115} fill={hue} opacity={0.18 * p} />
      {Array.from({ length: cnt }).map((_, i) => {
        const a = spin + (i * Math.PI * 2) / cnt;
        const q = easeOut(at(t, start + i * 0.05, 0.3));
        return (
          <circle key={i} cx={cx + Math.cos(a) * orbR} cy={cy + Math.sin(a) * orbR}
                  r={width * 0.018} fill="#FFC93C" opacity={0.9 * q} />
        );
      })}
    </svg>
  );
};

/** 折线/路径生长：给一串点，连线按进度画出来。讲"趋势/路径/传导"用它。 */
const LineTrace = ({ points = [[0.1, 0.7], [0.4, 0.4], [0.7, 0.55], [0.9, 0.2]],
                     t = 1, start = 0.06, hue = '#34D399', width: sw = 6 }: any) => {
  const { width, height } = useVideoConfig();
  const p = easeOut(at(t, start, 0.42));
  const pts0: number[][] = (Array.isArray(points) ? points : [])
    .filter((pt: any) => Array.isArray(pt) && pt.length >= 2)
    .map((pt: number[]) => [R(pt[0], 0.5), R(pt[1], 0.5)]);
  const pts2 = pts0.length >= 2 ? pts0 : [[0.1, 0.7], [0.4, 0.4], [0.7, 0.55], [0.9, 0.2]];
  const pts = pts2.map((pt: number[]) => `${width * pt[0]},${height * pt[1]}`).join(' ');
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <polyline points={pts} fill="none" stroke={hue} strokeWidth={sw}
                strokeLinecap="round" strokeLinejoin="round"
                pathLength={1} strokeDasharray={1} strokeDashoffset={1 - p} />
      {pts2.map((pt: number[], i: number) => {
        const q = easeOut(at(t, start + (i / pts2.length) * 0.4, 0.2));
        return <circle key={i} cx={width * pt[0]} cy={height * pt[1]}
                       r={sw * 1.6 * q} fill="#FFC93C" opacity={q} />;
      })}
    </svg>
  );
};

/** 光球：一团会呼吸的辉光。当"能量/太阳/焦点"用，也用来给空画面加密度。 */
const GlowOrb = ({ t = 1, start = 0, hue = '#FF6B2C', x = 0.5, y = 0.42, r = 0.18 }: any) => {
  const { width, height } = useVideoConfig();
  const p = easeOut(at(t, start, 0.34));
  const breathe = 1 + 0.06 * Math.sin(t * Math.PI * 3);
  const ox = R(x, 0.5);
  const oy = R(y, 0.42);
  const orbR = width * R(r, 0.18) * p * breathe;
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <defs>
        <radialGradient id="og">
          <stop offset="0%" stopColor={hue} stopOpacity={0.95} />
          <stop offset="45%" stopColor={hue} stopOpacity={0.35} />
          <stop offset="100%" stopColor={hue} stopOpacity={0} />
        </radialGradient>
      </defs>
      <circle cx={width * ox} cy={height * oy} r={orbR * 2.1} fill="url(#og)" />
      <circle cx={width * ox} cy={height * oy} r={orbR} fill={hue} opacity={0.92} />
    </svg>
  );
};

/** 扫描网格：透视地面网格 + 一条扫描线。科技感的底子。 */
const ScanGrid = ({ t = 1, start = 0, hue = '#22D3EE', y = 0.68 }: any) => {
  const { width, height } = useVideoConfig();
  const p = easeOut(at(t, start, 0.36));
  const gy = R(y, 0.68);
  const rows = 9;
  const lineY = height * (gy + ((t * 1.4) % 1) * (1 - gy));
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <rect x={0} y={height * gy} width={width} height={height * (1 - gy)}
            fill="#0d141d" opacity={0.9 * p} />
      {Array.from({ length: rows }).map((_, i) => {
        const ry = height * gy + (height * (1 - gy) * i) / rows;
        return <line key={`h${i}`} x1={0} y1={ry} x2={width} y2={ry}
                     stroke={hue} strokeWidth={1} opacity={0.16 * p} />;
      })}
      {Array.from({ length: 9 }).map((_, i) => (
        <line key={`v${i}`} x1={width * (i / 8)} y1={height * gy}
              x2={width * (0.5 + (i / 8 - 0.5) * 2.6)} y2={height}
              stroke={hue} strokeWidth={1} opacity={0.14 * p} />
      ))}
      <line x1={0} y1={lineY} x2={width} y2={lineY} stroke={hue}
            strokeWidth={3} opacity={0.55 * p} />
    </svg>
  );
};

/** 粒子场：确定性撒点，按 t 缓慢上浮。给"物质/尘埃/数据流"当底。 */
const Particles = ({ count = 90, t = 1, start = 0, hue = '#22D3EE', seed = 7 }: any) => {
  const { width, height } = useVideoConfig();
  const p = easeOut(at(t, start, 0.3));
  const cnt = N(count, 90, 200);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      {Array.from({ length: cnt }).map((_, i) => {
        const rx = random(`x${seed}-${i}`);
        const ry = random(`y${seed}-${i}`);
        const rr = 1.5 + random(`r${seed}-${i}`) * 3.5;
        const drift = ((ry - t * 0.16) % 1 + 1) % 1;
        return <circle key={i} cx={rx * width} cy={drift * height} r={rr}
                       fill={i % 3 === 0 ? '#FFC93C' : hue} opacity={0.5 * p} />;
      })}
    </svg>
  );
};

/** 斜色带：一条高饱和的斜向色块，占画面 20~28%。
 *  **这是"画面有颜色"最快的一件**——抽帧质检里"寡淡"的镜（亮且有色 <11%）
 *  十有八九就是缺它：深蓝渐变 + 白字，content 够、vivid 不够。 */
const Ribbon = ({ t = 1, start = 0.04, hue = '#FF6B2C', angle = -18,
                  thick = 0.26, y = 0.62, opacity = 0.92 }: any) => {
  const { width, height } = useVideoConfig();
  const p = easeOut(at(t, start, 0.36));
  const tk = R(thick, 0.26);
  const ry = R(y, 0.62);
  const ang = Math.max(-45, Math.min(45, typeof angle === 'number' && isFinite(angle) ? angle : -18));
  const th = Math.max(0, height * tk * p);
  const shift = (1 - p) * width * 0.45;
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <g transform={`rotate(${ang} ${width / 2} ${height * ry}) translate(${shift} 0)`}>
        <rect x={-width * 0.3} y={height * ry - th / 2} width={width * 1.6}
              height={th} fill={hue} opacity={opacity} />
      </g>
    </svg>
  );
};

/** 前景 HUD：四角 L 形标记 + 右侧刻度。**前景层的标准件**——
 *  一镜里加了它，画面立刻有"三层"（底/中景/前景），元素数也上去了。
 *  它不抢主体，所以任何镜都能加。 */
const HudFrame = ({ t = 1, start = 0.02, hue = '#EAFBFF', inset = 0.055 }: any) => {
  const { width, height } = useVideoConfig();
  const p = easeOut(at(t, start, 0.4));
  const m = width * R(inset, 0.055);
  const L = width * 0.075 * p;
  const sw = Math.max(2, width * 0.0035);
  const corners: [number, number, number, number][] = [
    [m, m, 1, 1], [width - m, m, -1, 1],
    [m, height - m, 1, -1], [width - m, height - m, -1, -1],
  ];
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0, pointerEvents: 'none' }}>
      {corners.map((c, i) => (
        <g key={i} opacity={0.7 * p} stroke={hue} strokeWidth={sw} fill="none">
          <line x1={c[0]} y1={c[1]} x2={c[0] + c[2] * L} y2={c[1]} />
          <line x1={c[0]} y1={c[1]} x2={c[0]} y2={c[1] + c[3] * L} />
        </g>
      ))}
      {Array.from({ length: 7 }).map((_, i) => {
        const ty = height * 0.30 + i * height * 0.058;
        return <line key={`s${i}`} x1={width - m} y1={ty}
                     x2={width - m + (i % 2 ? width * 0.018 : width * 0.034) * p}
                     y2={ty} stroke={hue} strokeWidth={sw * 0.7} opacity={0.4 * p} />;
      })}
    </svg>
  );
};

/** 章节标记：右上角「第 183 号文明 / 属于"三日凌空"」。叙事片靠它分段。 */
const ChapterMark = ({ index = '', title = '', sub = '', t = 1, start = 0.04,
                       hue = '#E8C88A' }: any) => {
  const { width } = useVideoConfig();
  const p = easeOut(at(t, start, 0.34));
  if (!index && !title && !sub) return null;
  return (
    <div style={{
      position: 'absolute', right: width * 0.045, top: width * 0.04,
      textAlign: 'right', fontFamily: TOKENS.fontStack, opacity: p,
      transform: `translateY(${(1 - p) * 10}px)`,
    }}>
      {index ? (
        <div style={{ fontSize: width * 0.0155, color: hue, letterSpacing: '0.14em' }}>
          — {index}
        </div>
      ) : null}
      {title ? (
        <div style={{ fontSize: width * 0.0195, color: '#F2F5F8', fontWeight: 600,
                      marginTop: width * 0.005 }}>{title}</div>
      ) : null}
      {sub ? (
        <div style={{ fontSize: width * 0.0128, color: 'rgba(232,200,138,0.72)',
                      marginTop: width * 0.004 }}>{sub}</div>
      ) : null}
    </div>
  );
};

/** 时间标记：左下角「地球时间 1975 年」。给叙事一条可数的坐标。 */
const TimeMark = ({ text = '', t = 1, start = 0.1, hue = '#B9C4CF' }: any) => {
  const { width, height } = useVideoConfig();
  const p = easeOut(at(t, start, 0.4));
  if (!text) return null;
  return (
    <div style={{
      position: 'absolute', left: width * 0.045, bottom: height * 0.032,
      fontFamily: TOKENS.fontStack, fontSize: Math.min(width, height) * 0.022,
      color: hue, letterSpacing: '0.1em', opacity: 0.85 * p,
    }}>{text}</div>
  );
};

/** 带高亮的字幕：`text` 里出现 `hi` 的那一段换成 `hiColor`。
 *  参考片每一句都有一个词是暖色的（"一封信"、"警告"）——那一下就是视觉重音。
 *
 *  **不铺暗带，靠描边 + 双层阴影**（2026-10-25 改）。原来是底部 36% 高的
 *  `rgba(3,5,9,0.80)` 渐变——它确实保证了可读，但它把画面下三分之一整块压暗，
 *  看起来像"字幕把画面割开了"。参考片没有这条带子，靠的就是描边与阴影。
 *  `scrim>0` 仍可显式打开（比如字幕正好压在大太阳上那种极端情况）。 */
const RichCaption = ({ text = '', hi = '', hiColor = '#E8A33D', t = 1, start = 0.04,
                       size = 0.047, y = 0.845, bottom = 0.08, color = '#F2F5F8',
                       align = 'center', scrim = 0, stroke = 1 }: any) => {
  const { width, height } = useVideoConfig();
  // 字号按**短边**算：原来按宽度算，同一个 0.038 在 1920 宽是 73px、
  // 1280 宽是 48.6px、720 竖屏是 27px——观感差三倍。按短边归一化之后，
  // 横屏与竖屏的字占画面**比例**一致。参考片实测：1280×720、约 34px → 34/720≈0.047。
  const base = Math.min(width, height);
  const p = easeOut(at(t, start, 0.3));
  const fs = base * Math.min(0.075, Math.max(0.026, R(size, 0.047)));
  const cy = R(y, 0.845);
  const bt = R(bottom, 0.08);
  const sc = R(scrim, 0);
  const st = R(stroke, 1);
  const src = String(text || '');
  const key = String(hi || '');
  if (!src) return null;
  const parts = key && src.includes(key) ? src.split(key) : null;
  // **`bottom` 优先**：叙事片的字幕是整句话（30~45 字），按 `top` 定位时
  // 3 行会从画面下沿漏出去（真机踩过）。按底部锚定，字多就往上长，永远不会出画。
  // 2026-10-25：`bottom` 的单位从 `width` 改成 `height`——底边距本来就该按高算，
  // 按宽算在横屏上会偏出 1.8 倍。
  const pos: any = bt > 0
    ? { bottom: height * bt }
    : { top: `calc(${cy * 100}% - ${fs * 0.6}px)` };
  return (
    <>
      {sc > 0 ? (
        <div style={{
          position: 'absolute', left: 0, right: 0, bottom: 0,
          height: `${18 + 18 * sc}%`, opacity: p, pointerEvents: 'none',
          backgroundImage: `linear-gradient(to top, rgba(3,5,9,${0.80 * sc}), rgba(3,5,9,0))`,
        }} />
      ) : null}
      <div style={{
        position: 'absolute', left: width * 0.06, width: width * 0.88,
        ...pos, textAlign: align, fontFamily: TOKENS.fontStack,
        fontWeight: 600, fontSize: fs, lineHeight: 1.34, color, opacity: p,
        transform: `translateY(${(1 - p) * 14}px)`,
        // 折行要均衡：长句刚好超一点时会留下孤零零的一两个字（"缝。"单独一行）。
        // `balance` 让两行长度接近；浏览器不认就忽略，没有副作用。
        textWrap: 'balance',
        // **不要黑条，要描边 + 双层阴影**：`scrim` 那条 36% 高的黑渐变会把画面
        // 下三分之一整块压暗，看起来像"字幕把画面割开了"。参考片没有它，
        // 靠的就是这一组描边与阴影。压在暗画面上，白字本来就有对比。
        textShadow: '0 2px 8px rgba(0,0,0,0.95), 0 0 26px rgba(0,0,0,0.80)',
        WebkitTextStroke: st ? '0.55px rgba(0,0,0,0.55)' : undefined,
        paintOrder: 'stroke fill',
      }}>
      {parts ? (
        <>
          {parts.map((seg: string, i: number) => (
            <React.Fragment key={i}>
              {i ? <span style={{ color: hiColor }}>{key}</span> : null}{seg}
            </React.Fragment>
          ))}
        </>
      ) : src}
      </div>
    </>
  );
};

// ─────────────────────────────────────────────────────────────────────────────
// 电影感场景零件（叙事片用）。**这一组是"画具象东西"的**，上面那一组是"排版信息"的。
//
// 为什么需要两组：参考片（三体叙事 135 秒）放大看是纯代码画的——抛物面是标准椭圆弧
// 加均匀描边、星星是完美圆点、鸟是几笔折线、地平线是纯矩形、天空是线性渐变。
// 它不是插画，是**剪影 + 渐变 + 光**。我们原来只有信息图零件，所以只能画"圆 + 色带"。
// ─────────────────────────────────────────────────────────────────────────────

/** 天空：竖向三段渐变 + 一处光晕 + 可选云带。叙事片的底，永远第一个铺。 */
const Sky = ({ top = '#0a1020', mid = '#2a2340', low = '#7a4630',
               glowY = 0.18, glowHue = '#ffd9a0', glow = 0.55, glowR = 0.5,
               t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const g = R(glow, 0.55);
  const gy = R(glowY, 0.18);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <defs>
        <linearGradient id="sk" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={top} />
          <stop offset="55%" stopColor={mid} />
          <stop offset="100%" stopColor={low} />
        </linearGradient>
        <radialGradient id="skg">
          <stop offset="0%" stopColor={glowHue} stopOpacity={0.9 * g} />
          <stop offset="55%" stopColor={glowHue} stopOpacity={0.22 * g} />
          <stop offset="100%" stopColor={glowHue} stopOpacity={0} />
        </radialGradient>
      </defs>
      <rect x={0} y={0} width={width} height={height} fill="url(#sk)" />
      <circle cx={width * 0.5} cy={height * gy} r={width * R(glowR, 0.5)}
              fill="url(#skg)" />
    </svg>
  );
};

/** 太阳/月亮：一个实心圆 + 一圈柔光。`r` 是半径占宽度的比例。 */
const Sun = ({ x = 0.18, y = 0.2, r = 0.055, hue = '#ffe6b0', halo = 0.5, t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const cx = width * R(x, 0.18);
  const cy = height * R(y, 0.2);
  const rr = width * R(r, 0.055);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <defs>
        <radialGradient id="sunh">
          <stop offset="0%" stopColor={hue} stopOpacity={0.55 * R(halo, 0.5)} />
          <stop offset="100%" stopColor={hue} stopOpacity={0} />
        </radialGradient>
      </defs>
      <circle cx={cx} cy={cy} r={rr * 4.2} fill="url(#sunh)" />
      <circle cx={cx} cy={cy} r={rr} fill={hue} opacity={0.96} />
    </svg>
  );
};

/** 地平线：一条硬边 + 下方压暗 + 横向反光条（水面/海面）。 */
const Horizon = ({ y = 0.72, ground = '#0a0d14', glowHue = '#ffb066',
                   ripple = 0.4, t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const gy = height * R(y, 0.72);
  const rp = R(ripple, 0.4);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <rect x={0} y={gy} width={width} height={Math.max(0, height - gy)} fill={ground} />
      {Array.from({ length: 7 }).map((_, i) => {
        const ry = gy + (height - gy) * (0.08 + i * 0.13);
        const w = width * (0.34 - i * 0.03) * (1 + 0.1 * Math.sin(t * 3 + i));
        return (
          <rect key={i} x={width * 0.5 - w / 2} y={ry} width={Math.max(0, w)}
                height={Math.max(1, height * 0.004)} fill={glowHue}
                opacity={0.22 * rp * (1 - i * 0.11)} />
        );
      })}
    </svg>
  );
};

/** 星点场：确定性撒点 + 轻微闪烁。**参考片里那些完美圆点就是这个**。 */
const StarField = ({ count = 140, seed = 7, t = 1, hue = '#dfeaff', opacity = 0.9 }: any) => {
  const { width, height } = useVideoConfig();
  const n = N(count, 140, 400);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      {Array.from({ length: n }).map((_, i) => {
        const x = random(`sx${seed}-${i}`) * width;
        const y = random(`sy${seed}-${i}`) * height;
        const r = 0.6 + random(`sr${seed}-${i}`) * 1.8;
        const tw = 0.55 + 0.45 * Math.sin(t * 6 + i);
        return <circle key={i} cx={x} cy={y} r={r} fill={hue}
                       opacity={opacity * tw * (0.35 + random(`so${seed}-${i}`) * 0.65)} />;
      })}
    </svg>
  );
};

/** 光束：从一点射出的锥形光（探照灯 / 信号射线 / 逆光）。 */
const Beam = ({ x = 0.5, y = 0.2, angle = 90, spread = 7, length = 0.9,
                hue = '#8ff0d8', opacity = 0.4, t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const cx = width * R(x, 0.5);
  const cy = height * R(y, 0.2);
  const L = width * R(length, 0.9);
  const a = (typeof angle === 'number' ? angle : 90) * Math.PI / 180;
  const sp = (Math.max(0.5, Math.min(30, spread)) * Math.PI / 180);
  const x1 = cx + Math.cos(a - sp) * L;
  const y1 = cy + Math.sin(a - sp) * L;
  const x2 = cx + Math.cos(a + sp) * L;
  const y2 = cy + Math.sin(a + sp) * L;
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <defs>
        <linearGradient id="bm" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={hue} stopOpacity={0.55 * R(opacity, 0.4)} />
          <stop offset="100%" stopColor={hue} stopOpacity={0} />
        </linearGradient>
      </defs>
      <polygon points={`${cx},${cy} ${x1},${y1} ${x2},${y2}`} fill="url(#bm)" />
    </svg>
  );
};

/** 废墟天际线：一排高低不一的剪影 + 若干火点。城市/基地的远景。 */
const Ruin = ({ y = 0.72, seed = 3, count = 18, hue = '#ff7a2f',
                fires = 5, t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const n = N(count, 18, 40);
  const base = height * R(y, 0.72);
  const f = N(fires, 5, 12);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      {Array.from({ length: n }).map((_, i) => {
        const w = width * (0.018 + random(`rw${seed}-${i}`) * 0.035);
        const h = height * (0.03 + random(`rh${seed}-${i}`) * 0.17);
        const x = (width + w * 2) * (i / n) - w;
        return <rect key={i} x={x} y={base - h} width={Math.max(1, w)}
                     height={Math.max(1, h)} fill="#04060a" />;
      })}
      {Array.from({ length: f }).map((_, i) => {
        const x = width * (0.06 + random(`fx${seed}-${i}`) * 0.86);
        const fy = base - height * (0.01 + random(`fy${seed}-${i}`) * 0.06);
        const fl = 0.7 + 0.3 * Math.sin(t * 9 + i * 2);
        return <ellipse key={`f${i}`} cx={x} cy={fy} rx={width * 0.012 * fl}
                        ry={height * 0.012 * fl} fill={hue} opacity={0.85} />;
      })}
    </svg>
  );
};

/** 射电望远镜剪影：抛物面 + 支架 + 基座。**参考片第 2 镜那个**。 */
const Dish = ({ x = 0.66, y = 0.62, r = 0.24, tilt = -18, rim = '#7fe6cf',
                rimW = 3, t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const cx = width * R(x, 0.66);
  const cy = height * R(y, 0.62);
  const R0 = width * R(r, 0.24);
  const rot = Math.max(-60, Math.min(60, typeof tilt === 'number' ? tilt : -18));
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <g transform={`rotate(${rot} ${cx} ${cy})`}>
        {/* 抛物面：一个椭圆 + 一条上缘弧光 */}
        <ellipse cx={cx} cy={cy} rx={R0} ry={R0 * 0.92} fill="#05070c" />
        <path d={`M ${cx - R0} ${cy} A ${R0} ${R0 * 0.92} 0 0 1 ${cx + R0} ${cy}`}
              fill="none" stroke={rim} strokeWidth={rimW} opacity={0.9} />
        {/* 支架 */}
        <line x1={cx} y1={cy} x2={cx + R0 * 0.55} y2={cy - R0 * 0.95}
              stroke="#05070c" strokeWidth={Math.max(3, width * 0.004)} />
        <line x1={cx} y1={cy} x2={cx - R0 * 0.2} y2={cy - R0 * 0.9}
              stroke="#05070c" strokeWidth={Math.max(3, width * 0.004)} />
        <circle cx={cx + R0 * 0.55} cy={cy - R0 * 0.95} r={width * 0.008}
                fill={rim} opacity={0.85} />
      </g>
      {/* 基座 */}
      <rect x={cx - R0 * 0.09} y={cy} width={Math.max(2, R0 * 0.18)}
            height={Math.max(2, height * (0.98 - y * 0.98))} fill="#05070c" />
    </svg>
  );
};

/** 行星：球体 + 明暗交界 + 可选环。太空镜的主体。 */
const Planet = ({ x = 0.66, y = 0.36, r = 0.2, hue = '#c9a06a',
                  dark = '#0a0a0c', ring = false, t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const cx = width * R(x, 0.66);
  const cy = height * R(y, 0.36);
  const rr = width * R(r, 0.2);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <defs>
        <radialGradient id="pl" cx="34%" cy="32%" r="76%">
          <stop offset="0%" stopColor={hue} stopOpacity={0.95} />
          <stop offset="58%" stopColor={hue} stopOpacity={0.55} />
          <stop offset="100%" stopColor={dark} stopOpacity={1} />
        </radialGradient>
      </defs>
      <circle cx={cx} cy={cy} r={rr} fill="url(#pl)" />
      {ring ? (
        <ellipse cx={cx} cy={cy} rx={rr * 1.55} ry={rr * 0.28} fill="none"
                 stroke={hue} strokeWidth={Math.max(1.5, width * 0.0018)}
                 opacity={0.5} />
      ) : null}
    </svg>
  );
};

/** 人影：头 + 肩 + 躯干的剪影，可指定朝向与高度。叙事片的"有人在场"。 */
const Figure = ({ x = 0.2, y = 0.96, h = 0.5, flip = false, rim = '',
                  t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const cx = width * R(x, 0.2);
  const baseY = height * R(y, 0.96);
  const H = height * R(h, 0.5);
  const w = H * 0.42;
  const dir = flip ? -1 : 1;
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      <g transform={`translate(${cx} ${baseY}) scale(${dir} 1)`}>
        {/* 头 */}
        <ellipse cx={0} cy={-H * 0.9} rx={H * 0.075} ry={H * 0.095} fill="#04060a" />
        {/* 颈 + 肩 + 躯干（一条闭合路径，肩线是斜的，看起来才像人） */}
        <path d={`M ${-H * 0.05} ${-H * 0.82} L ${-w * 0.5} ${-H * 0.72}
                  L ${-w * 0.42} ${-H * 0.28} L ${-w * 0.3} 0 L ${w * 0.3} 0
                  L ${w * 0.42} ${-H * 0.28} L ${w * 0.5} ${-H * 0.72}
                  L ${H * 0.05} ${-H * 0.82} Z`} fill="#04060a" />
        {rim ? (
          <path d={`M ${-w * 0.5} ${-H * 0.72} L ${-w * 0.42} ${-H * 0.28}
                    L ${-w * 0.3} 0`} fill="none" stroke={rim}
                strokeWidth={Math.max(1, width * 0.0016)} opacity={0.55} />
        ) : null}
      </g>
    </svg>
  );
};

/** 舰队/点阵：一片按透视排布的小点。太空战的"两千艘战舰"。 */
const Fleet = ({ y = 0.78, count = 260, seed = 5, hue = '#cfd8e3',
                 spread = 1.0, t = 1 }: any) => {
  const { width, height } = useVideoConfig();
  const n = N(count, 260, 600);
  const base = height * R(y, 0.78);
  const sp = R(spread, 1.0);
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0 }}>
      {Array.from({ length: n }).map((_, i) => {
        const px = width * (0.5 + (random(`fx${seed}-${i}`) - 0.5) * 1.8 * sp);
        const py = base - height * random(`fy${seed}-${i}`) * 0.22 * sp;
        const r = 0.8 + random(`fr${seed}-${i}`) * 1.6;
        return <circle key={i} cx={px} cy={py} r={r} fill={hue}
                       opacity={0.35 + random(`fo${seed}-${i}`) * 0.5} />;
      })}
    </svg>
  );
};

/** 整镜运镜：把整个场景包起来做缓慢推拉。
 *  **长镜靠它撑住**——一张不动的画面挂 10 秒就是幻灯片；推拉 8% 就"活"了。 */
const Camera = ({ children, z0 = 1, z1 = 1.08, panX = 0, panY = 0 }: any) => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  const p = durationInFrames > 1 ? frame / (durationInFrames - 1) : 0;
  const a = S(z0, 1);
  const b = S(z1, 1.08);
  const s = a + (b - a) * p;
  const dx = Math.max(-1, Math.min(1, panX)) * 40 * (1 - p) * 0.5;
  const dy = Math.max(-1, Math.min(1, panY)) * 30 * (1 - p) * 0.5;
  return (
    <AbsoluteFill style={{ transform: `scale(${s}) translate(${dx}px, ${dy}px)` }}>
      {children}
    </AbsoluteFill>
  );
};

/** 跨镜接力：把「贯穿物件」从上一镜的位置**接到**下一镜的位置。
 *
 *  为什么需要它：每一镜都是自包含组件，切镜时上一镜整个卸载——观众的眼睛断了。
 *  这一层画在 `TransitionSeries` **外面**，只在切点前后各 `dur/2` 帧里出现：
 *  从 A 的位置/大小插值到 B 的位置/大小，两头淡、中间亮。
 *  它不画新东西，只画一团柔光——所以不会抢主体的戏，只负责"跟得住"。
 *
 *  `hops` 由 Python 侧按每镜声明的 `MOTIF_AT` 生成（见 `story.parse_motif_at`）。 */
const SharedMorph = ({ hops = [] }: any) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  return (
    <>
      {hops.map((h: any, i: number) => {
        const half = Math.max(2, h.dur / 2);
        const p = (frame - (h.at - half)) / (half * 2);
        if (p <= 0 || p >= 1) return null;
        const q = p * p * (3 - 2 * p);            // smoothstep：起止都缓
        const a = h.from, b = h.to;
        const x = (a[0] + (b[0] - a[0]) * q) * width;
        const y = (a[1] + (b[1] - a[1]) * q) * height;
        const r = Math.max(1, (a[2] + (b[2] - a[2]) * q) * width);
        const op = Math.sin(p * Math.PI) * 0.55;  // 两头淡、中间亮；峰值别太高
        return (
          <svg key={i} viewBox={`0 0 ${width} ${height}`} width={width} height={height}
               style={{ position: 'absolute', inset: 0, pointerEvents: 'none' }}>
            <defs>
              <radialGradient id={`sm${i}`}>
                <stop offset="0%" stopColor={h.hue} stopOpacity={0.85 * op} />
                <stop offset="52%" stopColor={h.hue} stopOpacity={0.26 * op} />
                <stop offset="100%" stopColor={h.hue} stopOpacity={0} />
              </radialGradient>
            </defs>
            {/* 半径收在 1.7×：2.6× 时整帧被洗白，看着像镜头光斑而不是"那件东西在走" */}
            <circle cx={x} cy={y} r={Math.max(2, r * 1.7)} fill={`url(#sm${i})`} />
            <circle cx={x} cy={y} r={Math.max(1, r * 0.42)} fill={h.hue}
                    opacity={0.85 * op} />
          </svg>
        );
      })}
    </>
  );
};

/** 胶片颗粒：全片统一的一层噪点，压住"太干净"的数字感。 */
const Grain = ({ opacity = 0.06, seed = 3 }: any) => {
  const { width, height } = useVideoConfig();
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0, pointerEvents: 'none' }}>
      {Array.from({ length: 240 }).map((_, i) => (
        <rect key={i} x={random(`gx${seed}-${i}`) * width}
              y={random(`gy${seed}-${i}`) * height}
              width={2 + random(`gw${seed}-${i}`) * 3}
              height={2 + random(`gh${seed}-${i}`) * 3}
              fill={i % 2 ? '#FFFFFF' : '#000000'} opacity={opacity} />
      ))}
    </svg>
  );
};

/** 暗角：四角压暗，把视线收到中间。和 Grain 一起构成"全局层"。 */
const Vignette = ({ strength = 0.55 }: any) => {
  const { width, height } = useVideoConfig();
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
         style={{ position: 'absolute', inset: 0, pointerEvents: 'none' }}>
      <defs>
        <radialGradient id="vg" cx="50%" cy="50%" r="72%">
          <stop offset="55%" stopColor="#000000" stopOpacity={0} />
          <stop offset="100%" stopColor="#000000" stopOpacity={strength} />
        </radialGradient>
      </defs>
      <rect x={0} y={0} width={width} height={height} fill="url(#vg)" />
    </svg>
  );
};

/** 对照表：两三列、最多六行。**这是信息图的主力**，也是模型自己画不出来的那一类——
 *  表格是「数据 → 坐标」的映射，让模型每次重画必然歪（列宽不齐、行高不一、数值不对齐）。
 *  所以它做成**确定性组件**：分镜只给数据，排版由这里算。
 *
 *  `cols` 两到三列；`rows` 每行与 `cols` 等长。第一列左对齐，其余列：能认出是数字
 *  （含 % 与千分位）就右对齐并染成暖色——那一列就是这张表的重点。
 *  `link` 给了文字就在左侧画一条竖虚线 + 端点圆，表示「这些项都出自同一处」。
 *  行逐个淡入，`start + 0.10 + i*0.05`，让眼睛跟着往下走。 */
const CompareTable = ({ title = '', cols = [], rows = [], x = 0.5, y = 0.52,
                        w = 0.46, link = '', t = 1, start = 0.08,
                        hue = '#E8A33D' }: any) => {
  const { width, height } = useVideoConfig();
  const base = Math.min(width, height);
  const p = easeOut(at(t, start, 0.4));
  const cs = (Array.isArray(cols) ? cols : []).map((c: any) => String(c ?? ''));
  const rs = (Array.isArray(rows) ? rows : [])
    .filter((r: any) => Array.isArray(r) && r.length)
    .slice(0, 6)
    .map((r: any) => r.map((c: any) => String(c ?? '')));
  if (!cs.length || !rs.length) return null;
  const nCol = Math.min(3, Math.max(2, cs.length));
  const boxW = width * R(w, 0.46);
  const rowH = base * 0.038;
  const fsHead = base * 0.016;
  const fsCell = base * 0.019;
  const fsTitle = base * 0.022;
  const padX = base * 0.022;
  const isNum = (s: string) => /^[\d.,%+\-]+$/.test(s.trim());
  const left = width * R(x, 0.5) - boxW / 2;
  const top = height * R(y, 0.52) - (rowH * (rs.length + 1)) / 2;
  return (
    <div style={{ position: 'absolute', left, top, width: boxW, opacity: p,
                  fontFamily: TOKENS.fontStack,
                  // **不铺底色**：`dg/no-raw-styled-div` 禁止用 div 带纯色 background
                  // 画色块（要用 SVG rect + 主题色板）。而这里铺一块半透明底本来也
                  // 不是必需的——画面是暗的，白字加描边直接读得清，铺底反而遮画面。
                  // 表格靠一圈细线立起来，跟参考片那种"信息层"一个意思。
                  border: '1px solid rgba(255,255,255,0.14)',
                  borderRadius: base * 0.008,
                  padding: `${base * 0.018}px ${padX}px`,
                  boxSizing: 'border-box' }}>
      {title ? (
        <div style={{ fontSize: fsTitle, color: hue, letterSpacing: '0.12em',
                      marginBottom: base * 0.012 }}>{title}</div>
      ) : null}
      <div style={{ display: 'flex', fontSize: fsHead, color: 'rgba(242,245,248,0.55)',
                    letterSpacing: '0.10em', paddingBottom: base * 0.008,
                    borderBottom: '1px solid rgba(255,255,255,0.14)' }}>
        {cs.slice(0, nCol).map((c: string, i: number) => (
          <div key={i} style={{ flex: i ? 1 : 1.4,
                                textAlign: i ? 'right' : 'left' }}>{c}</div>
        ))}
      </div>
      {rs.map((r: string[], ri: number) => (
        <div key={ri} style={{
          display: 'flex', fontSize: fsCell, height: rowH, alignItems: 'center',
          opacity: easeOut(at(t, start + 0.10 + ri * 0.05, 0.25)),
          borderBottom: ri < rs.length - 1 ? '1px solid rgba(255,255,255,0.07)' : 'none',
        }}>
          {r.slice(0, nCol).map((c: string, i: number) => (
            <div key={i} style={{ flex: i ? 1 : 1.4,
                                  textAlign: i ? 'right' : 'left',
                                  color: i && isNum(c) ? hue : '#F2F5F8',
                                  fontVariantNumeric: 'tabular-nums' }}>{c}</div>
          ))}
        </div>
      ))}
      {link ? (
        <>
          <div style={{ position: 'absolute', left: -base * 0.05, top: base * 0.02,
                        bottom: base * 0.02, width: 0,
                        borderLeft: `1px dashed ${hue}66` }} />
          <div style={{ position: 'absolute', left: -base * 0.05 - base * 0.007,
                        top: base * 0.02, width: base * 0.014, height: base * 0.014,
                        borderRadius: '50%', background: hue, opacity: 0.85 }} />
          <div style={{ position: 'absolute', left: -base * 0.05 - base * 0.09,
                        top: base * 0.016, fontSize: fsHead, color: hue,
                        opacity: 0.9, whiteSpace: 'nowrap' }}>{link}</div>
        </>
      ) : null}
    </div>
  );
};


const MOTIF_AT_01 = { x: 0.62, y: 0.46, r: 0.16 };
const Inner01 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓入缓出的推镜
  const ease = (x: number) => (x < 0.5 ? 2 * x * x : 1 - Math.pow(-2 * x + 2, 2) / 2);
  const push = 1 + 0.06 * ease(Math.min(1, t * 1.15));

  // 主体：一条"薄"的肌束剪影 —— 细长、带纤维纹
  // 建立 → 动：先亮起轮廓，再让纤维纹逐条浮现
  const outlineIn = Math.min(1, t / 0.35);
  const fiberIn = (i: number) => {
    const s = 0.30 + i * 0.055;
    return Math.max(0, Math.min(1, (t - s) / 0.22));
  };

  const cx = width * 0.62;
  const cy = height * 0.46;
  const bw = width * 0.30;   // 半宽
  const bh = height * 0.30;  // 半高

  // 肌束外形：两端收尖的纺锤形
  const bodyPath = `
    M ${cx - bw} ${cy}
    C ${cx - bw * 0.72} ${cy - bh * 0.92}, ${cx + bw * 0.72} ${cy - bh * 0.92}, ${cx + bw} ${cy}
    C ${cx + bw * 0.72} ${cy + bh * 0.92}, ${cx - bw * 0.72} ${cy + bh * 0.92}, ${cx - bw} ${cy}
    Z`;

  // 纤维纹：沿长轴的一组细弧
  const fibers = Array.from({ length: 7 }, (_, i) => {
    const k = (i - 3) / 3; // -1..1
    const y0 = cy + k * bh * 0.62;
    const sag = bh * 0.16 * (1 - Math.abs(k) * 0.55);
    return {
      d: `M ${cx - bw * 0.80} ${y0} Q ${cx} ${y0 + sag} ${cx + bw * 0.80} ${y0}`,
      p: fiberIn(i),
    };
  });

  // 字幕规格
  const fs = Math.min(width, height) * 0.058;
  const capY = height * (1 - 0.080);
  const capText = "薄肌，不是瘦出来的";

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0B0E13", "#0B0E13")` }}>
      <svg
        width={Math.max(0, width)}
        height={Math.max(0, height)}
        viewBox={`0 0 ${width} ${height}`}
        style={{ position: "absolute", inset: 0 }}
      >
        <defs>
          <radialGradient id="glow" cx="0.62" cy="0.46" r="0.55">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.20" />
            <stop offset="55%" stopColor="#7FD4E8" stopOpacity="0.06" />
            <stop offset="100%" stopColor="#0B0E13" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="muscle" x1="0" y1="0" x2="1" y2="0.35">
            <stop offset="0%" stopColor="#1B2A33" />
            <stop offset="42%" stopColor="#2E4A57" />
            <stop offset="72%" stopColor="#3E6474" />
            <stop offset="100%" stopColor="#22343D" />
          </linearGradient>
          <linearGradient id="rim" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.15" />
            <stop offset="50%" stopColor="#E8EDF2" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0.15" />
          </linearGradient>
          <linearGradient id="floor" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0B0E13" stopOpacity="0" />
            <stop offset="100%" stopColor="#05070A" stopOpacity="1" />
          </linearGradient>
          <clipPath id="bodyClip">
            <path d={bodyPath} />
          </clipPath>
        </defs>

        {/* 背景：低地平线 + 冷光晕 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="#0B0E13" />
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#glow)" />
        <rect
          x="0"
          y={height * 0.72}
          width={Math.max(0, width)}
          height={Math.max(0, height * 0.28)}
          fill="url(#floor)"
        />
        {/* 地平线细线 */}
        <line
          x1={width * 0.06}
          y1={height * 0.72}
          x2={width * 0.94}
          y2={height * 0.72}
          stroke="#7FD4E8"
          strokeOpacity={0.18}
          strokeWidth={1}
        />

        {/* 主体组：整体缓推 */}
        <g
          transform={`translate(${cx} ${cy}) scale(${push}) translate(${-cx} ${-cy})`}
        >
          {/* 投影 */}
          <ellipse
            cx={cx}
            cy={cy + bh * 1.02}
            rx={Math.max(0, bw * 0.86)}
            ry={Math.max(0, bh * 0.10)}
            fill="#000000"
            opacity={0.45}
          />

          {/* 肌束本体 */}
          <path
            d={bodyPath}
            fill="url(#muscle)"
            opacity={0.35 + 0.65 * outlineIn}
          />

          {/* 纤维纹（裁剪在体内） */}
          <g clipPath="url(#bodyClip)">
            {fibers.map((f, i) => (
              <path
                key={i}
                d={f.d}
                fill="none"
                stroke="#7FD4E8"
                strokeOpacity={0.55 * f.p}
                strokeWidth={Math.max(1, width * 0.0022)}
                strokeLinecap="round"
              />
            ))}
            {/* 高光带 */}
            <ellipse
              cx={cx - bw * 0.18}
              cy={cy - bh * 0.34}
              rx={Math.max(0, bw * 0.52)}
              ry={Math.max(0, bh * 0.16)}
              fill="#E8EDF2"
              opacity={0.10 * outlineIn}
            />
          </g>

          {/* 轮廓描边 */}
          <path
            d={bodyPath}
            fill="none"
            stroke="url(#rim)"
            strokeWidth={Math.max(1.2, width * 0.0032)}
            strokeOpacity={outlineIn}
          />

          {/* 两端肌腱细线 */}
          <line
            x1={cx - bw * 1.02}
            y1={cy}
            x2={cx - bw * 0.98}
            y2={cy}
            stroke="#E8EDF2"
            strokeOpacity={0.5 * outlineIn}
            strokeWidth={Math.max(1, width * 0.002)}
          />
          <line
            x1={cx + bw * 0.98}
            y1={cy}
            x2={cx + bw * 1.02}
            y2={cy}
            stroke="#E8EDF2"
            strokeOpacity={0.5 * outlineIn}
            strokeWidth={Math.max(1, width * 0.002)}
          />
        </g>

        {/* 字幕：直接压在画面上，无底衬 */}
        <text
          x={width / 2}
          y={capY}
          textAnchor="middle"
          dominantBaseline="alphabetic"
          fontFamily={TOKENS.fontStack}
          fontSize={fs}
          fontWeight={500}
          fill="#E8EDF2"
          letterSpacing={fs * 0.04}
        >
          {capText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S01 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#05070c', '#05070c')` }}>
      <Inner01 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_02 = { x: 0.5, y: 0.42, r: 0.16 };
const Inner02 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓推：0 -> 1
  const push = 1 + 0.06 * t;
  // 线条"点亮"进度：先建立躯干，再亮线条
  const bodyIn = Math.min(1, t / 0.35);
  const lineIn = Math.max(0, Math.min(1, (t - 0.3) / 0.5));

  const cx = width * 0.5;
  const cy = height * 0.42;
  const s = Math.min(width, height) * 0.001;

  // 躯干轮廓（侧身剪影，抽象化）
  const torso = `
    M ${cx - 120 * s} ${cy + 210 * s}
    C ${cx - 150 * s} ${cy + 60 * s}, ${cx - 130 * s} ${cy - 90 * s}, ${cx - 70 * s} ${cy - 170 * s}
    C ${cx - 30 * s} ${cy - 220 * s}, ${cx + 40 * s} ${cy - 215 * s}, ${cx + 80 * s} ${cy - 160 * s}
    C ${cx + 130 * s} ${cy - 90 * s}, ${cx + 140 * s} ${cy + 70 * s}, ${cx + 110 * s} ${cy + 210 * s}
    Z
  `;

  // 肌肉线条（几道弧线，冷青高光）
  const lines = [
    `M ${cx - 95 * s} ${cy - 120 * s} C ${cx - 40 * s} ${cy - 150 * s}, ${cx + 30 * s} ${cy - 145 * s}, ${cx + 70 * s} ${cy - 110 * s}`,
    `M ${cx - 105 * s} ${cy - 40 * s} C ${cx - 45 * s} ${cy - 70 * s}, ${cx + 35 * s} ${cy - 65 * s}, ${cx + 85 * s} ${cy - 25 * s}`,
    `M ${cx - 100 * s} ${cy + 45 * s} C ${cx - 40 * s} ${cy + 15 * s}, ${cx + 40 * s} ${cy + 20 * s}, ${cx + 90 * s} ${cy + 60 * s}`,
    `M ${cx - 85 * s} ${cy + 130 * s} C ${cx - 30 * s} ${cy + 100 * s}, ${cx + 35 * s} ${cy + 105 * s}, ${cx + 80 * s} ${cy + 145 * s}`,
  ];

  const fontSize = Math.min(width, height) * 0.058;
  const captionY = height * (1 - 0.080);

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0B0E13", "#0B0E13")` }}>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        width={Math.max(0, width)}
        height={Math.max(0, height)}
        style={{ position: "absolute", inset: 0 }}
      >
        <defs>
          <radialGradient id="glow" cx="50%" cy="42%" r="55%">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.22" />
            <stop offset="60%" stopColor="#7FD4E8" stopOpacity="0.05" />
            <stop offset="100%" stopColor="#0B0E13" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="bodyFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1A222C" />
            <stop offset="100%" stopColor="#0E131A" />
          </linearGradient>
          <linearGradient id="lineGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.15" />
            <stop offset="50%" stopColor="#E8EDF2" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0.15" />
          </linearGradient>
          <clipPath id="bodyClip">
            <path d={torso} />
          </clipPath>
        </defs>

        {/* 背景光晕 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#glow)" />

        {/* 地平线低 */}
        <line
          x1={0}
          y1={height * 0.86}
          x2={width}
          y2={height * 0.86}
          stroke="#7FD4E8"
          strokeOpacity="0.12"
          strokeWidth={1}
        />

        <g transform={`translate(${cx} ${cy}) scale(${push}) translate(${-cx} ${-cy})`}>
          {/* 躯干剪影 */}
          <path
            d={torso}
            fill="url(#bodyFill)"
            stroke="#7FD4E8"
            strokeOpacity={0.35 * bodyIn}
            strokeWidth={1.5}
            opacity={0.4 + 0.6 * bodyIn}
          />

          {/* 肌肉线条：逐条点亮 */}
          <g clipPath="url(#bodyClip)">
            {lines.map((d, i) => {
              const local = Math.max(0, Math.min(1, (lineIn - i * 0.12) / 0.4));
              return (
                <path
                  key={i}
                  d={d}
                  fill="none"
                  stroke="url(#lineGrad)"
                  strokeWidth={2.2}
                  strokeLinecap="round"
                  strokeDasharray="400"
                  strokeDashoffset={400 * (1 - local)}
                  opacity={0.9}
                />
              );
            })}
          </g>

          {/* 高光点：体脂低处的骨点 */}
          <circle
            cx={cx - 60 * s}
            cy={cy - 150 * s}
            r={Math.max(0, 3.5)}
            fill="#E8EDF2"
            opacity={0.85 * lineIn}
          />
          <circle
            cx={cx + 55 * s}
            cy={cy - 130 * s}
            r={Math.max(0, 3)}
            fill="#E8EDF2"
            opacity={0.7 * lineIn}
          />
        </g>

        {/* 字幕：题款式，居中偏下 */}
        <text
          x={width * 0.5}
          y={captionY}
          textAnchor="middle"
          fontFamily={TOKENS.fontStack}
          fontSize={fontSize}
          fill="#E8EDF2"
          opacity={0.92}
          letterSpacing={1}
        >
          是低体脂托住的肌肉线条
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S02 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.88)' }}>
        <Inner02 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_03 = { x: 0.5, y: 0.62, r: 0.16 };
const Inner03 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  const { width, height } = useVideoConfig();
  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 缓入缓出
  const ease = (x: number) => (x <= 0 ? 0 : x >= 1 ? 1 : x * x * (3 - 2 * x));

  // 阶段：0-0.28 建立（厚肌块浮现），0.28-0.62 厚肌堆围度（向右上堆叠），
  // 0.62-0.95 薄肌收比例（收窄、拉长、变薄）
  const p1 = ease(Math.min(1, Math.max(0, (t - 0.05) / 0.25)));
  const p2 = ease(Math.min(1, Math.max(0, (t - 0.30) / 0.32)));
  const p3 = ease(Math.min(1, Math.max(0, (t - 0.62) / 0.33)));

  // 主体：一块"肌"的剖面 —— 厚块 → 堆高 → 收薄拉长
  const cx = W * 0.5;
  const baseY = H * 0.66;
  const thickW = W * (0.46 + 0.10 * p2 - 0.20 * p3);
  const thickH = H * (0.16 + 0.10 * p2 - 0.09 * p3);
  const skew = W * (0.02 * p2 - 0.03 * p3);

  // 堆叠层数（厚肌堆围度）
  const layers = 5;
  const layerGap = H * 0.028;

  // 字幕规格
  const fs = short * 0.058;
  const subY = H * (1 - 0.080);
  const subText = '厚肌堆围度，薄肌收比例';

  // 光从左上来
  const lightX = W * 0.18;
  const lightY = H * 0.10;

  return (
    <AbsoluteFill style={{ background: '#0B0E13' }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0.6" y2="1">
            <stop offset="0%" stopColor="#12171F" />
            <stop offset="55%" stopColor="#0B0E13" />
            <stop offset="100%" stopColor="#070A0E" />
          </linearGradient>
          <radialGradient id="keyLight" cx={lightX / W} cy={lightY / H} r="0.75">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.20" />
            <stop offset="45%" stopColor="#7FD4E8" stopOpacity="0.06" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="muscleTop" x1="0" y1="0" x2="0.3" y2="1">
            <stop offset="0%" stopColor="#E8EDF2" />
            <stop offset="60%" stopColor="#9FB4C2" />
            <stop offset="100%" stopColor="#5E7484" />
          </linearGradient>
          <linearGradient id="muscleSide" x1="0" y1="0" x2="1" y2="0.4">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.85" />
            <stop offset="100%" stopColor="#2E4A57" stopOpacity="0.9" />
          </linearGradient>
          <linearGradient id="floorGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1A222C" />
            <stop offset="100%" stopColor="#0B0E13" />
          </linearGradient>
          <linearGradient id="subPlate" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0B0E13" stopOpacity="0.0" />
            <stop offset="35%" stopColor="#0B0E13" stopOpacity="0.72" />
            <stop offset="100%" stopColor="#0B0E13" stopOpacity="0.92" />
          </linearGradient>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#keyLight)" />

        {/* 地平线（低） */}
        <rect x="0" y={H * 0.72} width={Math.max(0, W)} height={Math.max(0, H * 0.28)} fill="url(#floorGrad)" />
        <line
          x1={0}
          y1={H * 0.72}
          x2={W}
          y2={H * 0.72}
          stroke="#7FD4E8"
          strokeOpacity={0.22}
          strokeWidth={1.2}
        />

        {/* 背景细线网格（负空间里的刻度感） */}
        {[0.18, 0.34, 0.5, 0.66, 0.82].map((gx, i) => (
          <line
            key={`g${i}`}
            x1={W * gx}
            y1={H * 0.72}
            x2={W * gx}
            y2={H * 0.72 + H * 0.16}
            stroke="#7FD4E8"
            strokeOpacity={0.07}
            strokeWidth={1}
          />
        ))}

        {/* 主体：厚肌堆叠块 */}
        <g opacity={0.15 + 0.85 * p1}>
          {Array.from({ length: layers }).map((_, i) => {
            const li = layers - 1 - i;
            const appear = Math.min(1, Math.max(0, (p2 * layers - li) / 1));
            const w = thickW * (1 - li * 0.055);
            const h = thickH * (1 - li * 0.10);
            const y = baseY - li * layerGap - h;
            const x = cx - w / 2 + skew * (li / layers);
            const op = 0.25 + 0.75 * appear;
            return (
              <g key={`L${i}`} opacity={op}>
                {/* 侧面（暗） */}
                <polygon
                  points={`${x},${y + h} ${x + w},${y + h} ${x + w + w * 0.06},${y + h - h * 0.22} ${x + w * 0.06},${y + h - h * 0.22}`}
                  fill="url(#muscleSide)"
                  opacity={0.55}
                />
                {/* 顶面（亮） */}
                <polygon
                  points={`${x + w * 0.06},${y + h - h * 0.22} ${x + w + w * 0.06},${y + h - h * 0.22} ${x + w + w * 0.06},${y + h * 0.78 - h * 0.22} ${x + w * 0.06},${y + h * 0.78 - h * 0.22}`}
                  fill="url(#muscleTop)"
                  opacity={0.9}
                />
                {/* 正面 */}
                <rect
                  x={x}
                  y={y}
                  width={Math.max(0, w)}
                  height={Math.max(0, h)}
                  fill="url(#muscleTop)"
                  opacity={0.82}
                  stroke="#E8EDF2"
                  strokeOpacity={0.35}
                  strokeWidth={1}
                />
                {/* 高光细线 */}
                <line
                  x1={x + w * 0.08}
                  y1={y + h * 0.12}
                  x2={x + w * 0.92}
                  y2={y + h * 0.12}
                  stroke="#E8EDF2"
                  strokeOpacity={0.55}
                  strokeWidth={1.4}
                />
              </g>
            );
          })}
        </g>

        {/* 收比例：一条细长的骨白标尺，从厚块右侧延伸出去 */}
        <g opacity={p3}>
          <line
            x1={cx + thickW * 0.5 + W * 0.02}
            y1={baseY - thickH * 0.5}
            x2={cx + thickW * 0.5 + W * 0.02 + W * 0.16 * p3}
            y2={baseY - thickH * 0.5}
            stroke="#7FD4E8"
            strokeWidth={2}
            strokeOpacity={0.85}
          />
          <circle
            cx={cx + thickW * 0.5 + W * 0.02 + W * 0.16 * p3}
            cy={baseY - thickH * 0.5}
            r={Math.max(0, W * 0.008)}
            fill="#7FD4E8"
          />
        </g>

        {/* 字幕底衬（无边框，纯渐变压暗） */}
        <rect
          x={0}
          y={subY - fs * 1.6}
          width={Math.max(0, W)}
          height={Math.max(0, fs * 2.6)}
          fill="url(#subPlate)"
        />

        {/* 字幕：题款式，居中，骨白 */}
        <text
          x={W / 2}
          y={subY}
          textAnchor="middle"
          fontFamily={TOKENS.fontStack}
          fontSize={fs}
          fill="#E8EDF2"
          letterSpacing={fs * 0.06}
        >
          {subText}
        </text>

        {/* 章节标记：右上角细线 + 编号 */}
        <g opacity={0.55}>
          <line
            x1={W * 0.82}
            y1={H * 0.075}
            x2={W * 0.92}
            y2={H * 0.075}
            stroke="#7FD4E8"
            strokeWidth={1.2}
          />
          <text
            x={W * 0.92}
            y={H * 0.075 - fs * 0.28}
            textAnchor="end"
            fontFamily={TOKENS.fontStack}
            fontSize={fs * 0.42}
            fill="#7FD4E8"
            letterSpacing={fs * 0.08}
          >
            03 / 12
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S03 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <Inner03 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_04 = { x: 0.62, y: 0.46, r: 0.16 };

const Inner04 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓推：0 -> 1 的轻微推近
  const push = 1 + 0.06 * t;
  // 主体建立：0.0~0.35 出现，之后缓慢呼吸
  const build = Math.min(1, Math.max(0, (t - 0.02) / 0.33));
  const ease = build * build * (3 - 2 * build);
  // 脂肪层厚度（遮住肌肉的"雾"）
  const fat = 0.55 + 0.45 * ease;
  // 字幕出现
  const capIn = Math.min(1, Math.max(0, (t - 0.42) / 0.22));

  const cx = width * 0.5;
  const cy = height * 0.46;
  const R = width * 0.30;

  // 肌肉纤维（被遮住的"看不见"的部分）
  const fibers: JSX.Element[] = [];
  const N = 9;
  for (let i = 0; i < N; i++) {
    const a = -Math.PI * 0.62 + (i / (N - 1)) * Math.PI * 1.24;
    const x1 = cx + Math.cos(a) * R * 0.30;
    const y1 = cy + Math.sin(a) * R * 0.30;
    const x2 = cx + Math.cos(a) * R * 0.92;
    const y2 = cy + Math.sin(a) * R * 0.92;
    fibers.push(
      <line
        key={i}
        x1={x1}
        y1={y1}
        x2={x2}
        y2={y2}
        stroke="#7FD4E8"
        strokeWidth={width * 0.006}
        strokeLinecap="round"
        opacity={0.55 * (1 - fat * 0.75)}
      />
    );
  }

  const capSize = Math.min(width, height) * 0.058;
  const capY = height * (1 - 0.080);

  return (
    <AbsoluteFill style={{ background: "#0B0E13" }}>
      <svg
        width={Math.max(0, width)}
        height={Math.max(0, height)}
        viewBox={`0 0 ${width} ${height}`}
        style={{ position: "absolute", inset: 0 }}
      >
        <defs>
          <radialGradient id="bgGlow" cx="0.62" cy="0.42" r="0.75">
            <stop offset="0%" stopColor="#16202B" />
            <stop offset="55%" stopColor="#0E141B" />
            <stop offset="100%" stopColor="#0B0E13" />
          </radialGradient>
          <radialGradient id="muscleGrad" cx="0.5" cy="0.45" r="0.6">
            <stop offset="0%" stopColor="#9FE4F2" />
            <stop offset="60%" stopColor="#7FD4E8" />
            <stop offset="100%" stopColor="#3E7C8C" />
          </radialGradient>
          <radialGradient id="fatGrad" cx="0.5" cy="0.5" r="0.55">
            <stop offset="0%" stopColor="#E8EDF2" stopOpacity="0.30" />
            <stop offset="70%" stopColor="#E8EDF2" stopOpacity="0.16" />
            <stop offset="100%" stopColor="#E8EDF2" stopOpacity="0.05" />
          </radialGradient>
          <linearGradient id="rimLight" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#E8EDF2" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0.15" />
          </linearGradient>
          <mask id="fatMask">
            <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="black" />
            <circle cx={cx} cy={cy} r={Math.max(0, R * (0.55 + 0.45 * fat))} fill="white" />
          </mask>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#bgGlow)" />

        {/* 地平线低 */}
        <line
          x1={0}
          y1={height * 0.80}
          x2={width}
          y2={height * 0.80}
          stroke="#1E2A36"
          strokeWidth={1.5}
        />

        <g transform={`translate(${cx} ${cy}) scale(${push}) translate(${-cx} ${-cy})`}>
          {/* 外圈：体脂的"雾" */}
          <circle
            cx={cx}
            cy={cy}
            r={Math.max(0, R * (0.55 + 0.45 * fat))}
            fill="url(#fatGrad)"
            stroke="#E8EDF2"
            strokeOpacity={0.18}
            strokeWidth={1.5}
          />

          {/* 肌肉主体 */}
          <circle
            cx={cx}
            cy={cy}
            r={Math.max(0, R * 0.92)}
            fill="url(#muscleGrad)"
            opacity={0.35 + 0.55 * ease}
          />

          {/* 肌肉纤维 */}
          <g>{fibers}</g>

          {/* 高光弧 */}
          <path
            d={`M ${cx - R * 0.72} ${cy - R * 0.42}
                A ${R * 0.92} ${R * 0.92} 0 0 1 ${cx + R * 0.30} ${cy - R * 0.86}`}
            fill="none"
            stroke="url(#rimLight)"
            strokeWidth={width * 0.012}
            strokeLinecap="round"
            opacity={0.85}
          />

          {/* 中心核 */}
          <circle
            cx={cx}
            cy={cy}
            r={Math.max(0, R * 0.16)}
            fill="#E8EDF2"
            opacity={0.85}
          />
        </g>

        {/* 字幕 */}
        <g opacity={capIn}>
          <text
            x={width * 0.5}
            y={capY}
            textAnchor="middle"
            dominantBaseline="middle"
            fontSize={capSize}
            fontWeight={600}
            fill="#E8EDF2"
            letterSpacing={1}
            style={{ fontFamily: TOKENS.fontStack }}
          >
            体脂高，肌肉再多也看不见
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S04 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <Inner04 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_05 = { x: 0.62, y: 0.44, r: 0.10 };

const Inner05 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 两条曲线的生长进度：先体脂，后肌肉，错开
  const pFat = Math.min(1, Math.max(0, (t - 0.10) / 0.55));
  const pMus = Math.min(1, Math.max(0, (t - 0.34) / 0.55));
  const ease = (x: number) => 1 - Math.pow(1 - x, 3);

  // 图表区域（偏心：偏右下，左侧留大量负空间）
  const gx0 = W * 0.20;
  const gx1 = W * 0.90;
  const gy0 = H * 0.30;
  const gy1 = H * 0.62;

  // 体脂曲线：先升后缓降
  const fatPts: Array<[number, number]> = [];
  const musPts: Array<[number, number]> = [];
  const N = 64;
  for (let i = 0; i <= N; i++) {
    const u = i / N;
    const x = gx0 + (gx1 - gx0) * u;
    // 体脂：起点高，中段抬升，末端回落
    const fy = 0.72 - 0.30 * Math.sin(Math.PI * Math.min(1, u * 1.05)) + 0.10 * u;
    // 肌肉：起点低，稳步上行
    const my = 0.80 - 0.52 * Math.pow(u, 0.85);
    fatPts.push([x, gy0 + (gy1 - gy0) * fy]);
    musPts.push([x, gy0 + (gy1 - gy0) * my]);
  }

  const buildPath = (pts: Array<[number, number]>, p: number) => {
    const n = Math.max(1, Math.floor(pts.length * p));
    let d = `M ${pts[0][0]} ${pts[0][1]}`;
    for (let i = 1; i < n; i++) {
      const [x, y] = pts[i];
      d += ` L ${x} ${y}`;
    }
    return d;
  };

  const fatD = buildPath(fatPts, ease(pFat));
  const musD = buildPath(musPts, ease(pMus));

  // 字幕规格
  const fs = short * 0.058;
  const capY = H * (1 - 0.080);
  const caption = "体脂与肌肉量，是两条曲线";

  // 缓推
  const push = 1 + 0.045 * t;

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0B0E13", "#0B0E13")` }}>
      <svg
        width={Math.max(0, W)}
        height={Math.max(0, H)}
        viewBox={`0 0 ${W} ${H}`}
        style={{ position: "absolute", inset: 0 }}
      >
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0.4" y2="1">
            <stop offset="0%" stopColor="#12171F" />
            <stop offset="60%" stopColor="#0B0E13" />
            <stop offset="100%" stopColor="#080A0E" />
          </linearGradient>
          <linearGradient id="fatGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#E8EDF2" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#E8EDF2" stopOpacity="0.95" />
          </linearGradient>
          <linearGradient id="musGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.45" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="1" />
          </linearGradient>
          <radialGradient id="glow" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.28" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0" />
          </radialGradient>
          <filter id="soft" x="-30%" y="-30%" width="160%" height="160%">
            <feGaussianBlur stdDeviation={short * 0.006} />
          </filter>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />

        {/* 左上冷光晕（光从左上） */}
        <ellipse
          cx={W * 0.12}
          cy={H * 0.10}
          rx={Math.max(0, W * 0.55)}
          ry={Math.max(0, H * 0.30)}
          fill="url(#glow)"
        />

        {/* 缓推组 */}
        <g
          transform={`translate(${W / 2} ${H / 2}) scale(${push}) translate(${-W / 2} ${-H / 2})`}
        >
          {/* 网格：极淡，只做空间暗示 */}
          <g stroke="#7FD4E8" strokeOpacity="0.10" strokeWidth={1}>
            {[0, 0.25, 0.5, 0.75, 1].map((g, i) => (
              <line
                key={`h${i}`}
                x1={gx0}
                y1={gy0 + (gy1 - gy0) * g}
                x2={gx1}
                y2={gy0 + (gy1 - gy0) * g}
              />
            ))}
            {[0, 0.25, 0.5, 0.75, 1].map((g, i) => (
              <line
                key={`v${i}`}
                x1={gx0 + (gx1 - gx0) * g}
                y1={gy0}
                x2={gx0 + (gx1 - gx0) * g}
                y2={gy1}
              />
            ))}
          </g>

          {/* 基线 */}
          <line
            x1={gx0}
            y1={gy1}
            x2={gx1}
            y2={gy1}
            stroke="#E8EDF2"
            strokeOpacity="0.35"
            strokeWidth={1.5}
          />

          {/* 体脂曲线（骨白，先出现） */}
          <path
            d={fatD}
            fill="none"
            stroke="url(#fatGrad)"
            strokeWidth={short * 0.010}
            strokeLinecap="round"
            strokeLinejoin="round"
            filter="url(#soft)"
            opacity={0.5}
          />
          <path
            d={fatD}
            fill="none"
            stroke="url(#fatGrad)"
            strokeWidth={short * 0.0055}
            strokeLinecap="round"
            strokeLinejoin="round"
          />

          {/* 肌肉曲线（冷青，后出现） */}
          <path
            d={musD}
            fill="none"
            stroke="url(#musGrad)"
            strokeWidth={short * 0.012}
            strokeLinecap="round"
            strokeLinejoin="round"
            filter="url(#soft)"
            opacity={0.55}
          />
          <path
            d={musD}
            fill="none"
            stroke="url(#musGrad)"
            strokeWidth={short * 0.0065}
            strokeLinecap="round"
            strokeLinejoin="round"
          />

          {/* 曲线端点：小圆点 */}
          {pFat > 0.02 && (
            <circle
              cx={fatPts[Math.max(0, Math.floor(fatPts.length * ease(pFat)) - 1)][0]}
              cy={fatPts[Math.max(0, Math.floor(fatPts.length * ease(pFat)) - 1)][1]}
              r={Math.max(0, short * 0.008)}
              fill="#E8EDF2"
            />
          )}
          {pMus > 0.02 && (
            <circle
              cx={musPts[Math.max(0, Math.floor(musPts.length * ease(pMus)) - 1)][0]}
              cy={musPts[Math.max(0, Math.floor(musPts.length * ease(pMus)) - 1)][1]}
              r={Math.max(0, short * 0.009)}
              fill="#7FD4E8"
            />
          )}

          {/* 左侧竖轴刻度（细线，短） */}
          <g stroke="#E8EDF2" strokeOpacity="0.28" strokeWidth={1.2}>
            {[0, 0.25, 0.5, 0.75, 1].map((g, i) => (
              <line
                key={`t${i}`}
                x1={gx0 - short * 0.012}
                y1={gy0 + (gy1 - gy0) * g}
                x2={gx0}
                y2={gy0 + (gy1 - gy0) * g}
              />
            ))}
          </g>
        </g>

        {/* 字幕：手写批注感，压在下方负空间 */}
        <text
          x={W / 2}
          y={capY}
          textAnchor="middle"
          fontFamily={TOKENS.fontStack}
          fontSize={fs}
          fill="#E8EDF2"
          letterSpacing={fs * 0.04}
        >
          {caption}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S05 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.80)' }}>
        <Inner05 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_06 = { x: 0.62, y: 0.44, r: 0.16 };

const Inner06 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓入缓出
  const ease = (x: number) => (x <= 0 ? 0 : x >= 1 ? 1 : x * x * (3 - 2 * x));

  // 建立：0.00-0.35 轮廓出现；0.30-0.70 内部填充；0.55-0.90 高光扫过
  const outlineP = ease(Math.min(1, Math.max(0, (t - 0.02) / 0.33)));
  const fillP = ease(Math.min(1, Math.max(0, (t - 0.30) / 0.40)));
  const sweepP = ease(Math.min(1, Math.max(0, (t - 0.55) / 0.35)));

  // 构图：偏心，主体偏右，左侧大量负空间
  const cx = width * 0.62;
  const cy = height * 0.44;
  const R = width * 0.16;

  // 躯干轮廓（简化的侧身剪影，细线描边）
  const bodyPath = `
    M ${cx - R * 0.95} ${cy - R * 1.55}
    C ${cx - R * 0.35} ${cy - R * 1.75}, ${cx + R * 0.55} ${cy - R * 1.55}, ${cx + R * 0.85} ${cy - R * 1.05}
    C ${cx + R * 1.05} ${cy - R * 0.55}, ${cx + R * 0.95} ${cy + R * 0.15}, ${cx + R * 0.70} ${cy + R * 0.75}
    C ${cx + R * 0.45} ${cy + R * 1.35}, ${cx - R * 0.10} ${cy + R * 1.65}, ${cx - R * 0.75} ${cy + R * 1.55}
    C ${cx - R * 1.25} ${cy + R * 1.45}, ${cx - R * 1.45} ${cy + R * 0.85}, ${cx - R * 1.35} ${cy + R * 0.15}
    C ${cx - R * 1.25} ${cy - R * 0.55}, ${cx - R * 1.20} ${cy - R * 1.20}, ${cx - R * 0.95} ${cy - R * 1.55}
    Z
  `;

  // 肌肉线条（适度肌肉的暗示）
  const muscleLines = [
    `M ${cx - R * 0.55} ${cy - R * 0.85} C ${cx - R * 0.15} ${cy - R * 0.65}, ${cx + R * 0.25} ${cy - R * 0.70}, ${cx + R * 0.55} ${cy - R * 0.95}`,
    `M ${cx - R * 0.60} ${cy - R * 0.30} C ${cx - R * 0.20} ${cy - R * 0.10}, ${cx + R * 0.20} ${cy - R * 0.15}, ${cx + R * 0.50} ${cy - R * 0.40}`,
    `M ${cx - R * 0.55} ${cy + R * 0.25} C ${cx - R * 0.15} ${cy + R * 0.45}, ${cx + R * 0.20} ${cy + R * 0.40}, ${cx + R * 0.45} ${cy + R * 0.15}`,
    `M ${cx - R * 0.40} ${cy + R * 0.80} C ${cx - R * 0.05} ${cy + R * 0.95}, ${cx + R * 0.25} ${cy + R * 0.90}, ${cx + R * 0.40} ${cy + R * 0.70}`,
  ];

  // 字幕规格
  const fontSize = Math.min(width, height) * 0.058;
  const captionY = height * (1 - 0.080);
  const captionText = "薄肌的核心：低体脂 + 适度肌肉";

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0B0E13", "#0B0E13")` }}>
      <svg
        width={Math.max(0, width)}
        height={Math.max(0, height)}
        viewBox={`0 0 ${width} ${height}`}
        style={{ position: "absolute", inset: 0 }}
      >
        <defs>
          {/* 背景径向光晕：冷青，从右上打来 */}
          <radialGradient id="bgGlow" cx="0.78" cy="0.22" r="0.75">
            <stop offset="0%" stopColor="#1A2A33" stopOpacity="0.95" />
            <stop offset="55%" stopColor="#101820" stopOpacity="0.85" />
            <stop offset="100%" stopColor="#0B0E13" stopOpacity="1" />
          </radialGradient>

          {/* 躯干填充：冷青到骨白的渐变 */}
          <linearGradient id="bodyFill" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.55" />
            <stop offset="60%" stopColor="#4A8FA0" stopOpacity="0.35" />
            <stop offset="100%" stopColor="#1E3A44" stopOpacity="0.25" />
          </linearGradient>

          {/* 高光扫过遮罩 */}
          <linearGradient id="sweepGrad" x1="0" y1="0" x2="1" y2="0.3">
            <stop offset="0%" stopColor="#E8EDF2" stopOpacity="0" />
            <stop offset="45%" stopColor="#E8EDF2" stopOpacity="0.55" />
            <stop offset="55%" stopColor="#E8EDF2" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#E8EDF2" stopOpacity="0" />
          </linearGradient>

          <clipPath id="bodyClip">
            <path d={bodyPath} />
          </clipPath>

          {/* 字幕底衬：无，纯文字 */}
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#bgGlow)" />

        {/* 背景细线网格：极淡，暗示"体脂刻度" */}
        <g opacity="0.10" stroke="#7FD4E8" strokeWidth="1">
          {Array.from({ length: 7 }).map((_, i) => {
            const y = height * (0.12 + i * 0.11);
            return <line key={i} x1={width * 0.06} y1={y} x2={width * 0.94} y2={y} />;
          })}
        </g>

        {/* 左侧负空间：一条竖直细线 + 小刻度，像测量尺 */}
        <g opacity="0.35" stroke="#7FD4E8" strokeWidth="1.2">
          <line x1={width * 0.10} y1={height * 0.18} x2={width * 0.10} y2={height * 0.72} />
          {Array.from({ length: 9 }).map((_, i) => {
            const y = height * (0.18 + i * 0.0675);
            const long = i % 2 === 0;
            return (
              <line
                key={i}
                x1={width * 0.10}
                y1={y}
                x2={width * (long ? 0.135 : 0.122)}
                y2={y}
              />
            );
          })}
        </g>

        {/* 主体：躯干轮廓（细线描边，逐步画出） */}
        <path
          d={bodyPath}
          fill="none"
          stroke="#7FD4E8"
          strokeWidth={2.2}
          strokeLinecap="round"
          strokeLinejoin="round"
          pathLength={1}
          strokeDasharray={1}
          strokeDashoffset={1 - outlineP}
          opacity={0.9}
        />

        {/* 主体填充：内部渐变，随 fillP 显现 */}
        <g clipPath="url(#bodyClip)" opacity={fillP}>
          <rect
            x={cx - R * 2}
            y={cy - R * 2}
            width={Math.max(0, R * 4)}
            height={Math.max(0, R * 4)}
            fill="url(#bodyFill)"
          />
          {/* 肌肉线条 */}
          <g
            stroke="#E8EDF2"
            strokeWidth={1.4}
            fill="none"
            strokeLinecap="round"
            opacity={0.75}
          >
            {muscleLines.map((d, i) => (
              <path
                key={i}
                d={d}
                pathLength={1}
                strokeDasharray={1}
                strokeDashoffset={1 - Math.min(1, Math.max(0, (fillP - i * 0.08) / 0.6))}
              />
            ))}
          </g>
        </g>

        {/* 高光扫过：斜向光带，clip 在躯干内 */}
        <g clipPath="url(#bodyClip)">
          <rect
            x={cx - R * 2 + sweepP * R * 4}
            y={cy - R * 2}
            width={Math.max(0, R * 1.2)}
            height={Math.max(0, R * 4)}
            fill="url(#sweepGrad)"
            opacity={sweepP > 0 && sweepP < 1 ? 0.9 : 0}
            transform={`rotate(-18 ${cx} ${cy})`}
          />
        </g>

        {/* 主体外圈：一圈极淡的冷青辉光 */}
        <ellipse
          cx={cx}
          cy={cy}
          rx={Math.max(0, R * 1.55)}
          ry={Math.max(0, R * 1.85)}
          fill="none"
          stroke="#7FD4E8"
          strokeWidth="1"
          opacity={0.18 * outlineP}
        />

        {/* 字幕：手写批注感，骨白，居中，无底衬 */}
        <text
          x={width * 0.5}
          y={captionY}
          textAnchor="middle"
          dominantBaseline="middle"
          fill="#E8EDF2"
          fontSize={fontSize}
          fontFamily={TOKENS.fontStack}
          letterSpacing={fontSize * 0.04}
          opacity={0.95}
        >
          {captionText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S06 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.50)' }}>
        <Inner06 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_07 = { x: 0.62, y: 0.46, r: 0.16 };
const Inner07 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  const { width, height } = useVideoConfig();
  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 缓动
  const ease = (x: number) => 1 - Math.pow(1 - Math.min(1, Math.max(0, x)), 3);
  const p1 = ease(t / 0.55);          // 主体建立
  const p2 = ease((t - 0.35) / 0.5);  // 细线描出
  const p3 = ease((t - 0.55) / 0.45); // 字幕

  // 主体：一块"围度"的剖面——偏心的大弧块（不是堆叠，是收束）
  const cx = W * 0.62;
  const cy = H * 0.46;
  const R = short * 0.30;

  // 背景分层
  const bgTop = "#0B0E13";
  const bgBot = "#12171F";

  // 字幕规格
  const fs = short * 0.058;
  const subY = H * (1 - 0.080);
  const subColor = "#E8EDF2";

  // 弧块路径：一个被"削"过的圆——右侧饱满，左侧收束
  const arcPath = (rr: number, squash: number) => {
    const pts: string[] = [];
    const N = 64;
    for (let i = 0; i <= N; i++) {
      const a = (i / N) * Math.PI * 2;
      // 左侧收束：x 方向压缩随角度变化
      const k = 1 - 0.42 * Math.max(0, Math.cos(a + Math.PI)); // 左半收
      const x = cx + Math.cos(a) * rr * k;
      const y = cy + Math.sin(a) * rr * squash;
      pts.push(`${i === 0 ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`);
    }
    return pts.join(" ") + " Z";
  };

  const squash = 0.86 + 0.06 * p1;

  return (
    <AbsoluteFill style={{ background: bgTop }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgG" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={bgTop} />
            <stop offset="100%" stopColor={bgBot} />
          </linearGradient>
          <radialGradient id="glowG" cx="0.62" cy="0.46" r="0.55">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.22" />
            <stop offset="60%" stopColor="#7FD4E8" stopOpacity="0.05" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="bodyG" x1="0.2" y1="0.1" x2="0.9" y2="0.95">
            <stop offset="0%" stopColor="#2A3A46" />
            <stop offset="55%" stopColor="#1B2733" />
            <stop offset="100%" stopColor="#0F161E" />
          </linearGradient>
          <linearGradient id="rimG" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0.15" />
          </linearGradient>
          <clipPath id="bodyClip">
            <path d={arcPath(R, squash)} />
          </clipPath>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgG)" />
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#glowG)" />

        {/* 地平线低：一条极细的冷线 */}
        <line
          x1={0}
          y1={H * 0.78}
          x2={W}
          y2={H * 0.78}
          stroke="#7FD4E8"
          strokeOpacity={0.18}
          strokeWidth={1}
        />

        {/* 主体：收束的剖面块 */}
        <g opacity={0.35 + 0.65 * p1}>
          <path d={arcPath(R, squash)} fill="url(#bodyG)" />
          {/* 内部细线：几道"围度"刻度，但被收束——不是堆叠 */}
          <g clipPath="url(#bodyClip)" opacity={0.9 * p2}>
            {[0.30, 0.46, 0.62, 0.78].map((f, i) => {
              const rr = R * f;
              const k = 1 - 0.42 * 0.5;
              return (
                <ellipse
                  key={i}
                  cx={cx}
                  cy={cy}
                  rx={Math.max(0, rr * k)}
                  ry={Math.max(0, rr * squash)}
                  fill="none"
                  stroke="#7FD4E8"
                  strokeOpacity={0.28 + 0.12 * i}
                  strokeWidth={1.2}
                />
              );
            })}
            {/* 高光斜带 */}
            <rect
              x={cx - R}
              y={cy - R}
              width={Math.max(0, R * 2)}
              height={Math.max(0, R * 2)}
              fill="url(#rimG)"
              opacity={0.10}
              transform={`rotate(-28 ${cx} ${cy})`}
            />
          </g>
          {/* 外轮廓描边 */}
          <path
            d={arcPath(R, squash)}
            fill="none"
            stroke="#7FD4E8"
            strokeOpacity={0.85}
            strokeWidth={1.6}
            strokeDasharray={`${R * 6.2 * p2} ${R * 6.2}`}
          />
        </g>

        {/* 收束的"束"：从右侧向中心收的一根细线 + 小点 */}
        <g opacity={p2}>
          <path
            d={`M ${W * 0.90} ${H * 0.30} Q ${W * 0.78} ${H * 0.40} ${cx + R * 0.55} ${cy - R * 0.30}`}
            fill="none"
            stroke="#E8EDF2"
            strokeOpacity={0.55}
            strokeWidth={1.4}
          />
          <circle cx={W * 0.90} cy={H * 0.30} r={Math.max(0, short * 0.008)} fill="#E8EDF2" opacity={0.9} />
        </g>

        {/* 字幕：题款式，右下偏中，无底衬 */}
        <g opacity={p3}>
          <text
            x={W * 0.5}
            y={subY}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontSize={fs}
            fill={subColor}
            letterSpacing={fs * 0.06}
          >
            不是一味堆围度
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S07 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.42)' }}>
        <Inner07 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_08 = { x: 0.72, y: 0.62, r: 0.10 };

const Inner08 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓入缓出的进度
  const ease = (x: number) => (x < 0.5 ? 2 * x * x : 1 - Math.pow(-2 * x + 2, 2) / 2);
  const p = ease(Math.min(1, Math.max(0, t)));

  // 跑步机履带滚动
  const beltOffset = (t * 260) % 40;

  // 人物摆臂/摆腿相位
  const phase = t * Math.PI * 4;
  const legSwing = Math.sin(phase) * 14;
  const armSwing = Math.sin(phase + Math.PI) * 12;

  // 字幕规格
  const shortSide = Math.min(width, height);
  const fontSize = shortSide * 0.058;
  const captionY = height * (1 - 0.080);

  // 机位：轻微推近
  const zoom = 1 + 0.06 * p;
  const camX = width * 0.5;
  const camY = height * 0.5;

  return (
    <AbsoluteFill style={{ background: "#0B0E13" }}>
      <svg
        width={Math.max(0, width)}
        height={Math.max(0, height)}
        viewBox={`0 0 ${width} ${height}`}
        style={{position:"absolute", inset:0, display: "block" }}
      >
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#12161D" />
            <stop offset="55%" stopColor="#0B0E13" />
            <stop offset="100%" stopColor="#070A0E" />
          </linearGradient>
          <radialGradient id="keyLight" cx="0.22" cy="0.18" r="0.75">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.20" />
            <stop offset="45%" stopColor="#7FD4E8" stopOpacity="0.06" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="floorGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1A2029" />
            <stop offset="100%" stopColor="#0A0D12" />
          </linearGradient>
          <linearGradient id="beltGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#2A333F" />
            <stop offset="100%" stopColor="#161C24" />
          </linearGradient>
          <linearGradient id="bodyGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#E8EDF2" />
            <stop offset="100%" stopColor="#9FB0BE" />
          </linearGradient>
          <linearGradient id="rimGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0" />
            <stop offset="60%" stopColor="#7FD4E8" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0.2" />
          </linearGradient>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#bgGrad)" />
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#keyLight)" />

        <g transform={`translate(${camX} ${camY}) scale(${zoom}) translate(${-camX} ${-camY})`}>
          {/* 地平线 / 地面 */}
          <rect x="0" y={height * 0.66} width={Math.max(0, width)} height={Math.max(0, height * 0.34)} fill="url(#floorGrad)" />
          <line
            x1="0"
            y1={height * 0.66}
            x2={width}
            y2={height * 0.66}
            stroke="#7FD4E8"
            strokeOpacity="0.18"
            strokeWidth="1.5"
          />

          {/* 跑步机 */}
          <g>
            {/* 机身底座 */}
            <polygon
              points={`
                ${width * 0.14},${height * 0.70}
                ${width * 0.86},${height * 0.70}
                ${width * 0.80},${height * 0.80}
                ${width * 0.20},${height * 0.80}
              `}
              fill="url(#beltGrad)"
              stroke="#3A4552"
              strokeWidth="1.5"
            />
            {/* 履带纹路 */}
            {Array.from({ length: 14 }).map((_, i) => {
              const x = width * 0.16 + i * (width * 0.68 / 13) + beltOffset * 0.4;
              return (
                <line
                  key={i}
                  x1={x}
                  y1={height * 0.705}
                  x2={x - width * 0.02}
                  y2={height * 0.795}
                  stroke="#4A5766"
                  strokeWidth="1.2"
                  strokeOpacity="0.7"
                />
              );
            })}
            {/* 扶手 */}
            <line
              x1={width * 0.20}
              y1={height * 0.70}
              x2={width * 0.16}
              y2={height * 0.44}
              stroke="#5A6878"
              strokeWidth="4"
              strokeLinecap="round"
            />
            <line
              x1={width * 0.80}
              y1={height * 0.70}
              x2={width * 0.84}
              y2={height * 0.44}
              stroke="#5A6878"
              strokeWidth="4"
              strokeLinecap="round"
            />
            <line
              x1={width * 0.16}
              y1={height * 0.44}
              x2={width * 0.84}
              y2={height * 0.44}
              stroke="#5A6878"
              strokeWidth="4"
              strokeLinecap="round"
            />
            {/* 控制面板 */}
            <rect
              x={width * 0.40}
              y={height * 0.40}
              width={Math.max(0, width * 0.20)}
              height={Math.max(0, height * 0.055)}
              rx="4"
              fill="#1E2630"
              stroke="#7FD4E8"
              strokeOpacity="0.5"
              strokeWidth="1.2"
            />
            <rect
              x={width * 0.43}
              y={height * 0.415}
              width={Math.max(0, width * 0.14)}
              height={Math.max(0, height * 0.022)}
              rx="2"
              fill="#7FD4E8"
              fillOpacity="0.35"
            />
          </g>

          {/* 人物剪影 */}
          <g>
            {/* 腿 */}
            <line
              x1={width * 0.50}
              y1={height * 0.60}
              x2={width * 0.50 + legSwing}
              y2={height * 0.70}
              stroke="url(#bodyGrad)"
              strokeWidth="9"
              strokeLinecap="round"
            />
            <line
              x1={width * 0.50}
              y1={height * 0.60}
              x2={width * 0.50 - legSwing}
              y2={height * 0.70}
              stroke="url(#bodyGrad)"
              strokeWidth="9"
              strokeLinecap="round"
            />
            {/* 躯干 */}
            <line
              x1={width * 0.50}
              y1={height * 0.60}
              x2={width * 0.50}
              y2={height * 0.44}
              stroke="url(#bodyGrad)"
              strokeWidth="14"
              strokeLinecap="round"
            />
            {/* 手臂 */}
            <line
              x1={width * 0.50}
              y1={height * 0.47}
              x2={width * 0.50 + armSwing}
              y2={height * 0.56}
              stroke="url(#bodyGrad)"
              strokeWidth="7"
              strokeLinecap="round"
            />
            <line
              x1={width * 0.50}
              y1={height * 0.47}
              x2={width * 0.50 - armSwing}
              y2={height * 0.56}
              stroke="url(#bodyGrad)"
              strokeWidth="7"
              strokeLinecap="round"
            />
            {/* 头 */}
            <circle
              cx={width * 0.50}
              cy={height * 0.40}
              r={Math.max(0, height * 0.028)}
              fill="url(#bodyGrad)"
            />
            {/* 冷青轮廓光 */}
            <line
              x1={width * 0.50 + 6}
              y1={height * 0.44}
              x2={width * 0.50 + 6}
              y2={height * 0.60}
              stroke="url(#rimGrad)"
              strokeWidth="2.5"
              strokeLinecap="round"
            />
          </g>

          {/* 地面投影 */}
          <ellipse
            cx={width * 0.50}
            cy={height * 0.705}
            rx={Math.max(0, width * 0.10)}
            ry={Math.max(0, height * 0.012)}
            fill="#000"
            fillOpacity="0.45"
          />
        </g>

        {/* 字幕：误区一：只做有氧 */}
        <text
          x={width * 0.5}
          y={captionY}
          textAnchor="middle"
          dominantBaseline="alphabetic"
          fontSize={fontSize}
          fontWeight="600"
          fill="#E8EDF2"
          letterSpacing={fontSize * 0.04}
          style={{ fontFamily: TOKENS.fontStack }}
        >
          误区一：只做有氧
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S08 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.33)' }}>
        <Inner08 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_09 = { x: 0.5, y: 0.62, r: 0.16 };
const Inner09 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  const { width, height } = useVideoConfig();
  const short = Math.min(width, height);

  // 建立 -> 动：0~0.35 建立，0.35~1 变化
  const build = Math.min(1, t / 0.35);
  const move = Math.max(0, Math.min(1, (t - 0.35) / 0.65));

  // 哑铃（那件贯穿的东西）：从画面中偏下，随 move 微微下沉并轻微倾斜
  const cx = width * 0.5;
  const cy = height * 0.62 + move * height * 0.012;
  const tilt = -8 + move * 10; // 度
  const barW = short * 0.30;
  const barH = short * 0.022;
  const plateR = short * 0.075;
  const plateR2 = short * 0.055;

  // 字幕规格
  const fs = short * 0.058;
  const capY = height * (1 - 0.080);
  const capText = "误区二：只练大重量";

  // 光从左上
  const gx = width * 0.18;
  const gy = height * 0.10;

  return (
    <AbsoluteFill style={{ background: "#0B0E13" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="bgGlow" cx="0.2" cy="0.12" r="0.9">
            <stop offset="0%" stopColor="#1B2A33" stopOpacity="0.95" />
            <stop offset="55%" stopColor="#10161D" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#0B0E13" stopOpacity="1" />
          </radialGradient>
          <linearGradient id="plateGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#9FE3F2" />
            <stop offset="45%" stopColor="#7FD4E8" />
            <stop offset="100%" stopColor="#3E7C8C" />
          </linearGradient>
          <linearGradient id="barGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#E8EDF2" />
            <stop offset="50%" stopColor="#A9B6C0" />
            <stop offset="100%" stopColor="#5A6873" />
          </linearGradient>
          <linearGradient id="floorGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#141B23" stopOpacity="0" />
            <stop offset="100%" stopColor="#1E2A34" stopOpacity="0.9" />
          </linearGradient>
          <radialGradient id="shadowGrad" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#000000" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#000000" stopOpacity="0" />
          </radialGradient>
          <filter id="softGlow" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation={short * 0.012} result="b" />
            <feMerge>
              <feMergeNode in="b" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#bgGlow)" />

        {/* 地平线低：地面带 */}
        <rect
          x="0"
          y={height * 0.74}
          width={Math.max(0, width)}
          height={Math.max(0, height * 0.26)}
          fill="url(#floorGrad)"
        />
        <line
          x1="0"
          y1={height * 0.74}
          x2={width}
          y2={height * 0.74}
          stroke="#2C3B47"
          strokeWidth={1.2}
          opacity={0.8}
        />

        {/* 左上冷光斜束 */}
        <polygon
          points={`${gx},${gy} ${width * 0.62},${height * 0.02} ${width * 0.78},${height * 0.30} ${width * 0.30},${height * 0.42}`}
          fill="#7FD4E8"
          opacity={0.05 + 0.05 * build}
        />

        {/* 地面投影 */}
        <ellipse
          cx={cx}
          cy={height * 0.755}
          rx={Math.max(0, short * 0.24)}
          ry={Math.max(0, short * 0.035)}
          fill="url(#shadowGrad)"
          opacity={0.9}
        />

        {/* 哑铃组 */}
        <g transform={`translate(${cx} ${cy}) rotate(${tilt})`}>
          {/* 横杆 */}
          <rect
            x={-barW / 2}
            y={-barH / 2}
            width={Math.max(0, barW)}
            height={Math.max(0, barH)}
            rx={Math.max(0, barH / 2)}
            fill="url(#barGrad)"
            stroke="#E8EDF2"
            strokeWidth={1}
            opacity={0.95}
          />
          {/* 左外片 */}
          <ellipse
            cx={-barW / 2 + plateR * 0.35}
            cy={0}
            rx={Math.max(0, plateR * 0.42)}
            ry={Math.max(0, plateR)}
            fill="url(#plateGrad)"
            stroke="#E8EDF2"
            strokeWidth={1.4}
          />
          {/* 左内片 */}
          <ellipse
            cx={-barW / 2 + plateR * 0.95}
            cy={0}
            rx={Math.max(0, plateR2 * 0.42)}
            ry={Math.max(0, plateR2)}
            fill="#5FA9BC"
            stroke="#CFE9F2"
            strokeWidth={1.1}
            opacity={0.95}
          />
          {/* 右内片 */}
          <ellipse
            cx={barW / 2 - plateR * 0.95}
            cy={0}
            rx={Math.max(0, plateR2 * 0.42)}
            ry={Math.max(0, plateR2)}
            fill="#5FA9BC"
            stroke="#CFE9F2"
            strokeWidth={1.1}
            opacity={0.95}
          />
          {/* 右外片 */}
          <ellipse
            cx={barW / 2 - plateR * 0.35}
            cy={0}
            rx={Math.max(0, plateR * 0.42)}
            ry={Math.max(0, plateR)}
            fill="url(#plateGrad)"
            stroke="#E8EDF2"
            strokeWidth={1.4}
          />
          {/* 高光条 */}
          <rect
            x={-barW / 2 + plateR * 0.1}
            y={-barH * 0.18}
            width={Math.max(0, barW - plateR * 0.2)}
            height={Math.max(0, barH * 0.16)}
            rx={Math.max(0, barH * 0.08)}
            fill="#E8EDF2"
            opacity={0.55}
          />
        </g>

        {/* 细线描边：地面刻度线，暗示"重量刻度" */}
        <g opacity={0.35 + 0.25 * build}>
          {[0.12, 0.24, 0.36, 0.48, 0.60, 0.72, 0.84].map((p, i) => (
            <line
              key={i}
              x1={width * p}
              y1={height * 0.74}
              x2={width * p}
              y2={height * 0.74 + (i % 2 === 0 ? short * 0.018 : short * 0.010)}
              stroke="#7FD4E8"
              strokeWidth={1}
            />
          ))}
        </g>

        {/* 字幕：手写批注感，骨白，压在暗底上 */}
        <g>
          <text
            x={width * 0.5}
            y={capY}
            textAnchor="middle"
            dominantBaseline="alphabetic"
            fontFamily={TOKENS.fontStack}
            fontSize={fs}
            fill="#E8EDF2"
            letterSpacing={fs * 0.04}
            opacity={0.55 + 0.45 * build}
          >
            {capText}
          </text>
          {/* 批注下划线，冷青细线 */}
          <line
            x1={width * 0.5 - fs * 3.1}
            y1={capY + fs * 0.28}
            x2={width * 0.5 + fs * 3.1}
            y2={capY + fs * 0.28}
            stroke="#7FD4E8"
            strokeWidth={1.4}
            opacity={0.5 * build}
          />
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S09 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.40)' }}>
        <Inner09 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_10 = { x: 0.62, y: 0.46, r: 0.10 };
const Inner10 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓动
  const ease = (x: number) => 1 - Math.pow(1 - x, 3);
  const p1 = ease(Math.min(1, Math.max(0, (t - 0.05) / 0.45)));   // 桌面/盘子建立
  const p2 = ease(Math.min(1, Math.max(0, (t - 0.30) / 0.40)));   // 食物块出现
  const p3 = ease(Math.min(1, Math.max(0, (t - 0.55) / 0.35)));   // 叉子划过 / 划掉
  const p4 = ease(Math.min(1, Math.max(0, (t - 0.62) / 0.30)));   // 字幕

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 主体：一只盘子（俯视偏心右下），盘里几块食物被叉子推开/划掉
  const cx = W * 0.62;
  const cy = H * 0.46;
  const R = short * 0.30;

  // 字幕规格
  const fs = short * 0.058;
  const capY = H * (1 - 0.080);

  const font = TOKENS.fontStack;

  return (
    <AbsoluteFill style={{ background: "#0B0E13" }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="plateG" cx="0.42" cy="0.36" r="0.75">
            <stop offset="0%" stopColor="#1A222C" />
            <stop offset="70%" stopColor="#121821" />
            <stop offset="100%" stopColor="#0B0E13" />
          </radialGradient>
          <radialGradient id="glowG" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="foodG" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#E8EDF2" />
            <stop offset="100%" stopColor="#9FB4C2" />
          </linearGradient>
          <linearGradient id="tableG" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#141B24" />
            <stop offset="100%" stopColor="#0B0E13" />
          </linearGradient>
          <clipPath id="plateClip">
            <circle cx={cx} cy={cy} r={Math.max(0, R)} />
          </clipPath>
        </defs>

        {/* 背景：桌面，低地平线，左上冷光 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#tableG)" />
        <ellipse cx={W * 0.18} cy={H * 0.10} rx={Math.max(0, W * 0.55)} ry={Math.max(0, H * 0.30)} fill="url(#glowG)" />

        {/* 桌面细线（透视暗示） */}
        <line x1="0" y1={H * 0.72} x2={W} y2={H * 0.66} stroke="#1E2833" strokeWidth={1.2} />
        <line x1="0" y1={H * 0.80} x2={W} y2={H * 0.74} stroke="#18212B" strokeWidth={1} />

        {/* 盘子：建立（缩放淡入） */}
        <g opacity={p1} transform={`translate(${cx} ${cy}) scale(${0.86 + 0.14 * p1}) translate(${-cx} ${-cy})`}>
          {/* 盘影 */}
          <ellipse cx={cx + R * 0.06} cy={cy + R * 0.10} rx={Math.max(0, R * 1.02)} ry={Math.max(0, R * 0.98)} fill="#05070A" opacity={0.55} />
          {/* 盘身 */}
          <circle cx={cx} cy={cy} r={Math.max(0, R)} fill="url(#plateG)" stroke="#2A3744" strokeWidth={2} />
          {/* 盘沿内圈 */}
          <circle cx={cx} cy={cy} r={Math.max(0, R * 0.80)} fill="none" stroke="#243040" strokeWidth={1.4} />
          {/* 盘面高光弧 */}
          <path
            d={`M ${cx - R * 0.62} ${cy - R * 0.42} A ${R * 0.78} ${R * 0.78} 0 0 1 ${cx + R * 0.10} ${cy - R * 0.74}`}
            fill="none" stroke="#7FD4E8" strokeWidth={2.2} strokeLinecap="round" opacity={0.55}
          />

          {/* 盘中食物块：三块，依次出现 */}
          <g clipPath="url(#plateClip)">
            <g opacity={p2}>
              <rect x={cx - R * 0.42} y={cy - R * 0.30} width={Math.max(0, R * 0.34)} height={Math.max(0, R * 0.26)} rx={Math.max(0, R * 0.05)}
                fill="url(#foodG)" stroke="#0B0E13" strokeWidth={1.5} />
              <rect x={cx - R * 0.02} y={cy - R * 0.44} width={Math.max(0, R * 0.30)} height={Math.max(0, R * 0.22)} rx={Math.max(0, R * 0.05)}
                fill="url(#foodG)" stroke="#0B0E13" strokeWidth={1.5} opacity={0.92} />
              <rect x={cx - R * 0.20} y={cy + R * 0.06} width={Math.max(0, R * 0.38)} height={Math.max(0, R * 0.24)} rx={Math.max(0, R * 0.05)}
                fill="url(#foodG)" stroke="#0B0E13" strokeWidth={1.5} opacity={0.85} />
            </g>

            {/* 叉子划过：一道冷青斜线把食物划掉 */}
            <g opacity={p3}>
              <line
                x1={cx - R * 0.55} y1={cy + R * 0.34}
                x2={cx - R * 0.55 + R * 1.10 * p3} y2={cy + R * 0.34 - R * 0.86 * p3}
                stroke="#7FD4E8" strokeWidth={R * 0.055} strokeLinecap="round" opacity={0.9}
              />
            </g>
          </g>

          {/* 叉子（前景，从右下伸入，随 p3 移动） */}
          <g opacity={p2 * 0.95} transform={`translate(${cx + R * 0.55 - R * 0.30 * p3} ${cy + R * 0.62 - R * 0.30 * p3}) rotate(-38)`}>
            <rect x={-R * 0.035} y={0} width={Math.max(0, R * 0.07)} height={Math.max(0, R * 0.62)} rx={Math.max(0, R * 0.03)} fill="#C9D6E0" stroke="#0B0E13" strokeWidth={1.2} />
            <rect x={-R * 0.10} y={-R * 0.16} width={Math.max(0, R * 0.20)} height={Math.max(0, R * 0.18)} rx={Math.max(0, R * 0.03)} fill="#C9D6E0" stroke="#0B0E13" strokeWidth={1.2} />
            <line x1={-R * 0.05} y1={-R * 0.16} x2={-R * 0.05} y2={-R * 0.02} stroke="#0B0E13" strokeWidth={1.4} />
            <line x1={R * 0.05} y1={-R * 0.16} x2={R * 0.05} y2={-R * 0.02} stroke="#0B0E13" strokeWidth={1.4} />
          </g>
        </g>

        {/* 字幕：误区三：忽略饮食 */}
        <g opacity={p4}>
          <text
            x={W * 0.5}
            y={capY}
            textAnchor="middle"
            fontFamily={font}
            fontSize={fs}
            fontWeight={600}
            fill="#E8EDF2"
            letterSpacing={fs * 0.04}
          >
            误区三：忽略饮食
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S10 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.39)' }}>
        <Inner10 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_11 = { x: 0.5, y: 0.62, r: 0.16 };

const Inner11 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓入缓出的进度
  const ease = (x: number) => (x < 0.5 ? 2 * x * x : 1 - Math.pow(-2 * x + 2, 2) / 2);
  const p = ease(Math.min(1, Math.max(0, t)));

  // 机位：轻微推近 + 上移
  const camScale = 1.0 + 0.06 * p;
  const camY = -10 * p;

  const cx = width * 0.5;
  const cy = height * 0.62;

  // 天平：左盘=练，右盘=吃
  const beamLen = width * 0.30;
  const tilt = (p - 0.5) * 0.10; // 弧度，先左倾后回正
  const beamY = cy - height * 0.10;

  // 左盘（练）位置
  const lx = cx - beamLen * Math.cos(tilt);
  const ly = beamY - beamLen * Math.sin(tilt);
  // 右盘（吃）位置
  const rx = cx + beamLen * Math.cos(tilt);
  const ry = beamY + beamLen * Math.sin(tilt);

  const panR = width * 0.085;
  const panDrop = height * 0.085;

  // 字幕
  const fontSize = Math.min(width, height) * 0.058;
  const captionY = height * (1 - 0.080);
  const caption = "薄肌是练与吃的比例学";

  return (
    <AbsoluteFill style={{ background: "#0B0E13" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow" cx="50%" cy="45%" r="60%">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.16" />
            <stop offset="60%" stopColor="#7FD4E8" stopOpacity="0.04" />
            <stop offset="100%" stopColor="#0B0E13" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="beamGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#E8EDF2" stopOpacity="0.9" />
            <stop offset="50%" stopColor="#7FD4E8" stopOpacity="1" />
            <stop offset="100%" stopColor="#E8EDF2" stopOpacity="0.9" />
          </linearGradient>
          <linearGradient id="panGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#7FD4E8" stopOpacity="0.12" />
          </linearGradient>
          <filter id="soft" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation="6" />
          </filter>
        </defs>

        {/* 背景光晕 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#glow)" />

        {/* 地平线 */}
        <line
          x1={0}
          y1={height * 0.80}
          x2={width}
          y2={height * 0.80}
          stroke="#E8EDF2"
          strokeOpacity="0.10"
          strokeWidth="1"
        />

        <g transform={`translate(${cx}, ${cy + camY}) scale(${camScale}) translate(${-cx}, ${-cy})`}>
          {/* 支架 */}
          <line
            x1={cx}
            y1={beamY}
            x2={cx}
            y2={cy + height * 0.16}
            stroke="#E8EDF2"
            strokeOpacity="0.55"
            strokeWidth="2.5"
          />
          {/* 底座 */}
          <polygon
            points={`${cx - width * 0.10},${cy + height * 0.16} ${cx + width * 0.10},${cy + height * 0.16} ${cx + width * 0.06},${cy + height * 0.185} ${cx - width * 0.06},${cy + height * 0.185}`}
            fill="#E8EDF2"
            fillOpacity="0.18"
            stroke="#E8EDF2"
            strokeOpacity="0.5"
            strokeWidth="1.5"
          />
          {/* 支点 */}
          <circle cx={cx} cy={beamY} r={Math.max(0, width * 0.012)} fill="#7FD4E8" />

          {/* 横梁 */}
          <line
            x1={lx}
            y1={ly}
            x2={rx}
            y2={ry}
            stroke="url(#beamGrad)"
            strokeWidth="4"
            strokeLinecap="round"
          />

          {/* 左吊绳 + 左盘（练） */}
          <line x1={lx} y1={ly} x2={lx} y2={ly + panDrop} stroke="#E8EDF2" strokeOpacity="0.6" strokeWidth="1.5" />
          <ellipse
            cx={lx}
            cy={ly + panDrop}
            rx={Math.max(0, panR)}
            ry={Math.max(0, panR * 0.28)}
            fill="url(#panGrad)"
            stroke="#7FD4E8"
            strokeOpacity="0.85"
            strokeWidth="2"
          />
          {/* 左盘上的哑铃剪影 */}
          <g transform={`translate(${lx}, ${ly + panDrop - panR * 0.55})`}>
            <rect x={-panR * 0.55} y={-3} width={Math.max(0, panR * 1.1)} height={Math.max(0, 6)} rx={Math.max(0, 3)} fill="#E8EDF2" fillOpacity="0.9" />
            <rect x={-panR * 0.62} y={-9} width={Math.max(0, panR * 0.16)} height={Math.max(0, 18)} rx={Math.max(0, 3)} fill="#7FD4E8" />
            <rect x={panR * 0.46} y={-9} width={Math.max(0, panR * 0.16)} height={Math.max(0, 18)} rx={Math.max(0, 3)} fill="#7FD4E8" />
          </g>

          {/* 右吊绳 + 右盘（吃） */}
          <line x1={rx} y1={ry} x2={rx} y2={ry + panDrop} stroke="#E8EDF2" strokeOpacity="0.6" strokeWidth="1.5" />
          <ellipse
            cx={rx}
            cy={ry + panDrop}
            rx={Math.max(0, panR)}
            ry={Math.max(0, panR * 0.28)}
            fill="url(#panGrad)"
            stroke="#7FD4E8"
            strokeOpacity="0.85"
            strokeWidth="2"
          />
          {/* 右盘上的碗/食剪影 */}
          <g transform={`translate(${rx}, ${ry + panDrop - panR * 0.5})`}>
            <path
              d={`M ${-panR * 0.5} 0 Q ${-panR * 0.5} ${panR * 0.55} 0 ${panR * 0.55} Q ${panR * 0.5} ${panR * 0.55} ${panR * 0.5} 0 Z`}
              fill="#E8EDF2"
              fillOpacity="0.9"
            />
            <line x1={-panR * 0.55} y1={0} x2={panR * 0.55} y2={0} stroke="#7FD4E8" strokeWidth="2.5" strokeLinecap="round" />
          </g>

          {/* 刻度弧线（比例学） */}
          <path
            d={`M ${cx - beamLen * 0.9} ${beamY + height * 0.02} A ${beamLen * 0.9} ${beamLen * 0.9} 0 0 1 ${cx + beamLen * 0.9} ${beamY + height * 0.02}`}
            fill="none"
            stroke="#7FD4E8"
            strokeOpacity="0.28"
            strokeWidth="1.5"
            strokeDasharray="3 7"
          />
          {/* 刻度点 */}
          {[-0.6, -0.3, 0, 0.3, 0.6].map((k, i) => {
            const ang = Math.PI / 2 + k * 0.9;
            const rr = beamLen * 0.9;
            return (
              <circle
                key={i}
                cx={cx + rr * Math.cos(ang)}
                cy={beamY + height * 0.02 + rr * Math.sin(ang) * 0.35}
                r={Math.max(0, 2.5)}
                fill="#E8EDF2"
                fillOpacity="0.5"
              />
            );
          })}
        </g>

        {/* 字幕：题款式，居中偏下 */}
        <text
          x={width * 0.5}
          y={captionY}
          textAnchor="middle"
          fontSize={fontSize}
          fill="#E8EDF2"
          fontFamily={TOKENS.fontStack}
          letterSpacing={fontSize * 0.08}
          style={{ paintOrder: "stroke", stroke: "#0B0E13", strokeWidth: fontSize * 0.10, strokeLinejoin: "round" }}
        >
          {caption}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S11 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.67)' }}>
        <Inner11 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_12 = { x: 0.62, y: 0.46, r: 0.10 };

const Inner12 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓推：0 -> 1
  const push = 1 + 0.06 * t;
  // 线条自现：0.15 -> 1
  const reveal = Math.min(1, Math.max(0, (t - 0.12) / 0.62));
  // 高光扫过
  const sweep = Math.min(1, Math.max(0, (t - 0.55) / 0.45));

  const cx = width * 0.62;
  const cy = height * 0.46;
  const bodyH = height * 0.40;
  const bodyW = bodyH * 0.34;

  // 躯干轮廓（侧身，低体脂的收腰）
  const torso = `
    M ${cx - bodyW * 0.52} ${cy - bodyH * 0.50}
    C ${cx - bodyW * 0.62} ${cy - bodyH * 0.22},
      ${cx - bodyW * 0.30} ${cy - bodyH * 0.02},
      ${cx - bodyW * 0.34} ${cy + bodyH * 0.16}
    C ${cx - bodyW * 0.38} ${cy + bodyH * 0.34},
      ${cx - bodyW * 0.20} ${cy + bodyH * 0.50},
      ${cx - bodyW * 0.10} ${cy + bodyH * 0.52}
    L ${cx + bodyW * 0.10} ${cy + bodyH * 0.52}
    C ${cx + bodyW * 0.20} ${cy + bodyH * 0.50},
      ${cx + bodyW * 0.38} ${cy + bodyH * 0.34},
      ${cx + bodyW * 0.34} ${cy + bodyH * 0.16}
    C ${cx + bodyW * 0.30} ${cy - bodyH * 0.02},
      ${cx + bodyW * 0.62} ${cy - bodyH * 0.22},
      ${cx + bodyW * 0.52} ${cy - bodyH * 0.50}
    Z
  `;

  // 肌肉线条（腹直肌、腹外斜肌、胸线）
  const lines = [
    // 胸线
    `M ${cx - bodyW * 0.40} ${cy - bodyH * 0.30} Q ${cx} ${cy - bodyH * 0.22} ${cx + bodyW * 0.40} ${cy - bodyH * 0.30}`,
    // 腹直肌中线
    `M ${cx} ${cy - bodyH * 0.18} L ${cx} ${cy + bodyH * 0.34}`,
    // 腹直肌横纹
    `M ${cx - bodyW * 0.22} ${cy - bodyH * 0.06} Q ${cx} ${cy - bodyH * 0.02} ${cx + bodyW * 0.22} ${cy - bodyH * 0.06}`,
    `M ${cx - bodyW * 0.24} ${cy + bodyH * 0.08} Q ${cx} ${cy + bodyH * 0.12} ${cx + bodyW * 0.24} ${cy + bodyH * 0.08}`,
    `M ${cx - bodyW * 0.22} ${cy + bodyH * 0.22} Q ${cx} ${cy + bodyH * 0.26} ${cx + bodyW * 0.22} ${cy + bodyH * 0.22}`,
    // 腹外斜肌
    `M ${cx - bodyW * 0.34} ${cy + bodyH * 0.02} Q ${cx - bodyW * 0.26} ${cy + bodyH * 0.20} ${cx - bodyW * 0.16} ${cy + bodyH * 0.36}`,
    `M ${cx + bodyW * 0.34} ${cy + bodyH * 0.02} Q ${cx + bodyW * 0.26} ${cy + bodyH * 0.20} ${cx + bodyW * 0.16} ${cy + bodyH * 0.36}`,
  ];

  const lineLen = 400;
  const dash = lineLen * (1 - reveal);

  const fontSize = Math.min(width, height) * 0.058;
  const captionY = height * (1 - 0.080);
  const caption = "低体脂，适度肌肉，线条自现";

  return (
    <AbsoluteFill style={{ background: "#0B0E13" }}>
      <svg
        width={Math.max(0, width)}
        height={Math.max(0, height)}
        viewBox={`0 0 ${width} ${height}`}
        style={{ position: "absolute", inset: 0 }}
      >
        <defs>
          <radialGradient id="glow" cx="0.62" cy="0.42" r="0.55">
            <stop offset="0%" stopColor="#7FD4E8" stopOpacity="0.22" />
            <stop offset="55%" stopColor="#7FD4E8" stopOpacity="0.06" />
            <stop offset="100%" stopColor="#0B0E13" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="bodyFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1A2430" />
            <stop offset="100%" stopColor="#0F151D" />
          </linearGradient>
          <linearGradient id="sweepGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#E8EDF2" stopOpacity="0" />
            <stop offset="50%" stopColor="#E8EDF2" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#E8EDF2" stopOpacity="0" />
          </linearGradient>
          <clipPath id="bodyClip">
            <path d={torso} />
          </clipPath>
          <filter id="soft" x="-20%" y="-20%" width="140%" height="140%">
            <feGaussianBlur stdDeviation={width * 0.006} />
          </filter>
        </defs>

        {/* 背景光晕 */}
        <rect width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#glow)" />

        {/* 背景细网格（低地平线，负空间） */}
        <g stroke="#7FD4E8" strokeOpacity="0.06" strokeWidth="1">
          {Array.from({ length: 9 }).map((_, i) => (
            <line
              key={`h${i}`}
              x1={0}
              y1={height * 0.72 + i * height * 0.035}
              x2={width}
              y2={height * 0.72 + i * height * 0.035}
            />
          ))}
        </g>

        {/* 主体：躯干 */}
        <g transform={`translate(${cx} ${cy}) scale(${push}) translate(${-cx} ${-cy})`}>
          <path d={torso} fill="url(#bodyFill)" stroke="#7FD4E8" strokeWidth={width * 0.0035} strokeOpacity="0.85" />

          {/* 肌肉线条，逐条自现 */}
          <g clipPath="url(#bodyClip)">
            {lines.map((d, i) => (
              <path
                key={i}
                d={d}
                fill="none"
                stroke="#7FD4E8"
                strokeWidth={width * 0.0028}
                strokeOpacity={0.55 + 0.35 * reveal}
                strokeLinecap="round"
                strokeDasharray={lineLen}
                strokeDashoffset={dash + i * 6}
              />
            ))}
          </g>

          {/* 高光扫过 */}
          <g clipPath="url(#bodyClip)">
            <rect
              x={cx - bodyW * 0.9 + sweep * bodyW * 1.8}
              y={cy - bodyH * 0.6}
              width={Math.max(0, bodyW * 0.5)}
              height={Math.max(0, bodyH * 1.2)}
              fill="url(#sweepGrad)"
              opacity={sweep > 0 && sweep < 1 ? 0.9 : 0}
              transform={`rotate(12 ${cx} ${cy})`}
            />
          </g>

          {/* 轮廓描边高光 */}
          <path
            d={torso}
            fill="none"
            stroke="#E8EDF2"
            strokeWidth={width * 0.0018}
            strokeOpacity={0.35 * reveal}
          />
        </g>

        {/* 左侧竖排题款 */}
        <g opacity={0.85}>
          <line
            x1={width * 0.10}
            y1={height * 0.18}
            x2={width * 0.10}
            y2={height * 0.18 + height * 0.16 * reveal}
            stroke="#7FD4E8"
            strokeWidth={width * 0.002}
            strokeOpacity="0.6"
          />
          <text
            x={width * 0.10 + fontSize * 0.9}
            y={height * 0.18 + fontSize * 0.9}
            fill="#7FD4E8"
            fillOpacity={0.75 * reveal}
            fontSize={fontSize * 0.62}
            fontFamily={TOKENS.fontStack}
            letterSpacing={fontSize * 0.12}
          >
            十二
          </text>
        </g>

        {/* 字幕：题款式，居中，底衬 0 */}
        <text
          x={width * 0.5}
          y={captionY}
          textAnchor="middle"
          fill="#E8EDF2"
          fontSize={fontSize}
          fontFamily={TOKENS.fontStack}
          letterSpacing={fontSize * 0.06}
          opacity={Math.min(1, Math.max(0, (t - 0.35) / 0.35))}
        >
          {caption}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S12 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0B0E13', '#0B0E13')` }}>
      <div style={{ filter: 'brightness(1.69)' }}>
        <Inner12 dur={dur} />
      </div>
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};


const Drift: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const frame = useCurrentFrame();
  const x = Math.sin(frame / 97) * 4;
  const y = Math.cos(frame / 131) * 3;
  const s = 1.008;
  return (
    <AbsoluteFill style={{ transform: `translate(${x}px, ${y}px) scale(${s})` }}>
      {children}
    </AbsoluteFill>
  );
};


const GlobalFX: React.FC<{ cuts?: number[]; fx?: string[] }> = ({
  cuts = [], fx = ['grain', 'vignette'],
}) => {
  const frame = useCurrentFrame();
  const { durationInFrames, width, height } = useVideoConfig();
  const t = durationInFrames > 0 ? frame / durationInFrames : 0;
  const on = (k: string) => fx.indexOf(k) >= 0;

  // 3 快门闪：切点前后 1 帧白闪，模拟剪辑点
  const nearCut = on('flash') && cuts.some((c) => Math.abs(frame - c) <= 1);
  // 4 暗场呼吸：整片亮度缓慢起伏
  const breath = 0.03 + 0.03 * Math.sin(t * Math.PI * 6);
  // 2 扫光：每 150 帧斜向扫过一次
  const sweepPos = ((frame % 150) / 150) * 1.6 - 0.3;

  return (
    <>
      {/* 2 扫光 */}
      {on('sweep') ? (
        <div style={{
          position: 'absolute', inset: 0, pointerEvents: 'none',
          backgroundImage: `linear-gradient(115deg, rgba(255,255,255,0) ${sweepPos * 100}%, rgba(255,255,255,0.055) ${sweepPos * 100 + 8}%, rgba(255,255,255,0) ${sweepPos * 100 + 16}%)`,
        }} />
      ) : null}
      {/* 4 暗场呼吸 */}
      {on('breath') ? (
        <div style={{ position: 'absolute', inset: 0, pointerEvents: 'none',
                      backgroundImage: `linear-gradient(rgba(0,0,0,${Math.max(0, breath)}), rgba(0,0,0,${Math.max(0, breath)}))` }} />
      ) : null}
      {/* 3 快门闪 */}
      {nearCut ? (
        <div style={{ position: 'absolute', inset: 0, pointerEvents: 'none',
                      backgroundImage: 'linear-gradient(rgba(255,255,255,0.32), rgba(255,255,255,0.32))' }} />
      ) : null}
      {/* 5 颗粒 + 6 暗角 */}
      {on('grain') ? <Grain opacity={0.05} seed={11} /> : null}
      {on('vignette') ? <Vignette strength={0.48} /> : null}
      {/* 7 扫描线 */}
      {on('scanline') ? (
        <svg viewBox={`0 0 ${width} ${height}`} width={width} height={height}
             style={{ position: 'absolute', inset: 0, pointerEvents: 'none' }}>
          <rect x={0} y={(t * 130) % 100 * height / 100} width={width} height={2}
                fill="#22D3EE" opacity={0.05} />
        </svg>
      ) : null}
    </>
  );
};

const Shot: React.FC = () => (
  <AbsoluteFill style={{ backgroundColor: '#0a0c12' }}>
    <Drift>
      <TransitionSeries>
        <TransitionSeries.Sequence durationInFrames={98}>
          <S01 dur={98} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition presentation={fade()} timing={linearTiming({ durationInFrames: 8 })} />
        <TransitionSeries.Sequence durationInFrames={106}>
          <S02 dur={106} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={120}>
          <S03 dur={120} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={128}>
          <S04 dur={128} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition presentation={fade()} timing={linearTiming({ durationInFrames: 8 })} />
        <TransitionSeries.Sequence durationInFrames={110}>
          <S05 dur={110} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={115}>
          <S06 dur={115} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={98}>
          <S07 dur={98} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition presentation={fade()} timing={linearTiming({ durationInFrames: 8 })} />
        <TransitionSeries.Sequence durationInFrames={105}>
          <S08 dur={105} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={105}>
          <S09 dur={105} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={113}>
          <S10 dur={113} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition presentation={fade()} timing={linearTiming({ durationInFrames: 8 })} />
        <TransitionSeries.Sequence durationInFrames={105}>
          <S11 dur={105} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={119}>
          <S12 dur={119} />
        </TransitionSeries.Sequence>
      </TransitionSeries>
    </Drift>
    <GlobalFX cuts={[94, 196, 316, 440, 546, 661, 755, 856, 961, 1070, 1171]} fx={[]} />
  </AbsoluteFill>
);

export default Shot;
