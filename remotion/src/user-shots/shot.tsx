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


const MOTIF_AT_01 = { x: 0.22, y: 0.20, r: 0.10 };
const Inner01 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;
  const short = Math.min(width, height);

  // 日期数字：0~0.42 从中央放大，0.42~0.72 缩回左上角，之后停住
  const grow = Math.min(1, t / 0.42);
  const easeGrow = 1 - Math.pow(1 - grow, 3);
  const shrink = t < 0.42 ? 0 : Math.min(1, (t - 0.42) / 0.30);
  const easeShrink = 1 - Math.pow(1 - shrink, 3);

  const startScale = 0.35 + 3.4 * easeGrow;
  const endScale = 0.62;
  const scale = startScale + (endScale - startScale) * easeShrink;

  const cx0 = width * 0.5;
  const cy0 = height * 0.46;
  const cx1 = width * 0.22;
  const cy1 = height * 0.20;
  const cx = cx0 + (cx1 - cx0) * easeShrink;
  const cy = cy0 + (cy1 - cy0) * easeShrink;

  // 播放键脉冲
  const pulse = 0.5 + 0.5 * Math.sin(t * Math.PI * 5.2);
  const pulse2 = 0.5 + 0.5 * Math.sin(t * Math.PI * 5.2 - 1.1);
  const btnR = short * 0.085;
  const bx = width * 0.80;
  const by = height * 0.845;

  // 字幕规格
  const fs = short * 0.045;
  const capY = height * (1 - 0.080);
  const capText = "2026年8月29日，一条视频炸了";

  // 网格线
  const gridCols = 6;
  const gridRows = 9;

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glowG" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.55" />
            <stop offset="55%" stopColor="#B6FF3C" stopOpacity="0.12" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="glowO" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.85" />
            <stop offset="60%" stopColor="#FF7A2F" stopOpacity="0.18" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="numG" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#E6FFB0" />
            <stop offset="45%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#6FBF1E" />
          </linearGradient>
          <linearGradient id="capBg" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0A0C0B" stopOpacity="0" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0.92" />
          </linearGradient>
          <filter id="soft" x="-40%" y="-40%" width="180%" height="180%">
            <feGaussianBlur stdDeviation={short * 0.012} />
          </filter>
        </defs>

        {/* 背景：杂志网格 */}
        <g opacity="0.16" stroke="#B6FF3C" strokeWidth="1">
          {Array.from({ length: gridCols - 1 }).map((_, i) => (
            <line
              key={`v${i}`}
              x1={(width / gridCols) * (i + 1)}
              y1={0}
              x2={(width / gridCols) * (i + 1)}
              y2={height}
            />
          ))}
          {Array.from({ length: gridRows - 1 }).map((_, i) => (
            <line
              key={`h${i}`}
              x1={0}
              y1={(height / gridRows) * (i + 1)}
              x2={width}
              y2={(height / gridRows) * (i + 1)}
            />
          ))}
        </g>

        {/* 左上角暗块，给缩回的数字一个落点 */}
        <rect x={0} y={0} width={Math.max(0, width * 0.46)} height={Math.max(0, height * 0.30)} fill="#0F1410" opacity="0.9" />
        <rect
          x={width * 0.02}
          y={height * 0.055}
          width={Math.max(0, width * 0.40)}
          height={Math.max(0, height * 0.19)}
          fill="none"
          stroke="#B6FF3C"
          strokeWidth="1.5"
          opacity={0.35 + 0.25 * easeShrink}
        />

        {/* 中央光晕 */}
        <ellipse
          cx={cx}
          cy={cy}
          rx={Math.max(0, short * 0.55 * (0.6 + 0.4 * easeGrow))}
          ry={Math.max(0, short * 0.55 * (0.6 + 0.4 * easeGrow))}
          fill="url(#glowG)"
          opacity={0.9 - 0.45 * easeShrink}
        />

        {/* 日期数字 */}
        <g transform={`translate(${cx} ${cy}) scale(${scale})`}>
          <text
            x={0}
            y={0}
            textAnchor="middle"
            dominantBaseline="central"
            fontFamily={TOKENS.fontStack}
            fontWeight="900"
            fontSize={short * 0.30}
            fill="url(#numG)"
            letterSpacing={-short * 0.006}
          >
            08.29
          </text>
          <text
            x={0}
            y={short * 0.20}
            textAnchor="middle"
            dominantBaseline="central"
            fontFamily={TOKENS.fontStack}
            fontWeight="700"
            fontSize={short * 0.075}
            fill="#B6FF3C"
            opacity="0.85"
            letterSpacing={short * 0.012}
          >
            2026
          </text>
        </g>

        {/* 数字下方的细线 */}
        <line
          x1={cx - short * 0.22 * scale}
          y1={cy + short * 0.30 * scale}
          x2={cx + short * 0.22 * scale}
          y2={cy + short * 0.30 * scale}
          stroke="#B6FF3C"
          strokeWidth="2"
          opacity={0.5 * (1 - easeShrink * 0.6)}
        />

        {/* 右下角播放键 */}
        <g>
          <circle cx={bx} cy={by} r={Math.max(0, btnR * (1.9 + 0.5 * pulse))} fill="url(#glowO)" opacity={0.55} />
          <circle
            cx={bx}
            cy={by}
            r={Math.max(0, btnR * (1.25 + 0.22 * pulse2))}
            fill="none"
            stroke="#FF7A2F"
            strokeWidth="2"
            opacity={0.35 + 0.35 * pulse2}
          />
          <circle cx={bx} cy={by} r={Math.max(0, btnR)} fill="#FF7A2F" />
          <circle cx={bx} cy={by} r={Math.max(0, btnR * 0.82)} fill="#0A0C0B" opacity="0.18" />
          <polygon
            points={`${bx - btnR * 0.28},${by - btnR * 0.42} ${bx - btnR * 0.28},${by + btnR * 0.42} ${bx + btnR * 0.46},${by}`}
            fill="#0A0C0B"
          />
        </g>

        {/* 字幕底衬 */}
        <rect
          x={0}
          y={capY - fs * 1.5}
          width={Math.max(0, width)}
          height={Math.max(0, fs * 2.6)}
          fill="url(#capBg)"
        />
        <text
          x={width * 0.5}
          y={capY}
          textAnchor="middle"
          dominantBaseline="alphabetic"
          fontFamily={TOKENS.fontStack}
          fontWeight="700"
          fontSize={fs}
          fill="#F2F5F8"
          opacity={0.25 + 0.75 * Math.min(1, Math.max(0, (t - 0.55) / 0.25))}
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
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner01 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_02 = { x: 0.72, y: 0.46, r: 0.16 };

const Inner02 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 缓入缓出
  const ease = (x: number) => (x < 0 ? 0 : x > 1 ? 1 : x * x * (3 - 2 * x));

  // 阶段：0-0.25 网格建立；0.2-0.5 剪影升起；0.45-0.7 标题竖排落下；0.6-0.85 字幕条；0.8-1 微光扫过
  const gridP = ease((t - 0.02) / 0.28);
  const figP = ease((t - 0.18) / 0.34);
  const titleP = ease((t - 0.42) / 0.3);
  const capP = ease((t - 0.58) / 0.26);
  const sweepP = ease((t - 0.78) / 0.22);

  // 轻微运镜：整体缓慢推近
  const zoom = 1 + 0.045 * ease(t);

  // 网格区域（右侧）
  const gx0 = W * 0.40;
  const gx1 = W * 0.965;
  const gy0 = H * 0.20;
  const gy1 = H * 0.80;

  // 剪影几何
  const cx = W * 0.72;
  const headR = short * 0.062;
  const headY = H * 0.335;
  const shoulderY = headY + headR * 1.55;
  const hipY = H * 0.665;
  const shoulderW = short * 0.115;
  const hipW = short * 0.088;

  // 字幕规格
  const capFont = short * 0.045;
  const capY = H * (1 - 0.080);
  const capText = "百万粉博主邵艾伦发布《为什么我劝所有男人练薄肌？》";

  // 网格线
  const gridLines: { x1: number; y1: number; x2: number; y2: number }[] = [];
  const cols = 9;
  const rows = 13;
  for (let i = 0; i <= cols; i++) {
    const x = gx0 + ((gx1 - gx0) * i) / cols;
    gridLines.push({ x1: x, y1: gy0, x2: x, y2: gy1 });
  }
  for (let j = 0; j <= rows; j++) {
    const y = gy0 + ((gy1 - gy0) * j) / rows;
    gridLines.push({ x1: gx0, y1: y, x2: gx1, y2: y });
  }

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        width={Math.max(0, W)}
        height={Math.max(0, H)}
        style={{position:"absolute", inset:0, display: "block" }}
      >
        <defs>
          <radialGradient id="bgGlow" cx="0.72" cy="0.42" r="0.62">
            <stop offset="0%" stopColor="#16210F" stopOpacity="1" />
            <stop offset="55%" stopColor="#0D120C" stopOpacity="1" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="1" />
          </radialGradient>
          <linearGradient id="gridFade" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.10" />
            <stop offset="45%" stopColor="#B6FF3C" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0.16" />
          </linearGradient>
          <linearGradient id="figGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="1" />
            <stop offset="100%" stopColor="#C24E12" stopOpacity="1" />
          </linearGradient>
          <linearGradient id="sweepGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0" />
            <stop offset="50%" stopColor="#B6FF3C" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </linearGradient>
          <clipPath id="gridClip">
            <rect x={gx0} y={gy0} width={Math.max(0, gx1 - gx0)} height={Math.max(0, gy1 - gy0)} />
          </clipPath>
          <clipPath id="figClip">
            <rect x={0} y={0} width={Math.max(0, W)} height={Math.max(0, H)} />
          </clipPath>
        </defs>

        {/* 背景 */}
        <rect x={0} y={0} width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGlow)" />

        {/* 左侧竖排大标题区：暗色竖条 */}
        <rect
          x={W * 0.045}
          y={H * 0.10}
          width={Math.max(0, W * 0.20)}
          height={Math.max(0, H * 0.72)}
          fill="#0E1310"
          opacity={0.9}
        />
        <rect
          x={W * 0.045}
          y={H * 0.10}
          width={Math.max(0, W * 0.20)}
          height={Math.max(0, H * 0.72)}
          fill="none"
          stroke="#B6FF3C"
          strokeWidth={1.2}
          opacity={0.35 * titleP}
        />

        {/* 竖排标题文字（逐字落下） */}
        <g opacity={titleP}>
          {["薄", "肌", "宣", "言"].map((ch, i) => {
            const p = ease((t - 0.42 - i * 0.05) / 0.22);
            const y = H * 0.155 + i * short * 0.135;
            return (
              <text
                key={i}
                x={W * 0.145}
                y={y + (1 - p) * -short * 0.05}
                fill="#F2F5F8"
                fontSize={short * 0.115}
                fontWeight={800}
                textAnchor="middle"
                opacity={p}
                style={{ fontFamily: TOKENS.fontStack }}
              >
                {ch}
              </text>
            );
          })}
          {/* 竖排小字副标 */}
          <text
            x={W * 0.145}
            y={H * 0.745}
            fill="#B6FF3C"
            fontSize={short * 0.030}
            textAnchor="middle"
            opacity={titleP}
            style={{ fontFamily: TOKENS.fontStack, letterSpacing: 2 }}
          >
            ISSUE 02
          </text>
        </g>

        {/* 网格 */}
        <g clipPath="url(#gridClip)" opacity={gridP}>
          {gridLines.map((l, i) => (
            <line
              key={i}
              x1={l.x1}
              y1={l.y1}
              x2={l.x2}
              y2={l.y2}
              stroke="url(#gridFade)"
              strokeWidth={1}
            />
          ))}
          {/* 网格上的高亮节点 */}
          <circle cx={gx0 + (gx1 - gx0) * 0.5} cy={gy0 + (gy1 - gy0) * 0.5} r={Math.max(0, short * 0.006)} fill="#B6FF3C" opacity={0.9} />
        </g>

        {/* 网格边框 */}
        <rect
          x={gx0}
          y={gy0}
          width={Math.max(0, gx1 - gx0)}
          height={Math.max(0, gy1 - gy0)}
          fill="none"
          stroke="#B6FF3C"
          strokeWidth={1.6}
          opacity={0.5 * gridP}
        />

        {/* 几何人形剪影：圆头 + 梯形躯干 */}
        <g clipPath="url(#figClip)" opacity={figP}>
          {/* 地面投影 */}
          <ellipse
            cx={cx}
            cy={hipY + short * 0.012}
            rx={Math.max(0, short * 0.13)}
            ry={Math.max(0, short * 0.018)}
            fill="#000000"
            opacity={0.55}
          />
          {/* 躯干梯形 */}
          <polygon
            points={`
              ${cx - shoulderW},${shoulderY}
              ${cx + shoulderW},${shoulderY}
              ${cx + hipW},${hipY}
              ${cx - hipW},${hipY}
            `}
            fill="url(#figGrad)"
          />
          {/* 躯干上的荧光绿描边 */}
          <polygon
            points={`
              ${cx - shoulderW},${shoulderY}
              ${cx + shoulderW},${shoulderY}
              ${cx + hipW},${hipY}
              ${cx - hipW},${hipY}
            `}
            fill="none"
            stroke="#B6FF3C"
            strokeWidth={1.4}
            opacity={0.55}
          />
          {/* 头 */}
          <circle cx={cx} cy={headY} r={Math.max(0, headR)} fill="url(#figGrad)" />
          <circle
            cx={cx}
            cy={headY}
            r={Math.max(0, headR)}
            fill="none"
            stroke="#B6FF3C"
            strokeWidth={1.4}
            opacity={0.55}
          />
          {/* 颈部连接 */}
          <rect
            x={cx - headR * 0.32}
            y={headY + headR * 0.85}
            width={Math.max(0, headR * 0.64)}
            height={Math.max(0, shoulderY - (headY + headR * 0.85) + 2)}
            fill="url(#figGrad)"
          />
          {/* 躯干上的杂志式横线（肌理） */}
          {[0.25, 0.45, 0.65].map((f, i) => {
            const y = shoulderY + (hipY - shoulderY) * f;
            const halfW = shoulderW + (hipW - shoulderW) * f;
            return (
              <line
                key={i}
                x1={cx - halfW * 0.7}
                y1={y}
                x2={cx + halfW * 0.7}
                y2={y}
                stroke="#0A0C0B"
                strokeWidth={1.6}
                opacity={0.35}
              />
            );
          })}
        </g>

        {/* 扫光 */}
        <g clipPath="url(#gridClip)" opacity={sweepP}>
          <rect
            x={gx0 + (gx1 - gx0) * (sweepP * 1.2 - 0.1)}
            y={gy0}
            width={Math.max(0, (gx1 - gx0) * 0.22)}
            height={Math.max(0, gy1 - gy0)}
            fill="url(#sweepGrad)"
          />
        </g>

        {/* 右上角小标记 */}
        <g opacity={0.85 * titleP}>
          <rect x={W * 0.80} y={H * 0.055} width={Math.max(0, W * 0.14)} height={Math.max(0, short * 0.028)} fill="#B6FF3C" />
          <text
            x={W * 0.87}
            y={H * 0.055 + short * 0.021}
            fill="#0A0C0B"
            fontSize={short * 0.020}
            fontWeight={800}
            textAnchor="middle"
            style={{ fontFamily: TOKENS.fontStack, letterSpacing: 1 }}
          >
            COVER
          </text>
        </g>

        {/* 字幕底衬 */}
        <g opacity={capP}>
          <rect
            x={W * 0.08}
            y={capY - capFont * 0.95}
            width={Math.max(0, W * 0.84)}
            height={Math.max(0, capFont * 1.55)}
            fill="#000000"
            opacity={0.25}
            rx={Math.max(0, capFont * 0.18)}
          />
          <text
            x={W * 0.5}
            y={capY}
            fill="#F2F5F8"
            fontSize={capFont}
            textAnchor="middle"
            style={{ fontFamily: TOKENS.fontStack, fontWeight: 600 }}
          >
            {capText}
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S02 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner02 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_03 = { x: 0.50, y: 0.56, r: 0.17 };

const Inner03 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 建立 → 动：0~0.18 人形与标签建立，0.18 后标签抖动
  const build = Math.min(1, t / 0.18);
  const ease = 1 - Math.pow(1 - build, 3);

  // 标签抖动（梗图贴纸感）
  const jitterAmp = t > 0.18 ? 1 : 0;
  const jx = Math.sin(t * 47.0) * 3.2 * jitterAmp;
  const jy = Math.cos(t * 39.0) * 2.6 * jitterAmp;
  const jr = Math.sin(t * 31.0) * 2.4 * jitterAmp;

  // 人形轻微呼吸
  const breathe = 1 + Math.sin(t * Math.PI * 2 * 1.1) * 0.008;

  const cx = width * 0.50;
  const cy = height * 0.56;
  const S = width * 0.17; // 人形尺度

  // 字幕规格
  const fs = Math.min(width, height) * 0.045;
  const subY = height * (1 - 0.080);
  const sub = "他自称「薄肌教父」";

  // 标签位置（头顶）
  const tagX = cx + width * 0.055;
  const tagY = cy - S * 1.62;

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glowG" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="bodyG" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#7FBF1E" stopOpacity="0.85" />
          </linearGradient>
          <linearGradient id="tagG" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#FF9A4D" />
            <stop offset="100%" stopColor="#FF7A2F" />
          </linearGradient>
          <pattern id="grid" width={Math.max(0, width * 0.0625)} height={Math.max(0, width * 0.0625)} patternUnits="userSpaceOnUse">
            <path d={`M ${width * 0.0625} 0 L 0 0 0 ${width * 0.0625}`} fill="none" stroke="#B6FF3C" strokeOpacity="0.10" strokeWidth="1" />
          </pattern>
        </defs>

        {/* 背景网格（低地平线，信息密集但留黑边） */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#grid)" />
        {/* 地平线 */}
        <line x1="0" y1={height * 0.80} x2={width} y2={height * 0.80} stroke="#B6FF3C" strokeOpacity="0.28" strokeWidth="1.5" />
        {/* 地面暗块 */}
        <rect x="0" y={height * 0.80} width={Math.max(0, width)} height={Math.max(0, height * 0.20)} fill="#0E1210" />

        {/* 人形光晕 */}
        <ellipse cx={cx} cy={cy} rx={Math.max(0, S * 2.4)} ry={Math.max(0, S * 2.4)} fill="url(#glowG)" opacity={ease} />

        {/* 几何薄肌人形：圆头 + 梯形躯干 + 细四肢 */}
        <g transform={`translate(${cx} ${cy}) scale(${breathe})`} opacity={ease}>
          {/* 腿 */}
          <polygon points={`${-S * 0.30},${S * 0.55} ${-S * 0.10},${S * 0.55} ${-S * 0.14},${S * 1.28} ${-S * 0.34},${S * 1.28}`} fill="url(#bodyG)" />
          <polygon points={`${S * 0.10},${S * 0.55} ${S * 0.30},${S * 0.55} ${S * 0.34},${S * 1.28} ${S * 0.14},${S * 1.28}`} fill="url(#bodyG)" />
          {/* 躯干（梯形，薄肌） */}
          <polygon points={`${-S * 0.52},${-S * 0.42} ${S * 0.52},${-S * 0.42} ${S * 0.34},${S * 0.62} ${-S * 0.34},${S * 0.62}`} fill="url(#bodyG)" />
          {/* 胸肌分割线 */}
          <line x1="0" y1={-S * 0.34} x2="0" y2={S * 0.10} stroke="#0A0C0B" strokeOpacity="0.55" strokeWidth={S * 0.045} />
          <line x1={-S * 0.40} y1={-S * 0.10} x2={S * 0.40} y2={-S * 0.10} stroke="#0A0C0B" strokeOpacity="0.35" strokeWidth={S * 0.035} />
          {/* 手臂 */}
          <polygon points={`${-S * 0.52},${-S * 0.36} ${-S * 0.70},${-S * 0.30} ${-S * 0.66},${S * 0.42} ${-S * 0.50},${S * 0.40}`} fill="url(#bodyG)" />
          <polygon points={`${S * 0.52},${-S * 0.36} ${S * 0.70},${-S * 0.30} ${S * 0.66},${S * 0.42} ${S * 0.50},${S * 0.40}`} fill="url(#bodyG)" />
          {/* 头 */}
          <circle cx="0" cy={-S * 0.78} r={Math.max(0, S * 0.30)} fill="url(#bodyG)" />
          {/* 颈 */}
          <rect x={-S * 0.09} y={-S * 0.50} width={Math.max(0, S * 0.18)} height={Math.max(0, S * 0.12)} fill="url(#bodyG)" />
        </g>

        {/* 头顶暖橙标签「薄肌教父」——梗图贴纸，歪斜抖动 */}
        <g
          transform={`translate(${tagX + jx} ${tagY + jy}) rotate(${-8 + jr})`}
          opacity={ease}
        >
          {/* 贴纸白边 */}
          <rect
            x={-width * 0.155}
            y={-height * 0.032}
            width={Math.max(0, width * 0.31)}
            height={Math.max(0, height * 0.064)}
            rx={Math.max(0, height * 0.010)}
            fill="#F2F5F8"
            opacity="0.92"
          />
          {/* 橙色标签主体 */}
          <rect
            x={-width * 0.148}
            y={-height * 0.026}
            width={Math.max(0, width * 0.296)}
            height={Math.max(0, height * 0.052)}
            rx={Math.max(0, height * 0.008)}
            fill="url(#tagG)"
          />
          {/* 标签文字 */}
          <text
            x="0"
            y={height * 0.012}
            textAnchor="middle"
            fontSize={height * 0.036}
            fontWeight="900"
            fill="#0A0C0B"
            fontFamily={TOKENS.fontStack}
            letterSpacing="1"
          >
            薄肌教父
          </text>
          {/* 贴纸小尖角 */}
          <polygon
            points={`${-width * 0.02},${height * 0.026} ${width * 0.02},${height * 0.026} ${-width * 0.005},${height * 0.048}`}
            fill="#FF7A2F"
          />
        </g>

        {/* 字幕：底衬 + 文字 */}
        <rect
          x={width * 0.5 - (sub.length * fs * 0.52) - fs * 0.5}
          y={subY - fs * 0.95}
          width={Math.max(0, sub.length * fs * 1.04 + fs)}
          height={Math.max(0, fs * 1.5)}
          rx={Math.max(0, fs * 0.18)}
          fill="#0A0C0B"
          opacity="0.25"
        />
        <text
          x={width * 0.5}
          y={subY}
          textAnchor="middle"
          fontSize={fs}
          fill="#F2F5F8"
          fontFamily={TOKENS.fontStack}
          fontWeight="600"
          letterSpacing="0.5"
        >
          {sub}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S03 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner03 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_04 = { x: 0.735, y: 0.455, r: 0.115 };

const Inner04 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 分屏中线
  const splitX = W * 0.5;

  // 左半屏：噪点吞没进度
  const noiseProgress = Math.min(1, Math.max(0, (t - 0.12) / 0.62));
  // 右半屏：箭头生长
  const arrowGrow = Math.min(1, Math.max(0, (t - 0.28) / 0.42));
  // 人形出现
  const figureIn = Math.min(1, Math.max(0, (t - 0.18) / 0.35));

  // 字幕规格
  const fs = short * 0.045;
  const capY = H * (1 - 0.080);
  const capText = "原本是英语博主，AI冲击下转型人生导师";

  // 噪点块（确定性伪随机）
  const rnd = (i: number) => {
    const x = Math.sin(i * 127.1 + 311.7) * 43758.5453;
    return x - Math.floor(x);
  };

  const letters = ["A", "B", "C"];
  const letterY = [H * 0.20, H * 0.36, H * 0.52];

  // 人形几何参数
  const fx = W * 0.735;
  const fy = H * 0.455;
  const headR = short * 0.052;
  const bodyW = short * 0.115;
  const bodyH = short * 0.20;

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="leftBg" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#121614" />
            <stop offset="100%" stopColor="#0A0C0B" />
          </linearGradient>
          <linearGradient id="rightBg" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#141210" />
            <stop offset="100%" stopColor="#0A0C0B" />
          </linearGradient>
          <linearGradient id="arrowGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.15" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="1" />
          </linearGradient>
          <radialGradient id="figureGlow" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.30" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="noiseFade" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#0A0C0B" stopOpacity="0" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0.85" />
          </linearGradient>
          <clipPath id="leftClip">
            <rect x="0" y="0" width={Math.max(0, splitX)} height={Math.max(0, H)} />
          </clipPath>
          <clipPath id="rightClip">
            <rect x={splitX} y="0" width={Math.max(0, W - splitX)} height={Math.max(0, H)} />
          </clipPath>
        </defs>

        {/* 背景分屏 */}
        <rect x="0" y="0" width={Math.max(0, splitX)} height={Math.max(0, H)} fill="url(#leftBg)" />
        <rect x={splitX} y="0" width={Math.max(0, W - splitX)} height={Math.max(0, H)} fill="url(#rightBg)" />

        {/* 杂志网格线（细） */}
        <g opacity="0.10" stroke="#B6FF3C" strokeWidth="1">
          {[0.18, 0.34, 0.5, 0.66, 0.82].map((p, i) => (
            <line key={`h${i}`} x1="0" y1={H * p} x2={W} y2={H * p} />
          ))}
          {[0.12, 0.28, 0.44, 0.6, 0.76, 0.92].map((p, i) => (
            <line key={`v${i}`} x1={W * p} y1="0" x2={W * p} y2={H} />
          ))}
        </g>

        {/* 分屏中缝 */}
        <line
          x1={splitX}
          y1={H * 0.06}
          x2={splitX}
          y2={H * 0.86}
          stroke="#2A2E2B"
          strokeWidth="2"
        />

        {/* ===== 左半屏：ABC 被噪点吞没 ===== */}
        <g clipPath="url(#leftClip)">
          {letters.map((ch, i) => {
            const swallow = Math.min(1, Math.max(0, noiseProgress * 1.5 - i * 0.22));
            const alpha = 1 - swallow * 0.92;
            return (
              <text
                key={ch}
                x={W * 0.16}
                y={letterY[i]}
                fill="#B6FF3C"
                fillOpacity={alpha}
                fontSize={short * 0.155}
                fontFamily={TOKENS.fontStack}
                fontWeight="800"
                letterSpacing={-2}
              >
                {ch}
              </text>
            );
          })}

          {/* 噪点方块群：从左向右吞没 */}
          <g>
            {Array.from({ length: 150 }).map((_, i) => {
              const rx = rnd(i * 3 + 1);
              const ry = rnd(i * 3 + 2);
              const rs = rnd(i * 3 + 3);
              const px = rx * splitX;
              const py = ry * H * 0.82 + H * 0.04;
              const size = 3 + rs * 9;
              // 吞没波前：从左往右
              const wave = noiseProgress * 1.25;
              const local = px / splitX;
              const appear = Math.min(1, Math.max(0, (wave - local * 0.85) * 3.2));
              if (appear <= 0.01) return null;
              const g = 60 + Math.floor(rs * 90);
              return (
                <rect
                  key={`n${i}`}
                  x={px}
                  y={py}
                  width={Math.max(0, size)}
                  height={Math.max(0, size)}
                  fill={`rgb(${g},${g + 4},${g})`}
                  opacity={appear * 0.85}
                />
              );
            })}
          </g>

          {/* 噪点右侧渐隐遮罩 */}
          <rect
            x={splitX * 0.55}
            y="0"
            width={Math.max(0, splitX * 0.45)}
            height={Math.max(0, H)}
            fill="url(#noiseFade)"
            opacity={noiseProgress * 0.9}
          />

          {/* 左半屏小标签 */}
          <text
            x={W * 0.06}
            y={H * 0.075}
            fill="#6E7A6E"
            fontSize={short * 0.026}
            fontFamily={TOKENS.fontStack}
            letterSpacing={3}
          >
            ENGLISH / 2019
          </text>
        </g>

        {/* ===== 右半屏：暖橙箭头 → 几何人形 ===== */}
        <g clipPath="url(#rightClip)">
          {/* 人形光晕 */}
          <circle
            cx={fx}
            cy={fy}
            r={Math.max(0, short * 0.24)}
            fill="url(#figureGlow)"
            opacity={figureIn}
          />

          {/* 箭头：从左侧指向人形 */}
          <g opacity={arrowGrow}>
            <line
              x1={splitX + W * 0.03}
              y1={fy}
              x2={splitX + W * 0.03 + (fx - headR - (splitX + W * 0.03)) * arrowGrow}
              y2={fy}
              stroke="url(#arrowGrad)"
              strokeWidth={short * 0.014}
              strokeLinecap="round"
            />
            <polygon
              points={`
                ${fx - headR - short * 0.005},${fy}
                ${fx - headR - short * 0.045},${fy - short * 0.028}
                ${fx - headR - short * 0.045},${fy + short * 0.028}
              `}
              fill="#FF7A2F"
              opacity={arrowGrow}
            />
          </g>

          {/* 几何薄肌人形 */}
          <g opacity={figureIn}>
            {/* 头 */}
            <circle cx={fx} cy={fy - bodyH * 0.62} r={Math.max(0, headR)} fill="#B6FF3C" />
            {/* 方框眼镜 */}
            <g stroke="#0A0C0B" strokeWidth={short * 0.008} fill="none">
              <rect
                x={fx - headR * 0.72}
                y={fy - bodyH * 0.62 - headR * 0.28}
                width={Math.max(0, headR * 0.62)}
                height={Math.max(0, headR * 0.5)}
                rx={Math.max(0, 2)}
              />
              <rect
                x={fx + headR * 0.10}
                y={fy - bodyH * 0.62 - headR * 0.28}
                width={Math.max(0, headR * 0.62)}
                height={Math.max(0, headR * 0.5)}
                rx={Math.max(0, 2)}
              />
              <line
                x1={fx - headR * 0.10}
                y1={fy - bodyH * 0.62 - headR * 0.03}
                x2={fx + headR * 0.10}
                y2={fy - bodyH * 0.62 - headR * 0.03}
              />
            </g>
            {/* 躯干（梯形，薄肌） */}
            <polygon
              points={`
                ${fx - bodyW * 0.5},${fy - bodyH * 0.10}
                ${fx + bodyW * 0.5},${fy - bodyH * 0.10}
                ${fx + bodyW * 0.34},${fy + bodyH * 0.55}
                ${fx - bodyW * 0.34},${fy + bodyH * 0.55}
              `}
              fill="#B6FF3C"
            />
            {/* 手臂（细线） */}
            <line
              x1={fx - bodyW * 0.5}
              y1={fy - bodyH * 0.02}
              x2={fx - bodyW * 0.78}
              y2={fy + bodyH * 0.30}
              stroke="#B6FF3C"
              strokeWidth={short * 0.012}
              strokeLinecap="round"
            />
            <line
              x1={fx + bodyW * 0.5}
              y1={fy - bodyH * 0.02}
              x2={fx + bodyW * 0.78}
              y2={fy + bodyH * 0.30}
              stroke="#B6FF3C"
              strokeWidth={short * 0.012}
              strokeLinecap="round"
            />
            {/* 腿 */}
            <line
              x1={fx - bodyW * 0.20}
              y1={fy + bodyH * 0.55}
              x2={fx - bodyW * 0.26}
              y2={fy + bodyH * 0.92}
              stroke="#B6FF3C"
              strokeWidth={short * 0.014}
              strokeLinecap="round"
            />
            <line
              x1={fx + bodyW * 0.20}
              y1={fy + bodyH * 0.55}
              x2={fx + bodyW * 0.26}
              y2={fy + bodyH * 0.92}
              stroke="#B6FF3C"
              strokeWidth={short * 0.014}
              strokeLinecap="round"
            />
          </g>

          {/* 右半屏小标签 */}
          <text
            x={splitX + W * 0.04}
            y={H * 0.075}
            fill="#FF7A2F"
            fontSize={short * 0.026}
            fontFamily={TOKENS.fontStack}
            letterSpacing={3}
          >
            MENTOR / 2024
          </text>
        </g>

        {/* ===== 字幕（统一规格） ===== */}
        <g>
          <rect
            x={W * 0.08}
            y={capY - fs * 1.05}
            width={Math.max(0, W * 0.84)}
            height={Math.max(0, fs * 1.75)}
            fill="#0A0C0B"
            opacity="0.25"
            rx={Math.max(0, fs * 0.18)}
          />
          <text
            x={W * 0.5}
            y={capY}
            fill="#F2F5F8"
            fontSize={fs}
            fontFamily={TOKENS.fontStack}
            fontWeight="600"
            textAnchor="middle"
            letterSpacing={0.5}
          >
            {capText}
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
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner04 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_05 = { x: 0.78, y: 0.62, r: 0.10 };
const Inner05 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 网格收缩：0 -> 1 快速收缩
  const gridT = Math.min(1, Math.max(0, (t - 0.05) / 0.45));
  const gridEase = 1 - Math.pow(1 - gridT, 3);
  const gridScale = 1.9 - 0.9 * gridEase;
  const gridOpacity = 0.55 * (1 - gridEase * 0.55);

  // 大叉划过：0.30 -> 0.62
  const slashT = Math.min(1, Math.max(0, (t - 0.30) / 0.32));
  const slashEase = 1 - Math.pow(1 - slashT, 2.2);

  // 术语字块被划后压暗
  const dimT = Math.min(1, Math.max(0, (t - 0.52) / 0.30));

  // 人形淡入
  const figT = Math.min(1, Math.max(0, (t - 0.55) / 0.35));

  // 字幕
  const capT = Math.min(1, Math.max(0, (t - 0.62) / 0.30));

  const short = Math.min(width, height);
  const capSize = short * 0.045;
  const capY = height * (1 - 0.080);
  const capText = "薄肌，不是专业健身术语";

  // 术语字块位置
  const blockX = width * 0.10;
  const blockY = height * 0.30;
  const blockW = width * 0.80;
  const blockH = height * 0.20;

  // 网格
  const gridLines: number[] = [];
  for (let i = 0; i <= 14; i++) gridLines.push(i / 14);

  // 人形几何（薄肌剪影）
  const fx = width * MOTIF_AT_05.x;
  const fy = height * MOTIF_AT_05.y;
  const fr = width * MOTIF_AT_05.r;

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow5" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="slashGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0.95" />
          </linearGradient>
          <linearGradient id="blockGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1A1F1C" />
            <stop offset="100%" stopColor="#121614" />
          </linearGradient>
          <clipPath id="slashClip">
            <rect x="0" y="0" width={Math.max(0, width * slashEase)} height={Math.max(0, height)} />
          </clipPath>
        </defs>

        {/* 背景光晕 */}
        <ellipse cx={width * 0.5} cy={height * 0.42} rx={Math.max(0, width * 0.7)} ry={Math.max(0, height * 0.5)} fill="url(#glow5)" />

        {/* 收缩网格 */}
        <g
          opacity={gridOpacity}
          transform={`translate(${width * 0.5} ${height * 0.42}) scale(${gridScale}) translate(${-width * 0.5} ${-height * 0.42})`}
        >
          {gridLines.map((g, i) => (
            <line
              key={`v${i}`}
              x1={width * g}
              y1={0}
              x2={width * g}
              y2={height}
              stroke="#B6FF3C"
              strokeWidth={1}
              strokeOpacity={0.35}
            />
          ))}
          {gridLines.map((g, i) => (
            <line
              key={`h${i}`}
              x1={0}
              y1={height * g}
              x2={width}
              y2={height * g}
              stroke="#B6FF3C"
              strokeWidth={1}
              strokeOpacity={0.35}
            />
          ))}
        </g>

        {/* 术语字块 */}
        <g opacity={1 - dimT * 0.55}>
          <rect
            x={blockX}
            y={blockY}
            width={Math.max(0, blockW)}
            height={Math.max(0, blockH)}
            fill="url(#blockGrad)"
            stroke="#2A322C"
            strokeWidth={2}
          />
          <rect
            x={blockX}
            y={blockY}
            width={Math.max(0, blockW)}
            height={Math.max(0, 4)}
            fill="#FF7A2F"
            opacity={0.8}
          />
          <text
            x={width * 0.5}
            y={blockY + blockH * 0.62}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontSize={short * 0.085}
            fontWeight={800}
            fill="#F2F5F8"
            letterSpacing={short * 0.008}
          >
            专业术语
          </text>
          <text
            x={blockX + blockW - 12}
            y={blockY + 26}
            textAnchor="end"
            fontFamily={TOKENS.fontStack}
            fontSize={short * 0.022}
            fill="#B6FF3C"
            opacity={0.7}
          >
            JARGON
          </text>
        </g>

        {/* 荧光绿大叉 */}
        <g clipPath="url(#slashClip)">
          <line
            x1={blockX - width * 0.02}
            y1={blockY - height * 0.02}
            x2={blockX + blockW + width * 0.02}
            y2={blockY + blockH + height * 0.02}
            stroke="url(#slashGrad)"
            strokeWidth={short * 0.028}
            strokeLinecap="round"
          />
          <line
            x1={blockX + blockW + width * 0.02}
            y1={blockY - height * 0.02}
            x2={blockX - width * 0.02}
            y2={blockY + blockH + height * 0.02}
            stroke="url(#slashGrad)"
            strokeWidth={short * 0.028}
            strokeLinecap="round"
          />
        </g>

        {/* 几何薄肌人形 */}
        <g opacity={figT}>
          {/* 头 */}
          <circle cx={fx} cy={fy - fr * 1.55} r={Math.max(0, fr * 0.42)} fill="#B6FF3C" opacity={0.92} />
          {/* 躯干（薄肌：窄腰宽肩梯形） */}
          <polygon
            points={`
              ${fx - fr * 0.62},${fy - fr * 1.05}
              ${fx + fr * 0.62},${fy - fr * 1.05}
              ${fx + fr * 0.34},${fy + fr * 0.35}
              ${fx - fr * 0.34},${fy + fr * 0.35}
            `}
            fill="#B6FF3C"
            opacity={0.88}
          />
          {/* 手臂 */}
          <line x1={fx - fr * 0.62} y1={fy - fr * 0.95} x2={fx - fr * 0.95} y2={fy + fr * 0.15} stroke="#B6FF3C" strokeWidth={fr * 0.16} strokeLinecap="round" opacity={0.85} />
          <line x1={fx + fr * 0.62} y1={fy - fr * 0.95} x2={fx + fr * 0.95} y2={fy + fr * 0.15} stroke="#B6FF3C" strokeWidth={fr * 0.16} strokeLinecap="round" opacity={0.85} />
          {/* 腿 */}
          <line x1={fx - fr * 0.22} y1={fy + fr * 0.35} x2={fx - fr * 0.30} y2={fy + fr * 1.35} stroke="#B6FF3C" strokeWidth={fr * 0.18} strokeLinecap="round" opacity={0.85} />
          <line x1={fx + fr * 0.22} y1={fy + fr * 0.35} x2={fx + fr * 0.30} y2={fy + fr * 1.35} stroke="#B6FF3C" strokeWidth={fr * 0.18} strokeLinecap="round" opacity={0.85} />
          {/* 腹肌刻线 */}
          <line x1={fx - fr * 0.18} y1={fy - fr * 0.35} x2={fx + fr * 0.18} y2={fy - fr * 0.35} stroke="#0A0C0B" strokeWidth={fr * 0.05} opacity={0.6} />
          <line x1={fx - fr * 0.16} y1={fy - fr * 0.10} x2={fx + fr * 0.16} y2={fy - fr * 0.10} stroke="#0A0C0B" strokeWidth={fr * 0.05} opacity={0.6} />
        </g>

        {/* 字幕 */}
        <g opacity={capT}>
          <rect
            x={width * 0.5 - (capText.length * capSize * 0.52) / 2 - capSize * 0.4}
            y={capY - capSize * 1.05}
            width={Math.max(0, capText.length * capSize * 0.52 + capSize * 0.8)}
            height={Math.max(0, capSize * 1.5)}
            fill="#0A0C0B"
            opacity={0.25}
            rx={Math.max(0, capSize * 0.15)}
          />
          <text
            x={width * 0.5}
            y={capY}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontSize={capSize}
            fontWeight={600}
            fill="#F2F5F8"
          >
            {capText}
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S05 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner05 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_06 = { x: 0.5, y: 0.46, r: 0.13 };

const Inner06 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 建立 → 动：先出三个剪影，再框选中间，再出字幕
  const appear = Math.min(1, Math.max(0, (t - 0.04) / 0.22));
  const selectIn = Math.min(1, Math.max(0, (t - 0.34) / 0.20));
  const capIn = Math.min(1, Math.max(0, (t - 0.52) / 0.22));

  // 缓推（本镜自己写 AbsoluteFill，所以自己给一点呼吸）
  const push = 1 + 0.035 * t;

  const cx = W * 0.5;
  const baseY = H * 0.70;          // 地平线低
  const figH = H * 0.40;
  const gap = W * 0.235;

  const xs = [cx - gap, cx, cx + gap];

  // 三个几何人形：细线 / 荧光绿轮廓 / 粗块暖橙
  const drawThin = (x: number, k: number) => {
    const h = figH * 0.98;
    const top = baseY - h;
    const sw = Math.max(1.2, short * 0.0035);
    return (
      <g opacity={k} stroke="#8E9A93" strokeWidth={sw} fill="none" strokeLinecap="round">
        <circle cx={x} cy={top + h * 0.085} r={Math.max(0, h * 0.075)} />
        <line x1={x} y1={top + h * 0.17} x2={x} y2={top + h * 0.60} />
        <line x1={x} y1={top + h * 0.26} x2={x - h * 0.13} y2={top + h * 0.50} />
        <line x1={x} y1={top + h * 0.26} x2={x + h * 0.13} y2={top + h * 0.50} />
        <line x1={x} y1={top + h * 0.60} x2={x - h * 0.10} y2={baseY} />
        <line x1={x} y1={top + h * 0.60} x2={x + h * 0.10} y2={baseY} />
      </g>
    );
  };

  const drawMuscle = (x: number, k: number) => {
    const h = figH;
    const top = baseY - h;
    const sw = Math.max(2, short * 0.0075);
    const headR = h * 0.082;
    const shY = top + h * 0.20;
    const hipY = top + h * 0.58;
    const shW = h * 0.155;
    const hipW = h * 0.105;
    return (
      <g opacity={k} stroke="#B6FF3C" strokeWidth={sw} fill="none" strokeLinejoin="round" strokeLinecap="round">
        <circle cx={x} cy={top + headR * 1.15} r={Math.max(0, headR)} />
        {/* 躯干：肩宽腰窄的梯形轮廓 */}
        <path d={`M ${x - shW} ${shY} L ${x + shW} ${shY} L ${x + hipW} ${hipY} L ${x - hipW} ${hipY} Z`} />
        {/* 胸线 */}
        <line x1={x - shW * 0.72} y1={top + h * 0.30} x2={x + shW * 0.72} y2={top + h * 0.30} />
        {/* 腹线 */}
        <line x1={x - hipW * 0.55} y1={top + h * 0.42} x2={x + hipW * 0.55} y2={top + h * 0.42} />
        <line x1={x - hipW * 0.55} y1={top + h * 0.50} x2={x + hipW * 0.55} y2={top + h * 0.50} />
        {/* 手臂 */}
        <path d={`M ${x - shW} ${shY} L ${x - shW * 1.28} ${top + h * 0.44} L ${x - shW * 1.05} ${top + h * 0.62}`} />
        <path d={`M ${x + shW} ${shY} L ${x + shW * 1.28} ${top + h * 0.44} L ${x + shW * 1.05} ${top + h * 0.62}`} />
        {/* 腿 */}
        <path d={`M ${x - hipW * 0.6} ${hipY} L ${x - hipW * 0.85} ${baseY}`} />
        <path d={`M ${x + hipW * 0.6} ${hipY} L ${x + hipW * 0.85} ${baseY}`} />
      </g>
    );
  };

  const drawBulk = (x: number, k: number) => {
    const h = figH * 1.02;
    const top = baseY - h;
    const headR = h * 0.085;
    const shY = top + h * 0.21;
    const hipY = top + h * 0.56;
    const shW = h * 0.20;
    const hipW = h * 0.13;
    return (
      <g opacity={k} fill="#FF7A2F">
        <circle cx={x} cy={top + headR * 1.1} r={Math.max(0, headR)} />
        <path d={`M ${x - shW} ${shY} L ${x + shW} ${shY} L ${x + hipW} ${hipY} L ${x - hipW} ${hipY} Z`} />
        {/* 粗块手臂 */}
        <rect x={x - shW * 1.42} y={shY - h * 0.01} width={Math.max(0, shW * 0.42)} height={Math.max(0, h * 0.30)} rx={Math.max(0, h * 0.03)} />
        <rect x={x + shW * 1.00} y={shY - h * 0.01} width={Math.max(0, shW * 0.42)} height={Math.max(0, h * 0.30)} rx={Math.max(0, h * 0.03)} />
        {/* 粗块腿 */}
        <rect x={x - hipW * 1.05} y={hipY - h * 0.01} width={Math.max(0, hipW * 0.78)} height={Math.max(0, baseY - hipY + h * 0.01)} rx={Math.max(0, h * 0.025)} />
        <rect x={x + hipW * 0.27} y={hipY - h * 0.01} width={Math.max(0, hipW * 0.78)} height={Math.max(0, baseY - hipY + h * 0.01)} rx={Math.max(0, h * 0.025)} />
      </g>
    );
  };

  // 高亮框选（中间那个）
  const boxW = W * 0.30;
  const boxH = figH * 1.16;
  const boxX = xs[1] - boxW / 2;
  const boxY = baseY - figH * 1.06;

  // 字幕规格
  const fs = short * 0.045;
  const capY = H * (1 - 0.080);
  const capText = "低体脂、围度不夸张、线条清晰";

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow6" cx="50%" cy="42%" r="62%">
            <stop offset="0%" stopColor="#1A2418" stopOpacity="1" />
            <stop offset="60%" stopColor="#0E1310" stopOpacity="1" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="1" />
          </radialGradient>
          <linearGradient id="floor6" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#141A15" stopOpacity="1" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="1" />
          </linearGradient>
          <linearGradient id="sel6" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.16" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0.02" />
          </linearGradient>
          <pattern id="grid6" width={Math.max(0, W * 0.0625)} height={Math.max(0, W * 0.0625)} patternUnits="userSpaceOnUse">
            <path d={`M ${W * 0.0625} 0 L 0 0 0 ${W * 0.0625}`} fill="none" stroke="#1E2A22" strokeWidth="1" />
          </pattern>
        </defs>

        <g transform={`translate(${W / 2} ${H * 0.5}) scale(${push}) translate(${-W / 2} ${-H * 0.5})`}>
          {/* 背景：径向光 + 网格 */}
          <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#glow6)" />
          <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#grid6)" opacity="0.55" />

          {/* 地平线 / 地面 */}
          <rect x="0" y={baseY} width={Math.max(0, W)} height={Math.max(0, H - baseY)} fill="url(#floor6)" />
          <line x1="0" y1={baseY} x2={W} y2={baseY} stroke="#2A3A2E" strokeWidth="1.5" />

          {/* 杂志网格刻度 */}
          <g stroke="#243026" strokeWidth="1">
            <line x1={W * 0.08} y1={H * 0.12} x2={W * 0.08} y2={H * 0.88} />
            <line x1={W * 0.92} y1={H * 0.12} x2={W * 0.92} y2={H * 0.88} />
          </g>

          {/* 三个几何人形 */}
          {drawThin(xs[0], appear)}
          {drawMuscle(xs[1], appear)}
          {drawBulk(xs[2], appear)}

          {/* 高亮框选（中间） */}
          <g opacity={selectIn}>
            <rect x={boxX} y={boxY} width={Math.max(0, boxW)} height={Math.max(0, boxH)} fill="url(#sel6)" />
            <rect
              x={boxX}
              y={boxY}
              width={Math.max(0, boxW)}
              height={Math.max(0, boxH)}
              fill="none"
              stroke="#B6FF3C"
              strokeWidth={Math.max(2, short * 0.006)}
            />
            {/* 四角标记 */}
            {[
              [boxX, boxY, 1, 1],
              [boxX + boxW, boxY, -1, 1],
              [boxX, boxY + boxH, 1, -1],
              [boxX + boxW, boxY + boxH, -1, -1],
            ].map(([px, py, sx, sy], i) => {
              const L = boxW * 0.16;
              return (
                <g key={i} stroke="#B6FF3C" strokeWidth={Math.max(2.5, short * 0.008)} fill="none">
                  <line x1={px} y1={py} x2={px + L * sx} y2={py} />
                  <line x1={px} y1={py} x2={px} y2={py + L * sy} />
                </g>
              );
            })}
            {/* 标签 */}
            <rect
              x={boxX}
              y={boxY - short * 0.052}
              width={Math.max(0, boxW * 0.62)}
              height={Math.max(0, short * 0.042)}
              fill="#B6FF3C"
            />
            <text
              x={boxX + boxW * 0.31}
              y={boxY - short * 0.020}
              fill="#0A0C0B"
              fontSize={short * 0.028}
              fontWeight="700"
              textAnchor="middle"
              fontFamily={TOKENS.fontStack}
              letterSpacing={short * 0.002}
            >
              TARGET
            </text>
          </g>

          {/* 底部字幕：底衬 + 文字 */}
          <g opacity={capIn}>
            <rect
              x={W * 0.5 - (capText.length * fs * 0.52) / 2 - fs * 0.5}
              y={capY - fs * 1.05}
              width={Math.max(0, capText.length * fs * 0.52 + fs)}
              height={Math.max(0, fs * 1.55)}
              fill="#000000"
              opacity="0.25"
              rx={Math.max(0, fs * 0.18)}
            />
            <text
              x={W * 0.5}
              y={capY}
              fill="#F2F5F8"
              fontSize={fs}
              textAnchor="middle"
              fontFamily={TOKENS.fontStack}
              fontWeight="600"
              letterSpacing={fs * 0.02}
            >
              {capText}
            </text>
          </g>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S06 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner06 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_07 = { x: 0.5, y: 0.46, r: 0.17 };
const Inner07 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 时间轴：0-0.18 建立；0.18-0.46 外套滑上；0.46-0.62 停住；0.62-0.86 滑下；0.86-1 收尾
  const ease = (x: number) => {
    const c = Math.max(0, Math.min(1, x));
    return c * c * (3 - 2 * c);
  };
  const up = ease((t - 0.18) / 0.28);      // 外套滑上进度
  const down = ease((t - 0.62) / 0.24);    // 外套滑下进度
  const cover = Math.max(0, up - down);    // 净遮盖量 0..1

  const cx = width * 0.5;
  const cy = height * 0.46;
  const bodyW = width * 0.30;
  const bodyH = height * 0.40;

  // 外套矩形：从上方滑入，遮住躯干
  const coatTop = cy - bodyH * 0.52 - (1 - cover) * bodyH * 1.15;
  const coatH = bodyH * 1.05;
  const coatW = bodyW * 1.28;

  // 字幕规格
  const fs = Math.min(width, height) * 0.045;
  const capY = height * (1 - 0.080);
  const capText = "通俗说：穿衣显瘦，脱衣有肉";

  // 网格背景
  const gridStep = width * 0.09;

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0.4" y2="1">
            <stop offset="0%" stopColor="#12160F" />
            <stop offset="55%" stopColor="#0A0C0B" />
            <stop offset="100%" stopColor="#070908" />
          </linearGradient>
          <linearGradient id="coatGrad" x1="0" y1="0" x2="0.2" y2="1">
            <stop offset="0%" stopColor="#2A2E33" />
            <stop offset="60%" stopColor="#1B1F22" />
            <stop offset="100%" stopColor="#121517" />
          </linearGradient>
          <linearGradient id="muscleGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#D6FF6A" />
            <stop offset="55%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#7FC71F" />
          </linearGradient>
          <radialGradient id="glow" cx="0.5" cy="0.42" r="0.55">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.20" />
            <stop offset="60%" stopColor="#B6FF3C" stopOpacity="0.05" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="orangeEdge" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0.15" />
          </linearGradient>
          <clipPath id="bodyClip">
            <rect x={cx - bodyW / 2} y={cy - bodyH / 2} width={Math.max(0, bodyW)} height={Math.max(0, bodyH)} rx={Math.max(0, bodyW * 0.16)} />
          </clipPath>
          <mask id="coatMask">
            <rect x={0} y={0} width={Math.max(0, width)} height={Math.max(0, height)} fill="black" />
            <rect
              x={cx - coatW / 2}
              y={coatTop}
              width={Math.max(0, coatW)}
              height={Math.max(0, coatH)}
              rx={Math.max(0, coatW * 0.10)}
              fill="white"
            />
          </mask>
        </defs>

        {/* 背景 */}
        <rect x={0} y={0} width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#bgGrad)" />

        {/* 杂志网格 */}
        <g stroke="#1E241C" strokeWidth={1} opacity={0.55}>
          {Array.from({ length: Math.ceil(width / gridStep) + 1 }).map((_, i) => (
            <line key={`v${i}`} x1={i * gridStep} y1={0} x2={i * gridStep} y2={height} />
          ))}
          {Array.from({ length: Math.ceil(height / gridStep) + 1 }).map((_, i) => (
            <line key={`h${i}`} x1={0} y1={i * gridStep} x2={width} y2={i * gridStep} />
          ))}
        </g>

        {/* 光晕 */}
        <ellipse cx={cx} cy={cy - bodyH * 0.1} rx={Math.max(0, width * 0.42)} ry={Math.max(0, height * 0.30)} fill="url(#glow)" />

        {/* 左侧竖排标记 */}
        <g opacity={0.85}>
          <rect x={width * 0.055} y={height * 0.14} width={Math.max(0, width * 0.012)} height={Math.max(0, height * 0.10)} fill="#FF7A2F" />
          <text
            x={width * 0.085}
            y={height * 0.155}
            fill="#8A9384"
            fontSize={width * 0.026}
            fontFamily={TOKENS.fontStack}
            letterSpacing={2}
          >
            FIG.07
          </text>
          <text
            x={width * 0.085}
            y={height * 0.185}
            fill="#5E665A"
            fontSize={width * 0.020}
            fontFamily={TOKENS.fontStack}
            letterSpacing={1}
          >
            LAYER / COAT
          </text>
        </g>

        {/* 人形本体（几何薄肌剪影） */}
        <g>
          {/* 头 */}
          <circle cx={cx} cy={cy - bodyH * 0.62} r={Math.max(0, bodyW * 0.20)} fill="#3A4038" stroke="#5A6354" strokeWidth={2} />
          {/* 颈 */}
          <rect x={cx - bodyW * 0.06} y={cy - bodyH * 0.50} width={Math.max(0, bodyW * 0.12)} height={Math.max(0, bodyH * 0.08)} fill="#3A4038" />
          {/* 躯干 */}
          <rect
            x={cx - bodyW / 2}
            y={cy - bodyH / 2}
            width={Math.max(0, bodyW)}
            height={Math.max(0, bodyH)}
            rx={Math.max(0, bodyW * 0.16)}
            fill="#2E342C"
            stroke="#4A5244"
            strokeWidth={2}
          />
          {/* 手臂 */}
          <rect x={cx - bodyW * 0.72} y={cy - bodyH * 0.42} width={Math.max(0, bodyW * 0.16)} height={Math.max(0, bodyH * 0.62)} rx={Math.max(0, bodyW * 0.08)} fill="#333A30" />
          <rect x={cx + bodyW * 0.56} y={cy - bodyH * 0.42} width={Math.max(0, bodyW * 0.16)} height={Math.max(0, bodyH * 0.62)} rx={Math.max(0, bodyW * 0.08)} fill="#333A30" />

          {/* 荧光绿腹肌块（被外套遮住的部分） */}
          <g clipPath="url(#bodyClip)">
            <g fill="url(#muscleGrad)">
              {/* 胸肌两块 */}
              <rect x={cx - bodyW * 0.34} y={cy - bodyH * 0.34} width={Math.max(0, bodyW * 0.30)} height={Math.max(0, bodyH * 0.16)} rx={Math.max(0, bodyW * 0.05)} />
              <rect x={cx + bodyW * 0.04} y={cy - bodyH * 0.34} width={Math.max(0, bodyW * 0.30)} height={Math.max(0, bodyH * 0.16)} rx={Math.max(0, bodyW * 0.05)} />
              {/* 腹肌六块 */}
              <rect x={cx - bodyW * 0.30} y={cy - bodyH * 0.12} width={Math.max(0, bodyW * 0.26)} height={Math.max(0, bodyH * 0.11)} rx={Math.max(0, bodyW * 0.04)} />
              <rect x={cx + bodyW * 0.04} y={cy - bodyH * 0.12} width={Math.max(0, bodyW * 0.26)} height={Math.max(0, bodyH * 0.11)} rx={Math.max(0, bodyW * 0.04)} />
              <rect x={cx - bodyW * 0.30} y={cy + bodyH * 0.02} width={Math.max(0, bodyW * 0.26)} height={Math.max(0, bodyH * 0.11)} rx={Math.max(0, bodyW * 0.04)} />
              <rect x={cx + bodyW * 0.04} y={cy + bodyH * 0.02} width={Math.max(0, bodyW * 0.26)} height={Math.max(0, bodyH * 0.11)} rx={Math.max(0, bodyW * 0.04)} />
              <rect x={cx - bodyW * 0.30} y={cy + bodyH * 0.16} width={Math.max(0, bodyW * 0.26)} height={Math.max(0, bodyH * 0.11)} rx={Math.max(0, bodyW * 0.04)} />
              <rect x={cx + bodyW * 0.04} y={cy + bodyH * 0.16} width={Math.max(0, bodyW * 0.26)} height={Math.max(0, bodyH * 0.11)} rx={Math.max(0, bodyW * 0.04)} />
            </g>
            {/* 肌肉高光边 */}
            <g stroke="#E8FFB0" strokeWidth={1.5} opacity={0.5} fill="none">
              <line x1={cx} y1={cy - bodyH * 0.36} x2={cx} y2={cy + bodyH * 0.28} />
            </g>
          </g>

          {/* 外套矩形（用遮罩滑入滑出） */}
          <g mask="url(#coatMask)">
            <rect
              x={cx - coatW / 2}
              y={coatTop}
              width={Math.max(0, coatW)}
              height={Math.max(0, coatH)}
              rx={Math.max(0, coatW * 0.10)}
              fill="url(#coatGrad)"
              stroke="#4A5244"
              strokeWidth={2}
            />
            {/* 外套翻领 */}
            <path
              d={`M ${cx - coatW * 0.18} ${coatTop + coatH * 0.06}
                  L ${cx} ${coatTop + coatH * 0.30}
                  L ${cx + coatW * 0.18} ${coatTop + coatH * 0.06}`}
              fill="none"
              stroke="#5A6354"
              strokeWidth={2.5}
            />
            {/* 外套纽扣 */}
            <circle cx={cx} cy={coatTop + coatH * 0.52} r={Math.max(0, coatW * 0.022)} fill="#6A7364" />
            <circle cx={cx} cy={coatTop + coatH * 0.68} r={Math.max(0, coatW * 0.022)} fill="#6A7364" />
            {/* 外套高光 */}
            <rect
              x={cx - coatW * 0.44}
              y={coatTop + coatH * 0.04}
              width={Math.max(0, coatW * 0.06)}
              height={Math.max(0, coatH * 0.88)}
              rx={Math.max(0, coatW * 0.03)}
              fill="#3E4640"
              opacity={0.6}
            />
          </g>

          {/* 人形轮廓高亮（薄肌型荧光绿轮廓） */}
          <rect
            x={cx - bodyW / 2}
            y={cy - bodyH / 2}
            width={Math.max(0, bodyW)}
            height={Math.max(0, bodyH)}
            rx={Math.max(0, bodyW * 0.16)}
            fill="none"
            stroke="#B6FF3C"
            strokeWidth={2.5}
            opacity={0.55}
          />
        </g>

        {/* 右侧标注：遮盖状态指示 */}
        <g>
          <rect
            x={width * 0.80}
            y={height * 0.20}
            width={Math.max(0, width * 0.13)}
            height={Math.max(0, height * 0.055)}
            rx={Math.max(0, 4)}
            fill="#12160F"
            stroke="#FF7A2F"
            strokeWidth={1.5}
          />
          <text
            x={width * 0.865}
            y={height * 0.238}
            fill="#FF7A2F"
            fontSize={width * 0.024}
            fontFamily={TOKENS.fontStack}
            textAnchor="middle"
            letterSpacing={1}
          >
            {cover > 0.5 ? "COVERED" : "EXPOSED"}
          </text>
        </g>

        {/* 底部字幕 */}
        <g>
          <rect
            x={width * 0.5 - (capText.length * fs * 0.52) / 2 - fs * 0.4}
            y={capY - fs * 0.95}
            width={Math.max(0, capText.length * fs * 0.52 + fs * 0.8)}
            height={Math.max(0, fs * 1.5)}
            rx={Math.max(0, fs * 0.2)}
            fill="#000000"
            opacity={0.25}
          />
          <text
            x={width * 0.5}
            y={capY}
            fill="#F2F5F8"
            fontSize={fs}
            fontFamily={TOKENS.fontStack}
            textAnchor="middle"
            letterSpacing={1}
          >
            {capText}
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
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner07 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_08 = { x: 0.235, y: 0.615, r: 0.075 };
const Inner08 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  const { width, height } = useVideoConfig();
  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 时间轴
  const cardIn = Math.min(1, Math.max(0, (t - 0.10) / 0.34));      // 引号卡片滑入
  const cardEase = 1 - Math.pow(1 - cardIn, 3);
  const quoteIn = Math.min(1, Math.max(0, (t - 0.34) / 0.30));     // 引文逐行
  const figShrink = Math.min(1, Math.max(0, (t - 0.06) / 0.42));   // 人形缩小成剪影
  const figEase = 1 - Math.pow(1 - figShrink, 3);
  const lineGrow = Math.min(1, Math.max(0, (t - 0.20) / 0.40));    // 地平线生长
  const capIn = Math.min(1, Math.max(0, (t - 0.52) / 0.26));       // 字幕

  // 地平线
  const horizonY = H * 0.735;

  // 人形：从大（上一镜的尺度感）缩到小剪影
  const figScale = 1 - 0.62 * figEase;
  const figCX = W * (0.30 - 0.065 * figEase);
  const figBaseY = H * 0.735;
  const figH = H * 0.30 * figScale;
  const figW = figH * 0.34;
  const figAlpha = 0.95 - 0.45 * figEase; // 缩小时变暗成剪影

  // 卡片
  const cardW = W * 0.60;
  const cardH = H * 0.40;
  const cardX = W * 0.355 + (1 - cardEase) * W * 0.55;
  const cardY = H * 0.175;

  // 字幕规格
  const capSize = short * 0.045;
  const capY = H * (1 - 0.080);
  const capText = "北体大讲师姜磊：这是大众审美，不是健身术语";

  const fontStack = TOKENS.fontStack;

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0A0C0B" />
            <stop offset="62%" stopColor="#101512" />
            <stop offset="100%" stopColor="#070908" />
          </linearGradient>
          <linearGradient id="floorGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1A2318" />
            <stop offset="100%" stopColor="#0A0C0B" />
          </linearGradient>
          <linearGradient id="cardGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#F2F5F8" />
            <stop offset="100%" stopColor="#D9E0E6" />
          </linearGradient>
          <linearGradient id="greenGlow" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0.15" />
          </linearGradient>
          <radialGradient id="halo" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <filter id="soft" x="-40%" y="-40%" width="180%" height="180%">
            <feGaussianBlur stdDeviation={short * 0.012} />
          </filter>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />

        {/* 光晕（来自左上，延续上一镜光向） */}
        <ellipse cx={W * 0.18} cy={H * 0.22} rx={Math.max(0, W * 0.55)} ry={Math.max(0, H * 0.30)}
          fill="url(#halo)" />

        {/* 杂志网格：细竖线 */}
        <g stroke="#1E2A20" strokeWidth={1} opacity={0.55}>
          {[0.12, 0.30, 0.48, 0.66, 0.84].map((p, i) => (
            <line key={i} x1={W * p} y1={H * 0.06} x2={W * p} y2={H * 0.70} />
          ))}
        </g>

        {/* 低地平线 */}
        <rect x="0" y={horizonY} width={Math.max(0, W)} height={Math.max(0, H - horizonY)} fill="url(#floorGrad)" />
        <line
          x1={W * 0.04}
          y1={horizonY}
          x2={W * 0.04 + (W * 0.92) * lineGrow}
          y2={horizonY}
          stroke="#B6FF3C"
          strokeWidth={2.5}
          opacity={0.85}
        />
        {/* 地平线上的刻度 */}
        <g stroke="#B6FF3C" strokeWidth={1.5} opacity={0.5 * lineGrow}>
          {[0.20, 0.36, 0.52, 0.68, 0.84].map((p, i) => (
            <line key={i} x1={W * p} y1={horizonY} x2={W * p} y2={horizonY + short * 0.018} />
          ))}
        </g>

        {/* 几何薄肌人形（缩小成剪影） */}
        <g opacity={figAlpha}>
          {/* 头 */}
          <circle
            cx={figCX}
            cy={figBaseY - figH * 0.90}
            r={Math.max(0, figW * 0.30)}
            fill="#B6FF3C"
            opacity={0.85}
          />
          {/* 躯干：薄肌轮廓 */}
          <path
            d={`M ${figCX - figW * 0.42} ${figBaseY - figH * 0.72}
                L ${figCX - figW * 0.30} ${figBaseY - figH * 0.30}
                L ${figCX + figW * 0.30} ${figBaseY - figH * 0.30}
                L ${figCX + figW * 0.42} ${figBaseY - figH * 0.72}
                Z`}
            fill="none"
            stroke="#B6FF3C"
            strokeWidth={Math.max(1.5, short * 0.006)}
            opacity={0.9}
          />
          {/* 腹肌块（薄肌） */}
          <g fill="#B6FF3C" opacity={0.75}>
            <rect x={figCX - figW * 0.16} y={figBaseY - figH * 0.62} width={Math.max(0, figW * 0.13)} height={Math.max(0, figH * 0.07)} rx={Math.max(0, 1)} />
            <rect x={figCX + figW * 0.03} y={figBaseY - figH * 0.62} width={Math.max(0, figW * 0.13)} height={Math.max(0, figH * 0.07)} rx={Math.max(0, 1)} />
            <rect x={figCX - figW * 0.16} y={figBaseY - figH * 0.52} width={Math.max(0, figW * 0.13)} height={Math.max(0, figH * 0.07)} rx={Math.max(0, 1)} />
            <rect x={figCX + figW * 0.03} y={figBaseY - figH * 0.52} width={Math.max(0, figW * 0.13)} height={Math.max(0, figH * 0.07)} rx={Math.max(0, 1)} />
          </g>
          {/* 腿 */}
          <line x1={figCX - figW * 0.18} y1={figBaseY - figH * 0.30}
            x2={figCX - figW * 0.22} y2={figBaseY}
            stroke="#B6FF3C" strokeWidth={Math.max(1.5, short * 0.006)} opacity={0.85} />
          <line x1={figCX + figW * 0.18} y1={figBaseY - figH * 0.30}
            x2={figCX + figW * 0.22} y2={figBaseY}
            stroke="#B6FF3C" strokeWidth={Math.max(1.5, short * 0.006)} opacity={0.85} />
          {/* 手臂 */}
          <line x1={figCX - figW * 0.42} y1={figBaseY - figH * 0.70}
            x2={figCX - figW * 0.55} y2={figBaseY - figH * 0.38}
            stroke="#B6FF3C" strokeWidth={Math.max(1.5, short * 0.006)} opacity={0.85} />
          <line x1={figCX + figW * 0.42} y1={figBaseY - figH * 0.70}
            x2={figCX + figW * 0.55} y2={figBaseY - figH * 0.38}
            stroke="#B6FF3C" strokeWidth={Math.max(1.5, short * 0.006)} opacity={0.85} />
        </g>

        {/* 引号卡片 */}
        <g transform={`translate(${cardX}, ${cardY})`} opacity={cardEase}>
          {/* 卡片阴影 */}
          <rect x={short * 0.008} y={short * 0.008} width={Math.max(0, cardW)} height={Math.max(0, cardH)}
            fill="#000000" opacity={0.5} rx={Math.max(0, short * 0.012)} />
          {/* 卡片主体 */}
          <rect x="0" y="0" width={Math.max(0, cardW)} height={Math.max(0, cardH)}
            fill="url(#cardGrad)" rx={Math.max(0, short * 0.012)} />
          {/* 顶部色条 */}
          <rect x="0" y="0" width={Math.max(0, cardW)} height={Math.max(0, short * 0.012)}
            fill="#FF7A2F" rx={Math.max(0, short * 0.006)} />
          {/* 大引号 */}
          <text
            x={cardW * 0.06}
            y={cardH * 0.30}
            fontFamily={fontStack}
            fontSize={short * 0.16}
            fontWeight={700}
            fill="#FF7A2F"
            opacity={0.9}
          >
            “
          </text>
          {/* 引文行 */}
          <g opacity={quoteIn}>
            <text
              x={cardW * 0.10}
              y={cardH * 0.42}
              fontFamily={fontStack}
              fontSize={short * 0.042}
              fontWeight={700}
              fill="#0A0C0B"
            >
              这是大众审美，
            </text>
            <text
              x={cardW * 0.10}
              y={cardH * 0.56}
              fontFamily={fontStack}
              fontSize={short * 0.042}
              fontWeight={700}
              fill="#0A0C0B"
            >
              不是健身术语。
            </text>
            {/* 署名 */}
            <text
              x={cardW * 0.10}
              y={cardH * 0.78}
              fontFamily={fontStack}
              fontSize={short * 0.030}
              fill="#3A4A3E"
            >
              —— 姜磊 · 北体大讲师
            </text>
            {/* 底部装饰线 */}
            <line
              x1={cardW * 0.10}
              y1={cardH * 0.86}
              x2={cardW * 0.10 + (cardW * 0.55) * quoteIn}
              y2={cardH * 0.86}
              stroke="#B6FF3C"
              strokeWidth={2}
            />
          </g>
        </g>

        {/* 字幕底衬 */}
        <rect
          x={W * 0.06}
          y={capY - capSize * 1.05}
          width={Math.max(0, W * 0.88)}
          height={Math.max(0, capSize * 1.55)}
          fill="#000000"
          opacity={0.25 * capIn}
          rx={Math.max(0, short * 0.008)}
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={capY}
          textAnchor="middle"
          fontFamily={fontStack}
          fontSize={capSize}
          fontWeight={600}
          fill="#F2F5F8"
          opacity={capIn}
        >
          {capText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S08 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner08 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_09 = { x: 0.5, y: 0.235, r: 0.115 };

const Inner09 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const cx = W / 2;
  const midY = H * 0.46;

  // 建立 → 动：0~0.35 建立，0.35~1 缓慢呼吸/推进
  const build = Math.min(1, t / 0.35);
  const breathe = 0.5 + 0.5 * Math.sin((t - 0.35) * Math.PI * 1.6);
  const push = 1 + 0.035 * Math.max(0, t - 0.35);

  // 字幕规格
  const fs = Math.min(W, H) * 0.045;
  const capY = H * (1 - 0.080);
  const capText = "理论有两层：一层身材，一层生活";

  // 上半：几何肌肉线条（荧光绿）
  const muscleLines = [
    { y: 0.10, w: 0.30, o: 0.95 },
    { y: 0.145, w: 0.42, o: 0.85 },
    { y: 0.19, w: 0.50, o: 0.75 },
    { y: 0.235, w: 0.44, o: 0.65 },
    { y: 0.28, w: 0.34, o: 0.55 },
    { y: 0.325, w: 0.24, o: 0.45 },
    { y: 0.37, w: 0.16, o: 0.35 },
  ];

  // 下半：齿轮与日历
  const gearTeeth = 12;
  const gearR = W * 0.115;
  const gearCx = W * 0.30;
  const gearCy = H * 0.70;
  const gear2R = W * 0.075;
  const gear2Cx = W * 0.50;
  const gear2Cy = H * 0.775;

  const calX = W * 0.66;
  const calY = H * 0.655;
  const calW = W * 0.24;
  const calH = H * 0.135;

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="greenGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#D6FF7A" />
            <stop offset="100%" stopColor="#B6FF3C" />
          </linearGradient>
          <linearGradient id="orangeGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FFA05C" />
            <stop offset="100%" stopColor="#FF7A2F" />
          </linearGradient>
          <radialGradient id="greenGlow" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="orangeGlow" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.20" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </radialGradient>
          <clipPath id="topHalf">
            <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, midY)} />
          </clipPath>
          <clipPath id="bottomHalf">
            <rect x="0" y={midY} width={Math.max(0, W)} height={Math.max(0, H - midY)} />
          </clipPath>
        </defs>

        {/* 背景网格 */}
        <g opacity="0.10" stroke="#F2F5F8" strokeWidth="1">
          {Array.from({ length: 9 }).map((_, i) => (
            <line key={`v${i}`} x1={(W / 8) * i} y1="0" x2={(W / 8) * i} y2={H} />
          ))}
          {Array.from({ length: 15 }).map((_, i) => (
            <line key={`h${i}`} x1="0" y1={(H / 14) * i} x2={W} y2={(H / 14) * i} />
          ))}
        </g>

        {/* 上半：荧光绿光晕 */}
        <ellipse cx={cx} cy={H * 0.22} rx={Math.max(0, W * 0.55)} ry={Math.max(0, H * 0.28)} fill="url(#greenGlow)" />

        {/* 上半：几何肌肉线条 */}
        <g clipPath="url(#topHalf)" transform={`translate(${cx} ${H * 0.235}) scale(${push}) translate(${-cx} ${-H * 0.235})`}>
          {muscleLines.map((l, i) => {
            const appear = Math.min(1, Math.max(0, (build - i * 0.06) / 0.4));
            const w = W * l.w * appear;
            const y = H * l.y;
            return (
              <g key={i} opacity={l.o * appear}>
                <rect
                  x={cx - w / 2}
                  y={y}
                  width={Math.max(0, w)}
                  height={Math.max(0, H * 0.016)}
                  rx={Math.max(0, H * 0.008)}
                  fill="url(#greenGrad)"
                />
                <rect
                  x={cx - w / 2}
                  y={y + H * 0.016}
                  width={Math.max(0, w)}
                  height={Math.max(0, H * 0.004)}
                  rx={Math.max(0, H * 0.002)}
                  fill="#B6FF3C"
                  opacity="0.35"
                />
              </g>
            );
          })}
          {/* 中央竖脊线 */}
          <line
            x1={cx}
            y1={H * 0.08}
            x2={cx}
            y2={H * 0.40}
            stroke="#B6FF3C"
            strokeWidth={W * 0.006}
            opacity={0.55 * build}
          />
          {/* 几何薄肌人形剪影（贯穿物） */}
          <g opacity={0.9 * build}>
            <polygon
              points={`${cx},${H * 0.115} ${cx + W * 0.055},${H * 0.175} ${cx + W * 0.035},${H * 0.30} ${cx - W * 0.035},${H * 0.30} ${cx - W * 0.055},${H * 0.175}`}
              fill="none"
              stroke="#B6FF3C"
              strokeWidth={W * 0.005}
              opacity="0.85"
            />
            <circle cx={cx} cy={H * 0.095} r={Math.max(0, W * 0.028)} fill="none" stroke="#B6FF3C" strokeWidth={W * 0.005} />
            <line x1={cx - W * 0.055} y1={H * 0.175} x2={cx - W * 0.10} y2={H * 0.255} stroke="#B6FF3C" strokeWidth={W * 0.004} opacity="0.7" />
            <line x1={cx + W * 0.055} y1={H * 0.175} x2={cx + W * 0.10} y2={H * 0.255} stroke="#B6FF3C" strokeWidth={W * 0.004} opacity="0.7" />
          </g>
        </g>

        {/* 分割线 */}
        <line
          x1="0"
          y1={midY}
          x2={W}
          y2={midY}
          stroke="#F2F5F8"
          strokeWidth={W * 0.004}
          opacity={0.35 * build}
          strokeDasharray={`${W * 0.02} ${W * 0.012}`}
        />

        {/* 下半：暖橙光晕 */}
        <ellipse cx={W * 0.45} cy={H * 0.72} rx={Math.max(0, W * 0.55)} ry={Math.max(0, H * 0.22)} fill="url(#orangeGlow)" />

        {/* 下半：齿轮与日历 */}
        <g clipPath="url(#bottomHalf)" transform={`translate(${W * 0.45} ${H * 0.72}) scale(${push}) translate(${-W * 0.45} ${-H * 0.72})`}>
          {/* 大齿轮 */}
          <g opacity={0.9 * build}>
            {Array.from({ length: gearTeeth }).map((_, i) => {
              const a = (i / gearTeeth) * Math.PI * 2 + t * 0.6;
              const x1 = gearCx + Math.cos(a) * gearR * 0.92;
              const y1 = gearCy + Math.sin(a) * gearR * 0.92;
              const x2 = gearCx + Math.cos(a) * gearR * 1.18;
              const y2 = gearCy + Math.sin(a) * gearR * 1.18;
              return (
                <line
                  key={i}
                  x1={x1}
                  y1={y1}
                  x2={x2}
                  y2={y2}
                  stroke="url(#orangeGrad)"
                  strokeWidth={W * 0.018}
                  strokeLinecap="round"
                />
              );
            })}
            <circle cx={gearCx} cy={gearCy} r={Math.max(0, gearR)} fill="none" stroke="url(#orangeGrad)" strokeWidth={W * 0.012} />
            <circle cx={gearCx} cy={gearCy} r={Math.max(0, gearR * 0.55)} fill="none" stroke="#FF7A2F" strokeWidth={W * 0.006} opacity="0.6" />
            <circle cx={gearCx} cy={gearCy} r={Math.max(0, gearR * 0.18)} fill="#FF7A2F" opacity="0.85" />
          </g>

          {/* 小齿轮 */}
          <g opacity={0.75 * build}>
            {Array.from({ length: 8 }).map((_, i) => {
              const a = (i / 8) * Math.PI * 2 - t * 0.9;
              const x1 = gear2Cx + Math.cos(a) * gear2R * 0.9;
              const y1 = gear2Cy + Math.sin(a) * gear2R * 0.9;
              const x2 = gear2Cx + Math.cos(a) * gear2R * 1.2;
              const y2 = gear2Cy + Math.sin(a) * gear2R * 1.2;
              return (
                <line
                  key={i}
                  x1={x1}
                  y1={y1}
                  x2={x2}
                  y2={y2}
                  stroke="#FFA05C"
                  strokeWidth={W * 0.012}
                  strokeLinecap="round"
                />
              );
            })}
            <circle cx={gear2Cx} cy={gear2Cy} r={Math.max(0, gear2R)} fill="none" stroke="#FFA05C" strokeWidth={W * 0.008} />
            <circle cx={gear2Cx} cy={gear2Cy} r={Math.max(0, gear2R * 0.2)} fill="#FFA05C" opacity="0.8" />
          </g>

          {/* 日历 */}
          <g opacity={0.9 * build}>
            <rect
              x={calX}
              y={calY}
              width={Math.max(0, calW)}
              height={Math.max(0, calH)}
              rx={Math.max(0, W * 0.012)}
              fill="none"
              stroke="url(#orangeGrad)"
              strokeWidth={W * 0.008}
            />
            <rect
              x={calX}
              y={calY}
              width={Math.max(0, calW)}
              height={Math.max(0, calH * 0.28)}
              rx={Math.max(0, W * 0.012)}
              fill="#FF7A2F"
              opacity="0.85"
            />
            <line x1={calX + calW * 0.25} y1={calY - H * 0.012} x2={calX + calW * 0.25} y2={calY + H * 0.012} stroke="#FFA05C" strokeWidth={W * 0.006} strokeLinecap="round" />
            <line x1={calX + calW * 0.75} y1={calY - H * 0.012} x2={calX + calW * 0.75} y2={calY + H * 0.012} stroke="#FFA05C" strokeWidth={W * 0.006} strokeLinecap="round" />
            {Array.from({ length: 3 }).map((_, r) =>
              Array.from({ length: 4 }).map((_, c) => (
                <rect
                  key={`${r}-${c}`}
                  x={calX + calW * (0.12 + c * 0.22)}
                  y={calY + calH * (0.42 + r * 0.18)}
                  width={Math.max(0, calW * 0.10)}
                  height={Math.max(0, calH * 0.10)}
                  rx={Math.max(0, W * 0.004)}
                  fill="#FFA05C"
                  opacity={0.5 + 0.4 * Math.sin(t * 3 + r + c)}
                />
              ))
            )}
          </g>
        </g>

        {/* 字幕 */}
        <g>
          <rect
            x={W * 0.08}
            y={capY - fs * 0.95}
            width={Math.max(0, W * 0.84)}
            height={Math.max(0, fs * 1.55)}
            rx={Math.max(0, fs * 0.18)}
            fill="#0A0C0B"
            opacity="0.25"
          />
          <text
            x={cx}
            y={capY}
            textAnchor="middle"
            fontSize={fs}
            fill="#F2F5F8"
            fontFamily={TOKENS.fontStack}
            fontWeight="600"
            letterSpacing={fs * 0.02}
          >
            {capText}
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S09 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner09 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_10 = { x: 0.5, y: 0.52, r: 0.13 };

const Inner10 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 关键词依次弹入：四个词，四个角
  const words = ["低体脂", "适度肌肉", "线条流畅", "克制松弛"];
  const corners = [
    { x: W * 0.26, y: H * 0.20, rot: -4 },
    { x: W * 0.74, y: H * 0.20, rot: 4 },
    { x: W * 0.26, y: H * 0.34, rot: 3 },
    { x: W * 0.74, y: H * 0.34, rot: -3 },
  ];
  const wordStart = [0.06, 0.20, 0.34, 0.48];

  // 中央人形：几何薄肌剪影，静止
  const cx = W * 0.5;
  const cy = H * 0.52;
  const s = short * 0.001;

  // 字幕
  const capSize = short * 0.045;
  const capY = H * 0.920;
  const capText = "低体脂、适度肌肉、线条流畅、克制松弛";

  // 背景网格
  const gridStep = short * 0.09;

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow10" cx="50%" cy="52%" r="55%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.16" />
            <stop offset="55%" stopColor="#B6FF3C" stopOpacity="0.04" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="bodyGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.95" />
            <stop offset="60%" stopColor="#8FD62A" stopOpacity="0.85" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0.55" />
          </linearGradient>
          <linearGradient id="tagGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.20" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0.10" />
          </linearGradient>
          <filter id="softGlow" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation={short * 0.012} result="b" />
            <feMerge>
              <feMergeNode in="b" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        {/* 背景：近黑 + 杂志网格 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="#0A0C0B" />
        <g opacity="0.10" stroke="#B6FF3C" strokeWidth="1">
          {Array.from({ length: Math.ceil(W / gridStep) + 1 }).map((_, i) => (
            <line key={`v${i}`} x1={i * gridStep} y1="0" x2={i * gridStep} y2={H} />
          ))}
          {Array.from({ length: Math.ceil(H / gridStep) + 1 }).map((_, i) => (
            <line key={`h${i}`} x1="0" y1={i * gridStep} x2={W} y2={i * gridStep} />
          ))}
        </g>

        {/* 中央光晕 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#glow10)" />

        {/* 低地平线 */}
        <line
          x1="0"
          y1={H * 0.78}
          x2={W}
          y2={H * 0.78}
          stroke="#B6FF3C"
          strokeOpacity="0.18"
          strokeWidth="1.5"
        />

        {/* 中央几何薄肌人形（静止） */}
        <g filter="url(#softGlow)">
          {/* 头 */}
          <circle cx={cx} cy={cy - 118 * s} r={Math.max(0, 26 * s)} fill="url(#bodyGrad)" />
          {/* 颈 */}
          <rect
            x={cx - 8 * s}
            y={cy - 96 * s}
            width={Math.max(0, 16 * s)}
            height={Math.max(0, 16 * s)}
            fill="#B6FF3C"
            opacity="0.9"
          />
          {/* 躯干：倒三角 */}
          <polygon
            points={`
              ${cx - 62 * s},${cy - 78 * s}
              ${cx + 62 * s},${cy - 78 * s}
              ${cx + 34 * s},${cy + 40 * s}
              ${cx - 34 * s},${cy + 40 * s}
            `}
            fill="url(#bodyGrad)"
          />
          {/* 胸肌分割线 */}
          <line
            x1={cx}
            y1={cy - 70 * s}
            x2={cx}
            y2={cy + 10 * s}
            stroke="#0A0C0B"
            strokeWidth={3 * s}
            opacity="0.55"
          />
          {/* 腹肌横线 */}
          {[0, 1, 2].map((i) => (
            <line
              key={`ab${i}`}
              x1={cx - 26 * s}
              y1={cy - 30 * s + i * 22 * s}
              x2={cx + 26 * s}
              y2={cy - 30 * s + i * 22 * s}
              stroke="#0A0C0B"
              strokeWidth={2.5 * s}
              opacity="0.45"
            />
          ))}
          {/* 手臂 */}
          <polygon
            points={`
              ${cx - 62 * s},${cy - 74 * s}
              ${cx - 92 * s},${cy - 20 * s}
              ${cx - 78 * s},${cy + 30 * s}
              ${cx - 58 * s},${cy + 20 * s}
              ${cx - 66 * s},${cy - 30 * s}
            `}
            fill="#B6FF3C"
            opacity="0.85"
          />
          <polygon
            points={`
              ${cx + 62 * s},${cy - 74 * s}
              ${cx + 92 * s},${cy - 20 * s}
              ${cx + 78 * s},${cy + 30 * s}
              ${cx + 58 * s},${cy + 20 * s}
              ${cx + 66 * s},${cy - 30 * s}
            `}
            fill="#B6FF3C"
            opacity="0.85"
          />
          {/* 腿 */}
          <polygon
            points={`
              ${cx - 34 * s},${cy + 40 * s}
              ${cx - 6 * s},${cy + 40 * s}
              ${cx - 10 * s},${cy + 140 * s}
              ${cx - 30 * s},${cy + 140 * s}
            `}
            fill="#8FD62A"
            opacity="0.8"
          />
          <polygon
            points={`
              ${cx + 34 * s},${cy + 40 * s}
              ${cx + 6 * s},${cy + 40 * s}
              ${cx + 10 * s},${cy + 140 * s}
              ${cx + 30 * s},${cy + 140 * s}
            `}
            fill="#8FD62A"
            opacity="0.8"
          />
        </g>

        {/* 四角关键词标签 */}
        {words.map((w, i) => {
          const start = wordStart[i];
          const local = Math.max(0, Math.min(1, (t - start) / 0.14));
          // 弹入：overshoot 缓动
          const ease = local < 1 ? 1 - Math.pow(1 - local, 3) : 1;
          const overshoot = local < 1 ? Math.sin(local * Math.PI) * 0.12 : 0;
          const scale = ease + overshoot;
          const opacity = Math.min(1, local * 2.2);
          const c = corners[i];
          const tagW = short * 0.30;
          const tagH = short * 0.075;
          return (
            <g
              key={w}
              transform={`translate(${c.x}, ${c.y}) rotate(${c.rot}) scale(${scale})`}
              opacity={opacity}
            >
              <rect
                x={-tagW / 2}
                y={-tagH / 2}
                width={Math.max(0, tagW)}
                height={Math.max(0, tagH)}
                rx={Math.max(0, tagH * 0.18)}
                fill="url(#tagGrad)"
                stroke="#B6FF3C"
                strokeWidth="1.5"
                strokeOpacity="0.7"
              />
              <text
                x="0"
                y={tagH * 0.14}
                textAnchor="middle"
                fontSize={short * 0.038}
                fontWeight="700"
                fill="#F2F5F8"
                fontFamily={TOKENS.fontStack}
                letterSpacing="1"
              >
                {w}
              </text>
              {/* 角标 */}
              <circle
                cx={-tagW / 2 + tagH * 0.28}
                cy={-tagH / 2 + tagH * 0.28}
                r={Math.max(0, tagH * 0.08)}
                fill="#FF7A2F"
              />
            </g>
          );
        })}

        {/* 字幕底衬 */}
        <rect
          x={W * 0.06}
          y={capY - capSize * 1.15}
          width={Math.max(0, W * 0.88)}
          height={Math.max(0, capSize * 1.9)}
          rx={Math.max(0, capSize * 0.25)}
          fill="#0A0C0B"
          opacity="0.55"
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={capY}
          textAnchor="middle"
          fontSize={capSize}
          fontWeight="600"
          fill="#F2F5F8"
          fontFamily={TOKENS.fontStack}
          letterSpacing="0.5"
        >
          {capText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S10 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner10 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_11 = { x: 0.30, y: 0.46, r: 0.13 };

const Inner11 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const cx = W * 0.5;
  const cy = H * 0.46;

  // 变形进度：0 -> 1
  const morph = Math.min(1, Math.max(0, (t - 0.08) / 0.42));
  const ease = morph < 0.5 ? 2 * morph * morph : 1 - Math.pow(-2 * morph + 2, 2) / 2;

  // 人形 -> 机柜 的插值
  const bodyW = W * (0.16 + 0.20 * ease);
  const bodyH = H * (0.30 + 0.10 * ease);
  const bodyX = cx - bodyW / 2;
  const bodyY = cy - bodyH / 2;

  // 指示灯闪烁
  const blink = (i: number) => {
    const phase = (t * 3.2 + i * 0.37) % 1;
    return phase < 0.5 ? 1 : 0.25;
  };

  // 风扇旋转
  const fanAngle = t * 720;

  // 字幕规格
  const fs = Math.min(W, H) * 0.045;
  const subY = H * (1 - 0.080);
  const subText = "他把身体比作需要维护的「碳基服务器」";

  // 网格线
  const gridLines = [];
  for (let i = 1; i < 8; i++) {
    gridLines.push(
      <line
        key={`gv${i}`}
        x1={(W * i) / 8}
        y1={0}
        x2={(W * i) / 8}
        y2={H}
        stroke="#B6FF3C"
        strokeWidth={0.5}
        opacity={0.06}
      />
    );
  }
  for (let i = 1; i < 12; i++) {
    gridLines.push(
      <line
        key={`gh${i}`}
        x1={0}
        y1={(H * i) / 12}
        x2={W}
        y2={(H * i) / 12}
        stroke="#B6FF3C"
        strokeWidth={0.5}
        opacity={0.06}
      />
    );
  }

  // 机柜槽位
  const slots = [];
  const slotCount = 6;
  const slotGap = bodyH / (slotCount + 1);
  for (let i = 0; i < slotCount; i++) {
    const sy = bodyY + slotGap * (i + 1) - slotGap * 0.28;
    const sh = slotGap * 0.56;
    const sx = bodyX + bodyW * 0.08;
    const sw = bodyW * 0.84;
    const isFan = i === 2 || i === 4;
    slots.push(
      <g key={`slot${i}`}>
        <rect
          x={sx}
          y={sy}
          width={Math.max(0, sw)}
          height={Math.max(0, sh)}
          rx={Math.max(0, sh * 0.15)}
          fill="#0A0C0B"
          stroke="#B6FF3C"
          strokeWidth={1.2}
          opacity={0.85}
        />
        {isFan ? (
          <g transform={`translate(${sx + sw * 0.5}, ${sy + sh * 0.5})`}>
            <circle r={Math.max(0, sh * 0.36)} fill="none" stroke="#FF7A2F" strokeWidth={1.5} opacity={0.9} />
            <g transform={`rotate(${fanAngle})`}>
              {[0, 90, 180, 270].map((a) => (
                <path
                  key={a}
                  d={`M 0 0 L ${sh * 0.32} ${-sh * 0.08} L ${sh * 0.32} ${sh * 0.08} Z`}
                  fill="#FF7A2F"
                  opacity={0.85}
                  transform={`rotate(${a})`}
                />
              ))}
            </g>
            <circle r={Math.max(0, sh * 0.08)} fill="#FF7A2F" />
          </g>
        ) : (
          <g>
            {[0, 1, 2, 3].map((j) => (
              <circle
                key={j}
                cx={sx + sw * (0.15 + j * 0.22)}
                cy={sy + sh * 0.5}
                r={Math.max(0, sh * 0.09)}
                fill="#B6FF3C"
                opacity={blink(i * 4 + j)}
              />
            ))}
          </g>
        )}
      </g>
    );
  }

  // 人形残留轮廓（变形前）
  const humanOpacity = Math.max(0, 1 - ease * 1.6);

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity={0.18} />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity={0} />
          </radialGradient>
          <linearGradient id="bodyGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1a2218" />
            <stop offset="100%" stopColor="#0e120d" />
          </linearGradient>
          <linearGradient id="orangeGlow" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity={0.5} />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity={0} />
          </linearGradient>
        </defs>

        {/* 网格 */}
        <g>{gridLines}</g>

        {/* 背景光晕 */}
        <ellipse cx={cx} cy={cy} rx={Math.max(0, W * 0.45)} ry={Math.max(0, H * 0.35)} fill="url(#glow)" />

        {/* 人形残留 */}
        {humanOpacity > 0.01 && (
          <g opacity={humanOpacity}>
            <circle cx={cx} cy={bodyY - H * 0.04} r={Math.max(0, W * 0.045)} fill="none" stroke="#B6FF3C" strokeWidth={2} />
            <line x1={cx} y1={bodyY} x2={cx} y2={bodyY + bodyH * 0.5} stroke="#B6FF3C" strokeWidth={2} />
            <line x1={cx - W * 0.06} y1={bodyY + bodyH * 0.15} x2={cx + W * 0.06} y2={bodyY + bodyH * 0.15} stroke="#B6FF3C" strokeWidth={2} />
            <line x1={cx} y1={bodyY + bodyH * 0.5} x2={cx - W * 0.05} y2={bodyY + bodyH * 0.85} stroke="#B6FF3C" strokeWidth={2} />
            <line x1={cx} y1={bodyY + bodyH * 0.5} x2={cx + W * 0.05} y2={bodyY + bodyH * 0.85} stroke="#B6FF3C" strokeWidth={2} />
          </g>
        )}

        {/* 机柜主体 */}
        <g opacity={ease}>
          <rect
            x={bodyX}
            y={bodyY}
            width={Math.max(0, bodyW)}
            height={Math.max(0, bodyH)}
            rx={Math.max(0, W * 0.012)}
            fill="url(#bodyGrad)"
            stroke="#B6FF3C"
            strokeWidth={2}
            opacity={0.95}
          />
          {/* 顶部散热格栅 */}
          <g opacity={0.7}>
            {[0, 1, 2, 3, 4].map((i) => (
              <line
                key={i}
                x1={bodyX + bodyW * 0.1}
                y1={bodyY + bodyH * 0.04 + i * bodyH * 0.012}
                x2={bodyX + bodyW * 0.9}
                y2={bodyY + bodyH * 0.04 + i * bodyH * 0.012}
                stroke="#B6FF3C"
                strokeWidth={1}
              />
            ))}
          </g>
          {slots}
          {/* 底部橙色散热光 */}
          <rect
            x={bodyX + bodyW * 0.1}
            y={bodyY + bodyH * 0.92}
            width={Math.max(0, bodyW * 0.8)}
            height={Math.max(0, bodyH * 0.04)}
            fill="url(#orangeGlow)"
            opacity={0.8}
          />
        </g>

        {/* 左侧标注线 */}
        <g opacity={Math.min(1, ease * 1.5)}>
          <line x1={bodyX - W * 0.08} y1={bodyY + bodyH * 0.3} x2={bodyX - W * 0.02} y2={bodyY + bodyH * 0.3} stroke="#B6FF3C" strokeWidth={1} opacity={0.6} />
          <text x={bodyX - W * 0.09} y={bodyY + bodyH * 0.3 + 4} fill="#B6FF3C" fontSize={W * 0.022} textAnchor="end" opacity={0.7} fontFamily={TOKENS.fontStack}>CPU</text>
          <line x1={bodyX + bodyW + W * 0.02} y1={bodyY + bodyH * 0.6} x2={bodyX + bodyW + W * 0.08} y2={bodyY + bodyH * 0.6} stroke="#FF7A2F" strokeWidth={1} opacity={0.6} />
          <text x={bodyX + bodyW + W * 0.09} y={bodyY + bodyH * 0.6 + 4} fill="#FF7A2F" fontSize={W * 0.022} textAnchor="start" opacity={0.7} fontFamily={TOKENS.fontStack}>FAN</text>
        </g>

        {/* 字幕底衬 */}
        <rect
          x={W * 0.08}
          y={subY - fs * 1.1}
          width={Math.max(0, W * 0.84)}
          height={Math.max(0, fs * 1.6)}
          fill="#0A0C0B"
          opacity={0.25}
          rx={Math.max(0, fs * 0.2)}
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={subY}
          fill="#F2F5F8"
          fontSize={fs}
          textAnchor="middle"
          fontFamily={TOKENS.fontStack}
          fontWeight={500}
        >
          {subText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S11 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner11 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_12 = { x: 0.78, y: 0.30, r: 0.055 };
const Inner12 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 曲线生长进度：先建立坐标系，再长曲线，最后末端化形
  const gridIn = Math.min(1, t / 0.18);
  const curveP = Math.min(1, Math.max(0, (t - 0.16) / 0.62));
  const morphP = Math.min(1, Math.max(0, (t - 0.74) / 0.26));

  const W = width;
  const H = height;
  const padL = W * 0.12;
  const padR = W * 0.10;
  const padB = H * 0.20;
  const padT = H * 0.14;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  // 复利曲线：y = 指数增长，从左下到右上
  const N = 60;
  const pts: { x: number; y: number }[] = [];
  for (let i = 0; i <= N; i++) {
    const u = i / N;
    const gx = padL + u * plotW;
    const gy = padT + plotH - Math.pow(u, 2.35) * plotH;
    pts.push({ x: gx, y: gy });
  }
  // 按进度截取
  const shown = Math.max(2, Math.floor(curveP * (N + 1)));
  const vis = pts.slice(0, shown);
  const dPath = vis.map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
  const tip = vis[vis.length - 1];

  // 末端人形（几何薄肌人形）
  const figX = tip.x;
  const figY = tip.y;
  const figS = W * 0.052;

  // 字幕规格
  const fs = Math.min(W, H) * 0.045;
  const capY = H * (1 - 0.080);
  const capText = "称薄肌是「有复利性的资产」";

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0.6" y2="1">
            <stop offset="0%" stopColor="#0E1210" />
            <stop offset="100%" stopColor="#070908" />
          </linearGradient>
          <linearGradient id="curveGrad" x1="0" y1="1" x2="1" y2="0">
            <stop offset="0%" stopColor="#5E8A1E" />
            <stop offset="55%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#D8FF7A" />
          </linearGradient>
          <linearGradient id="fillGrad" x1="0" y1="1" x2="0" y2="0">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.02" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0.16" />
          </linearGradient>
          <radialGradient id="glow" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <filter id="soft" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation={W * 0.008} />
          </filter>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />

        {/* 网格（先建立） */}
        <g opacity={gridIn}>
          {[0, 0.25, 0.5, 0.75, 1].map((g, i) => (
            <line
              key={`h${i}`}
              x1={padL}
              y1={padT + plotH * g}
              x2={padL + plotW}
              y2={padT + plotH * g}
              stroke="#1C2420"
              strokeWidth={1.2}
            />
          ))}
          {[0, 0.25, 0.5, 0.75, 1].map((g, i) => (
            <line
              key={`v${i}`}
              x1={padL + plotW * g}
              y1={padT}
              x2={padL + plotW * g}
              y2={padT + plotH}
              stroke="#1C2420"
              strokeWidth={1.2}
            />
          ))}
          {/* 坐标轴 */}
          <line x1={padL} y1={padT} x2={padL} y2={padT + plotH} stroke="#3A4A40" strokeWidth={2} />
          <line x1={padL} y1={padT + plotH} x2={padL + plotW} y2={padT + plotH} stroke="#3A4A40" strokeWidth={2} />
        </g>

        {/* 曲线下方填充 */}
        {curveP > 0.02 && (
          <path
            d={`${dPath} L${tip.x.toFixed(1)},${(padT + plotH).toFixed(1)} L${padL},${(padT + plotH).toFixed(1)} Z`}
            fill="url(#fillGrad)"
          />
        )}

        {/* 主曲线 */}
        {curveP > 0.02 && (
          <>
            <path d={dPath} fill="none" stroke="#B6FF3C" strokeWidth={W * 0.014} opacity={0.25} filter="url(#soft)" />
            <path d={dPath} fill="none" stroke="url(#curveGrad)" strokeWidth={W * 0.007} strokeLinecap="round" strokeLinejoin="round" />
          </>
        )}

        {/* 曲线末端光晕 */}
        {curveP > 0.05 && (
          <circle cx={tip.x} cy={tip.y} r={Math.max(0, W * 0.09)} fill="url(#glow)" opacity={0.9} />
        )}

        {/* 末端几何薄肌人形 */}
        {morphP > 0.01 && (
          <g transform={`translate(${figX},${figY}) scale(${morphP})`} opacity={morphP}>
            {/* 头 */}
            <circle cx={0} cy={-figS * 1.55} r={Math.max(0, figS * 0.42)} fill="#B6FF3C" />
            {/* 躯干（薄肌：窄腰宽肩的几何剪影） */}
            <polygon
              points={`${-figS * 0.62},${-figS * 1.05} ${figS * 0.62},${-figS * 1.05} ${figS * 0.34},${figS * 0.15} ${-figS * 0.34},${figS * 0.15}`}
              fill="#B6FF3C"
            />
            {/* 手臂 */}
            <line x1={-figS * 0.62} y1={-figS * 0.95} x2={-figS * 0.95} y2={-figS * 0.15} stroke="#B6FF3C" strokeWidth={figS * 0.22} strokeLinecap="round" />
            <line x1={figS * 0.62} y1={-figS * 0.95} x2={figS * 0.95} y2={-figS * 0.15} stroke="#B6FF3C" strokeWidth={figS * 0.22} strokeLinecap="round" />
            {/* 腿 */}
            <line x1={-figS * 0.22} y1={figS * 0.15} x2={-figS * 0.30} y2={figS * 1.15} stroke="#B6FF3C" strokeWidth={figS * 0.24} strokeLinecap="round" />
            <line x1={figS * 0.22} y1={figS * 0.15} x2={figS * 0.30} y2={figS * 1.15} stroke="#B6FF3C" strokeWidth={figS * 0.24} strokeLinecap="round" />
            {/* 暖橙点缀 */}
            <circle cx={0} cy={-figS * 0.55} r={Math.max(0, figS * 0.14)} fill="#FF7A2F" />
          </g>
        )}

        {/* 字幕底衬 */}
        <rect
          x={W * 0.06}
          y={capY - fs * 0.95}
          width={Math.max(0, W * 0.88)}
          height={Math.max(0, fs * 1.7)}
          rx={Math.max(0, fs * 0.18)}
          fill="#0A0C0B"
          opacity={0.25}
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={capY}
          textAnchor="middle"
          fontSize={fs}
          fill="#F2F5F8"
          fontFamily={TOKENS.fontStack}
          fontWeight={600}
          letterSpacing={W * 0.002}
        >
          {capText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S12 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner12 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_13 = { x: 0.72, y: 0.62, r: 0.10 };

const Inner13 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 砸入：0 -> 0.28 快速下落并轻微过冲，之后稳定
  const drop = t < 0.28 ? 1 - Math.pow(1 - t / 0.28, 3) : 1;
  const overshoot = t < 0.28 ? 0 : Math.max(0, 1 - (t - 0.28) / 0.12) * 0.035;
  const bookY = (1 - drop) * -height * 0.55 + overshoot * height;
  const bookRot = (1 - drop) * -14 + Math.sin(t * 3.2) * 0.6;

  // 冲击波
  const shock = t > 0.24 ? Math.min(1, (t - 0.24) / 0.5) : 0;
  const shockR = shock * width * 0.62;
  const shockO = shock > 0 ? (1 - shock) * 0.55 : 0;

  // 荧光绿高光扫过书页边缘
  const sweep = Math.min(1, Math.max(0, (t - 0.30) / 0.45));

  // 字幕
  const subSize = Math.min(width, height) * 0.045;
  const subY = height * (1 - 0.080);
  const subO = Math.min(1, Math.max(0, (t - 0.34) / 0.22));

  const cx = width * 0.5;
  const cy = height * 0.44;
  const bw = width * 0.62;
  const bh = height * 0.40;

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0.4" y2="1">
            <stop offset="0%" stopColor="#12160F" />
            <stop offset="55%" stopColor="#0A0C0B" />
            <stop offset="100%" stopColor="#070908" />
          </linearGradient>
          <linearGradient id="coverGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#1C2118" />
            <stop offset="60%" stopColor="#141812" />
            <stop offset="100%" stopColor="#0E110D" />
          </linearGradient>
          <linearGradient id="edgeGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.15" />
            <stop offset="45%" stopColor="#B6FF3C" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0.25" />
          </linearGradient>
          <linearGradient id="orangeGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#FF7A2F" />
            <stop offset="100%" stopColor="#FFB067" />
          </linearGradient>
          <radialGradient id="glowGrad" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.35" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="shockGrad" cx="0.5" cy="0.5" r="0.5">
            <stop offset="70%" stopColor="#B6FF3C" stopOpacity="0" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0.9" />
          </radialGradient>
          <pattern id="grid" width={Math.max(0, width * 0.08)} height={Math.max(0, width * 0.08)} patternUnits="userSpaceOnUse">
            <path d={`M ${width * 0.08} 0 L 0 0 0 ${width * 0.08}`} fill="none" stroke="#B6FF3C" strokeOpacity="0.06" strokeWidth="1" />
          </pattern>
          <clipPath id="coverClip">
            <rect x={cx - bw / 2} y={cy - bh / 2} width={Math.max(0, bw)} height={Math.max(0, bh)} rx={Math.max(0, width * 0.012)} />
          </clipPath>
        </defs>

        {/* 背景 */}
        <rect width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#bgGrad)" />
        <rect width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#grid)" />

        {/* 左上暖橙光斑（同光源方向：左上） */}
        <ellipse cx={width * 0.12} cy={height * 0.10} rx={Math.max(0, width * 0.42)} ry={Math.max(0, height * 0.22)} fill="#FF7A2F" opacity="0.10" />
        <ellipse cx={width * 0.10} cy={height * 0.08} rx={Math.max(0, width * 0.18)} ry={Math.max(0, height * 0.10)} fill="#FF7A2F" opacity="0.14" />

        {/* 冲击波 */}
        {shock > 0 && (
          <circle cx={cx} cy={cy + bh * 0.35} r={Math.max(0, shockR)} fill="none" stroke="#B6FF3C" strokeWidth={width * 0.006} opacity={shockO} />
        )}

        {/* 书页边缘荧光绿高光（书后侧） */}
        <g transform={`translate(${cx} ${cy + bookY}) rotate(${bookRot})`}>
          <rect
            x={-bw / 2 + width * 0.018}
            y={-bh / 2 + height * 0.012}
            width={Math.max(0, bw)}
            height={Math.max(0, bh)}
            rx={Math.max(0, width * 0.012)}
            fill="#B6FF3C"
            opacity={0.55}
          />
          {/* 书页层叠线 */}
          {[0, 1, 2, 3, 4].map((i) => (
            <line
              key={i}
              x1={-bw / 2 + width * 0.018 + i * width * 0.004}
              y1={-bh / 2 + height * 0.012}
              x2={-bw / 2 + width * 0.018 + i * width * 0.004}
              y2={bh / 2 + height * 0.012}
              stroke="#0A0C0B"
              strokeWidth={width * 0.0015}
              opacity={0.5}
            />
          ))}

          {/* 封面主体 */}
          <rect x={-bw / 2} y={-bh / 2} width={Math.max(0, bw)} height={Math.max(0, bh)} rx={Math.max(0, width * 0.012)} fill="url(#coverGrad)" stroke="#2A3324" strokeWidth={width * 0.002} />

          {/* 封面网格 */}
          <g clipPath="url(#coverClip)" opacity="0.5">
            {Array.from({ length: 7 }).map((_, i) => (
              <line key={`v${i}`} x1={-bw / 2 + (i + 1) * (bw / 8)} y1={-bh / 2} x2={-bw / 2 + (i + 1) * (bw / 8)} y2={bh / 2} stroke="#B6FF3C" strokeOpacity="0.10" strokeWidth="1" />
            ))}
            {Array.from({ length: 5 }).map((_, i) => (
              <line key={`h${i}`} x1={-bw / 2} y1={-bh / 2 + (i + 1) * (bh / 6)} x2={bw / 2} y2={-bh / 2 + (i + 1) * (bh / 6)} stroke="#B6FF3C" strokeOpacity="0.10" strokeWidth="1" />
            ))}
          </g>

          {/* 书名：暖橙粗体 */}
          <text
            x={0}
            y={-bh * 0.10}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontWeight="900"
            fontSize={width * 0.115}
            fill="url(#orangeGrad)"
            letterSpacing={width * 0.004}
          >
            薄肌圣经
          </text>
          <text
            x={0}
            y={bh * 0.06}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontWeight="700"
            fontSize={width * 0.030}
            fill="#B6FF3C"
            letterSpacing={width * 0.010}
            opacity="0.85"
          >
            GEOMETRY · VOL.01
          </text>

          {/* 封面上的几何人形（贯穿物） */}
          <g transform={`translate(${bw * 0.30} ${bh * 0.26})`} opacity="0.95">
            <circle cx={0} cy={-bh * 0.10} r={Math.max(0, width * 0.028)} fill="none" stroke="#B6FF3C" strokeWidth={width * 0.004} />
            <line x1={0} y1={-bh * 0.10 + width * 0.028} x2={0} y2={bh * 0.02} stroke="#B6FF3C" strokeWidth={width * 0.004} />
            <line x1={0} y1={-bh * 0.06} x2={-width * 0.045} y2={-bh * 0.01} stroke="#B6FF3C" strokeWidth={width * 0.004} />
            <line x1={0} y1={-bh * 0.06} x2={width * 0.045} y2={-bh * 0.01} stroke="#B6FF3C" strokeWidth={width * 0.004} />
            <line x1={0} y1={bh * 0.02} x2={-width * 0.035} y2={bh * 0.09} stroke="#B6FF3C" strokeWidth={width * 0.004} />
            <line x1={0} y1={bh * 0.02} x2={width * 0.035} y2={bh * 0.09} stroke="#B6FF3C" strokeWidth={width * 0.004} />
          </g>

          {/* 高光扫过 */}
          <g clipPath="url(#coverClip)">
            <rect
              x={-bw / 2 + sweep * bw * 1.4 - bw * 0.35}
              y={-bh / 2}
              width={Math.max(0, bw * 0.22)}
              height={Math.max(0, bh)}
              fill="#B6FF3C"
              opacity={0.18}
              transform={`skewX(-18)`}
            />
          </g>

          {/* 封面边框 */}
          <rect x={-bw / 2 + width * 0.012} y={-bh / 2 + height * 0.010} width={Math.max(0, bw - width * 0.024)} height={Math.max(0, bh - height * 0.020)} rx={Math.max(0, width * 0.006)} fill="none" stroke="#B6FF3C" strokeOpacity="0.35" strokeWidth={width * 0.0015} />
        </g>

        {/* 书脊荧光绿边 */}
        <g transform={`translate(${cx} ${cy + bookY}) rotate(${bookRot})`}>
          <rect x={-bw / 2 - width * 0.014} y={-bh / 2} width={Math.max(0, width * 0.014)} height={Math.max(0, bh)} fill="url(#edgeGrad)" />
        </g>

        {/* 底部光晕 */}
        <ellipse cx={cx} cy={cy + bh * 0.55} rx={Math.max(0, width * 0.55)} ry={Math.max(0, height * 0.10)} fill="url(#glowGrad)" opacity={0.6} />

        {/* 字幕 */}
        <g opacity={subO}>
          <rect
            x={width * 0.5 - width * 0.42}
            y={subY - subSize * 1.15}
            width={Math.max(0, width * 0.84)}
            height={Math.max(0, subSize * 1.9)}
            rx={Math.max(0, subSize * 0.25)}
            fill="#000000"
            opacity={0.25}
          />
          <text
            x={width * 0.5}
            y={subY}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontWeight="700"
            fontSize={subSize}
            fill="#F2F5F8"
          >
            配套视频《薄肌圣经》
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S13 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner13 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_14 = { x: 0.82, y: 0.30, r: 0.055 };

const Inner14 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 卡片布局：四张竖排卡片，从右侧滑入
  const cards = [
    { icon: 'barbell', label: '渐进超负荷', value: '+2.5', unit: 'kg/周', color: '#B6FF3C' },
    { icon: 'egg', label: '蛋白质', value: '1.8', unit: 'g/kg', color: '#FF7A2F' },
    { icon: 'scale', label: '热量盈余', value: '+300', unit: 'kcal', color: '#B6FF3C' },
    { icon: 'flame', label: '减脂', value: '-0.5', unit: '%/周', color: '#FF7A2F' },
  ];

  const cardW = W * 0.72;
  const cardH = H * 0.135;
  const gap = H * 0.028;
  const totalH = cards.length * cardH + (cards.length - 1) * gap;
  const startY = H * 0.20;
  const cardX = W * 0.14;

  // 字幕规格
  const subSize = short * 0.045;
  const subY = H * 0.92;
  const subText = '渐进超负荷、蛋白质、热量盈余与减脂';

  // 缓推
  const push = 1 + t * 0.04;

  return (
    <AbsoluteFill style={{ background: '#0A0C0B' }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0A0C0B" />
            <stop offset="60%" stopColor="#101512" />
            <stop offset="100%" stopColor="#0A0C0B" />
          </linearGradient>
          <linearGradient id="cardGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#1A211C" />
            <stop offset="100%" stopColor="#121815" />
          </linearGradient>
          <linearGradient id="greenGlow" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0.2" />
          </linearGradient>
          <linearGradient id="orangeGlow" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0.2" />
          </linearGradient>
          <radialGradient id="motifGlow" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.35" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
        </defs>

        {/* 背景 */}
        <rect width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />

        {/* 网格线（杂志感） */}
        <g stroke="#1E2620" strokeWidth="1" opacity="0.6">
          {[0.15, 0.35, 0.55, 0.75].map((p, i) => (
            <line key={i} x1={W * p} y1={0} x2={W * p} y2={H} />
          ))}
          {[0.12, 0.30, 0.48, 0.66, 0.84].map((p, i) => (
            <line key={i} x1={0} y1={H * p} x2={W} y2={H * p} />
          ))}
        </g>

        {/* 顶部小标题 */}
        <text
          x={W * 0.10}
          y={H * 0.115}
          fill="#B6FF3C"
          fontSize={short * 0.028}
          fontFamily={TOKENS.fontStack}
          letterSpacing="2"
          opacity={Math.min(1, t * 4)}
        >
          // 04 · 四要素
        </text>
        <line
          x1={W * 0.10}
          y1={H * 0.128}
          x2={W * 0.10 + W * 0.30 * Math.min(1, t * 3)}
          y2={H * 0.128}
          stroke="#B6FF3C"
          strokeWidth="2"
        />

        {/* 四张卡片 */}
        <g transform={`translate(${W * 0.5} ${H * 0.5}) scale(${push}) translate(${-W * 0.5} ${-H * 0.5})`}>
          {cards.map((c, i) => {
            const appear = Math.max(0, Math.min(1, (t - 0.08 - i * 0.11) / 0.22));
            const ease = 1 - Math.pow(1 - appear, 3);
            const slideX = (1 - ease) * W * 0.9;
            const y = startY + i * (cardH + gap);
            const isGreen = c.color === '#B6FF3C';
            return (
              <g key={i} transform={`translate(${slideX} 0)`} opacity={ease}>
                {/* 卡片底 */}
                <rect
                  x={cardX}
                  y={y}
                  width={Math.max(0, cardW)}
                  height={Math.max(0, cardH)}
                  rx={Math.max(0, cardH * 0.12)}
                  fill="url(#cardGrad)"
                  stroke={c.color}
                  strokeWidth="1.5"
                  strokeOpacity="0.55"
                />
                {/* 左侧色条 */}
                <rect
                  x={cardX}
                  y={y}
                  width={Math.max(0, cardH * 0.10)}
                  height={Math.max(0, cardH)}
                  rx={Math.max(0, cardH * 0.05)}
                  fill={c.color}
                  opacity="0.85"
                />
                {/* 图标区 */}
                <g transform={`translate(${cardX + cardH * 0.55} ${y + cardH * 0.5})`}>
                  {c.icon === 'barbell' && (
                    <g stroke={c.color} strokeWidth={cardH * 0.055} strokeLinecap="round" fill="none">
                      <line x1={-cardH * 0.22} y1={0} x2={cardH * 0.22} y2={0} />
                      <line x1={-cardH * 0.22} y1={-cardH * 0.14} x2={-cardH * 0.22} y2={cardH * 0.14} />
                      <line x1={cardH * 0.22} y1={-cardH * 0.14} x2={cardH * 0.22} y2={cardH * 0.14} />
                      <line x1={-cardH * 0.30} y1={-cardH * 0.10} x2={-cardH * 0.30} y2={cardH * 0.10} />
                      <line x1={cardH * 0.30} y1={-cardH * 0.10} x2={cardH * 0.30} y2={cardH * 0.10} />
                    </g>
                  )}
                  {c.icon === 'egg' && (
                    <ellipse cx={0} cy={0} rx={Math.max(0, cardH * 0.20)} ry={Math.max(0, cardH * 0.26)} fill={c.color} opacity="0.9" />
                  )}
                  {c.icon === 'scale' && (
                    <g stroke={c.color} strokeWidth={cardH * 0.05} fill="none" strokeLinecap="round">
                      <line x1={0} y1={-cardH * 0.22} x2={0} y2={cardH * 0.20} />
                      <line x1={-cardH * 0.26} y1={-cardH * 0.10} x2={cardH * 0.26} y2={-cardH * 0.10} />
                      <path d={`M ${-cardH * 0.26} ${-cardH * 0.10} L ${-cardH * 0.34} ${cardH * 0.06} L ${-cardH * 0.18} ${cardH * 0.06} Z`} fill={c.color} stroke="none" />
                      <path d={`M ${cardH * 0.26} ${-cardH * 0.10} L ${cardH * 0.18} ${cardH * 0.06} L ${cardH * 0.34} ${cardH * 0.06} Z`} fill={c.color} stroke="none" />
                    </g>
                  )}
                  {c.icon === 'flame' && (
                    <path
                      d={`M 0 ${-cardH * 0.26} C ${cardH * 0.18} ${-cardH * 0.10} ${cardH * 0.20} ${cardH * 0.10} 0 ${cardH * 0.24} C ${-cardH * 0.20} ${cardH * 0.10} ${-cardH * 0.18} ${-cardH * 0.10} 0 ${-cardH * 0.26} Z`}
                      fill={c.color}
                      opacity="0.9"
                    />
                  )}
                </g>
                {/* 标签 */}
                <text
                  x={cardX + cardH * 1.05}
                  y={y + cardH * 0.40}
                  fill="#F2F5F8"
                  fontSize={short * 0.032}
                  fontFamily={TOKENS.fontStack}
                  fontWeight="600"
                >
                  {c.label}
                </text>
                {/* 数值 */}
                <text
                  x={cardX + cardH * 1.05}
                  y={y + cardH * 0.78}
                  fill={c.color}
                  fontSize={short * 0.048}
                  fontFamily={TOKENS.fontStack}
                  fontWeight="700"
                >
                  {c.value}
                  <tspan fill="#8A968E" fontSize={short * 0.026} dx={6}>
                    {c.unit}
                  </tspan>
                </text>
                {/* 右侧序号 */}
                <text
                  x={cardX + cardW - cardH * 0.30}
                  y={y + cardH * 0.55}
                  fill={isGreen ? '#B6FF3C' : '#FF7A2F'}
                  fontSize={short * 0.022}
                  fontFamily={TOKENS.fontStack}
                  opacity="0.5"
                  textAnchor="end"
                >
                  0{i + 1}
                </text>
              </g>
            );
          })}
        </g>

        {/* 几何薄肌人形（右上角，小尺寸） */}
        <g transform={`translate(${W * 0.82} ${H * 0.30})`} opacity={Math.min(1, Math.max(0, (t - 0.55) * 3))}>
          <circle cx={0} cy={0} r={Math.max(0, short * 0.10)} fill="url(#motifGlow)" />
          {/* 头 */}
          <circle cx={0} cy={-short * 0.045} r={Math.max(0, short * 0.014)} fill="#B6FF3C" opacity="0.9" />
          {/* 躯干 */}
          <line x1={0} y1={-short * 0.030} x2={0} y2={short * 0.010} stroke="#B6FF3C" strokeWidth={short * 0.006} strokeLinecap="round" />
          {/* 手臂 */}
          <line x1={0} y1={-short * 0.020} x2={-short * 0.020} y2={-short * 0.005} stroke="#B6FF3C" strokeWidth={short * 0.005} strokeLinecap="round" />
          <line x1={0} y1={-short * 0.020} x2={short * 0.020} y2={-short * 0.005} stroke="#B6FF3C" strokeWidth={short * 0.005} strokeLinecap="round" />
          {/* 腿 */}
          <line x1={0} y1={short * 0.010} x2={-short * 0.014} y2={short * 0.035} stroke="#B6FF3C" strokeWidth={short * 0.005} strokeLinecap="round" />
          <line x1={0} y1={short * 0.010} x2={short * 0.014} y2={short * 0.035} stroke="#B6FF3C" strokeWidth={short * 0.005} strokeLinecap="round" />
        </g>

        {/* 字幕底衬 */}
        <rect
          x={W * 0.08}
          y={subY - subSize * 1.1}
          width={Math.max(0, W * 0.84)}
          height={Math.max(0, subSize * 1.9)}
          rx={Math.max(0, subSize * 0.3)}
          fill="#000000"
          opacity="0.25"
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={subY}
          fill="#F2F5F8"
          fontSize={subSize}
          fontFamily={TOKENS.fontStack}
          fontWeight="500"
          textAnchor="middle"
          opacity={Math.min(1, Math.max(0, (t - 0.45) * 3))}
        >
          {subText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S14 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner14 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_15 = { x: 0.845, y: 0.615, r: 0.052 };
const Inner15 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓动
  const ease = (x: number) => 1 - Math.pow(1 - Math.min(1, Math.max(0, x)), 3);
  const clamp01 = (x: number) => Math.min(1, Math.max(0, x));

  // 网格建立：0 -> 0.22
  const gridIn = ease(clamp01(t / 0.22));
  // 三天高亮依次点亮：0.24 / 0.34 / 0.44
  const d1 = ease(clamp01((t - 0.24) / 0.10));
  const d2 = ease(clamp01((t - 0.34) / 0.10));
  const d3 = ease(clamp01((t - 0.44) / 0.10));
  // 计时器圆环：0.30 -> 0.92 走到 40 分钟
  const ringP = ease(clamp01((t - 0.30) / 0.62));
  const minutes = Math.round(ringP * 40);
  // 字幕：0.58 起
  const capIn = ease(clamp01((t - 0.58) / 0.16));

  // 布局
  const W = width, H = height;
  const short = Math.min(W, H);
  const capSize = short * 0.045;
  const capY = H * (1 - 0.080);

  // 周历网格
  const gx = W * 0.075;
  const gy = H * 0.135;
  const gw = W * 0.60;
  const gh = H * 0.50;
  const cols = 7, rows = 4;
  const cw = gw / cols, ch = gh / rows;

  // 高亮的三天（列, 行）
  const hi = [
    { c: 1, r: 1, label: '背', p: d1 },
    { c: 3, r: 2, label: '胸', p: d2 },
    { c: 5, r: 1, label: '腿', p: d3 },
  ];

  // 计时器圆环
  const cx = W * 0.845, cy = H * 0.615;
  const R = short * 0.135;
  const circ = 2 * Math.PI * R;

  const dayNames = ['一', '二', '三', '四', '五', '六', '日'];

  return (
    <AbsoluteFill style={{ background: '#0A0C0B' }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0.6" y2="1">
            <stop offset="0%" stopColor="#101512" />
            <stop offset="55%" stopColor="#0A0C0B" />
            <stop offset="100%" stopColor="#070908" />
          </linearGradient>
          <linearGradient id="hiGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#D4FF6E" />
            <stop offset="100%" stopColor="#8FE01F" />
          </linearGradient>
          <radialGradient id="ringGlow" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.30" />
            <stop offset="70%" stopColor="#B6FF3C" stopOpacity="0.05" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="ringGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#FF7A2F" />
          </linearGradient>
          <filter id="soft" x="-40%" y="-40%" width="180%" height="180%">
            <feGaussianBlur stdDeviation={short * 0.012} />
          </filter>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />

        {/* 左上角杂志网格装饰线 */}
        <g opacity={0.35 * gridIn}>
          <line x1={W * 0.075} y1={H * 0.075} x2={W * 0.075 + gw} y2={H * 0.075} stroke="#2A332C" strokeWidth={1.5} />
          <line x1={W * 0.075} y1={H * 0.075} x2={W * 0.075} y2={H * 0.075 + gh} stroke="#2A332C" strokeWidth={1.5} />
        </g>

        {/* 标题小字 */}
        <text
          x={W * 0.075}
          y={H * 0.108}
          fill="#7C8A7E"
          fontSize={short * 0.026}
          fontFamily={TOKENS.fontStack}
          letterSpacing={short * 0.004}
          opacity={gridIn}
        >
          WEEKLY SPLIT / 3-DAY
        </text>

        {/* 周历网格 */}
        <g opacity={gridIn}>
          {/* 星期表头 */}
          {dayNames.map((d, i) => (
            <text
              key={`h${i}`}
              x={gx + cw * (i + 0.5)}
              y={gy - short * 0.018}
              fill="#5E6B60"
              fontSize={short * 0.024}
              fontFamily={TOKENS.fontStack}
              textAnchor="middle"
            >
              {d}
            </text>
          ))}
          {/* 格子 */}
          {Array.from({ length: rows }).map((_, r) =>
            Array.from({ length: cols }).map((_, c) => {
              const x = gx + c * cw;
              const y = gy + r * ch;
              return (
                <rect
                  key={`c${r}-${c}`}
                  x={x + 2}
                  y={y + 2}
                  width={Math.max(0, cw - 4)}
                  height={Math.max(0, ch - 4)}
                  fill="#121814"
                  stroke="#232C25"
                  strokeWidth={1.2}
                  rx={Math.max(0, 3)}
                />
              );
            })
          )}
        </g>

        {/* 三天高亮 */}
        {hi.map((h, i) => {
          const x = gx + h.c * cw;
          const y = gy + h.r * ch;
          const p = h.p;
          if (p <= 0) return null;
          return (
            <g key={`hi${i}`} opacity={p}>
              <rect
                x={x + 2}
                y={y + 2}
                width={Math.max(0, (cw - 4) * p)}
                height={Math.max(0, ch - 4)}
                fill="url(#hiGrad)"
                rx={Math.max(0, 3)}
              />
              <text
                x={x + cw / 2}
                y={y + ch / 2 + short * 0.014}
                fill="#0A0C0B"
                fontSize={short * 0.038}
                fontWeight={800}
                fontFamily={TOKENS.fontStack}
                textAnchor="middle"
                opacity={p}
              >
                {h.label}
              </text>
            </g>
          );
        })}

        {/* 计时器圆环 */}
        <g>
          <circle cx={cx} cy={cy} r={Math.max(0, R * 1.55)} fill="url(#ringGlow)" />
          {/* 底环 */}
          <circle
            cx={cx}
            cy={cy}
            r={Math.max(0, R)}
            fill="none"
            stroke="#1E2620"
            strokeWidth={short * 0.022}
          />
          {/* 进度环 */}
          <circle
            cx={cx}
            cy={cy}
            r={Math.max(0, R)}
            fill="none"
            stroke="url(#ringGrad)"
            strokeWidth={short * 0.022}
            strokeLinecap="round"
            strokeDasharray={circ}
            strokeDashoffset={circ * (1 - ringP)}
            transform={`rotate(-90 ${cx} ${cy})`}
          />
          {/* 中心数字 */}
          <text
            x={cx}
            y={cy + short * 0.012}
            fill="#F2F5F8"
            fontSize={short * 0.072}
            fontWeight={800}
            fontFamily={TOKENS.fontStack}
            textAnchor="middle"
          >
            {minutes}
          </text>
          <text
            x={cx}
            y={cy + short * 0.048}
            fill="#8FA394"
            fontSize={short * 0.024}
            fontFamily={TOKENS.fontStack}
            textAnchor="middle"
            letterSpacing={short * 0.003}
          >
            MIN / DAY
          </text>
        </g>

        {/* 几何薄肌人形（小剪影，站在圆环右下） */}
        <g opacity={0.9} transform={`translate(${W * 0.845} ${H * 0.615})`}>
          <g transform={`translate(0 ${short * 0.20}) scale(${short * 0.0016})`}>
            {/* 头 */}
            <circle cx={0} cy={-58} r={Math.max(0, 11)} fill="#B6FF3C" opacity={0.85} />
            {/* 躯干 */}
            <path d="M -13 -44 L 13 -44 L 9 6 L -9 6 Z" fill="#B6FF3C" opacity={0.7} />
            {/* 手臂 */}
            <path d="M -13 -42 L -26 -6 L -21 -4 L -9 -34 Z" fill="#B6FF3C" opacity={0.55} />
            <path d="M 13 -42 L 26 -6 L 21 -4 L 9 -34 Z" fill="#B6FF3C" opacity={0.55} />
            {/* 腿 */}
            <path d="M -9 6 L -13 58 L -5 58 L -2 8 Z" fill="#B6FF3C" opacity={0.6} />
            <path d="M 9 6 L 13 58 L 5 58 L 2 8 Z" fill="#B6FF3C" opacity={0.6} />
          </g>
        </g>

        {/* 字幕底衬 */}
        <rect
          x={W * 0.06}
          y={capY - capSize * 1.15}
          width={Math.max(0, W * 0.88)}
          height={Math.max(0, capSize * 1.9)}
          fill="#000000"
          opacity={0.25 * capIn}
          rx={Math.max(0, capSize * 0.3)}
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={capY}
          fill="#F2F5F8"
          fontSize={capSize}
          fontFamily={TOKENS.fontStack}
          fontWeight={600}
          textAnchor="middle"
          opacity={capIn}
        >
          核心：每周三天，背、胸、下肢，每天40分钟
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S15 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner15 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_16 = { x: 0.5, y: 0.46, r: 0.19 };
const Inner16 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 数字滚动：30 -> 19，前 65% 时间完成，带缓出
  const roll = Math.min(1, t / 0.65);
  const eased = 1 - Math.pow(1 - roll, 3);
  const pct = 30 - 11 * eased;
  const pctText = pct.toFixed(1);

  // 人形清晰度：0.25 -> 1，稍晚于数字启动
  const clarity = Math.min(1, Math.max(0, (t - 0.18) / 0.62));
  const clarityE = 1 - Math.pow(1 - clarity, 2.2);

  // 线条描边进度
  const strokeP = Math.min(1, Math.max(0, (t - 0.3) / 0.55));

  const cx = width * 0.5;
  const cy = height * 0.46;
  const s = Math.min(width, height) * 0.001;

  // 人形几何剪影（薄肌人形）：头 + 肩 + 躯干 + 腿
  const headR = 26 * s;
  const headY = cy - 150 * s;
  const shoulderY = cy - 108 * s;
  const hipY = cy + 40 * s;
  const footY = cy + 190 * s;

  const bodyPath = `
    M ${cx - 14 * s} ${headY + headR * 0.9}
    L ${cx - 62 * s} ${shoulderY}
    L ${cx - 46 * s} ${shoulderY + 26 * s}
    L ${cx - 40 * s} ${hipY - 30 * s}
    L ${cx - 34 * s} ${hipY}
    L ${cx - 30 * s} ${footY}
    L ${cx - 12 * s} ${footY}
    L ${cx - 10 * s} ${hipY + 10 * s}
    L ${cx + 10 * s} ${hipY + 10 * s}
    L ${cx + 12 * s} ${footY}
    L ${cx + 30 * s} ${footY}
    L ${cx + 34 * s} ${hipY}
    L ${cx + 40 * s} ${hipY - 30 * s}
    L ${cx + 46 * s} ${shoulderY + 26 * s}
    L ${cx + 62 * s} ${shoulderY}
    L ${cx + 14 * s} ${headY + headR * 0.9}
    Z
  `;

  const subSize = Math.min(width, height) * 0.045;
  const subY = height * (1 - 0.080);
  const caption = "体脂先降到20%以下，才看得见线条";

  // 网格线
  const gridLines = [];
  const gStep = height / 14;
  for (let i = 1; i < 14; i++) {
    gridLines.push(
      <line
        key={`h${i}`}
        x1={0}
        y1={i * gStep}
        x2={width}
        y2={i * gStep}
        stroke="#B6FF3C"
        strokeOpacity={0.045}
        strokeWidth={1}
      />
    );
  }
  const gStepV = width / 8;
  for (let i = 1; i < 8; i++) {
    gridLines.push(
      <line
        key={`v${i}`}
        x1={i * gStepV}
        y1={0}
        x2={i * gStepV}
        y2={height}
        stroke="#B6FF3C"
        strokeOpacity={0.045}
        strokeWidth={1}
      />
    );
  }

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow" cx="50%" cy="46%" r="55%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity={0.16} />
            <stop offset="55%" stopColor="#B6FF3C" stopOpacity={0.04} />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity={0} />
          </radialGradient>
          <linearGradient id="bodyFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity={0.9 * clarityE} />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity={0.55 * clarityE} />
          </linearGradient>
          <linearGradient id="numGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#F2F5F8" />
            <stop offset="100%" stopColor="#B6FF3C" />
          </linearGradient>
          <filter id="soft" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation={6 * s} />
          </filter>
          <filter id="blurBody" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation={(1 - clarityE) * 14 * s + 0.5} />
          </filter>
        </defs>

        {/* 背景网格 */}
        <g>{gridLines}</g>

        {/* 中央光晕 */}
        <ellipse cx={cx} cy={cy} rx={Math.max(0, width * 0.55)} ry={Math.max(0, height * 0.42)} fill="url(#glow)" />

        {/* 人形轮廓：模糊层 */}
        <g filter="url(#blurBody)" opacity={0.35 + 0.65 * clarityE}>
          <path d={bodyPath} fill="url(#bodyFill)" />
        </g>

        {/* 人形描边（清晰线条） */}
        <path
          d={bodyPath}
          fill="none"
          stroke="#B6FF3C"
          strokeWidth={2.2 * s}
          strokeOpacity={0.85 * clarityE}
          strokeDasharray={`${strokeP * 900 * s} ${900 * s}`}
          strokeLinejoin="round"
        />
        {/* 头部圆 */}
        <circle
          cx={cx}
          cy={headY}
          r={Math.max(0, headR)}
          fill="none"
          stroke="#B6FF3C"
          strokeWidth={2.2 * s}
          strokeOpacity={0.85 * clarityE}
        />
        {/* 内部结构线：胸线、腹线 */}
        <line
          x1={cx - 34 * s}
          y1={shoulderY + 40 * s}
          x2={cx + 34 * s}
          y2={shoulderY + 40 * s}
          stroke="#FF7A2F"
          strokeWidth={1.6 * s}
          strokeOpacity={0.7 * clarityE}
        />
        <line
          x1={cx - 26 * s}
          y1={shoulderY + 78 * s}
          x2={cx + 26 * s}
          y2={shoulderY + 78 * s}
          stroke="#FF7A2F"
          strokeWidth={1.4 * s}
          strokeOpacity={0.55 * clarityE}
        />

        {/* 数字：大号滚动 */}
        <text
          x={cx}
          y={cy - 210 * s}
          textAnchor="middle"
          fontFamily={TOKENS.fontStack}
          fontWeight={800}
          fontSize={Math.min(width, height) * 0.16}
          fill="url(#numGrad)"
          opacity={0.95}
        >
          {pctText}
        </text>
        <text
          x={cx + Math.min(width, height) * 0.115}
          y={cy - 210 * s}
          textAnchor="start"
          fontFamily={TOKENS.fontStack}
          fontWeight={700}
          fontSize={Math.min(width, height) * 0.055}
          fill="#FF7A2F"
          opacity={0.9}
        >
          %
        </text>

        {/* 顶部小标签 */}
        <text
          x={width * 0.08}
          y={height * 0.09}
          fontFamily={TOKENS.fontStack}
          fontWeight={700}
          fontSize={Math.min(width, height) * 0.028}
          fill="#B6FF3C"
          opacity={0.75}
          letterSpacing={2}
        >
          BODY FAT
        </text>
        <line
          x1={width * 0.08}
          y1={height * 0.105}
          x2={width * 0.08 + 90 * s}
          y2={height * 0.105}
          stroke="#B6FF3C"
          strokeWidth={1.5 * s}
          strokeOpacity={0.5}
        />

        {/* 底部字幕底衬 */}
        <rect
          x={width * 0.06}
          y={subY - subSize * 1.15}
          width={Math.max(0, width * 0.88)}
          height={Math.max(0, subSize * 1.9)}
          rx={Math.max(0, subSize * 0.3)}
          fill="#0A0C0B"
          opacity={0.25}
        />
        <text
          x={width * 0.5}
          y={subY}
          textAnchor="middle"
          fontFamily={TOKENS.fontStack}
          fontWeight={600}
          fontSize={subSize}
          fill="#F2F5F8"
        >
          {caption}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S16 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner16 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_17 = { x: 0.5, y: 0.62, r: 0.13 };
const Inner17 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 时间轴：先建立双手与礼盒，再开盖，再冒光
  const handIn = Math.min(1, Math.max(0, (t - 0.02) / 0.22));
  const lidOpen = Math.min(1, Math.max(0, (t - 0.34) / 0.26));
  const glowUp = Math.min(1, Math.max(0, (t - 0.5) / 0.3));
  const pulse = 0.5 + 0.5 * Math.sin(t * Math.PI * 3.2);

  const cx = width * 0.5;
  const cy = height * 0.56;
  const boxW = width * 0.19;
  const boxH = width * 0.13;
  const gap = width * 0.115;

  const ease = (v: number) => 1 - Math.pow(1 - v, 3);

  const captionSize = Math.min(width, height) * 0.045;
  const captionY = height * (1 - 0.08);

  const box = (bx: number, by: number, key: string) => {
    const open = ease(lidOpen);
    const lidLift = open * boxH * 0.85;
    const lidTilt = open * 16;
    return (
      <g key={key}>
        {/* 盒身 */}
        <rect
          x={bx - boxW / 2}
          y={by - boxH / 2}
          width={Math.max(0, boxW)}
          height={Math.max(0, boxH)}
          rx={Math.max(0, width * 0.008)}
          fill="url(#boxGrad)"
          stroke="#FFB27A"
          strokeWidth={width * 0.0022}
        />
        {/* 盒身缎带 */}
        <rect
          x={bx - boxW * 0.055}
          y={by - boxH / 2}
          width={Math.max(0, boxW * 0.11)}
          height={Math.max(0, boxH)}
          fill="#FFD9B8"
          opacity={0.55}
        />
        {/* 盒盖 */}
        <g transform={`translate(${bx} ${by - boxH / 2 - lidLift}) rotate(${-lidTilt})`}>
          <rect
            x={-boxW * 0.54}
            y={-boxH * 0.34}
            width={Math.max(0, boxW * 1.08)}
            height={Math.max(0, boxH * 0.34)}
            rx={Math.max(0, width * 0.006)}
            fill="#FF8C42"
            stroke="#FFC79A"
            strokeWidth={width * 0.002}
          />
          <rect
            x={-boxW * 0.055}
            y={-boxH * 0.34}
            width={Math.max(0, boxW * 0.11)}
            height={Math.max(0, boxH * 0.34)}
            fill="#FFE3CC"
            opacity={0.7}
          />
        </g>
        {/* 盒内荧光绿光 */}
        <ellipse
          cx={bx}
          cy={by - boxH * 0.42}
          rx={Math.max(0, boxW * 0.5 * (0.4 + 0.6 * glowUp))}
          ry={Math.max(0, boxH * 0.42 * (0.4 + 0.6 * glowUp))}
          fill="url(#innerGlow)"
          opacity={0.35 + 0.65 * glowUp}
        />
        {/* 冒出的光柱 */}
        <g opacity={glowUp}>
          <path
            d={`M ${bx - boxW * 0.34} ${by - boxH * 0.5}
                L ${bx - boxW * 0.62} ${by - boxH * 2.6}
                L ${bx + boxW * 0.62} ${by - boxH * 2.6}
                L ${bx + boxW * 0.34} ${by - boxH * 0.5} Z`}
            fill="url(#beamGrad)"
            opacity={0.55}
          />
          <circle
            cx={bx}
            cy={by - boxH * 1.5}
            r={Math.max(0, boxW * (0.16 + 0.1 * pulse))}
            fill="#D8FF7A"
            opacity={0.85}
          />
          <circle
            cx={bx}
            cy={by - boxH * 1.5}
            r={Math.max(0, boxW * (0.34 + 0.14 * pulse))}
            fill="#B6FF3C"
            opacity={0.22}
          />
        </g>
      </g>
    );
  };

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="bgGlow" cx="50%" cy="52%" r="62%">
            <stop offset="0%" stopColor="#1A2418" />
            <stop offset="60%" stopColor="#0E1310" />
            <stop offset="100%" stopColor="#070908" />
          </radialGradient>
          <linearGradient id="boxGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FF9A55" />
            <stop offset="100%" stopColor="#E85F1C" />
          </linearGradient>
          <radialGradient id="innerGlow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#EAFFB0" />
            <stop offset="55%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="beamGrad" x1="0" y1="1" x2="0" y2="0">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.75" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </linearGradient>
          <linearGradient id="handGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#3A4A3C" />
            <stop offset="100%" stopColor="#1B241D" />
          </linearGradient>
          <linearGradient id="figGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#5E8A22" stopOpacity="0.55" />
          </linearGradient>
        </defs>

        {/* 背景 */}
        <rect width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#bgGlow)" />

        {/* 杂志网格线 */}
        <g stroke="#2A3A2C" strokeWidth={1} opacity={0.5}>
          {[0.2, 0.4, 0.6, 0.8].map((p) => (
            <line key={`h${p}`} x1={0} y1={height * p} x2={width} y2={height * p} />
          ))}
          {[0.25, 0.5, 0.75].map((p) => (
            <line key={`v${p}`} x1={width * p} y1={0} x2={width * p} y2={height} />
          ))}
        </g>

        {/* 中央几何薄肌人形（贯穿物） */}
        <g transform={`translate(${cx} ${height * 0.62}) scale(${1 + 0.02 * pulse})`} opacity={0.9}>
          <ellipse cx={0} cy={-height * 0.155} rx={Math.max(0, width * 0.032)} ry={Math.max(0, width * 0.038)} fill="url(#figGrad)" />
          <path
            d={`M ${-width * 0.055} ${-height * 0.115}
                L ${width * 0.055} ${-height * 0.115}
                L ${width * 0.038} ${height * 0.02}
                L ${-width * 0.038} ${height * 0.02} Z`}
            fill="url(#figGrad)"
          />
          <path
            d={`M ${-width * 0.038} ${height * 0.02}
                L ${-width * 0.02} ${height * 0.02}
                L ${-width * 0.026} ${height * 0.115}
                L ${-width * 0.05} ${height * 0.115} Z`}
            fill="url(#figGrad)"
          />
          <path
            d={`M ${width * 0.02} ${height * 0.02}
                L ${width * 0.038} ${height * 0.02}
                L ${width * 0.05} ${height * 0.115}
                L ${width * 0.026} ${height * 0.115} Z`}
            fill="url(#figGrad)"
          />
        </g>

        {/* 两只手（几何剪影） */}
        <g opacity={ease(handIn)}>
          {/* 左手 */}
          <g transform={`translate(${cx - gap} ${cy + boxH * 0.55})`}>
            <path
              d={`M ${-width * 0.075} ${height * 0.02}
                  L ${-width * 0.02} ${height * 0.02}
                  L ${-width * 0.005} ${-height * 0.005}
                  L ${width * 0.05} ${-height * 0.005}
                  L ${width * 0.055} ${height * 0.012}
                  L ${width * 0.02} ${height * 0.012}
                  L ${width * 0.012} ${height * 0.045}
                  L ${-width * 0.06} ${height * 0.045} Z`}
              fill="url(#handGrad)"
              stroke="#4E6350"
              strokeWidth={width * 0.002}
            />
          </g>
          {/* 右手 */}
          <g transform={`translate(${cx + gap} ${cy + boxH * 0.55}) scale(-1 1)`}>
            <path
              d={`M ${-width * 0.075} ${height * 0.02}
                  L ${-width * 0.02} ${height * 0.02}
                  L ${-width * 0.005} ${-height * 0.005}
                  L ${width * 0.05} ${-height * 0.005}
                  L ${width * 0.055} ${height * 0.012}
                  L ${width * 0.02} ${height * 0.012}
                  L ${width * 0.012} ${height * 0.045}
                  L ${-width * 0.06} ${height * 0.045} Z`}
              fill="url(#handGrad)"
              stroke="#4E6350"
              strokeWidth={width * 0.002}
            />
          </g>
        </g>

        {/* 两个礼盒 */}
        {box(cx - gap, cy, "left")}
        {box(cx + gap, cy, "right")}

        {/* 字幕底衬 */}
        <rect
          x={width * 0.06}
          y={captionY - captionSize * 1.15}
          width={Math.max(0, width * 0.88)}
          height={Math.max(0, captionSize * 1.9)}
          rx={Math.max(0, captionSize * 0.3)}
          fill="#000000"
          opacity={0.25}
        />
        {/* 字幕 */}
        <text
          x={width * 0.5}
          y={captionY}
          textAnchor="middle"
          fontSize={captionSize}
          fill="#F2F5F8"
          fontFamily={TOKENS.fontStack}
          fontWeight={600}
          letterSpacing={captionSize * 0.04}
        >
          它给年轻男性许下两个承诺
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S17 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner17 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_18 = { x: 0.30, y: 0.46, r: 0.085 };
const Inner18 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓动
  const ease = (x: number) => (x <= 0 ? 0 : x >= 1 ? 1 : x * x * (3 - 2 * x));
  const clamp01 = (x: number) => (x < 0 ? 0 : x > 1 ? 1 : x);

  // 两个几何人形靠近：0.10 -> 0.55
  const approach = ease(clamp01((t - 0.10) / 0.45));
  // 爱心出现：0.50 -> 0.72
  const heartIn = ease(clamp01((t - 0.50) / 0.22));
  // 爱心跳动
  const beat = 1 + 0.10 * Math.sin((t - 0.72) * Math.PI * 2 * 2.2) * clamp01((t - 0.72) / 0.1);
  // 字幕
  const capIn = ease(clamp01((t - 0.62) / 0.20));

  // 机位：轻微横移 + 缓推
  const camX = -18 * (1 - approach) + 10 * t;
  const camScale = 1.0 + 0.05 * t;

  const cx = width / 2;
  const cy = height * 0.46;

  // 人形位置（左半屏）
  const leftBaseX = width * 0.30;
  const rightBaseX = width * 0.30 + width * 0.30;
  const gap = width * 0.30 * (1 - approach);
  const leftX = leftBaseX + gap * 0.5;
  const rightX = rightBaseX - gap * 0.5;

  const figH = height * 0.30;
  const figW = figH * 0.42;

  // 爱心位置：两人中间
  const heartX = (leftX + rightX) / 2;
  const heartY = cy - figH * 0.28;
  const heartR = width * 0.055 * heartIn * beat;

  // 字幕规格
  const shortSide = Math.min(width, height);
  const fontSize = shortSide * 0.045;
  const capY = height * (1 - 0.080);
  const caption = "「用薄肌换取约会自由」";

  // 几何人形（薄肌剪影）：头 + 躯干 + 手臂 + 腿
  const Figure = ({ x, flip }: { x: number; flip: number }) => {
    const hx = x;
    const hy = cy - figH * 0.5;
    const headR = figW * 0.30;
    const shoulderY = hy + headR * 2.1;
    const hipY = cy + figH * 0.18;
    const torsoW = figW * 0.52;
    const armLen = figH * 0.30;
    const legLen = figH * 0.34;
    return (
      <g>
        {/* 头 */}
        <circle cx={hx} cy={hy + headR} r={Math.max(0, headR)} fill="#B6FF3C" />
        {/* 颈 */}
        <rect
          x={hx - headR * 0.22}
          y={hy + headR * 1.85}
          width={Math.max(0, headR * 0.44)}
          height={Math.max(0, headR * 0.5)}
          fill="#B6FF3C"
        />
        {/* 躯干：倒梯形（薄肌） */}
        <polygon
          points={`
            ${hx - torsoW * 0.5},${shoulderY}
            ${hx + torsoW * 0.5},${shoulderY}
            ${hx + torsoW * 0.34},${hipY}
            ${hx - torsoW * 0.34},${hipY}
          `}
          fill="#B6FF3C"
        />
        {/* 手臂：朝对方伸出 */}
        <line
          x1={hx + flip * torsoW * 0.5}
          y1={shoulderY + figH * 0.02}
          x2={hx + flip * (torsoW * 0.5 + armLen * 0.9)}
          y2={shoulderY + figH * 0.10}
          stroke="#B6FF3C"
          strokeWidth={figW * 0.13}
          strokeLinecap="round"
        />
        <line
          x1={hx - flip * torsoW * 0.5}
          y1={shoulderY + figH * 0.02}
          x2={hx - flip * (torsoW * 0.5 + armLen * 0.55)}
          y2={shoulderY + figH * 0.16}
          stroke="#B6FF3C"
          strokeWidth={figW * 0.13}
          strokeLinecap="round"
        />
        {/* 腿 */}
        <line
          x1={hx - torsoW * 0.20}
          y1={hipY}
          x2={hx - torsoW * 0.28}
          y2={hipY + legLen}
          stroke="#B6FF3C"
          strokeWidth={figW * 0.15}
          strokeLinecap="round"
        />
        <line
          x1={hx + torsoW * 0.20}
          y1={hipY}
          x2={hx + torsoW * 0.28}
          y2={hipY + legLen}
          stroke="#B6FF3C"
          strokeWidth={figW * 0.15}
          strokeLinecap="round"
        />
      </g>
    );
  };

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg
        width={Math.max(0, width)}
        height={Math.max(0, height)}
        viewBox={`0 0 ${width} ${height}`}
        style={{ position: "absolute", inset: 0 }}
      >
        <defs>
          {/* 暖橙背景光晕 */}
          <radialGradient id="warmGlow" cx="50%" cy="42%" r="62%">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.55" />
            <stop offset="45%" stopColor="#FF7A2F" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0" />
          </radialGradient>
          {/* 爱心渐变 */}
          <radialGradient id="heartGrad" cx="50%" cy="40%" r="60%">
            <stop offset="0%" stopColor="#FFB27A" />
            <stop offset="55%" stopColor="#FF7A2F" />
            <stop offset="100%" stopColor="#C24A12" />
          </radialGradient>
          {/* 爱心外发光 */}
          <radialGradient id="heartHalo" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </radialGradient>
          {/* 网格 */}
          <pattern id="grid" width={Math.max(0, width * 0.08)} height={Math.max(0, width * 0.08)} patternUnits="userSpaceOnUse">
            <path
              d={`M ${width * 0.08} 0 L 0 0 0 ${width * 0.08}`}
              fill="none"
              stroke="#B6FF3C"
              strokeOpacity="0.06"
              strokeWidth="1"
            />
          </pattern>
          {/* 字幕底衬渐变 */}
          <linearGradient id="capScrim" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0A0C0B" stopOpacity="0" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0.85" />
          </linearGradient>
        </defs>

        {/* 背景：暖橙光晕 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="#0A0C0B" />
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#warmGlow)" />

        {/* 杂志网格 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#grid)" />

        {/* 地平线（低） */}
        <line
          x1="0"
          y1={height * 0.78}
          x2={width}
          y2={height * 0.78}
          stroke="#FF7A2F"
          strokeOpacity="0.35"
          strokeWidth="1.5"
        />

        {/* 机位变换组 */}
        <g transform={`translate(${camX} ${cy}) scale(${camScale}) translate(${-cx} ${-cy})`}>
          {/* 两人之间的地面阴影 */}
          <ellipse
            cx={(leftX + rightX) / 2}
            cy={cy + figH * 0.55}
            rx={Math.max(0, width * 0.22)}
            ry={Math.max(0, height * 0.012)}
            fill="#000000"
            opacity="0.5"
          />

          {/* 左人形（面向右） */}
          <Figure x={leftX} flip={1} />
          {/* 右人形（面向左） */}
          <Figure x={rightX} flip={-1} />

          {/* 爱心 */}
          {heartIn > 0.01 && (
            <g>
              <circle
                cx={heartX}
                cy={heartY}
                r={Math.max(0, heartR * 2.6)}
                fill="url(#heartHalo)"
              />
              <path
                d={`
                  M ${heartX} ${heartY + heartR * 0.85}
                  C ${heartX - heartR * 1.6} ${heartY - heartR * 0.15},
                    ${heartX - heartR * 0.95} ${heartY - heartR * 1.15},
                    ${heartX} ${heartY - heartR * 0.35}
                  C ${heartX + heartR * 0.95} ${heartY - heartR * 1.15},
                    ${heartX + heartR * 1.6} ${heartY - heartR * 0.15},
                    ${heartX} ${heartY + heartR * 0.85}
                  Z
                `}
                fill="url(#heartGrad)"
                stroke="#FFD9B8"
                strokeWidth={heartR * 0.06}
              />
            </g>
          )}
        </g>

        {/* 字幕底衬 */}
        <rect
          x="0"
          y={height * 0.80}
          width={Math.max(0, width)}
          height={Math.max(0, height * 0.20)}
          fill="url(#capScrim)"
          opacity={capIn}
        />

        {/* 字幕 */}
        <text
          x={width / 2}
          y={capY}
          textAnchor="middle"
          dominantBaseline="alphabetic"
          fontFamily={TOKENS.fontStack}
          fontSize={fontSize}
          fill="#F2F5F8"
          opacity={capIn}
          style={{ letterSpacing: "0.02em" }}
        >
          {caption}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S18 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner18 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_19 = { x: 0.68, y: 0.46, r: 0.16 };
const Inner19 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;
  const W = width;
  const H = height;

  // 进度条填充：0.15 -> 1，前 55% 时间完成
  const fill = Math.min(1, Math.max(0, (t - 0.12) / 0.55));
  const eased = fill * fill * (3 - 2 * fill);

  // 手柄按键脉冲
  const pulse = 0.5 + 0.5 * Math.sin(t * Math.PI * 6);

  // 人形轻微呼吸
  const breathe = Math.sin(t * Math.PI * 2) * 3;

  // 屏幕光晕强度
  const glow = 0.35 + 0.65 * eased;

  const cx = W * 0.68;
  const cy = H * 0.46;

  // 字幕规格
  const fs = Math.min(W, H) * 0.045;
  const capY = H * (1 - 0.080);
  const capText = "「用薄肌拿回人生控制权」";

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg viewBox={`0 0 ${W} ${H}`} width={Math.max(0, W)} height={Math.max(0, H)} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="screenGlow" cx="50%" cy="50%" r="60%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity={0.55 * glow} />
            <stop offset="55%" stopColor="#B6FF3C" stopOpacity={0.12 * glow} />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="barFill" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#7FD41F" />
            <stop offset="60%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#E4FF9E" />
          </linearGradient>
          <linearGradient id="bodyGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#2A2F2B" />
            <stop offset="100%" stopColor="#141815" />
          </linearGradient>
          <linearGradient id="orangeEdge" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0.15" />
          </linearGradient>
          <filter id="softGlow" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation="10" result="b" />
            <feMerge>
              <feMergeNode in="b" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        {/* 背景网格 */}
        <g opacity="0.10" stroke="#B6FF3C" strokeWidth="1">
          {Array.from({ length: 14 }).map((_, i) => (
            <line key={`v${i}`} x1={(W / 14) * i} y1={0} x2={(W / 14) * i} y2={H} />
          ))}
          {Array.from({ length: 20 }).map((_, i) => (
            <line key={`h${i}`} x1={0} y1={(H / 20) * i} x2={W} y2={(H / 20) * i} />
          ))}
        </g>

        {/* 左侧暗块（留黑边） */}
        <rect x="0" y="0" width={Math.max(0, W * 0.30)} height={Math.max(0, H)} fill="#0A0C0B" opacity="0.85" />

        {/* 屏幕光晕 */}
        <ellipse cx={cx} cy={cy} rx={Math.max(0, W * 0.42)} ry={Math.max(0, H * 0.30)} fill="url(#screenGlow)" />

        {/* 屏幕（进度条面板） */}
        <g>
          <rect
            x={W * 0.36}
            y={H * 0.20}
            width={Math.max(0, W * 0.58)}
            height={Math.max(0, H * 0.20)}
            rx={Math.max(0, W * 0.012)}
            fill="#0E1210"
            stroke="#B6FF3C"
            strokeOpacity="0.35"
            strokeWidth="1.5"
          />
          {/* 进度条槽 */}
          <rect
            x={W * 0.40}
            y={H * 0.285}
            width={Math.max(0, W * 0.50)}
            height={Math.max(0, H * 0.045)}
            rx={Math.max(0, H * 0.022)}
            fill="#1A1F1B"
            stroke="#2E3A2C"
            strokeWidth="1"
          />
          {/* 进度条填充 */}
          <rect
            x={W * 0.40}
            y={H * 0.285}
            width={Math.max(0, W * 0.50 * eased)}
            height={Math.max(0, H * 0.045)}
            rx={Math.max(0, H * 0.022)}
            fill="url(#barFill)"
            filter="url(#softGlow)"
          />
          {/* 满格标记 */}
          <g opacity={eased > 0.97 ? 1 : 0.25}>
            <rect
              x={W * 0.885}
              y={H * 0.278}
              width={Math.max(0, W * 0.012)}
              height={Math.max(0, H * 0.059)}
              fill="#E4FF9E"
            />
          </g>
          {/* 屏幕上的小字 */}
          <text
            x={W * 0.40}
            y={H * 0.255}
            fill="#B6FF3C"
            fontSize={H * 0.016}
            fontFamily={TOKENS.fontStack}
            opacity="0.85"
            letterSpacing="2"
          >
            CONTROL
          </text>
          <text
            x={W * 0.90}
            y={H * 0.255}
            fill="#F2F5F8"
            fontSize={H * 0.016}
            fontFamily={TOKENS.fontStack}
            textAnchor="end"
            opacity="0.7"
          >
            {Math.round(eased * 100)}%
          </text>
        </g>

        {/* 几何薄肌人形（主体） */}
        <g transform={`translate(${cx}, ${cy + H * 0.10 + breathe})`}>
          {/* 腿 */}
          <polygon points="-26,120 -6,120 -14,190 -34,190" fill="url(#bodyGrad)" stroke="#3A423B" strokeWidth="1" />
          <polygon points="6,120 26,120 34,190 14,190" fill="url(#bodyGrad)" stroke="#3A423B" strokeWidth="1" />
          {/* 躯干（薄肌：窄腰宽肩） */}
          <polygon
            points="-46,-40 46,-40 30,60 -30,60"
            fill="url(#bodyGrad)"
            stroke="#3A423B"
            strokeWidth="1.2"
          />
          {/* 胸肌分割线 */}
          <line x1="0" y1="-30" x2="0" y2="20" stroke="#B6FF3C" strokeOpacity="0.25" strokeWidth="1" />
          <line x1="-30" y1="-10" x2="30" y2="-10" stroke="#B6FF3C" strokeOpacity="0.18" strokeWidth="1" />
          {/* 腹肌横线 */}
          <line x1="-18" y1="25" x2="18" y2="25" stroke="#B6FF3C" strokeOpacity="0.15" strokeWidth="1" />
          <line x1="-14" y1="40" x2="14" y2="40" stroke="#B6FF3C" strokeOpacity="0.12" strokeWidth="1" />
          {/* 头 */}
          <circle cx="0" cy="-72" r="26" fill="url(#bodyGrad)" stroke="#3A423B" strokeWidth="1.2" />
          {/* 眼睛（荧光绿） */}
          <circle cx="-9" cy="-76" r="3.5" fill="#B6FF3C" filter="url(#softGlow)" />
          <circle cx="9" cy="-76" r="3.5" fill="#B6FF3C" filter="url(#softGlow)" />
          {/* 手臂（握持姿态） */}
          <polygon points="-46,-30 -66,10 -54,20 -38,0" fill="url(#bodyGrad)" stroke="#3A423B" strokeWidth="1" />
          <polygon points="46,-30 66,10 54,20 38,0" fill="url(#bodyGrad)" stroke="#3A423B" strokeWidth="1" />
          {/* 手柄 */}
          <g transform="translate(0, 30)">
            <rect x="-40" y="-14" width="80" height="34" rx="14" fill="#1C221D" stroke="#FF7A2F" strokeWidth="1.5" />
            {/* 左摇杆 */}
            <circle cx="-22" cy="3" r="7" fill="#0A0C0B" stroke="#B6FF3C" strokeWidth="1.2" />
            {/* 右按键 */}
            <circle cx="22" cy="3" r="7" fill="#0A0C0B" stroke="#FF7A2F" strokeWidth="1.2" />
            <circle cx="22" cy="3" r="3" fill="#FF7A2F" opacity={0.4 + 0.6 * pulse} />
            {/* 中间小灯 */}
            <rect x="-4" y="-6" width="8" height="4" rx="2" fill="#B6FF3C" opacity={0.5 + 0.5 * pulse} />
          </g>
        </g>

        {/* 右侧橙色装饰条 */}
        <rect x={W * 0.955} y={H * 0.10} width={Math.max(0, W * 0.008)} height={Math.max(0, H * 0.55)} fill="url(#orangeEdge)" />

        {/* 字幕底衬 */}
        <rect
          x={W * 0.08}
          y={capY - fs * 1.1}
          width={Math.max(0, W * 0.84)}
          height={Math.max(0, fs * 1.9)}
          rx={Math.max(0, fs * 0.3)}
          fill="#0A0C0B"
          opacity="0.25"
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={capY}
          fill="#F2F5F8"
          fontSize={fs}
          fontFamily={TOKENS.fontStack}
          fontWeight="600"
          textAnchor="middle"
          letterSpacing="1"
        >
          {capText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S19 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner19 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_20 = { x: 0.5, y: 0.62, r: 0.085 };
const Inner20 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  const { width, height } = useVideoConfig();
  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 入场节奏：先建立网格与卡片，再逐个点亮图标，最后落字幕
  const gridIn = Math.min(1, Math.max(0, (t - 0.02) / 0.16));
  const cardIn = Math.min(1, Math.max(0, (t - 0.10) / 0.20));
  const icon1 = Math.min(1, Math.max(0, (t - 0.26) / 0.14));
  const icon2 = Math.min(1, Math.max(0, (t - 0.36) / 0.14));
  const icon3 = Math.min(1, Math.max(0, (t - 0.46) / 0.14));
  const labelIn = Math.min(1, Math.max(0, (t - 0.58) / 0.16));
  const capIn = Math.min(1, Math.max(0, (t - 0.66) / 0.18));
  const ease = (x: number) => 1 - Math.pow(1 - x, 3);

  // 缓慢横移 + 微推
  const pan = (t - 0.5) * W * 0.035;
  const push = 1 + t * 0.03;

  // 三件套卡片布局
  const cardW = W * 0.235;
  const cardH = H * 0.30;
  const gap = W * 0.045;
  const totalW = cardW * 3 + gap * 2;
  const startX = (W - totalW) / 2;
  const cardY = H * 0.30;

  const capSize = short * 0.045;
  const capY = H * (1 - 0.080);

  const cards = [
    { x: startX, k: icon1, accent: "#B6FF3C" },
    { x: startX + cardW + gap, k: icon2, accent: "#FF7A2F" },
    { x: startX + (cardW + gap) * 2, k: icon3, accent: "#B6FF3C" },
  ];

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0.4" y2="1">
            <stop offset="0%" stopColor="#12160F" />
            <stop offset="55%" stopColor="#0A0C0B" />
            <stop offset="100%" stopColor="#050706" />
          </linearGradient>
          <radialGradient id="glowG" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="glowO" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.5" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="cardGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1B211A" />
            <stop offset="100%" stopColor="#0E120D" />
          </linearGradient>
          <pattern id="grid" width={Math.max(0, W * 0.0625)} height={Math.max(0, W * 0.0625)} patternUnits="userSpaceOnUse">
            <path d={`M ${W * 0.0625} 0 L 0 0 0 ${W * 0.0625}`} fill="none" stroke="#1E2A1C" strokeWidth="1" />
          </pattern>
        </defs>

        {/* 背景 */}
        <rect width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />
        <g opacity={0.55 * ease(gridIn)}>
          <rect width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#grid)" />
        </g>

        {/* 顶部标题条 */}
        <g opacity={ease(gridIn)}>
          <rect x={W * 0.08} y={H * 0.115} width={Math.max(0, W * 0.30)} height={Math.max(0, H * 0.012)} fill="#B6FF3C" />
          <text
            x={W * 0.08}
            y={H * 0.095}
            fill="#8FA88A"
            fontSize={short * 0.026}
            fontFamily={TOKENS.fontStack}
            letterSpacing={short * 0.006}
          >
            KIT / 03
          </text>
        </g>

        {/* 光晕 */}
        <ellipse cx={W * 0.5} cy={H * 0.46} rx={Math.max(0, W * 0.55)} ry={Math.max(0, H * 0.28)} fill="url(#glowG)" opacity={0.22 * ease(cardIn)} />

        {/* 三张卡片 */}
        <g transform={`translate(${pan} 0) translate(${W / 2} ${H / 2}) scale(${push}) translate(${-W / 2} ${-H / 2})`}>
          {cards.map((c, i) => {
            const k = ease(c.k);
            const cy = cardY + (1 - k) * H * 0.05;
            return (
              <g key={i} opacity={k}>
                {/* 卡片底 */}
                <rect
                  x={c.x}
                  y={cy}
                  width={Math.max(0, cardW)}
                  height={Math.max(0, cardH)}
                  rx={Math.max(0, W * 0.012)}
                  fill="url(#cardGrad)"
                  stroke="#2A3527"
                  strokeWidth={1.5}
                />
                {/* 顶部色条 */}
                <rect x={c.x} y={cy} width={Math.max(0, cardW)} height={Math.max(0, H * 0.008)} fill={c.accent} opacity={0.9} />
                {/* 序号 */}
                <text
                  x={c.x + cardW * 0.08}
                  y={cy + cardH * 0.14}
                  fill="#5C6B58"
                  fontSize={short * 0.022}
                  fontFamily={TOKENS.fontStack}
                >
                  0{i + 1}
                </text>

                {/* 图标 1：水杯 */}
                {i === 0 && (
                  <g transform={`translate(${c.x + cardW / 2} ${cy + cardH * 0.52})`}>
                    <path
                      d={`M ${-cardW * 0.16} ${-cardH * 0.20}
                          L ${cardW * 0.16} ${-cardH * 0.20}
                          L ${cardW * 0.12} ${cardH * 0.22}
                          L ${-cardW * 0.12} ${cardH * 0.22} Z`}
                      fill="none"
                      stroke="#B6FF3C"
                      strokeWidth={short * 0.006}
                      strokeLinejoin="round"
                    />
                    <path
                      d={`M ${-cardW * 0.135} ${cardH * 0.02}
                          L ${cardW * 0.135} ${cardH * 0.02}
                          L ${cardW * 0.12} ${cardH * 0.22}
                          L ${-cardW * 0.12} ${cardH * 0.22} Z`}
                      fill="#B6FF3C"
                      opacity={0.35}
                    />
                    <line
                      x1={-cardW * 0.16}
                      y1={-cardH * 0.20}
                      x2={cardW * 0.16}
                      y2={-cardH * 0.20}
                      stroke="#B6FF3C"
                      strokeWidth={short * 0.008}
                      strokeLinecap="round"
                    />
                  </g>
                )}

                {/* 图标 2：枕头 */}
                {i === 1 && (
                  <g transform={`translate(${c.x + cardW / 2} ${cy + cardH * 0.52})`}>
                    <path
                      d={`M ${-cardW * 0.20} ${-cardH * 0.10}
                          Q ${-cardW * 0.22} ${-cardH * 0.18} ${-cardW * 0.12} ${-cardH * 0.18}
                          L ${cardW * 0.12} ${-cardH * 0.18}
                          Q ${cardW * 0.22} ${-cardH * 0.18} ${cardW * 0.20} ${-cardH * 0.10}
                          L ${cardW * 0.20} ${cardH * 0.10}
                          Q ${cardW * 0.22} ${cardH * 0.18} ${cardW * 0.12} ${cardH * 0.18}
                          L ${-cardW * 0.12} ${cardH * 0.18}
                          Q ${-cardW * 0.22} ${cardH * 0.18} ${-cardW * 0.20} ${cardH * 0.10} Z`}
                      fill="#FF7A2F"
                      opacity={0.28}
                      stroke="#FF7A2F"
                      strokeWidth={short * 0.006}
                    />
                    <path
                      d={`M ${-cardW * 0.10} ${-cardH * 0.02} Q 0 ${-cardH * 0.06} ${cardW * 0.10} ${-cardH * 0.02}`}
                      fill="none"
                      stroke="#FF7A2F"
                      strokeWidth={short * 0.005}
                      strokeLinecap="round"
                    />
                  </g>
                )}

                {/* 图标 3：几何薄肌人形（贯穿物） */}
                {i === 2 && (
                  <g transform={`translate(${c.x + cardW / 2} ${cy + cardH * 0.52})`}>
                    {/* 头 */}
                    <circle cx={0} cy={-cardH * 0.20} r={Math.max(0, cardW * 0.055)} fill="#B6FF3C" />
                    {/* 躯干 */}
                    <path
                      d={`M ${-cardW * 0.075} ${-cardH * 0.13}
                          L ${cardW * 0.075} ${-cardH * 0.13}
                          L ${cardW * 0.055} ${cardH * 0.06}
                          L ${-cardW * 0.055} ${cardH * 0.06} Z`}
                      fill="#B6FF3C"
                      opacity={0.85}
                    />
                    {/* 手臂 */}
                    <line x1={-cardW * 0.075} y1={-cardH * 0.10} x2={-cardW * 0.14} y2={cardH * 0.02} stroke="#B6FF3C" strokeWidth={short * 0.007} strokeLinecap="round" />
                    <line x1={cardW * 0.075} y1={-cardH * 0.10} x2={cardW * 0.14} y2={cardH * 0.02} stroke="#B6FF3C" strokeWidth={short * 0.007} strokeLinecap="round" />
                    {/* 腿 */}
                    <line x1={-cardW * 0.03} y1={cardH * 0.06} x2={-cardW * 0.05} y2={cardH * 0.20} stroke="#B6FF3C" strokeWidth={short * 0.007} strokeLinecap="round" />
                    <line x1={cardW * 0.03} y1={cardH * 0.06} x2={cardW * 0.05} y2={cardH * 0.20} stroke="#B6FF3C" strokeWidth={short * 0.007} strokeLinecap="round" />
                    {/* 腹肌线 */}
                    <line x1={0} y1={-cardH * 0.10} x2={0} y2={cardH * 0.04} stroke="#0A0C0B" strokeWidth={short * 0.003} opacity={0.6} />
                  </g>
                )}
              </g>
            );
          })}
        </g>

        {/* 三件套标签 */}
        <g opacity={ease(labelIn)}>
          <rect
            x={W * 0.5 - W * 0.14}
            y={H * 0.665}
            width={Math.max(0, W * 0.28)}
            height={Math.max(0, H * 0.045)}
            rx={Math.max(0, H * 0.0225)}
            fill="none"
            stroke="#B6FF3C"
            strokeWidth={1.5}
          />
          <text
            x={W * 0.5}
            y={H * 0.665 + H * 0.031}
            fill="#B6FF3C"
            fontSize={short * 0.032}
            fontFamily={TOKENS.fontStack}
            textAnchor="middle"
            letterSpacing={short * 0.008}
          >
            三件套
          </text>
        </g>

        {/* 底部字幕 */}
        <g opacity={ease(capIn)}>
          <rect
            x={W * 0.08}
            y={capY - capSize * 1.15}
            width={Math.max(0, W * 0.84)}
            height={Math.max(0, capSize * 1.9)}
            fill="#000000"
            opacity={0.25}
            rx={Math.max(0, capSize * 0.15)}
          />
          <text
            x={W * 0.5}
            y={capY}
            fill="#F2F5F8"
            fontSize={capSize}
            fontFamily={TOKENS.fontStack}
            textAnchor="middle"
            letterSpacing={short * 0.002}
          >
            和大水、大睡并称「极简健康三件套」
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S20 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner20 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_21 = { x: 0.78, y: 0.62, r: 0.075 };

const Inner21 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 弹出节奏：先建立背景，再弹卡片，再出字，最后落字幕
  const pop = Math.min(1, Math.max(0, (t - 0.10) / 0.22));
  const popEase = 1 - Math.pow(1 - pop, 3);
  const quoteIn = Math.min(1, Math.max(0, (t - 0.34) / 0.20));
  const subIn = Math.min(1, Math.max(0, (t - 0.52) / 0.22));
  const motifIn = Math.min(1, Math.max(0, (t - 0.20) / 0.30));

  // 轻微推近
  const push = 1 + 0.035 * t;

  const cx = width * 0.5;
  const cy = height * 0.40;
  const cardW = width * 0.74;
  const cardH = height * 0.30;
  const cardX = cx - cardW / 2;
  const cardY = cy - cardH / 2;

  const subSize = Math.min(width, height) * 0.045;
  const subY = height * (1 - 0.080);

  // 扫描线
  const scanOffset = (t * 90) % 8;

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0.3" y2="1">
            <stop offset="0%" stopColor="#12160F" />
            <stop offset="55%" stopColor="#0A0C0B" />
            <stop offset="100%" stopColor="#070908" />
          </linearGradient>
          <linearGradient id="cardGrad" x1="0" y1="0" x2="0.2" y2="1">
            <stop offset="0%" stopColor="#FF8F4A" />
            <stop offset="60%" stopColor="#FF7A2F" />
            <stop offset="100%" stopColor="#D95A18" />
          </linearGradient>
          <linearGradient id="glowGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.30" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </linearGradient>
          <pattern id="scan" width="4" height="8" patternUnits="userSpaceOnUse" patternTransform={`translate(0 ${scanOffset})`}>
            <rect width="4" height="8" fill="none" />
            <rect width="4" height="1.6" y="0" fill="#B6FF3C" opacity="0.055" />
          </pattern>
          <pattern id="grid" width={Math.max(0, width * 0.0625)} height={Math.max(0, width * 0.0625)} patternUnits="userSpaceOnUse">
            <path d={`M ${width * 0.0625} 0 L 0 0 0 ${width * 0.0625}`} fill="none" stroke="#B6FF3C" strokeWidth="1" opacity="0.07" />
          </pattern>
          <radialGradient id="motifGlow" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.35" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
        </defs>

        {/* 背景 */}
        <rect width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#bgGrad)" />
        <rect width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#grid)" />

        {/* 左侧竖向杂志栏 */}
        <g opacity="0.55">
          <rect x={width * 0.055} y={height * 0.10} width={Math.max(0, width * 0.012)} height={Math.max(0, height * 0.30)} fill="#B6FF3C" opacity="0.5" />
          <text x={width * 0.055 + width * 0.012 + 8} y={height * 0.13} fill="#B6FF3C" fontSize={width * 0.026} fontFamily={TOKENS.fontStack} letterSpacing="2" opacity="0.75">21 / 31</text>
          <text x={width * 0.055 + width * 0.012 + 8} y={height * 0.155} fill="#8A9A80" fontSize={width * 0.020} fontFamily={TOKENS.fontStack} letterSpacing="1">QUOTE.CARD</text>
        </g>

        {/* 卡片背后的暖橙光晕 */}
        <ellipse cx={cx} cy={cy + cardH * 0.55} rx={Math.max(0, cardW * 0.62)} ry={Math.max(0, cardH * 0.55)} fill="url(#glowGrad)" opacity={popEase} />

        {/* 对话框卡片 */}
        <g transform={`translate(${cx} ${cy}) scale(${0.86 + 0.14 * popEase}) translate(${-cx} ${-cy})`} opacity={popEase}>
          {/* 阴影 */}
          <rect x={cardX + 10} y={cardY + 14} width={Math.max(0, cardW)} height={Math.max(0, cardH)} rx={Math.max(0, width * 0.028)} fill="#000000" opacity="0.55" />
          {/* 主体 */}
          <rect x={cardX} y={cardY} width={Math.max(0, cardW)} height={Math.max(0, cardH)} rx={Math.max(0, width * 0.028)} fill="url(#cardGrad)" />
          {/* 内描边 */}
          <rect x={cardX + 6} y={cardY + 6} width={Math.max(0, cardW - 12)} height={Math.max(0, cardH - 12)} rx={Math.max(0, width * 0.022)} fill="none" stroke="#FFD9B8" strokeWidth="1.5" opacity="0.55" />
          {/* 左上角小标签 */}
          <rect x={cardX + width * 0.035} y={cardY - height * 0.018} width={Math.max(0, width * 0.20)} height={Math.max(0, height * 0.036)} rx={Math.max(0, height * 0.018)} fill="#0A0C0B" />
          <text x={cardX + width * 0.035 + width * 0.10} y={cardY - height * 0.018 + height * 0.025} fill="#B6FF3C" fontSize={width * 0.024} fontFamily={TOKENS.fontStack} textAnchor="middle" letterSpacing="1.5">SAYS</text>

          {/* 引号 */}
          <text x={cardX + width * 0.045} y={cardY + height * 0.115} fill="#0A0C0B" fontSize={height * 0.11} fontFamily={TOKENS.fontStack} opacity={quoteIn * 0.85}>“</text>

          {/* 引号内文字 */}
          <g opacity={quoteIn}>
            <text x={cardX + width * 0.115} y={cardY + cardH * 0.42} fill="#0A0C0B" fontSize={width * 0.058} fontFamily={TOKENS.fontStack} fontWeight="700">新时代</text>
            <text x={cardX + width * 0.115} y={cardY + cardH * 0.42 + width * 0.075} fill="#0A0C0B" fontSize={width * 0.058} fontFamily={TOKENS.fontStack} fontWeight="700">版本答案</text>
          </g>

          {/* 右下角署名 */}
          <text x={cardX + cardW - width * 0.045} y={cardY + cardH - height * 0.028} fill="#3A1A08" fontSize={width * 0.026} fontFamily={TOKENS.fontStack} textAnchor="end" opacity={quoteIn * 0.9}>— 孙宇晨</text>
        </g>

        {/* 对话框尾巴 */}
        <g opacity={popEase}>
          <polygon
            points={`${cx - width * 0.06},${cy + cardH / 2 - 2} ${cx + width * 0.02},${cy + cardH / 2 - 2} ${cx - width * 0.02},${cy + cardH / 2 + height * 0.045}`}
            fill="#FF7A2F"
          />
        </g>

        {/* 几何薄肌人形（右下，小，指向卡片） */}
        <g opacity={motifIn} transform={`translate(${width * 0.78} ${height * 0.62})`}>
          <circle cx="0" cy="0" r={Math.max(0, width * 0.075)} fill="url(#motifGlow)" />
          {/* 头 */}
          <circle cx="0" cy={-width * 0.052} r={Math.max(0, width * 0.016)} fill="#B6FF3C" />
          {/* 躯干 */}
          <path d={`M ${-width * 0.014} ${-width * 0.034} L ${width * 0.014} ${-width * 0.034} L ${width * 0.010} ${width * 0.012} L ${-width * 0.010} ${width * 0.012} Z`} fill="#B6FF3C" />
          {/* 手臂（一只抬起指向卡片） */}
          <line x1={-width * 0.012} y1={-width * 0.028} x2={-width * 0.048} y2={-width * 0.052} stroke="#B6FF3C" strokeWidth={width * 0.006} strokeLinecap="round" />
          <line x1={width * 0.012} y1={-width * 0.028} x2={width * 0.030} y2={-width * 0.004} stroke="#B6FF3C" strokeWidth={width * 0.006} strokeLinecap="round" />
          {/* 腿 */}
          <line x1={-width * 0.006} y1={width * 0.012} x2={-width * 0.014} y2={width * 0.048} stroke="#B6FF3C" strokeWidth={width * 0.006} strokeLinecap="round" />
          <line x1={width * 0.006} y1={width * 0.012} x2={width * 0.014} y2={width * 0.048} stroke="#B6FF3C" strokeWidth={width * 0.006} strokeLinecap="round" />
        </g>

        {/* 扫描线覆盖 */}
        <rect width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#scan)" />

        {/* 底部字幕 */}
        <g opacity={subIn}>
          <rect
            x={cx - width * 0.42}
            y={subY - subSize * 1.05}
            width={Math.max(0, width * 0.84)}
            height={Math.max(0, subSize * 1.55)}
            rx={Math.max(0, subSize * 0.18)}
            fill="#0A0C0B"
            opacity="0.25"
          />
          <text
            x={cx}
            y={subY}
            fill="#F2F5F8"
            fontSize={subSize}
            fontFamily={TOKENS.fontStack}
            fontWeight="600"
            textAnchor="middle"
            letterSpacing="0.5"
          >
            孙宇晨称它是新时代版本答案
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S21 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner21 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_22 = { x: 0.5, y: 0.72, r: 0.16 };

const Inner22 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 字幕规格
  const fontSize = short * 0.045;
  const captionY = H * (1 - 0.080);
  const caption = "折射的是年轻男性的焦虑";

  // 缓推
  const push = 1 + 0.06 * t;

  // 人形布局：画面下方一排，略偏心
  const figures = [
    { x: 0.16, y: 0.80, s: 0.86, d: 0.00 },
    { x: 0.34, y: 0.83, s: 1.00, d: 0.10 },
    { x: 0.52, y: 0.79, s: 0.92, d: 0.20 },
    { x: 0.70, y: 0.84, s: 1.04, d: 0.30 },
    { x: 0.86, y: 0.81, s: 0.88, d: 0.40 },
  ];

  // 问号闪烁相位
  const blink = (i: number) => {
    const p = (t * 2.2 + i * 0.37) % 1;
    return p < 0.55 ? 1 : 0.35 + 0.65 * Math.abs(Math.sin(p * Math.PI * 3));
  };

  const bodyH = H * 0.20;

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        width={Math.max(0, W)}
        height={Math.max(0, H)}
        style={{ position: "absolute", inset: 0 }}
      >
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0A0C0B" />
            <stop offset="55%" stopColor="#101512" />
            <stop offset="100%" stopColor="#0A0C0B" />
          </linearGradient>
          <radialGradient id="floorGlow" cx="0.5" cy="0.9" r="0.7">
            <stop offset="0%" stopColor="#1B2A18" stopOpacity="0.9" />
            <stop offset="60%" stopColor="#0E1410" stopOpacity="0.5" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="figGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#8A9490" />
            <stop offset="100%" stopColor="#4A524E" />
          </linearGradient>
          <linearGradient id="figGradDark" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#6E7874" />
            <stop offset="100%" stopColor="#3A423E" />
          </linearGradient>
          <filter id="glowGreen" x="-60%" y="-60%" width="220%" height="220%">
            <feGaussianBlur stdDeviation={short * 0.012} result="b" />
            <feMerge>
              <feMergeNode in="b" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
          <linearGradient id="captionBg" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#000000" stopOpacity="0" />
            <stop offset="100%" stopColor="#000000" stopOpacity="0.55" />
          </linearGradient>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />
        <rect x="0" y={H * 0.55} width={Math.max(0, W)} height={Math.max(0, H * 0.45)} fill="url(#floorGlow)" />

        {/* 网格线（杂志感） */}
        <g stroke="#1E2622" strokeWidth={1} opacity={0.55}>
          <line x1={W * 0.08} y1={0} x2={W * 0.08} y2={H} />
          <line x1={W * 0.92} y1={0} x2={W * 0.92} y2={H} />
          <line x1={0} y1={H * 0.30} x2={W} y2={H * 0.30} />
        </g>

        {/* 顶部小标记 */}
        <g opacity={0.7}>
          <rect x={W * 0.08} y={H * 0.055} width={Math.max(0, short * 0.012)} height={Math.max(0, short * 0.012)} fill="#B6FF3C" />
          <text
            x={W * 0.08 + short * 0.024}
            y={H * 0.055 + short * 0.011}
            fill="#7E8A84"
            fontSize={short * 0.020}
            fontFamily={TOKENS.fontStack}
            letterSpacing={short * 0.002}
          >
            FIG.22 / REFRACTION
          </text>
        </g>

        {/* 主体：几何薄肌人形群 */}
        <g transform={`translate(${W * 0.5} ${H * 0.5}) scale(${push}) translate(${-W * 0.5} ${-H * 0.5})`}>
          {figures.map((f, i) => {
            const cx = W * f.x;
            const baseY = H * f.y;
            const h = bodyH * f.s;
            const headR = h * 0.16;
            const shoulderW = h * 0.30;
            const hipW = h * 0.20;
            const torsoH = h * 0.42;
            const legH = h * 0.42;
            const grad = i % 2 === 0 ? "url(#figGrad)" : "url(#figGradDark)";

            // 问号气泡位置
            const qx = cx + h * 0.10;
            const qy = baseY - h - headR * 2.4;
            const qScale = 0.55 + 0.45 * blink(i);

            return (
              <g key={i}>
                {/* 地面投影 */}
                <ellipse
                  cx={cx}
                  cy={baseY + h * 0.02}
                  rx={Math.max(0, shoulderW * 1.1)}
                  ry={Math.max(0, h * 0.05)}
                  fill="#000000"
                  opacity={0.45}
                />

                {/* 腿 */}
                <polygon
                  points={`
                    ${cx - hipW * 0.9},${baseY - legH}
                    ${cx - hipW * 0.15},${baseY - legH}
                    ${cx - hipW * 0.25},${baseY}
                    ${cx - hipW * 0.85},${baseY}
                  `}
                  fill={grad}
                />
                <polygon
                  points={`
                    ${cx + hipW * 0.15},${baseY - legH}
                    ${cx + hipW * 0.9},${baseY - legH}
                    ${cx + hipW * 0.85},${baseY}
                    ${cx + hipW * 0.25},${baseY}
                  `}
                  fill={grad}
                />

                {/* 躯干（薄肌：倒梯形） */}
                <polygon
                  points={`
                    ${cx - shoulderW},${baseY - legH - torsoH}
                    ${cx + shoulderW},${baseY - legH - torsoH}
                    ${cx + hipW},${baseY - legH}
                    ${cx - hipW},${baseY - legH}
                  `}
                  fill={grad}
                />

                {/* 手臂 */}
                <polygon
                  points={`
                    ${cx - shoulderW},${baseY - legH - torsoH + h * 0.02}
                    ${cx - shoulderW - h * 0.06},${baseY - legH - torsoH + h * 0.02}
                    ${cx - hipW - h * 0.05},${baseY - legH + h * 0.02}
                    ${cx - hipW},${baseY - legH + h * 0.02}
                  `}
                  fill={grad}
                  opacity={0.92}
                />
                <polygon
                  points={`
                    ${cx + shoulderW},${baseY - legH - torsoH + h * 0.02}
                    ${cx + shoulderW + h * 0.06},${baseY - legH - torsoH + h * 0.02}
                    ${cx + hipW + h * 0.05},${baseY - legH + h * 0.02}
                    ${cx + hipW},${baseY - legH + h * 0.02}
                  `}
                  fill={grad}
                  opacity={0.92}
                />

                {/* 头 */}
                <circle
                  cx={cx}
                  cy={baseY - legH - torsoH - headR * 0.9}
                  r={Math.max(0, headR)}
                  fill={grad}
                />

                {/* 问号气泡 */}
                <g transform={`translate(${qx} ${qy}) scale(${qScale})`}>
                  <circle
                    cx={0}
                    cy={0}
                    r={Math.max(0, headR * 1.35)}
                    fill="#0E1410"
                    stroke="#B6FF3C"
                    strokeWidth={short * 0.004}
                    opacity={0.95}
                  />
                  <text
                    x={0}
                    y={headR * 0.55}
                    textAnchor="middle"
                    fill="#B6FF3C"
                    fontSize={headR * 1.7}
                    fontFamily={TOKENS.fontStack}
                    fontWeight={700}
                    filter="url(#glowGreen)"
                  >
                    ?
                  </text>
                </g>
              </g>
            );
          })}
        </g>

        {/* 底部字幕底衬 */}
        <rect
          x={0}
          y={H * 0.86}
          width={Math.max(0, W)}
          height={Math.max(0, H * 0.14)}
          fill="url(#captionBg)"
        />

        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={captionY}
          textAnchor="middle"
          fill="#F2F5F8"
          fontSize={fontSize}
          fontFamily={TOKENS.fontStack}
          fontWeight={600}
          letterSpacing={short * 0.001}
        >
          {caption}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S22 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner22 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_23 = { x: 0.86, y: 0.30, r: 0.055 };
const Inner23 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 时间轴
  const bannerIn = Math.min(1, Math.max(0, (t - 0.10) / 0.28)); // 标题条幅滑入
  const bannerEase = 1 - Math.pow(1 - bannerIn, 3);
  const gridIn = Math.min(1, Math.max(0, t / 0.22));
  const captionIn = Math.min(1, Math.max(0, (t - 0.42) / 0.22));

  // 群聊网格：3 列 x 4 行
  const cols = 3;
  const rows = 4;
  const gridTop = H * 0.20;
  const gridBottom = H * 0.80;
  const gridLeft = W * 0.09;
  const gridRight = W * 0.91;
  const cellW = (gridRight - gridLeft) / cols;
  const cellH = (gridBottom - gridTop) / rows;

  const avatars: { cx: number; cy: number; r: number; lit: number; hue: string }[] = [];
  const litOrder = [0, 1, 2, 4, 5, 7, 8]; // 7 个亮起
  for (let i = 0; i < cols * rows; i++) {
    const c = i % cols;
    const r = Math.floor(i / cols);
    const cx = gridLeft + cellW * (c + 0.5);
    const cy = gridTop + cellH * (r + 0.5);
    const idx = litOrder.indexOf(i);
    const lit = idx >= 0 ? Math.min(1, Math.max(0, (t - 0.18 - idx * 0.055) / 0.16)) : 0;
    avatars.push({
      cx,
      cy,
      r: Math.min(cellW, cellH) * 0.30,
      lit,
      hue: idx % 2 === 0 ? "#B6FF3C" : "#FF7A2F",
    });
  }

  // 标题条幅
  const bannerH = H * 0.085;
  const bannerY = H * 0.075;
  const bannerW = W * 0.86;
  const bannerX = W * 0.07;
  const bannerOff = (1 - bannerEase) * (W * 0.95);

  // 字幕规格
  const capSize = short * 0.045;
  const capY = H * 0.92;
  const capText = "央视10月底报道：7人跟风建群比拼";

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <linearGradient id="bgGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0E1210" />
            <stop offset="55%" stopColor="#0A0C0B" />
            <stop offset="100%" stopColor="#070908" />
          </linearGradient>
          <linearGradient id="bannerGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#FF7A2F" />
            <stop offset="100%" stopColor="#B6FF3C" />
          </linearGradient>
          <radialGradient id="glowGreen" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="glowOrange" cx="0.5" cy="0.5" r="0.5">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.5" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </radialGradient>
          <pattern id="scan" width="4" height="4" patternUnits="userSpaceOnUse">
            <rect width="4" height="1" fill="#FFFFFF" opacity="0.025" />
          </pattern>
        </defs>

        {/* 背景 */}
        <rect width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGrad)" />
        <rect width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#scan)" />

        {/* 顶部状态栏感：细线 + 小点 */}
        <g opacity={0.55 * gridIn}>
          <line x1={W * 0.07} y1={H * 0.045} x2={W * 0.93} y2={H * 0.045} stroke="#2A332C" strokeWidth={1.5} />
          <circle cx={W * 0.07} cy={H * 0.045} r={Math.max(0, 3)} fill="#B6FF3C" />
          <circle cx={W * 0.93} cy={H * 0.045} r={Math.max(0, 3)} fill="#FF7A2F" />
        </g>

        {/* 群聊网格：卡片底 */}
        <g opacity={gridIn}>
          {avatars.map((a, i) => {
            const c = i % cols;
            const r = Math.floor(i / cols);
            const pad = Math.min(cellW, cellH) * 0.10;
            const x = gridLeft + cellW * c + pad;
            const y = gridTop + cellH * r + pad;
            const w = cellW - pad * 2;
            const h = cellH - pad * 2;
            return (
              <g key={`card-${i}`}>
                <rect
                  x={x}
                  y={y}
                  width={Math.max(0, w)}
                  height={Math.max(0, h)}
                  rx={Math.max(0, Math.min(w, h) * 0.14)}
                  fill="#121714"
                  stroke="#1E2620"
                  strokeWidth={1.5}
                />
                {/* 卡片内小横线，模拟消息行 */}
                <rect x={x + w * 0.12} y={y + h * 0.72} width={Math.max(0, w * 0.5)} height={Math.max(0, h * 0.05)} rx={Math.max(0, 2)} fill="#1C241E" />
                <rect x={x + w * 0.12} y={y + h * 0.82} width={Math.max(0, w * 0.32)} height={Math.max(0, h * 0.05)} rx={Math.max(0, 2)} fill="#1C241E" />
              </g>
            );
          })}
        </g>

        {/* 头像 */}
        <g>
          {avatars.map((a, i) => {
            const lit = a.lit;
            const baseR = a.r;
            const glowR = baseR * (2.2 + lit * 0.6);
            return (
              <g key={`av-${i}`}>
                {lit > 0.02 && (
                  <circle
                    cx={a.cx}
                    cy={a.cy}
                    r={Math.max(0, glowR)}
                    fill={a.hue === "#B6FF3C" ? "url(#glowGreen)" : "url(#glowOrange)"}
                    opacity={lit * 0.9}
                  />
                )}
                <circle
                  cx={a.cx}
                  cy={a.cy}
                  r={Math.max(0, baseR)}
                  fill={lit > 0.02 ? "#1A211B" : "#141A16"}
                  stroke={lit > 0.02 ? a.hue : "#2A332C"}
                  strokeWidth={2 + lit * 1.5}
                  opacity={0.6 + lit * 0.4}
                />
                {/* 几何人形剪影：头 + 肩 */}
                <circle
                  cx={a.cx}
                  cy={a.cy - baseR * 0.22}
                  r={Math.max(0, baseR * 0.30)}
                  fill={lit > 0.02 ? a.hue : "#3A453C"}
                  opacity={0.55 + lit * 0.45}
                />
                <path
                  d={`M ${a.cx - baseR * 0.52} ${a.cy + baseR * 0.62}
                      Q ${a.cx} ${a.cy + baseR * 0.05} ${a.cx + baseR * 0.52} ${a.cy + baseR * 0.62}
                      Z`}
                  fill={lit > 0.02 ? a.hue : "#3A453C"}
                  opacity={0.55 + lit * 0.45}
                />
                {/* 亮起时的对勾 */}
                {lit > 0.5 && (
                  <g opacity={(lit - 0.5) * 2}>
                    <circle cx={a.cx + baseR * 0.72} cy={a.cy - baseR * 0.72} r={Math.max(0, baseR * 0.30)} fill="#0A0C0B" />
                    <path
                      d={`M ${a.cx + baseR * 0.58} ${a.cy - baseR * 0.72}
                          L ${a.cx + baseR * 0.69} ${a.cy - baseR * 0.60}
                          L ${a.cx + baseR * 0.88} ${a.cy - baseR * 0.86}`}
                      stroke={a.hue}
                      strokeWidth={2.5}
                      fill="none"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </g>
                )}
              </g>
            );
          })}
        </g>

        {/* 标题条幅 */}
        <g transform={`translate(${bannerOff}, 0)`}>
          <rect
            x={bannerX}
            y={bannerY}
            width={Math.max(0, bannerW)}
            height={Math.max(0, bannerH)}
            rx={Math.max(0, bannerH * 0.18)}
            fill="url(#bannerGrad)"
            opacity={0.95}
          />
          <rect
            x={bannerX}
            y={bannerY}
            width={Math.max(0, bannerW)}
            height={Math.max(0, bannerH)}
            rx={Math.max(0, bannerH * 0.18)}
            fill="none"
            stroke="#0A0C0B"
            strokeWidth={2}
            opacity={0.4}
          />
          {/* 左侧 LIVE 标记 */}
          <circle cx={bannerX + bannerH * 0.55} cy={bannerY + bannerH * 0.5} r={Math.max(0, bannerH * 0.16)} fill="#0A0C0B" />
          <text
            x={bannerX + bannerH * 1.05}
            y={bannerY + bannerH * 0.66}
            fontFamily={TOKENS.fontStack}
            fontSize={bannerH * 0.46}
            fontWeight={800}
            fill="#0A0C0B"
            letterSpacing={1}
          >
            群聊 · 7 人已加入
          </text>
          {/* 右侧箭头 */}
          <path
            d={`M ${bannerX + bannerW - bannerH * 0.9} ${bannerY + bannerH * 0.5}
                L ${bannerX + bannerW - bannerH * 0.55} ${bannerY + bannerH * 0.5}
                M ${bannerX + bannerW - bannerH * 0.72} ${bannerY + bannerH * 0.32}
                L ${bannerX + bannerW - bannerH * 0.55} ${bannerY + bannerH * 0.5}
                L ${bannerX + bannerW - bannerH * 0.72} ${bannerY + bannerH * 0.68}`}
            stroke="#0A0C0B"
            strokeWidth={3}
            fill="none"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </g>

        {/* 贯穿元素：几何薄肌人形（右上角，小尺寸，作为"跟风者"之一） */}
        <g opacity={0.9}>
          <circle cx={W * 0.86} cy={H * 0.30} r={Math.max(0, short * 0.055 * 1.9)} fill="url(#glowGreen)" opacity={0.35} />
          <g stroke="#B6FF3C" strokeWidth={2.2} fill="none" strokeLinecap="round">
            <circle cx={W * 0.86} cy={H * 0.30 - short * 0.055 * 0.55} r={Math.max(0, short * 0.055 * 0.22)} />
            <line
              x1={W * 0.86}
              y1={H * 0.30 - short * 0.055 * 0.33}
              x2={W * 0.86}
              y2={H * 0.30 + short * 0.055 * 0.30}
            />
            <line
              x1={W * 0.86 - short * 0.055 * 0.30}
              y1={H * 0.30 - short * 0.055 * 0.05}
              x2={W * 0.86 + short * 0.055 * 0.30}
              y2={H * 0.30 - short * 0.055 * 0.05}
            />
            <line
              x1={W * 0.86}
              y1={H * 0.30 + short * 0.055 * 0.30}
              x2={W * 0.86 - short * 0.055 * 0.26}
              y2={H * 0.30 + short * 0.055 * 0.72}
            />
            <line
              x1={W * 0.86}
              y1={H * 0.30 + short * 0.055 * 0.30}
              x2={W * 0.86 + short * 0.055 * 0.26}
              y2={H * 0.30 + short * 0.055 * 0.72}
            />
          </g>
        </g>

        {/* 字幕底衬 + 字幕 */}
        <g opacity={captionIn}>
          <rect
            x={W * 0.06}
            y={capY - capSize * 1.05}
            width={Math.max(0, W * 0.88)}
            height={Math.max(0, capSize * 1.9)}
            rx={Math.max(0, capSize * 0.35)}
            fill="#000000"
            opacity={0.25}
          />
          <text
            x={W * 0.5}
            y={capY}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontSize={capSize}
            fontWeight={700}
            fill="#F2F5F8"
            letterSpacing={0.5}
          >
            {capText}
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S23 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner23 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_24 = { x: 0.5, y: 0.62, r: 0.13 };

const Inner24 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 时间轴
  const shake = Math.sin(t * Math.PI * 22) * (t > 0.18 ? 1 : 0) * (1 - t * 0.35);
  const shakeAmp = 5.5 * (t > 0.18 ? Math.min(1, (t - 0.18) * 6) : 0) * (1 - t * 0.4);
  const dx = shake * shakeAmp;
  const dy = Math.cos(t * Math.PI * 17) * shakeAmp * 0.7;

  // 头像 -> 警告图标 的转换进度（错峰）
  const conv = (i: number) => {
    const start = 0.10 + i * 0.055;
    return Math.max(0, Math.min(1, (t - start) / 0.16));
  };

  // 疼痛波纹
  const ripple = Math.max(0, Math.min(1, (t - 0.34) / 0.5));
  const ripple2 = Math.max(0, Math.min(1, (t - 0.46) / 0.5));

  const W = width;
  const H = height;
  const cx = W * 0.5;
  const cy = H * 0.42;

  // 四个头像位置（2x2 网格，偏心）
  const avatars = [
    { x: W * 0.30, y: H * 0.30 },
    { x: W * 0.66, y: H * 0.28 },
    { x: W * 0.32, y: H * 0.50 },
    { x: W * 0.68, y: H * 0.48 },
  ];
  const R = W * 0.085;

  // 字幕规格
  const fs = Math.min(W, H) * 0.045;
  const subY = H * (1 - 0.080);
  const subText = "第一天4个人腰部受伤就医";

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="bgGlow" cx="50%" cy="38%" r="70%">
            <stop offset="0%" stopColor="#141A12" />
            <stop offset="60%" stopColor="#0C0F0C" />
            <stop offset="100%" stopColor="#070908" />
          </radialGradient>
          <radialGradient id="painGlow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.85" />
            <stop offset="55%" stopColor="#FF7A2F" stopOpacity="0.28" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="warnGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FF9A4D" />
            <stop offset="100%" stopColor="#E24A1E" />
          </linearGradient>
          <linearGradient id="greenGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#D4FF7A" />
            <stop offset="100%" stopColor="#8FD41F" />
          </linearGradient>
          <filter id="soft" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation={W * 0.012} />
          </filter>
          <pattern id="grid" width={Math.max(0, W * 0.09)} height={Math.max(0, W * 0.09)} patternUnits="userSpaceOnUse">
            <path d={`M ${W * 0.09} 0 L 0 0 0 ${W * 0.09}`} fill="none" stroke="#1C241A" strokeWidth="1" />
          </pattern>
        </defs>

        {/* 背景 */}
        <rect width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGlow)" />
        <rect width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#grid)" opacity="0.55" />

        {/* 顶部信息条 */}
        <g opacity="0.9">
          <rect x={W * 0.08} y={H * 0.075} width={Math.max(0, W * 0.30)} height={Math.max(0, H * 0.016)} fill="#B6FF3C" opacity="0.85" />
          <rect x={W * 0.08} y={H * 0.105} width={Math.max(0, W * 0.18)} height={Math.max(0, H * 0.010)} fill="#3A4A32" />
        </g>

        {/* 震动组 */}
        <g transform={`translate(${dx}, ${dy})`}>
          {/* 疼痛波纹（腰部位置） */}
          <g>
            <ellipse
              cx={cx} cy={H * 0.60}
              rx={Math.max(0, W * (0.10 + ripple * 0.42))}
              ry={Math.max(0, H * (0.03 + ripple * 0.13))}
              fill="none" stroke="#FF7A2F" strokeWidth={W * 0.012}
              opacity={(1 - ripple) * 0.9}
            />
            <ellipse
              cx={cx} cy={H * 0.60}
              rx={Math.max(0, W * (0.10 + ripple2 * 0.42))}
              ry={Math.max(0, H * (0.03 + ripple2 * 0.13))}
              fill="none" stroke="#FFB070" strokeWidth={W * 0.008}
              opacity={(1 - ripple2) * 0.7}
            />
            <ellipse cx={cx} cy={H * 0.60} rx={Math.max(0, W * 0.20)} ry={Math.max(0, H * 0.07)} fill="url(#painGlow)" opacity={0.55 + 0.25 * Math.sin(t * 20)} />
          </g>

          {/* 四个头像 / 警告图标 */}
          {avatars.map((a, i) => {
            const c = conv(i);
            const pulse = 1 + 0.06 * Math.sin(t * 14 + i);
            return (
              <g key={i} transform={`translate(${a.x}, ${a.y})`}>
                {/* 头像底 */}
                <circle r={Math.max(0, R)} fill="#1A2118" stroke="#2C3A26" strokeWidth={W * 0.006} />
                {/* 几何人形剪影（头像内） */}
                <g opacity={1 - c}>
                  <circle cx={0} cy={-R * 0.28} r={Math.max(0, R * 0.26)} fill="#5A6B4E" />
                  <path
                    d={`M ${-R * 0.42} ${R * 0.55} Q 0 ${R * 0.05} ${R * 0.42} ${R * 0.55} Z`}
                    fill="#5A6B4E"
                  />
                </g>
                {/* 警告图标 */}
                <g opacity={c} transform={`scale(${pulse})`}>
                  <polygon
                    points={`0,${-R * 0.72} ${R * 0.78},${R * 0.62} ${-R * 0.78},${R * 0.62}`}
                    fill="url(#warnGrad)"
                    stroke="#FFD9B8"
                    strokeWidth={W * 0.004}
                  />
                  <rect x={-R * 0.07} y={-R * 0.30} width={Math.max(0, R * 0.14)} height={Math.max(0, R * 0.52)} rx={Math.max(0, R * 0.05)} fill="#1A0E06" />
                  <circle cx={0} cy={R * 0.40} r={Math.max(0, R * 0.09)} fill="#1A0E06" />
                </g>
                {/* 红色警示环 */}
                <circle
                  r={Math.max(0, R * (1.02 + 0.10 * Math.sin(t * 12 + i)))}
                  fill="none"
                  stroke="#FF4A2F"
                  strokeWidth={W * 0.005}
                  opacity={c * 0.55}
                />
              </g>
            );
          })}

          {/* 贯穿物：几何薄肌人形（腰部受伤者，中景） */}
          <g transform={`translate(${cx}, ${H * 0.62})`} opacity="0.95">
            {/* 头 */}
            <circle cx={0} cy={-H * 0.115} r={Math.max(0, W * 0.032)} fill="url(#greenGrad)" />
            {/* 躯干（薄肌） */}
            <path
              d={`M ${-W * 0.045} ${-H * 0.075}
                  L ${W * 0.045} ${-H * 0.075}
                  L ${W * 0.032} ${H * 0.02}
                  L ${-W * 0.032} ${H * 0.02} Z`}
              fill="url(#greenGrad)"
            />
            {/* 手臂 */}
            <path d={`M ${-W * 0.045} ${-H * 0.070} L ${-W * 0.085} ${H * 0.005} L ${-W * 0.070} ${H * 0.012} L ${-W * 0.032} ${-H * 0.055} Z`} fill="#8FD41F" />
            <path d={`M ${W * 0.045} ${-H * 0.070} L ${W * 0.085} ${H * 0.005} L ${W * 0.070} ${H * 0.012} L ${W * 0.032} ${-H * 0.055} Z`} fill="#8FD41F" />
            {/* 腿 */}
            <path d={`M ${-W * 0.030} ${H * 0.02} L ${-W * 0.045} ${H * 0.115} L ${-W * 0.020} ${H * 0.115} L ${-W * 0.008} ${H * 0.02} Z`} fill="#7ABF18" />
            <path d={`M ${W * 0.030} ${H * 0.02} L ${W * 0.045} ${H * 0.115} L ${W * 0.020} ${H * 0.115} L ${W * 0.008} ${H * 0.02} Z`} fill="#7ABF18" />
            {/* 腰部疼痛标记 */}
            <ellipse cx={0} cy={H * 0.005} rx={Math.max(0, W * 0.055)} ry={Math.max(0, H * 0.018)} fill="#FF7A2F" opacity={0.35 + 0.3 * Math.sin(t * 18)} filter="url(#soft)" />
            <circle cx={0} cy={H * 0.005} r={Math.max(0, W * 0.010)} fill="#FFD9B8" opacity={0.9} />
          </g>
        </g>

        {/* 字幕底衬 */}
        <rect
          x={W * 0.08}
          y={subY - fs * 1.05}
          width={Math.max(0, W * 0.84)}
          height={Math.max(0, fs * 1.55)}
          fill="#000000"
          opacity="0.25"
          rx={Math.max(0, fs * 0.15)}
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={subY}
          textAnchor="middle"
          fontSize={fs}
          fill="#F2F5F8"
          fontFamily={TOKENS.fontStack}
          fontWeight="700"
          letterSpacing={fs * 0.02}
        >
          {subText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S24 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner24 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_25 = { x: 0.72, y: 0.46, r: 0.13 };
const Inner25 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 印章盖下：0.10 -> 0.34 落下，之后轻微回弹
  const stampIn = Math.min(1, Math.max(0, (t - 0.10) / 0.24));
  const stampEase = 1 - Math.pow(1 - stampIn, 3);
  const stampScale = 1.55 - 0.55 * stampEase;
  const stampOpacity = Math.min(1, stampIn * 2.2);
  const stampY = -0.10 * (1 - stampEase);

  // 问号脸：0.42 起笔，0.62 完成
  const qIn = Math.min(1, Math.max(0, (t - 0.42) / 0.20));
  const qEase = 1 - Math.pow(1 - qIn, 3);

  // 网格淡入
  const gridIn = Math.min(1, Math.max(0, t / 0.18));

  // 字幕
  const capSize = short * 0.045;
  const capY = H * (1 - 0.080);
  const capText = "批评者：技术上没新意，提出者是门外汉";

  // 左半屏印章中心
  const sx = W * 0.27;
  const sy = H * 0.44;
  const sr = short * 0.155;

  // 右半屏人形
  const hx = W * 0.72;
  const hy = H * 0.46;
  const hs = short * 0.13;

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="bgGlow" cx="50%" cy="42%" r="72%">
            <stop offset="0%" stopColor="#141A16" />
            <stop offset="60%" stopColor="#0C100E" />
            <stop offset="100%" stopColor="#070908" />
          </radialGradient>
          <linearGradient id="stampGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FF7A2F" />
            <stop offset="100%" stopColor="#C24E12" />
          </linearGradient>
          <linearGradient id="bodyGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#6FA81E" />
          </linearGradient>
          <pattern id="grid" width={Math.max(0, short * 0.055)} height={Math.max(0, short * 0.055)} patternUnits="userSpaceOnUse">
            <path
              d={`M ${short * 0.055} 0 L 0 0 0 ${short * 0.055}`}
              fill="none"
              stroke="#1E2A22"
              strokeWidth="1"
            />
          </pattern>
          <filter id="softGlow" x="-40%" y="-40%" width="180%" height="180%">
            <feGaussianBlur stdDeviation={short * 0.012} result="b" />
            <feMerge>
              <feMergeNode in="b" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        {/* 背景 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#bgGlow)" />
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#grid)" opacity={0.55 * gridIn} />

        {/* 中缝分隔线 */}
        <line
          x1={W * 0.5}
          y1={H * 0.10}
          x2={W * 0.5}
          y2={H * 0.86}
          stroke="#243028"
          strokeWidth={2}
          strokeDasharray={`${short * 0.012} ${short * 0.012}`}
          opacity={0.9 * gridIn}
        />

        {/* ===== 左半屏：印章 ===== */}
        <g
          transform={`translate(${sx} ${sy + stampY * H}) scale(${stampScale})`}
          opacity={stampOpacity}
        >
          {/* 印章外框 */}
          <rect
            x={-sr}
            y={-sr * 0.62}
            width={Math.max(0, sr * 2)}
            height={Math.max(0, sr * 1.24)}
            rx={Math.max(0, sr * 0.10)}
            fill="none"
            stroke="url(#stampGrad)"
            strokeWidth={sr * 0.10}
          />
          <rect
            x={-sr * 0.90}
            y={-sr * 0.52}
            width={Math.max(0, sr * 1.80)}
            height={Math.max(0, sr * 1.04)}
            rx={Math.max(0, sr * 0.06)}
            fill="none"
            stroke="#FF7A2F"
            strokeWidth={sr * 0.028}
            opacity={0.75}
          />
          {/* 印章文字：无新意 */}
          <text
            x={0}
            y={sr * 0.10}
            textAnchor="middle"
            dominantBaseline="middle"
            fontFamily={TOKENS.fontStack}
            fontSize={sr * 0.52}
            fontWeight={800}
            fill="#FF7A2F"
            letterSpacing={sr * 0.04}
          >
            无新意
          </text>
          <text
            x={0}
            y={sr * 0.46}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontSize={sr * 0.16}
            fill="#FF7A2F"
            opacity={0.85}
            letterSpacing={sr * 0.06}
          >
            NO NOVELTY
          </text>
        </g>

        {/* 印章落下的冲击波纹 */}
        {stampIn > 0.85 && (
          <g opacity={Math.min(1, (stampIn - 0.85) / 0.15) * 0.7}>
            <ellipse
              cx={sx}
              cy={sy + sr * 0.62}
              rx={Math.max(0, sr * (1.0 + (stampIn - 0.85) * 3))}
              ry={Math.max(0, sr * 0.14 * (1 + (stampIn - 0.85) * 3))}
              fill="none"
              stroke="#FF7A2F"
              strokeWidth={2}
            />
          </g>
        )}

        {/* ===== 右半屏：几何薄肌人形 + 问号脸 ===== */}
        <g transform={`translate(${hx} ${hy})`}>
          {/* 光晕 */}
          <ellipse cx={0} cy={0} rx={Math.max(0, hs * 1.5)} ry={Math.max(0, hs * 1.7)} fill="#B6FF3C" opacity={0.05} />

          {/* 头 */}
          <circle cx={0} cy={-hs * 1.05} r={Math.max(0, hs * 0.42)} fill="url(#bodyGrad)" />
          {/* 颈 */}
          <rect x={-hs * 0.10} y={-hs * 0.68} width={Math.max(0, hs * 0.20)} height={Math.max(0, hs * 0.16)} fill="#8FCB2E" />
          {/* 躯干（薄肌梯形） */}
          <polygon
            points={`
              ${-hs * 0.52},${-hs * 0.52}
              ${hs * 0.52},${-hs * 0.52}
              ${hs * 0.34},${hs * 0.42}
              ${-hs * 0.34},${hs * 0.42}
            `}
            fill="url(#bodyGrad)"
          />
          {/* 胸肌分割线 */}
          <line
            x1={0}
            y1={-hs * 0.48}
            x2={0}
            y2={hs * 0.10}
            stroke="#0A0C0B"
            strokeWidth={hs * 0.035}
            opacity={0.55}
          />
          <path
            d={`M ${-hs * 0.44} ${-hs * 0.30} Q 0 ${-hs * 0.16} ${hs * 0.44} ${-hs * 0.30}`}
            fill="none"
            stroke="#0A0C0B"
            strokeWidth={hs * 0.03}
            opacity={0.45}
          />
          {/* 手臂 */}
          <rect x={-hs * 0.72} y={-hs * 0.50} width={Math.max(0, hs * 0.18)} height={Math.max(0, hs * 0.72)} rx={Math.max(0, hs * 0.09)} fill="#8FCB2E" />
          <rect x={hs * 0.54} y={-hs * 0.50} width={Math.max(0, hs * 0.18)} height={Math.max(0, hs * 0.72)} rx={Math.max(0, hs * 0.09)} fill="#8FCB2E" />
          {/* 腿 */}
          <rect x={-hs * 0.30} y={hs * 0.42} width={Math.max(0, hs * 0.22)} height={Math.max(0, hs * 0.62)} rx={Math.max(0, hs * 0.08)} fill="#6FA81E" />
          <rect x={hs * 0.08} y={hs * 0.42} width={Math.max(0, hs * 0.22)} height={Math.max(0, hs * 0.62)} rx={Math.max(0, hs * 0.08)} fill="#6FA81E" />

          {/* 问号脸：先画眼，再画问号嘴 */}
          <g opacity={qEase}>
            {/* 眼睛 */}
            <circle cx={-hs * 0.15} cy={-hs * 1.12} r={Math.max(0, hs * 0.055)} fill="#0A0C0B" />
            <circle cx={hs * 0.15} cy={-hs * 1.12} r={Math.max(0, hs * 0.055)} fill="#0A0C0B" />
            {/* 问号嘴 */}
            <path
              d={`
                M ${-hs * 0.16} ${-hs * 0.92}
                Q ${-hs * 0.16} ${-hs * 1.00} ${0} ${-hs * 1.00}
                Q ${hs * 0.16} ${-hs * 1.00} ${hs * 0.16} ${-hs * 0.90}
                Q ${hs * 0.16} ${-hs * 0.82} ${0} ${-hs * 0.82}
                L ${0} ${-hs * 0.76}
              `}
              fill="none"
              stroke="#0A0C0B"
              strokeWidth={hs * 0.055}
              strokeLinecap="round"
            />
            <circle cx={0} cy={-hs * 0.70} r={Math.max(0, hs * 0.035)} fill="#0A0C0B" />
          </g>

          {/* 问号旁的小问号装饰 */}
          <g opacity={qEase * 0.9}>
            <text
              x={hs * 0.62}
              y={-hs * 1.30}
              fontFamily={TOKENS.fontStack}
              fontSize={hs * 0.42}
              fontWeight={800}
              fill="#FF7A2F"
            >
              ?
            </text>
            <text
              x={-hs * 0.92}
              y={-hs * 0.72}
              fontFamily={TOKENS.fontStack}
              fontSize={hs * 0.30}
              fontWeight={800}
              fill="#FF7A2F"
              opacity={0.7}
            >
              ?
            </text>
          </g>
        </g>

        {/* 顶部小标签 */}
        <g opacity={gridIn}>
          <rect
            x={W * 0.08}
            y={H * 0.075}
            width={Math.max(0, short * 0.30)}
            height={Math.max(0, short * 0.062)}
            fill="#B6FF3C"
            opacity={0.14}
          />
          <text
            x={W * 0.08 + short * 0.018}
            y={H * 0.075 + short * 0.044}
            fontFamily={TOKENS.fontStack}
            fontSize={short * 0.030}
            fontWeight={700}
            fill="#B6FF3C"
            letterSpacing={short * 0.004}
          >
            PEER REVIEW · 25
          </text>
        </g>

        {/* 字幕底衬 */}
        <rect
          x={W * 0.08}
          y={capY - capSize * 1.05}
          width={Math.max(0, W * 0.84)}
          height={Math.max(0, capSize * 1.55)}
          fill="#000000"
          opacity={0.25}
          rx={Math.max(0, capSize * 0.18)}
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={capY}
          textAnchor="middle"
          fontFamily={TOKENS.fontStack}
          fontSize={capSize}
          fontWeight={600}
          fill="#F2F5F8"
        >
          {capText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S25 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner25 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_26 = { x: 0.78, y: 0.62, r: 0.055 };
const Inner26 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 闪烁：警告三角的脉冲（先建立，再动）
  const blink = 0.55 + 0.45 * Math.pow(Math.abs(Math.sin(t * Math.PI * 3.2)), 1.6);
  const pulse = 1 + 0.035 * Math.sin(t * Math.PI * 3.2);

  // 缓慢推近
  const push = 1 + 0.06 * t;

  const cx = width * 0.5;
  const cy = height * 0.42;
  const triR = Math.min(width, height) * 0.20;

  // 三角顶点
  const p1 = [cx, cy - triR];
  const p2 = [cx - triR * 0.92, cy + triR * 0.72];
  const p3 = [cx + triR * 0.92, cy + triR * 0.72];

  // 字幕规格
  const fs = Math.min(width, height) * 0.045;
  const subY = height * (1 - 0.080);
  const subText = "也没提醒训练风险和循序渐进";

  // 网格线
  const gridLines: number[] = [];
  for (let i = 1; i < 8; i++) gridLines.push((height / 8) * i);

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow" cx="50%" cy="42%" r="55%">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.22" />
            <stop offset="55%" stopColor="#FF7A2F" stopOpacity="0.05" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="triFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0.85" />
          </linearGradient>
          <linearGradient id="subBg" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0A0C0B" stopOpacity="0.0" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0.85" />
          </linearGradient>
          <filter id="soft" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation={Math.min(width, height) * 0.012} />
          </filter>
        </defs>

        {/* 背景网格 */}
        <g opacity="0.10" stroke="#B6FF3C" strokeWidth="1">
          {gridLines.map((y, i) => (
            <line key={`h${i}`} x1={0} y1={y} x2={width} y2={y} />
          ))}
          {[0.2, 0.4, 0.6, 0.8].map((fx, i) => (
            <line key={`v${i}`} x1={width * fx} y1={0} x2={width * fx} y2={height} />
          ))}
        </g>

        {/* 光晕 */}
        <rect x={0} y={0} width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#glow)" />

        {/* 主视觉：警告三角 */}
        <g transform={`translate(${cx} ${cy}) scale(${pulse}) translate(${-cx} ${-cy})`}>
          {/* 外发光 */}
          <polygon
            points={`${p1[0]},${p1[1]} ${p2[0]},${p2[1]} ${p3[0]},${p3[1]}`}
            fill="#FF7A2F"
            opacity={0.35 * blink}
            filter="url(#soft)"
          />
          {/* 三角主体 */}
          <polygon
            points={`${p1[0]},${p1[1]} ${p2[0]},${p2[1]} ${p3[0]},${p3[1]}`}
            fill="url(#triFill)"
            opacity={0.55 + 0.45 * blink}
            stroke="#F2F5F8"
            strokeWidth={Math.min(width, height) * 0.006}
            strokeLinejoin="round"
          />
          {/* 感叹号 */}
          <rect
            x={cx - triR * 0.055}
            y={cy - triR * 0.28}
            width={Math.max(0, triR * 0.11)}
            height={Math.max(0, triR * 0.42)}
            rx={Math.max(0, triR * 0.05)}
            fill="#0A0C0B"
            opacity={0.85}
          />
          <circle
            cx={cx}
            cy={cy + triR * 0.30}
            r={Math.max(0, triR * 0.065)}
            fill="#0A0C0B"
            opacity={0.85}
          />
        </g>

        {/* 旁边小字「风险提示缺失」 */}
        <g>
          <rect
            x={cx + triR * 0.95}
            y={cy - triR * 0.10}
            width={Math.max(0, width * 0.30)}
            height={Math.max(0, Math.min(width, height) * 0.055)}
            fill="#0A0C0B"
            opacity="0.7"
            rx={Math.max(0, 4)}
          />
          <text
            x={cx + triR * 1.02}
            y={cy + triR * 0.02}
            fill="#FF7A2F"
            fontSize={Math.min(width, height) * 0.032}
            fontFamily={TOKENS.fontStack}
            fontWeight="700"
            letterSpacing="1"
          >
            风险提示缺失
          </text>
        </g>

        {/* 几何薄肌人形（贯穿物） */}
        <g
          transform={`translate(${width * 0.78} ${height * 0.62}) scale(${push})`}
          opacity="0.9"
        >
          {/* 头 */}
          <circle cx={0} cy={-height * 0.055} r={Math.max(0, width * 0.022)} fill="#B6FF3C" opacity="0.9" />
          {/* 躯干 */}
          <line
            x1={0}
            y1={-height * 0.033}
            x2={0}
            y2={height * 0.02}
            stroke="#B6FF3C"
            strokeWidth={width * 0.008}
            strokeLinecap="round"
            opacity="0.85"
          />
          {/* 手臂 */}
          <line
            x1={0}
            y1={-height * 0.02}
            x2={-width * 0.028}
            y2={height * 0.005}
            stroke="#B6FF3C"
            strokeWidth={width * 0.006}
            strokeLinecap="round"
            opacity="0.75"
          />
          <line
            x1={0}
            y1={-height * 0.02}
            x2={width * 0.028}
            y2={height * 0.005}
            stroke="#B6FF3C"
            strokeWidth={width * 0.006}
            strokeLinecap="round"
            opacity="0.75"
          />
          {/* 腿 */}
          <line
            x1={0}
            y1={height * 0.02}
            x2={-width * 0.018}
            y2={height * 0.055}
            stroke="#B6FF3C"
            strokeWidth={width * 0.006}
            strokeLinecap="round"
            opacity="0.75"
          />
          <line
            x1={0}
            y1={height * 0.02}
            x2={width * 0.018}
            y2={height * 0.055}
            stroke="#B6FF3C"
            strokeWidth={width * 0.006}
            strokeLinecap="round"
            opacity="0.75"
          />
        </g>

        {/* 字幕底衬 */}
        <rect
          x={0}
          y={subY - fs * 1.6}
          width={Math.max(0, width)}
          height={Math.max(0, fs * 2.6)}
          fill="url(#subBg)"
          opacity="0.25"
        />
        {/* 字幕 */}
        <text
          x={width / 2}
          y={subY}
          fill="#F2F5F8"
          fontSize={fs}
          fontFamily={TOKENS.fontStack}
          fontWeight="600"
          textAnchor="middle"
          letterSpacing="0.5"
        >
          {subText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S26 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner26 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_27 = { x: 0.30, y: 0.62, r: 0.055 };
const Inner27 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 时间轴
  const open = Math.min(1, Math.max(0, (t - 0.12) / 0.34));      // 盒盖打开
  const lidEase = 1 - Math.pow(1 - open, 3);
  const labelIn = Math.min(1, Math.max(0, (t - 0.40) / 0.26));   // 标签升起
  const labelEase = 1 - Math.pow(1 - labelIn, 3);
  const arrowsIn = Math.min(1, Math.max(0, (t - 0.52) / 0.30));  // 箭头浮现
  const glow = 0.55 + 0.45 * Math.sin(t * Math.PI * 2.2);

  const cx = width * 0.5;
  const boxW = width * 0.52;
  const boxH = height * 0.20;
  const boxY = height * 0.60;
  const boxX = cx - boxW / 2;

  const short = Math.min(width, height);
  const fs = short * 0.045;
  const capY = height * (1 - 0.080);

  // 荧光绿箭头（指向捷径）
  const arrows = [
    { x: 0.14, y: 0.30, rot: 28, s: 1.0 },
    { x: 0.80, y: 0.26, rot: -34, s: 0.85 },
    { x: 0.86, y: 0.46, rot: -12, s: 0.7 },
    { x: 0.10, y: 0.50, rot: 14, s: 0.62 },
  ];

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="bgGlow" cx="50%" cy="58%" r="62%">
            <stop offset="0%" stopColor="#1A2418" stopOpacity="1" />
            <stop offset="60%" stopColor="#0E1310" stopOpacity="1" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="1" />
          </radialGradient>
          <linearGradient id="boxFront" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FF9A4D" />
            <stop offset="55%" stopColor="#FF7A2F" />
            <stop offset="100%" stopColor="#B84E17" />
          </linearGradient>
          <linearGradient id="boxLid" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FFB067" />
            <stop offset="100%" stopColor="#FF7A2F" />
          </linearGradient>
          <linearGradient id="innerDark" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#2A1408" />
            <stop offset="100%" stopColor="#120803" />
          </linearGradient>
          <linearGradient id="labelCard" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#F4F7F2" />
            <stop offset="100%" stopColor="#D8E0D2" />
          </linearGradient>
          <linearGradient id="greenArrow" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#7BD10F" />
          </linearGradient>
          <radialGradient id="greenHalo" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.35" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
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

        {/* 杂志网格 */}
        <g stroke="#B6FF3C" strokeOpacity="0.07" strokeWidth="1">
          {[0.2, 0.4, 0.6, 0.8].map((p, i) => (
            <line key={`v${i}`} x1={width * p} y1={0} x2={width * p} y2={height} />
          ))}
          {[0.18, 0.36, 0.54, 0.72, 0.9].map((p, i) => (
            <line key={`h${i}`} x1={0} y1={height * p} x2={width} y2={height * p} />
          ))}
        </g>

        {/* 荧光绿箭头群 —— 指向捷径 */}
        <g opacity={arrowsIn}>
          {arrows.map((a, i) => {
            const ax = width * a.x;
            const ay = height * a.y;
            const len = short * 0.16 * a.s;
            const w = short * 0.055 * a.s;
            const prog = Math.min(1, Math.max(0, (arrowsIn - i * 0.12) / 0.6));
            return (
              <g
                key={i}
                transform={`translate(${ax} ${ay}) rotate(${a.rot}) scale(${prog})`}
                opacity={0.55 + 0.45 * glow}
              >
                <circle r={Math.max(0, len * 0.9)} fill="url(#greenHalo)" />
                <polygon
                  points={`${-len * 0.5},${-w * 0.28} ${len * 0.15},${-w * 0.28} ${len * 0.15},${-w * 0.62} ${len * 0.55},0 ${len * 0.15},${w * 0.62} ${len * 0.15},${w * 0.28} ${-len * 0.5},${w * 0.28}`}
                  fill="url(#greenArrow)"
                  stroke="#0A0C0B"
                  strokeWidth={short * 0.004}
                />
              </g>
            );
          })}
        </g>

        {/* 礼盒阴影 */}
        <ellipse
          cx={cx}
          cy={boxY + boxH + short * 0.02}
          rx={Math.max(0, boxW * 0.62)}
          ry={Math.max(0, short * 0.022)}
          fill="#000000"
          opacity="0.55"
        />

        {/* 盒内暗腔 */}
        <rect
          x={boxX + boxW * 0.04}
          y={boxY - boxH * 0.55}
          width={Math.max(0, boxW * 0.92)}
          height={Math.max(0, boxH * 0.9)}
          fill="url(#innerDark)"
        />

        {/* 盒身 */}
        <rect x={boxX} y={boxY} width={Math.max(0, boxW)} height={Math.max(0, boxH)} fill="url(#boxFront)" />
        <rect
          x={boxX}
          y={boxY}
          width={Math.max(0, boxW)}
          height={Math.max(0, boxH * 0.10)}
          fill="#FFC48A"
          opacity="0.55"
        />
        {/* 盒身丝带 */}
        <rect
          x={cx - boxW * 0.035}
          y={boxY}
          width={Math.max(0, boxW * 0.07)}
          height={Math.max(0, boxH)}
          fill="#B6FF3C"
          opacity="0.85"
        />

        {/* 盒盖（打开，向后翻） */}
        <g
          transform={`translate(${cx} ${boxY}) rotate(${-lidEase * 62}) translate(${-cx} ${-boxY})`}
        >
          <rect
            x={boxX - boxW * 0.02}
            y={boxY - boxH * 0.30}
            width={Math.max(0, boxW * 1.04)}
            height={Math.max(0, boxH * 0.30)}
            fill="url(#boxLid)"
          />
          <rect
            x={cx - boxW * 0.035}
            y={boxY - boxH * 0.30}
            width={Math.max(0, boxW * 0.07)}
            height={Math.max(0, boxH * 0.30)}
            fill="#B6FF3C"
            opacity="0.9"
          />
        </g>

        {/* 标签卡：从盒中升起 */}
        <g
          transform={`translate(0 ${(1 - labelEase) * short * 0.10})`}
          opacity={labelEase}
        >
          <g transform={`translate(${cx} ${boxY - boxH * 0.30}) rotate(-4)`}>
            <rect
              x={-boxW * 0.40}
              y={-boxH * 0.62}
              width={Math.max(0, boxW * 0.80)}
              height={Math.max(0, boxH * 0.62)}
              fill="url(#labelCard)"
              stroke="#0A0C0B"
              strokeWidth={short * 0.005}
            />
            {/* 标签上的字：成功学 */}
            <text
              x={0}
              y={-boxH * 0.34}
              textAnchor="middle"
              fontSize={short * 0.062}
              fontWeight="900"
              fill="#0A0C0B"
              fontFamily={TOKENS.fontStack}
              letterSpacing={short * 0.004}
            >
              成功学
            </text>
            <line
              x1={-boxW * 0.30}
              y1={-boxH * 0.26}
              x2={boxW * 0.30}
              y2={-boxH * 0.26}
              stroke="#FF7A2F"
              strokeWidth={short * 0.006}
            />
            <text
              x={0}
              y={-boxH * 0.14}
              textAnchor="middle"
              fontSize={short * 0.030}
              fontWeight="700"
              fill="#3A4A32"
              fontFamily={TOKENS.fontStack}
            >
              人生捷径 · 速成
            </text>
            {/* 标签角标 */}
            <circle
              cx={boxW * 0.32}
              cy={-boxH * 0.52}
              r={Math.max(0, short * 0.020)}
              fill="#B6FF3C"
              stroke="#0A0C0B"
              strokeWidth={short * 0.004}
            />
          </g>
        </g>

        {/* 几何薄肌人形 —— 站在盒旁，被标签吸引 */}
        <g transform={`translate(${width * 0.30} ${height * 0.62})`} opacity="0.95">
          <g stroke="#B6FF3C" strokeWidth={short * 0.006} fill="none" filter="url(#softGlow)">
            <circle cx={0} cy={-short * 0.115} r={Math.max(0, short * 0.026)} fill="#B6FF3C" fillOpacity="0.18" />
            <line x1={0} y1={-short * 0.089} x2={0} y2={-short * 0.020} />
            <line x1={0} y1={-short * 0.075} x2={-short * 0.040} y2={-short * 0.045} />
            <line x1={0} y1={-short * 0.075} x2={short * 0.040} y2={-short * 0.048} />
            <line x1={0} y1={-short * 0.020} x2={-short * 0.030} y2={short * 0.030} />
            <line x1={0} y1={-short * 0.020} x2={short * 0.030} y2={short * 0.030} />
          </g>
        </g>

        {/* 字幕底衬 */}
        <rect
          x={width * 0.06}
          y={capY - fs * 1.05}
          width={Math.max(0, width * 0.88)}
          height={Math.max(0, fs * 1.55)}
          fill="#0A0C0B"
          opacity="0.25"
          rx={Math.max(0, fs * 0.12)}
        />
        {/* 字幕 */}
        <text
          x={width * 0.5}
          y={capY}
          textAnchor="middle"
          fontSize={fs}
          fontWeight="700"
          fill="#F2F5F8"
          fontFamily={TOKENS.fontStack}
        >
          被质疑是新型成功学：身材管理包装成人生捷径
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S27 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner27 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_28 = { x: 0.5, y: 0.62, r: 0.16 };

const Inner28 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 缓推
  const push = 1 + 0.06 * t;

  // 太阳升起
  const sunY = H * 0.60 - H * 0.10 * Math.min(1, t * 1.4);
  const sunR = short * 0.20;

  // 跑道透视
  const horizonY = H * 0.60;

  // 字幕规格
  const fs = short * 0.045;
  const capY = H * (1 - 0.080);
  const caption = "薄肌本身没问题，练身体永远值得";

  // 人形几何参数
  const figX = W * 0.5;
  const figBaseY = H * 0.78;
  const figH = short * 0.30;
  const headR = figH * 0.085;
  const shoulderY = figBaseY - figH * 0.72;
  const hipY = figBaseY - figH * 0.36;
  const shoulderW = figH * 0.20;
  const hipW = figH * 0.13;
  const limbW = figH * 0.055;

  // 呼吸/微动
  const breathe = Math.sin(t * Math.PI * 2 * 1.2) * figH * 0.006;

  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient("#0A0C0B", "#0A0C0B")` }}>
      <svg
        width={Math.max(0, W)}
        height={Math.max(0, H)}
        viewBox={`0 0 ${W} ${H}`}
        style={{position:"absolute", inset:0, display: "block" }}
      >
        <defs>
          <radialGradient id="sunGlow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#FFB066" stopOpacity="0.95" />
            <stop offset="45%" stopColor="#FF7A2F" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="skyGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#0A0C0B" />
            <stop offset="55%" stopColor="#12160F" />
            <stop offset="100%" stopColor="#1A1F14" />
          </linearGradient>
          <linearGradient id="trackGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#8FCC2E" />
            <stop offset="100%" stopColor="#5E8A1E" />
          </linearGradient>
          <linearGradient id="figGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#D8FF7A" />
            <stop offset="100%" stopColor="#9BE02A" />
          </linearGradient>
          <linearGradient id="capBg" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#000000" stopOpacity="0.25" />
            <stop offset="100%" stopColor="#000000" stopOpacity="0.25" />
          </linearGradient>
        </defs>

        <g transform={`translate(${W / 2} ${H / 2}) scale(${push}) translate(${-W / 2} ${-H / 2})`}>
          {/* 天空 */}
          <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, horizonY)} fill="url(#skyGrad)" />

          {/* 太阳光晕 */}
          <circle cx={W * 0.5} cy={sunY} r={Math.max(0, sunR * 2.4)} fill="url(#sunGlow)" />
          {/* 太阳本体 */}
          <circle cx={W * 0.5} cy={sunY} r={Math.max(0, sunR)} fill="#FF7A2F" />
          <circle cx={W * 0.5} cy={sunY} r={Math.max(0, sunR * 0.72)} fill="#FFB066" />

          {/* 地平线细线 */}
          <line
            x1="0"
            y1={horizonY}
            x2={W}
            y2={horizonY}
            stroke="#B6FF3C"
            strokeOpacity="0.35"
            strokeWidth={Math.max(1, short * 0.002)}
          />

          {/* 跑道（透视梯形） */}
          <polygon
            points={`${W * 0.30},${horizonY} ${W * 0.70},${horizonY} ${W * 1.05},${H} ${-W * 0.05},${H}`}
            fill="url(#trackGrad)"
          />
          {/* 跑道分道线 */}
          {[0.38, 0.5, 0.62].map((fx, i) => {
            const topX = W * (0.30 + (fx - 0.30) * 0.0) + W * (fx - 0.5) * 0.0;
            const xTop = W * 0.5 + (fx - 0.5) * W * 0.40;
            const xBot = W * 0.5 + (fx - 0.5) * W * 1.10;
            return (
              <line
                key={i}
                x1={xTop}
                y1={horizonY}
                x2={xBot}
                y2={H}
                stroke="#0A0C0B"
                strokeOpacity="0.45"
                strokeWidth={Math.max(1, short * 0.003)}
              />
            );
          })}
          {/* 跑道横向刻度 */}
          {[0.68, 0.78, 0.90].map((fy, i) => {
            const y = H * fy;
            const spread = (y - horizonY) / (H - horizonY);
            const halfW = W * 0.20 + spread * W * 0.35;
            return (
              <line
                key={`h${i}`}
                x1={W * 0.5 - halfW}
                y1={y}
                x2={W * 0.5 + halfW}
                y2={y}
                stroke="#0A0C0B"
                strokeOpacity="0.30"
                strokeWidth={Math.max(1, short * 0.0025)}
              />
            );
          })}

          {/* 几何薄肌人形 */}
          <g transform={`translate(0 ${breathe})`}>
            {/* 头 */}
            <circle cx={figX} cy={shoulderY - headR * 1.4} r={Math.max(0, headR)} fill="url(#figGrad)" />
            {/* 颈 */}
            <rect
              x={figX - limbW * 0.35}
              y={shoulderY - headR * 0.5}
              width={Math.max(0, limbW * 0.7)}
              height={Math.max(0, headR * 0.6)}
              fill="url(#figGrad)"
            />
            {/* 躯干（倒梯形，薄肌） */}
            <polygon
              points={`
                ${figX - shoulderW / 2},${shoulderY}
                ${figX + shoulderW / 2},${shoulderY}
                ${figX + hipW / 2},${hipY}
                ${figX - hipW / 2},${hipY}
              `}
              fill="url(#figGrad)"
            />
            {/* 胸肌分割线 */}
            <line
              x1={figX}
              y1={shoulderY + figH * 0.04}
              x2={figX}
              y2={shoulderY + figH * 0.16}
              stroke="#5E8A1E"
              strokeOpacity="0.55"
              strokeWidth={Math.max(1, short * 0.002)}
            />
            {/* 腹肌横线 */}
            {[0.20, 0.26, 0.32].map((fy, i) => (
              <line
                key={`ab${i}`}
                x1={figX - hipW * 0.42}
                y1={shoulderY + figH * fy}
                x2={figX + hipW * 0.42}
                y2={shoulderY + figH * fy}
                stroke="#5E8A1E"
                strokeOpacity="0.45"
                strokeWidth={Math.max(1, short * 0.0018)}
              />
            ))}
            {/* 左臂 */}
            <rect
              x={figX - shoulderW / 2 - limbW * 0.9}
              y={shoulderY + figH * 0.02}
              width={Math.max(0, limbW)}
              height={Math.max(0, figH * 0.34)}
              rx={Math.max(0, limbW * 0.4)}
              fill="url(#figGrad)"
            />
            {/* 右臂 */}
            <rect
              x={figX + shoulderW / 2 - limbW * 0.1}
              y={shoulderY + figH * 0.02}
              width={Math.max(0, limbW)}
              height={Math.max(0, figH * 0.34)}
              rx={Math.max(0, limbW * 0.4)}
              fill="url(#figGrad)"
            />
            {/* 左腿 */}
            <rect
              x={figX - hipW * 0.42 - limbW * 0.5}
              y={hipY}
              width={Math.max(0, limbW * 1.05)}
              height={Math.max(0, figBaseY - hipY)}
              rx={Math.max(0, limbW * 0.35)}
              fill="url(#figGrad)"
            />
            {/* 右腿 */}
            <rect
              x={figX + hipW * 0.42 - limbW * 0.55}
              y={hipY}
              width={Math.max(0, limbW * 1.05)}
              height={Math.max(0, figBaseY - hipY)}
              rx={Math.max(0, limbW * 0.35)}
              fill="url(#figGrad)"
            />
          </g>

          {/* 人形脚下阴影 */}
          <ellipse
            cx={figX}
            cy={figBaseY + figH * 0.02}
            rx={Math.max(0, figH * 0.22)}
            ry={Math.max(0, figH * 0.035)}
            fill="#0A0C0B"
            opacity="0.55"
          />

          {/* 字幕底衬 */}
          <rect
            x={W * 0.08}
            y={capY - fs * 1.1}
            width={Math.max(0, W * 0.84)}
            height={Math.max(0, fs * 1.7)}
            fill="url(#capBg)"
            rx={Math.max(0, fs * 0.15)}
          />
          {/* 字幕 */}
          <text
            x={W * 0.5}
            y={capY}
            textAnchor="middle"
            fontFamily={TOKENS.fontStack}
            fontSize={fs}
            fill="#F2F5F8"
            fontWeight={600}
            letterSpacing={fs * 0.02}
          >
            {caption}
          </text>
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S28 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner28 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_29 = { x: 0.50, y: 0.72, r: 0.13 };

const Inner29 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 缓推：0 -> 1，前 70% 完成
  const push = Math.min(1, t / 0.7);
  const scale = 1 + 0.06 * push;
  const cx = width / 2;
  const cy = height / 2;

  // 问号轻微摆动（先建立，再动）
  const sway = Math.sin(t * Math.PI * 1.6) * 0.012 * Math.min(1, Math.max(0, (t - 0.25) / 0.4));
  // 人形弯腰幅度
  const bend = 0.10 + 0.05 * Math.min(1, Math.max(0, (t - 0.15) / 0.6));

  // 字幕规格
  const fs = Math.min(width, height) * 0.045;
  const capY = height * (1 - 0.080);
  const capText = "有问题的是「练出某种身材就能改命」的许诺";

  // 人形几何参数（归一化后换算）
  const figX = MOTIF_AT_29.x * width;
  const figBaseY = MOTIF_AT_29.y * height;
  const figH = MOTIF_AT_29.r * width * 2.6; // 身高
  const headR = figH * 0.11;

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow" cx="50%" cy="42%" r="62%">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.30" />
            <stop offset="55%" stopColor="#FF7A2F" stopOpacity="0.08" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="qGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FFB067" />
            <stop offset="55%" stopColor="#FF7A2F" />
            <stop offset="100%" stopColor="#C24E12" />
          </linearGradient>
          <linearGradient id="floorGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#141A16" />
            <stop offset="100%" stopColor="#0A0C0B" />
          </linearGradient>
          <linearGradient id="figGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#5E8A1E" />
          </linearGradient>
          <filter id="soft" x="-30%" y="-30%" width="160%" height="160%">
            <feGaussianBlur stdDeviation={width * 0.012} />
          </filter>
        </defs>

        {/* 背景：低地平线 + 网格 */}
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="#0A0C0B" />
        <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="url(#glow)" />

        {/* 杂志网格 */}
        <g stroke="#1C241E" strokeWidth={1}>
          {[0.18, 0.36, 0.54, 0.72, 0.9].map((p, i) => (
            <line key={`v${i}`} x1={width * p} y1={0} x2={width * p} y2={height} />
          ))}
          {[0.2, 0.4, 0.6, 0.8].map((p, i) => (
            <line key={`h${i}`} x1={0} y1={height * p} x2={width} y2={height * p} />
          ))}
        </g>

        {/* 地面 */}
        <rect x="0" y={height * 0.80} width={Math.max(0, width)} height={Math.max(0, height * 0.20)} fill="url(#floorGrad)" />
        <line x1={0} y1={height * 0.80} x2={width} y2={height * 0.80} stroke="#2A3428" strokeWidth={2} />

        {/* 主视觉组：随缓推缩放 */}
        <g transform={`translate(${cx} ${cy}) scale(${scale}) translate(${-cx} ${-cy})`}>

          {/* 巨大暖橙问号 */}
          <g transform={`translate(${cx + sway * width} ${height * 0.30})`}>
            {/* 问号主体：钩 + 竖 + 点 */}
            <path
              d={`
                M ${-width * 0.20} ${-height * 0.10}
                C ${-width * 0.20} ${-height * 0.20},
                  ${width * 0.20} ${-height * 0.20},
                  ${width * 0.20} ${-height * 0.10}
                C ${width * 0.20} ${-height * 0.02},
                  ${width * 0.02} ${-height * 0.01},
                  ${width * 0.02} ${height * 0.06}
                L ${width * 0.02} ${height * 0.10}
              `}
              fill="none"
              stroke="url(#qGrad)"
              strokeWidth={width * 0.085}
              strokeLinecap="round"
            />
            {/* 问号点 */}
            <circle
              cx={width * 0.02}
              cy={height * 0.185}
              r={Math.max(0, width * 0.048)}
              fill="url(#qGrad)"
            />
            {/* 问号外发光 */}
            <path
              d={`
                M ${-width * 0.20} ${-height * 0.10}
                C ${-width * 0.20} ${-height * 0.20},
                  ${width * 0.20} ${-height * 0.20},
                  ${width * 0.20} ${-height * 0.10}
                C ${width * 0.20} ${-height * 0.02},
                  ${width * 0.02} ${-height * 0.01},
                  ${width * 0.02} ${height * 0.06}
                L ${width * 0.02} ${height * 0.10}
              `}
              fill="none"
              stroke="#FF7A2F"
              strokeOpacity={0.35}
              strokeWidth={width * 0.14}
              strokeLinecap="round"
              filter="url(#soft)"
            />
          </g>

          {/* 几何薄肌人形：微微弯腰 */}
          <g transform={`translate(${figX} ${figBaseY})`}>
            {/* 腿 */}
            <line
              x1={-figH * 0.10} y1={0}
              x2={-figH * 0.06} y2={-figH * 0.42}
              stroke="url(#figGrad)" strokeWidth={figH * 0.075} strokeLinecap="round"
            />
            <line
              x1={figH * 0.10} y1={0}
              x2={figH * 0.06} y2={-figH * 0.42}
              stroke="url(#figGrad)" strokeWidth={figH * 0.075} strokeLinecap="round"
            />
            {/* 躯干（前倾） */}
            <line
              x1={0} y1={-figH * 0.42}
              x2={figH * 0.06} y2={-figH * 0.72}
              stroke="url(#figGrad)" strokeWidth={figH * 0.10} strokeLinecap="round"
            />
            {/* 手臂（下垂） */}
            <line
              x1={figH * 0.02} y1={-figH * 0.66}
              x2={-figH * 0.10} y2={-figH * 0.44}
              stroke="url(#figGrad)" strokeWidth={figH * 0.055} strokeLinecap="round"
            />
            <line
              x1={figH * 0.10} y1={-figH * 0.66}
              x2={figH * 0.16} y2={-figH * 0.44}
              stroke="url(#figGrad)" strokeWidth={figH * 0.055} strokeLinecap="round"
            />
            {/* 头（前倾） */}
            <circle
              cx={figH * 0.06 + bend * figH * 0.5}
              cy={-figH * 0.80}
              r={Math.max(0, headR)}
              fill="#B6FF3C"
            />
            {/* 肩线高光 */}
            <line
              x1={-figH * 0.02} y1={-figH * 0.70}
              x2={figH * 0.14} y2={-figH * 0.70}
              stroke="#E4FFB0" strokeWidth={figH * 0.018} strokeLinecap="round" opacity={0.7}
            />
          </g>

          {/* 地面投影 */}
          <ellipse
            cx={figX} cy={figBaseY + figH * 0.02}
            rx={Math.max(0, figH * 0.22)} ry={Math.max(0, figH * 0.035)}
            fill="#000000" opacity={0.55}
          />
        </g>

        {/* 字幕底衬 */}
        <rect
          x={width * 0.06}
          y={capY - fs * 1.15}
          width={Math.max(0, width * 0.88)}
          height={Math.max(0, fs * 1.9)}
          fill="#0A0C0B"
          opacity={0.25}
          rx={Math.max(0, fs * 0.2)}
        />
        {/* 字幕 */}
        <text
          x={width * 0.5}
          y={capY}
          textAnchor="middle"
          fontSize={fs}
          fill="#F2F5F8"
          fontFamily={TOKENS.fontStack}
          fontWeight={600}
          letterSpacing={0.5}
        >
          {capText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S29 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner29 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_30 = { x: 0.62, y: 0.46, r: 0.13 };
const Inner30 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;

  // 时间轴
  const pInsert = Math.min(1, Math.max(0, (t - 0.06) / 0.30));   // 钥匙插入
  const pTurn   = Math.min(1, Math.max(0, (t - 0.38) / 0.22));   // 转动
  const pMorph  = Math.min(1, Math.max(0, (t - 0.58) / 0.26));   // 变形为人形
  const pFade   = Math.min(1, Math.max(0, (t - 0.84) / 0.16));   // 钥匙消失

  const ease = (x: number) => x * x * (3 - 2 * x);
  const eInsert = ease(pInsert);
  const eTurn = ease(pTurn);
  const eMorph = ease(pMorph);
  const eFade = ease(pFade);

  const cx = width * 0.5;
  const cy = height * 0.46;
  const lockR = Math.min(width, height) * 0.115;

  // 钥匙从左侧进入
  const keyStartX = -width * 0.35;
  const keyEndX = cx - lockR * 0.15;
  const keyX = keyStartX + (keyEndX - keyStartX) * eInsert;
  const keyY = cy;
  const keyRot = eTurn * 90;

  // 人形轮廓（几何薄肌）—— 从锁孔中"长"出来
  const figScale = 0.55 + 0.45 * eMorph;
  const figAlpha = eMorph * (1 - eFade * 0.15);
  const figX = cx + lockR * 0.9;
  const figY = cy - lockR * 0.1;

  // 字幕
  const fs = Math.min(width, height) * 0.045;
  const subY = height * (1 - 0.080);
  const subText = "身材是结果，不是钥匙";

  return (
    <AbsoluteFill style={{ background: "#0A0C0B" }}>
      <svg width={Math.max(0, width)} height={Math.max(0, height)} viewBox={`0 0 ${width} ${height}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glowG" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.55" />
            <stop offset="60%" stopColor="#B6FF3C" stopOpacity="0.12" />
            <stop offset="100%" stopColor="#B6FF3C" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="glowO" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.5" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="keyG" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#FF7A2F" />
            <stop offset="100%" stopColor="#FFB27A" />
          </linearGradient>
          <linearGradient id="figG" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#B6FF3C" />
            <stop offset="100%" stopColor="#6FBF1E" />
          </linearGradient>
          <mask id="lockMask">
            <rect x="0" y="0" width={Math.max(0, width)} height={Math.max(0, height)} fill="white" />
            <circle cx={cx} cy={cy} r={Math.max(0, lockR * 0.42)} fill="black" />
            <rect
              x={cx - lockR * 0.09}
              y={cy + lockR * 0.28}
              width={Math.max(0, lockR * 0.18)}
              height={Math.max(0, lockR * 0.55)}
              rx={Math.max(0, lockR * 0.05)}
              fill="black"
            />
          </mask>
        </defs>

        {/* 背景网格 */}
        <g opacity="0.10" stroke="#B6FF3C" strokeWidth="1">
          {Array.from({ length: 9 }).map((_, i) => (
            <line key={`v${i}`} x1={(width / 8) * i} y1="0" x2={(width / 8) * i} y2={height} />
          ))}
          {Array.from({ length: 14 }).map((_, i) => (
            <line key={`h${i}`} x1="0" y1={(height / 13) * i} x2={width} y2={(height / 13) * i} />
          ))}
        </g>

        {/* 暖橙光晕（左上，与上一镜同向） */}
        <circle cx={width * 0.18} cy={height * 0.16} r={Math.max(0, width * 0.42)} fill="url(#glowO)" />

        {/* 锁体 */}
        <g>
          <circle cx={cx} cy={cy} r={Math.max(0, lockR * 1.35)} fill="#12160F" stroke="#2A3320" strokeWidth="2" />
          <circle cx={cx} cy={cy} r={Math.max(0, lockR * 1.15)} fill="none" stroke="#B6FF3C" strokeWidth="1.5" opacity="0.35" />
          {/* 锁孔 */}
          <g mask="url(#lockMask)">
            <circle cx={cx} cy={cy} r={Math.max(0, lockR * 1.1)} fill="#0A0C0B" />
          </g>
          <circle cx={cx} cy={cy} r={Math.max(0, lockR * 0.42)} fill="#050706" />
          <rect
            x={cx - lockR * 0.09}
            y={cy + lockR * 0.28}
            width={Math.max(0, lockR * 0.18)}
            height={Math.max(0, lockR * 0.55)}
            rx={Math.max(0, lockR * 0.05)}
            fill="#050706"
          />
          {/* 锁孔内荧光 */}
          <circle cx={cx} cy={cy} r={Math.max(0, lockR * 0.42)} fill="url(#glowG)" opacity={0.35 + 0.4 * eTurn} />
        </g>

        {/* 钥匙 */}
        {eFade < 0.98 && (
          <g
            transform={`translate(${keyX} ${keyY}) rotate(${keyRot})`}
            opacity={1 - eFade}
          >
            {/* 钥匙柄 */}
            <circle cx={-lockR * 1.55} cy="0" r={Math.max(0, lockR * 0.42)} fill="none" stroke="url(#keyG)" strokeWidth={lockR * 0.16} />
            <circle cx={-lockR * 1.55} cy="0" r={Math.max(0, lockR * 0.16)} fill="#0A0C0B" />
            {/* 钥匙杆 */}
            <rect
              x={-lockR * 1.15}
              y={-lockR * 0.09}
              width={Math.max(0, lockR * 1.15)}
              height={Math.max(0, lockR * 0.18)}
              rx={Math.max(0, lockR * 0.04)}
              fill="url(#keyG)"
            />
            {/* 齿 */}
            <rect x={-lockR * 0.35} y={lockR * 0.09} width={Math.max(0, lockR * 0.14)} height={Math.max(0, lockR * 0.22)} fill="#FF7A2F" />
            <rect x={-lockR * 0.12} y={lockR * 0.09} width={Math.max(0, lockR * 0.14)} height={Math.max(0, lockR * 0.32)} fill="#FF7A2F" />
            <rect x={lockR * 0.10} y={lockR * 0.09} width={Math.max(0, lockR * 0.12)} height={Math.max(0, lockR * 0.20)} fill="#FF7A2F" />
          </g>
        )}

        {/* 几何薄肌人形轮廓 */}
        {eMorph > 0.02 && (
          <g
            transform={`translate(${figX} ${figY}) scale(${figScale})`}
            opacity={figAlpha}
          >
            {/* 头 */}
            <circle cx="0" cy={-lockR * 1.55} r={Math.max(0, lockR * 0.30)} fill="url(#figG)" />
            {/* 颈 */}
            <rect x={-lockR * 0.09} y={-lockR * 1.28} width={Math.max(0, lockR * 0.18)} height={Math.max(0, lockR * 0.16)} fill="url(#figG)" />
            {/* 肩/胸（梯形） */}
            <polygon
              points={`${-lockR * 0.62},${-lockR * 1.12} ${lockR * 0.62},${-lockR * 1.12} ${lockR * 0.42},${-lockR * 0.30} ${-lockR * 0.42},${-lockR * 0.30}`}
              fill="url(#figG)"
            />
            {/* 腰 */}
            <polygon
              points={`${-lockR * 0.42},${-lockR * 0.30} ${lockR * 0.42},${-lockR * 0.30} ${lockR * 0.30},${lockR * 0.10} ${-lockR * 0.30},${lockR * 0.10}`}
              fill="url(#figG)"
            />
            {/* 手臂 */}
            <rect x={-lockR * 0.78} y={-lockR * 1.08} width={Math.max(0, lockR * 0.16)} height={Math.max(0, lockR * 0.72)} rx={Math.max(0, lockR * 0.06)} fill="url(#figG)" />
            <rect x={lockR * 0.62} y={-lockR * 1.08} width={Math.max(0, lockR * 0.16)} height={Math.max(0, lockR * 0.72)} rx={Math.max(0, lockR * 0.06)} fill="url(#figG)" />
            {/* 腿 */}
            <rect x={-lockR * 0.28} y={lockR * 0.10} width={Math.max(0, lockR * 0.20)} height={Math.max(0, lockR * 0.85)} rx={Math.max(0, lockR * 0.05)} fill="url(#figG)" />
            <rect x={lockR * 0.08} y={lockR * 0.10} width={Math.max(0, lockR * 0.20)} height={Math.max(0, lockR * 0.85)} rx={Math.max(0, lockR * 0.05)} fill="url(#figG)" />
            {/* 高光边 */}
            <polygon
              points={`${-lockR * 0.62},${-lockR * 1.12} ${-lockR * 0.42},${-lockR * 1.12} ${-lockR * 0.30},${-lockR * 0.30} ${-lockR * 0.42},${-lockR * 0.30}`}
              fill="#E4FF9A"
              opacity="0.55"
            />
          </g>
        )}

        {/* 章节标记 */}
        <g opacity="0.85">
          <rect x={width * 0.08} y={height * 0.075} width={Math.max(0, width * 0.055)} height={Math.max(0, 3)} fill="#FF7A2F" />
          <text
            x={width * 0.08}
            y={height * 0.075 - 10}
            fill="#B6FF3C"
            fontSize={Math.min(width, height) * 0.026}
            fontFamily={TOKENS.fontStack}
            letterSpacing="2"
          >
            30 / 31
          </text>
        </g>

        {/* 字幕底衬 */}
        <rect
          x={width * 0.08}
          y={subY - fs * 1.15}
          width={Math.max(0, width * 0.84)}
          height={Math.max(0, fs * 1.7)}
          rx={Math.max(0, fs * 0.18)}
          fill="#0A0C0B"
          opacity="0.25"
        />
        {/* 字幕 */}
        <text
          x={width * 0.5}
          y={subY}
          fill="#F2F5F8"
          fontSize={fs}
          fontFamily={TOKENS.fontStack}
          textAnchor="middle"
          fontWeight="600"
        >
          {subText}
        </text>
      </svg>
    </AbsoluteFill>
  );
};
const S30 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner30 dur={dur} />
      <AbsoluteFill style={{ backgroundImage: `linear-gradient('#ffffff', '#ffffff')`, opacity: 0.0 }} />
    </AbsoluteFill>
  );
};

const MOTIF_AT_31 = { x: 0.5, y: 0.62, r: 0.055 };
const Inner31 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  const { width, height } = useVideoConfig();
  const W = width;
  const H = height;
  const short = Math.min(W, H);

  // 时间轴
  const crossIn = Math.min(1, Math.max(0, (t - 0.02) / 0.30));   // 十字淡入
  const crossOut = Math.min(1, Math.max(0, (t - 0.34) / 0.34));  // 十字淡出
  const crossA = crossIn * (1 - crossOut);
  const titleIn = Math.min(1, Math.max(0, (t - 0.16) / 0.26));
  const subIn = Math.min(1, Math.max(0, (t - 0.34) / 0.24));
  const capIn = Math.min(1, Math.max(0, (t - 0.50) / 0.26));
  const figIn = Math.min(1, Math.max(0, (t - 0.40) / 0.30));

  // 缓推
  const push = 1 + 0.045 * t;

  const cx = W * 0.5;
  const cy = H * 0.46;

  // 十字
  const crossArm = short * 0.30;
  const crossThick = short * 0.085;

  // 标题
  const titleSize = short * 0.135;
  const subSize = short * 0.052;

  // 字幕规格
  const capSize = short * 0.045;
  const capY = H * (1 - 0.080);
  const capText = '循序渐进，别第一天就把腰练进医院';

  // 人形（几何薄肌）
  const figX = W * MOTIF_AT_31.x;
  const figY = H * MOTIF_AT_31.y;
  const figS = short * 0.055;

  return (
    <AbsoluteFill style={{ background: '#0A0C0B' }}>
      <svg width={Math.max(0, W)} height={Math.max(0, H)} viewBox={`0 0 ${W} ${H}`} style={{position:"absolute", inset:0}}>
        <defs>
          <radialGradient id="glow" cx="50%" cy="46%" r="60%">
            <stop offset="0%" stopColor="#B6FF3C" stopOpacity="0.16" />
            <stop offset="55%" stopColor="#B6FF3C" stopOpacity="0.04" />
            <stop offset="100%" stopColor="#0A0C0B" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="crossGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FF7A2F" stopOpacity="0.95" />
            <stop offset="100%" stopColor="#FF7A2F" stopOpacity="0.55" />
          </linearGradient>
          <linearGradient id="titleGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#F2F5F8" />
            <stop offset="100%" stopColor="#B6FF3C" />
          </linearGradient>
          <pattern id="grid" width={Math.max(0, short * 0.09)} height={Math.max(0, short * 0.09)} patternUnits="userSpaceOnUse">
            <path d={`M ${short * 0.09} 0 L 0 0 0 ${short * 0.09}`} fill="none" stroke="#1A1F1C" strokeWidth="1" />
          </pattern>
        </defs>

        {/* 背景网格 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#grid)" opacity="0.55" />

        {/* 中央光晕 */}
        <rect x="0" y="0" width={Math.max(0, W)} height={Math.max(0, H)} fill="url(#glow)" />

        <g transform={`translate(${cx}, ${cy}) scale(${push}) translate(${-cx}, ${-cy})`}>
          {/* 医院十字（淡出） */}
          <g opacity={crossA}>
            <rect
              x={cx - crossThick / 2}
              y={cy - crossArm / 2}
              width={Math.max(0, crossThick)}
              height={Math.max(0, crossArm)}
              fill="url(#crossGrad)"
              rx={Math.max(0, crossThick * 0.18)}
            />
            <rect
              x={cx - crossArm / 2}
              y={cy - crossThick / 2}
              width={Math.max(0, crossArm)}
              height={Math.max(0, crossThick)}
              fill="url(#crossGrad)"
              rx={Math.max(0, crossThick * 0.18)}
            />
          </g>

          {/* 主标题 */}
          <g opacity={titleIn} transform={`translate(0, ${(1 - titleIn) * short * 0.03})`}>
            <text
              x={cx}
              y={cy - short * 0.02}
              textAnchor="middle"
              dominantBaseline="middle"
              fontFamily={TOKENS.fontStack}
              fontWeight={800}
              fontSize={titleSize}
              fill="url(#titleGrad)"
              letterSpacing={short * 0.006}
            >
              量力而行
            </text>
          </g>

          {/* 副标题 */}
          <g opacity={subIn}>
            <text
              x={cx}
              y={cy + titleSize * 0.72}
              textAnchor="middle"
              dominantBaseline="middle"
              fontFamily={TOKENS.fontStack}
              fontWeight={500}
              fontSize={subSize}
              fill="#B6FF3C"
              letterSpacing={short * 0.012}
            >
              KNOW YOUR LIMITS
            </text>
            <line
              x1={cx - short * 0.14}
              y1={cy + titleSize * 0.72 + subSize * 0.9}
              x2={cx + short * 0.14}
              y2={cy + titleSize * 0.72 + subSize * 0.9}
              stroke="#FF7A2F"
              strokeWidth={2}
              opacity={subIn * 0.8}
            />
          </g>

          {/* 几何薄肌人形 */}
          <g opacity={figIn * 0.95} transform={`translate(${figX}, ${figY})`}>
            {/* 头 */}
            <circle cx={0} cy={-figS * 1.55} r={Math.max(0, figS * 0.34)} fill="#B6FF3C" opacity="0.9" />
            {/* 躯干 */}
            <polygon
              points={`${-figS * 0.42},${-figS * 1.1} ${figS * 0.42},${-figS * 1.1} ${figS * 0.30},${figS * 0.35} ${-figS * 0.30},${figS * 0.35}`}
              fill="#B6FF3C"
              opacity="0.85"
            />
            {/* 手臂 */}
            <line x1={-figS * 0.42} y1={-figS * 0.95} x2={-figS * 0.72} y2={-figS * 0.1} stroke="#B6FF3C" strokeWidth={figS * 0.14} strokeLinecap="round" opacity="0.85" />
            <line x1={figS * 0.42} y1={-figS * 0.95} x2={figS * 0.72} y2={-figS * 0.1} stroke="#B6FF3C" strokeWidth={figS * 0.14} strokeLinecap="round" opacity="0.85" />
            {/* 腿 */}
            <line x1={-figS * 0.18} y1={figS * 0.35} x2={-figS * 0.26} y2={figS * 1.35} stroke="#B6FF3C" strokeWidth={figS * 0.16} strokeLinecap="round" opacity="0.85" />
            <line x1={figS * 0.18} y1={figS * 0.35} x2={figS * 0.26} y2={figS * 1.35} stroke="#B6FF3C" strokeWidth={figS * 0.16} strokeLinecap="round" opacity="0.85" />
            {/* 腰线警示 */}
            <line x1={-figS * 0.34} y1={figS * 0.05} x2={figS * 0.34} y2={figS * 0.05} stroke="#FF7A2F" strokeWidth={figS * 0.08} strokeLinecap="round" opacity="0.9" />
          </g>
        </g>

        {/* 字幕底衬 */}
        <rect
          x={W * 0.06}
          y={capY - capSize * 1.15}
          width={Math.max(0, W * 0.88)}
          height={Math.max(0, capSize * 2.1)}
          fill="#0A0C0B"
          opacity={0.25 * capIn}
          rx={Math.max(0, capSize * 0.3)}
        />
        {/* 字幕 */}
        <text
          x={W * 0.5}
          y={capY}
          textAnchor="middle"
          dominantBaseline="middle"
          fontFamily={TOKENS.fontStack}
          fontWeight={600}
          fontSize={capSize}
          fill="#F2F5F8"
          opacity={capIn}
        >
          {capText}
        </text>

        {/* 章节标记 */}
        <g opacity={0.7}>
          <text
            x={W * 0.08}
            y={H * 0.075}
            fontFamily={TOKENS.fontStack}
            fontWeight={700}
            fontSize={short * 0.028}
            fill="#B6FF3C"
            letterSpacing={short * 0.004}
          >
            31 / 31
          </text>
          <line
            x1={W * 0.08}
            y1={H * 0.088}
            x2={W * 0.08 + short * 0.10}
            y2={H * 0.088}
            stroke="#FF7A2F"
            strokeWidth={2}
          />
        </g>
      </svg>
    </AbsoluteFill>
  );
};
const S31 = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <AbsoluteFill style={{ backgroundImage: `linear-gradient('#0A0C0B', '#0A0C0B')` }}>
      <Inner31 dur={dur} />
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
        <TransitionSeries.Sequence durationInFrames={122}>
          <S01 dur={122} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S02 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={135}>
          <S03 dur={135} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S04 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={105}>
          <S05 dur={105} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={165}>
          <S06 dur={165} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={120}>
          <S07 dur={120} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={154}>
          <S08 dur={154} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={133}>
          <S09 dur={133} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={153}>
          <S10 dur={153} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={165}>
          <S11 dur={165} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={135}>
          <S12 dur={135} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={120}>
          <S13 dur={120} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S14 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={193}>
          <S15 dur={193} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={136}>
          <S16 dur={136} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={135}>
          <S17 dur={135} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S18 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S19 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={165}>
          <S20 dur={165} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S21 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={120}>
          <S22 dur={120} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S23 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={165}>
          <S24 dur={165} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S25 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={150}>
          <S26 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={165}>
          <S27 dur={165} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={143}>
          <S28 dur={143} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition presentation={fade()} timing={linearTiming({ durationInFrames: 8 })} />
        <TransitionSeries.Sequence durationInFrames={150}>
          <S29 dur={150} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={135}>
          <S30 dur={135} />
        </TransitionSeries.Sequence>
        <TransitionSeries.Sequence durationInFrames={149}>
          <S31 dur={149} />
        </TransitionSeries.Sequence>
      </TransitionSeries>
    </Drift>
    <GlobalFX cuts={[122, 272, 407, 557, 662, 827, 947, 1101, 1234, 1387, 1552, 1687, 1807, 1957, 2150, 2286, 2421, 2571, 2721, 2886, 3036, 3156, 3306, 3471, 3621, 3771, 3936, 4075, 4221, 4356]} fx={['grain', 'vignette', 'scanline']} />
  </AbsoluteFill>
);

export default Shot;
