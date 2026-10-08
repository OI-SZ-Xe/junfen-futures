/**
 * 文件路径: frontend/src/stores/theme.ts
 * 用途: 主题 store —— 深色 / 浅色 / 跟随系统，三态循环切换。
 *
 * 设计来源: UI 文档 3.1 主题切换。
 *   切换按钮放在顶部导航右侧，点击循环：深色 → 浅色 → 跟随系统 → 深色。
 *
 * ★ 为什么同时操作 `data-theme` 与 `.dark` 两个开关
 *   · 本项目的 CSS 变量定义在 `:root[data-theme="dark|light"]`（UI 文档 3.2），
 *     Tailwind 的语义令牌（bg-primary / text-up …）都绑定到这些变量；
 *   · Element Plus 的暗色主题则认 `<html class="dark">`
 *     （它自带的 dark/css-vars.css 就挂在 .dark 下）。
 *   两者**必须同时设置**，否则会出现「自己的组件变深色了、Element Plus 还是亮色」
 *   这种半截主题 —— 这是 Element Plus + 自定义主题最常见的坑。
 *
 * ★ 本地存储的键与取值必须与 index.html 的内联防闪白脚本一致
 *   键：STORAGE_KEYS.THEME（'jf:theme'）；取值：'dark' | 'light' | 'system'。
 *   内联脚本不能 import（必须在首帧前同步执行），因此那边硬编码了一份，
 *   改这里时务必同步改 index.html。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { STORAGE_KEYS, getRaw, setRaw } from '@/utils/storage'

/** 主题模式（用户的选择） */
export type ThemeMode = 'dark' | 'light' | 'system'

/** 实际生效的主题（把 system 解析后的结果） */
export type ResolvedTheme = 'dark' | 'light'

const THEME_MODES: ThemeMode[] = ['dark', 'light', 'system']

/** 系统暗色偏好的媒体查询（跟随系统模式要监听它的变化） */
const DARK_QUERY = '(prefers-color-scheme: dark)'

export const useThemeStore = defineStore('theme', () => {
  // ---- state ----
  /**
   * 当前模式。
   *
   * 初值直接读 localStorage（而不是等 onMounted 再读）：
   * 组件的第一次渲染就要用对主题，晚一帧会闪一下。
   * index.html 的内联脚本已经提前写好 data-theme，这里是让 store 的状态与 DOM 对齐。
   */
  const mode = ref<ThemeMode>(readStoredMode())

  /** 系统当前是否偏好暗色 */
  const systemDark = ref(
    typeof window !== 'undefined' && window.matchMedia
      ? window.matchMedia(DARK_QUERY).matches
      : true,
  )

  /** 媒体查询监听器（要在 dispose 时移除，否则热更新会累积多个监听） */
  let mediaQuery: MediaQueryList | null = null

  // ---- getters ----
  /** 实际生效的主题（用于给图表传色板等场景） */
  const resolved = computed<ResolvedTheme>(() =>
    mode.value === 'system' ? (systemDark.value ? 'dark' : 'light') : mode.value,
  )

  const isDark = computed(() => resolved.value === 'dark')

  /** 按钮上的文案（UI 文档：点击后循环切换） */
  const modeLabel = computed(() => {
    if (mode.value === 'dark') return '深色'
    if (mode.value === 'light') return '浅色'
    return '跟随系统'
  })

  /** 下一个模式（供按钮 tooltip 提示「点击后切换到 X」） */
  const nextMode = computed<ThemeMode>(() => {
    const index = THEME_MODES.indexOf(mode.value)
    return THEME_MODES[(index + 1) % THEME_MODES.length]
  })

  // ---- actions ----
  /** 把主题写入 DOM（两个开关都要动，原因见文件头说明） */
  function applyToDom(theme: ResolvedTheme): void {
    const root = document.documentElement
    root.setAttribute('data-theme', theme)
    root.classList.toggle('dark', theme === 'dark')
    // 让浏览器把滚动条、表单控件等原生元素也切到对应配色
    root.style.colorScheme = theme
  }

  /** 设置模式并持久化 */
  function setMode(next: ThemeMode): void {
    mode.value = next
    // 用 setRaw 而不是 JSON.stringify：内联脚本按裸字符串读，两边格式必须一致
    setRaw(STORAGE_KEYS.THEME, next)
    applyToDom(resolved.value)
  }

  /** 循环切换：深色 → 浅色 → 跟随系统 → 深色 */
  function cycleMode(): ThemeMode {
    setMode(nextMode.value)
    return mode.value
  }

  /** 在「深色 / 浅色」之间直接切换（忽略 system），供快捷键与快捷按钮用 */
  function toggleDark(): void {
    setMode(isDark.value ? 'light' : 'dark')
  }

  /** 监听系统主题变化（跟随系统模式下才生效） */
  function watchSystem(): void {
    if (typeof window === 'undefined' || !window.matchMedia) return
    mediaQuery = window.matchMedia(DARK_QUERY)

    const handler = (event: MediaQueryListEvent) => {
      systemDark.value = event.matches
      if (mode.value === 'system') {
        // 只有跟随系统时才需要动 DOM；其它模式下系统变化不影响我们的配色
        applyToDom(resolved.value)
      }
    }

    // 兼容旧 Safari：addEventListener 在部分版本不存在，需回退到 addListener
    if (typeof mediaQuery.addEventListener === 'function') {
      mediaQuery.addEventListener('change', handler)
    } else {
      mediaQuery.addListener(handler)
    }
  }

  /**
   * 初始化：把当前模式应用到 DOM 并开始监听系统偏好。
   * 由 main.ts 在挂载前调用一次（保证首屏就是正确主题）。
   */
  function init(): void {
    applyToDom(resolved.value)
    watchSystem()
  }

  return {
    // state
    mode,
    systemDark,
    // getters
    resolved,
    isDark,
    modeLabel,
    nextMode,
    // actions
    init,
    setMode,
    cycleMode,
    toggleDark,
  }
})

/**
 * 从 localStorage 读取模式。
 *
 * 与 index.html 内联脚本保持同一套校验逻辑：非法值一律回落到 'dark'
 * （深色是本项目的默认主题）。这样即使存储被手改成 'darkk' 也不会白屏。
 */
function readStoredMode(): ThemeMode {
  const raw = getRaw(STORAGE_KEYS.THEME)
  if (raw && (THEME_MODES as string[]).includes(raw)) {
    return raw as ThemeMode
  }
  return 'dark'
}
