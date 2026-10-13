/**
 * 文件路径: frontend/tailwind.config.js
 * 用途: Tailwind 设计令牌 —— 深色金融终端配色、等宽数字字体、间距/圆角/阴影。
 *
 * 设计来源: 《UI/UX 设计文档》第 2 节「视觉规范」（深色主题为默认）。
 *
 * 三种颜色的用法约定（重要，避免用错）
 * ------------------------------------------------------------------
 *   1) 语义令牌（推荐）：bg-primary / text-secondary / text-up / border-line ...
 *      它们绑定到 CSS 变量，`data-theme` 一变就整体换肤，**不需要写 dark: 变体**。
 *      → 页面与组件一律优先用这一组。
 *   2) 固定色值（term-* 命名空间）：#0D1117 这类设计原色，不随主题变化。
 *      → 只用于「图表」与「必须写死」的场合（见下面第 3 点）。
 *   3) ECharts / Lightweight Charts **无法解析 CSS 变量**（它们把颜色画进 canvas，
 *      需要真实 hex 字符串）。因此图表的颜色必须取固定色值：
 *      TS 侧统一从 `@/utils/constants` 的 CHART_COLORS 取，那里与这里的 term-* 一一对应。
 *
 * ⚠️ 红线：不要在两个地方各写一份 hex。新增颜色时改这里 + constants.ts 两处，
 *    并在 constants.ts 的注释里同步说明（那是唯一被图表消费的地方）。
 */

/** @type {import('tailwindcss').Config} */
export default {
  // 主题切换由 <html data-theme="dark|light"> 驱动（见 assets/styles/global.css）。
  // 这里同时声明 dark 变体跟随 .dark 类：ThemeStore 会**同时**打上
  // data-theme 与 .dark —— 后者是 Element Plus 暗色主题的开关。
  // 一般情况下用语义令牌就够，不需要写 dark:xxx。
  darkMode: ['class', '.dark'],

  content: [
    './index.html',
    './src/**/*.{vue,js,ts,jsx,tsx}',
    // 组件库的样式类是运行时注入的，不需要扫 node_modules
    './src/**/*.md',
  ],

  theme: {
    extend: {
      /**
       * 断点（响应式布局用）。
       *
       * ★★ 为什么显式声明而不是用 Tailwind 默认值
       *   本项目只有一个断点需求：**< 1024px 视为手机**（三栏 → 底部 Tab + 抽屉）。
       *   而 Tailwind 默认的 `lg` 是 1024px（min-width），即 `lg:` 表示 ≥1024px。
       *   为了与 `useMobileLayout.ts` 的 `max-width: 1023px` 严格对齐，
       *   这里显式写出 `mobile` 作为 **max-width** 变体 ——
       *   Tailwind v3 默认**没有** max-* 变体，因此必须自己声明。
       *
       * ⚠️ 两边必须一致（改这里就改 useMobileLayout.ts 的 MOBILE_BREAKPOINT_PX）：
       *     `mobile:` = max-width 1023px   （手机）
       *     `lg:`     = min-width 1024px   （桌面，Tailwind 默认）
       *   两者互补且无缝隙、无重叠。
       */
      screens: {
        // 手机（max-width 变体）：`mobile:hidden` = 手机上隐藏
        mobile: { max: '1023px' },
        // 保留并明确 desktop（与 lg 等价，语义更清晰）
        desktop: '1024px',
      },

      colors: {
        // =================================================================
        // 1) 语义令牌 → CSS 变量（随主题切换）
        // =================================================================
        'bg-primary': 'var(--bg-primary)',
        'bg-secondary': 'var(--bg-secondary)',
        'bg-tertiary': 'var(--bg-tertiary)',
        border: 'var(--border)',

        'text-primary': 'var(--text-primary)',
        'text-secondary': 'var(--text-secondary)',
        'text-disabled': 'var(--text-disabled)',

        // 浮在**图表 canvas 上**的图例/浮层专用槽位（2026-10-13，docs/08 A225）。
        //
        // ★ 为什么不能复用 bg-secondary / border：它们是「页面面板」的色，
        //   参照物是 --bg-primary；而 K 线画布的底色是 CHART_COLORS 里的
        //   #0d1117 / #ffffff。实测复用后“盒子 vs 画布”只有 1.09:1 / 1.06:1
        //   → 功能正常但肉眼看不出（真实 bug）。
        //   单开槽位后：边框 vs 画布 4.12:1 / 4.55:1，底色下文字均 ≥4.5:1。
        'legend-bg': 'var(--color-legend-bg)',
        'legend-border': 'var(--color-legend-border)',

        // 涨红跌绿（中国市场习惯：红涨绿跌）
        //   深色: up #F85149 / down #3FB950
        //   浅色: up #CF222E / down #1A7F37
        //
        // ★ solid = **实心按钮底色**（白字写在其上）。
        //   为什么与 DEFAULT 分开：DEFAULT 那两个色是「深底上的文字色」，
        //   必须够亮；当底色用时白字对比度不足
        //   （实测 --color-down #3FB950 + 白字仅 2.54:1，连 3:1 都不到）。
        //   详见 src/assets/styles/global.css 里的对比度实测表与历史 bug 说明。
        up: {
          DEFAULT: 'var(--color-up)',
          solid: 'var(--color-up-solid)',
          bg: 'var(--color-up-bg)',
        },
        down: {
          DEFAULT: 'var(--color-down)',
          solid: 'var(--color-down-solid)',
          bg: 'var(--color-down-bg)',
        },

        accent: 'var(--color-accent)', // 按钮、链接、选中
        warning: 'var(--color-warning)', // 风险提示
        // danger 分两个槽位（同 up / up-solid 的道理）：
        //   danger       → 文字 / 边框 / 浅底（深底上要看得清）
        //   danger.solid → 实心按钮底（上面写白字）
        // 两者不可能用同一个值：深底上的文字要亮、白字底下的填充要暗。
        danger: {
          DEFAULT: 'var(--color-danger)',
          solid: 'var(--color-danger-solid)',
        },

        // =================================================================
        // 2) 固定色值（图表与硬编码场合用；命名空间 term-*）
        // =================================================================
        term: {
          // ---- 深色主题（默认）----
          'bg-0': '#0D1117', // 背景-主
          'bg-1': '#161B22', // 背景-次
          'bg-2': '#21262D', // 背景-三级
          line: '#30363D', // 边框
          text: '#E6EDF3', // 文字-主
          'text-dim': '#8B949E', // 文字-次
          'text-off': '#484F58', // 文字-禁用
          up: '#F85149', // 涨（红）
          'up-bg': '#3D1A1A', // 涨背景高亮
          down: '#3FB950', // 跌（绿）
          'down-bg': '#1A3D1A', // 跌背景高亮
          accent: '#58A6FF', // 强调（蓝）
          warn: '#D29922', // 警告（橙）
          danger: '#DA3633', // 危险（红）

          // ---- 浅色主题 ----
          'l-bg-0': '#FFFFFF',
          'l-bg-1': '#F6F8FA',
          'l-bg-2': '#EAEEF2',
          'l-line': '#D0D7DE',
          'l-text': '#1F2328',
          'l-text-dim': '#656D76',
          'l-text-off': '#8C959F',
          'l-up': '#CF222E',
          'l-down': '#1A7F37',
          'l-accent': '#0969DA',
          'l-warn': '#9A6700',
          'l-danger': '#CF222E',
        },

        // 允许写 `text-brand-red` 这类直白名字（少量地方比 up/down 更可读）
        'brand-red': '#F85149',
        'brand-green': '#3FB950',
      },

      fontFamily: {
        // 正文用 Inter（UI 文档 2.2）
        sans: [
          'Inter',
          '-apple-system',
          'BlinkMacSystemFont',
          '"Segoe UI"',
          '"PingFang SC"',
          '"Hiragino Sans GB"',
          '"Microsoft YaHei"',
          'sans-serif',
        ],
        // ★ 所有数字一律等宽：保证数字宽度一致，跳动时不会左右晃动（UI 文档 2.2 的「关键」）
        mono: [
          '"JetBrains Mono"',
          '"Roboto Mono"',
          'ui-monospace',
          'SFMono-Regular',
          'Menlo',
          'Consolas',
          '"Liberation Mono"',
          'monospace',
        ],
      },

      fontSize: {
        // UI 文档 2.2 的字号表，做成具名令牌便于统一（数字三档 + 表格数字）
        'title-lg': ['24px', { lineHeight: '1.3', fontWeight: '700' }],
        'title-md': ['18px', { lineHeight: '1.4', fontWeight: '600' }],
        'title-sm': ['14px', { lineHeight: '1.5', fontWeight: '600' }],
        body: ['14px', { lineHeight: '1.6', fontWeight: '400' }],
        caption: ['12px', { lineHeight: '1.5', fontWeight: '400' }],

        'num-lg': ['32px', { lineHeight: '1.15', fontWeight: '700' }],
        'num-md': ['20px', { lineHeight: '1.2', fontWeight: '600' }],
        'num-sm': ['14px', { lineHeight: '1.3', fontWeight: '500' }],
        'num-xs': ['13px', { lineHeight: '1.3', fontWeight: '500' }],
      },

      // UI 文档 2.4 圆角
      borderRadius: {
        btn: '6px',
        input: '6px',
        card: '8px',
        modal: '12px',
        tag: '4px',
      },

      /**
       * 触摸友好的最小尺寸（手机端）。
       *
       * ★ 44px 是 Apple HIG 与 Material Design 共同推荐的最小可点区域：
       *   低于它，手指很容易点偏（尤其在下单/平仓这种不能点错的场景）。
       *   本项目大部分按钮是 24~32px 高（桌面紧凑布局），
       *   因此在手机端**必须**用 `min-h-touch` / `min-w-touch` 抬高。
       */
      spacing: {
        touch: '44px',
      },

      /**
       * 手机端的导航高度（底部 Tab 栏）。
       * 单独命名是为了与「安全区域」配合：
       *   内容区底部 padding 需要等于这个高度 + safe-area-inset-bottom，
       *   否则最后一个列表项会被 Tab 栏盖住。
       */
      height: {
        'mobile-nav': '56px',
      },

      /**
       * 安全区域（刘海屏 / 虚拟 Home 指示条）。
       * 用法：`pb-safe` 给底部留出系统手势区。
       */
      padding: {
        safe: 'env(safe-area-inset-bottom, 0px)',
      },

      // UI 文档 2.5 阴影
      boxShadow: {
        low: '0 1px 3px rgba(0,0,0,0.12)',
        mid: '0 4px 12px rgba(0,0,0,0.15)',
        high: '0 8px 24px rgba(0,0,0,0.2)',
        ultra: '0 16px 48px rgba(0,0,0,0.3)',
      },

      // UI 文档 2.3 间距系统（4px 基准）—— Tailwind 默认就是 4px 基准，
      // 这里把文档里的具名档位显式化，避免写数字时对不上文档
      spacing: {
        xs: '4px',
        sm: '8px',
        md: '12px',
        lg: '16px',
        xl: '24px',
        '2xl': '32px',
        '3xl': '48px',
      },

      // 关键尺寸（UI 文档 6.1）
      width: {
        'market-list': '240px', // 行情列表宽度
        'order-panel': '320px', // 下单面板宽度
        sidebar: '200px', // 左侧导航侧栏宽度（收起时为 w-12 = 48px）
      },
      height: {
        'app-header': '56px', // 顶部导航高度
        'app-footer': '32px', // 底部免责声明高度
      },

      // 数字跳动（UI 文档 8.1）：涨跌时一闪而过的高亮
      keyframes: {
        'flash-up': {
          '0%': { backgroundColor: 'rgba(248,81,73,0.35)' },
          '100%': { backgroundColor: 'transparent' },
        },
        'flash-down': {
          '0%': { backgroundColor: 'rgba(63,185,80,0.35)' },
          '100%': { backgroundColor: 'transparent' },
        },
        // 新闻滚动条
        'ticker-scroll': {
          '0%': { transform: 'translateX(0)' },
          '100%': { transform: 'translateX(-50%)' },
        },
        // 强平弹窗震动（UI 文档 8.3）
        shake: {
          '0%,100%': { transform: 'translateX(0)' },
          '20%': { transform: 'translateX(-6px)' },
          '40%': { transform: 'translateX(6px)' },
          '60%': { transform: 'translateX(-4px)' },
          '80%': { transform: 'translateX(4px)' },
        },
      },
      animation: {
        'flash-up': 'flash-up 500ms ease-out',
        'flash-down': 'flash-down 500ms ease-out',
        'ticker-scroll': 'ticker-scroll 40s linear infinite',
        shake: 'shake 400ms ease-in-out',
      },

      transitionDuration: {
        theme: '200ms', // UI 文档 3.1：主题切换 200ms 过渡
      },
    },
  },

  // 涨跌色会被「拼接」使用（如 `text-${dir}`），静态扫描可能漏掉。
  // 这里把关键的几个写进 safelist，保证样式一定存在。
  safelist: [
    'text-up',
    'text-down',
    'bg-up',
    'bg-down',
    'bg-up-bg',
    'bg-down-bg',
    'border-up',
    'border-down',
    'font-mono',
  ],

  plugins: [],
}
