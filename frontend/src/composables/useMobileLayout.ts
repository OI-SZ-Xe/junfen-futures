/**
 * 文件路径: frontend/src/composables/useMobileLayout.ts
 * 用途: 移动端布局检测 —— 判断是否处于「窄屏（手机/窄窗口）」模式。
 *
 * ★★ 四个关键设计决定
 *
 *   1) **用 `matchMedia` 而不是监听 `resize`**
 *      `window.matchMedia('(max-width: 1023px)')` 的 `change` 事件只在
 *      **跨越断点时**才触发；而 `resize` 在手机上会因为地址栏收起/展开
 *      **每次滚动都触发**（高度变化），一次滚动能触发几十次回调。
 *      用 matchMedia 既省性能，语义也更准确（我们要的是「是否窄屏」，不是「尺寸变了」）。
 *
 *   2) **断点取 1024px，与 Tailwind 的 `lg` 一致**
 *      本项目三栏布局用的就是 `lg:` 前缀隐藏下单面板（`hidden lg:flex`）。
 *      若这里用别的值（如 768），会出现「1023px 时三栏塌了但面板还在」的不一致。
 *      **一个断点，一处定义** —— 改这里必须同步改 Home.vue / ChannelPlay.vue 的 class。
 *
 *   3) **SSR / 无 window 环境的安全兜底**
 *      代码在 `onMounted` 之外被调用时可能没有 window（构建期预渲染），
 *      因此初始值取 `false`（桌面）而不是抛错。
 *
 *   4) **模块级单例监听**
 *      多个组件同时用这个 composable 时，只注册**一个** matchMedia 监听，
 *      大家共享同一个响应式值。否则 5 个组件就是 5 个监听器。
 */

import { computed, onBeforeUnmount, ref, watch, type ComputedRef, type Ref } from 'vue'

/** 移动端断点（与 Tailwind lg 一致：< 1024px 视为窄屏） */
export const MOBILE_BREAKPOINT_PX = 1024

/** 媒体查询语句（一处定义，便于全局统一改） */
export const MOBILE_MEDIA_QUERY = `(max-width: ${MOBILE_BREAKPOINT_PX - 1}px)`

// ===========================================================================
// 模块级单例（见文件头说明 4）
// ===========================================================================
/** 是否窄屏（全局共享的响应式值） */
const isMobile = ref(false)

/** 已注册的清理函数集合（每个使用者持有一份） */
let listenerCount = 0
let mediaQueryList: MediaQueryList | null = null

/** matchMedia 的 change 处理器 */
function handleChange(event: MediaQueryListEvent): void {
  isMobile.value = event.matches
}

/** 注册监听（首个使用者触发） */
function register(): void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    // 无 matchMedia（极老浏览器 / 非浏览器环境）：保持桌面布局
    return
  }
  listenerCount += 1
  if (mediaQueryList) {
    /**
     * ★ 已注册时也要**重新同步一次**当前值。
     *
     * 为什么需要（不是多余的一行）：
     *   `isMobile` 只在两处更新：① 首次 register 的初始同步；② change 事件。
     *   若某次调用发生在“环境已变、但 change 事件没到达”的时机
     *   （测试里直接替换 matchMedia；或浏览器在挂载监听前就已完成首次评估），
     *   `isMobile` 会停在旧值 —— 而调用方（如 tour store 选步骤集）
     *   拿到的是错的变体，且**不报错**。
     *   重读 `.matches` 只是读一个布尔值，代价可忽略，却把这个漏洞堵住。
     */
    isMobile.value = mediaQueryList.matches
    return
  }

  mediaQueryList = window.matchMedia(MOBILE_MEDIA_QUERY)
  // 立即同步初始值：**必须做** ——
  //   若只在 change 时更新，页面首次加载在窄屏上会先渲染成桌面布局，
  //   然后要等用户改变窗口大小才切换（看起来像「布局坏了」）。
  isMobile.value = mediaQueryList.matches
  mediaQueryList.addEventListener('change', handleChange)
}

/** 注销监听（最后一个使用者离开时移除） */
function unregister(): void {
  if (!mediaQueryList) return
  listenerCount = Math.max(0, listenerCount - 1)
  if (listenerCount > 0) return

  mediaQueryList.removeEventListener('change', handleChange)
  mediaQueryList = null
}

// ===========================================================================
// 对外接口
// ===========================================================================
export interface UseMobileLayoutReturn {
  /** 是否窄屏（响应式） */
  isMobile: Ref<boolean>
  /**
   * 是否宽屏（响应式，等价于 !isMobile，便于模板里直接用）。
   *
   * ⚠️ 类型必须写 `ComputedRef<boolean>` 而不是 `WritableComputedRef` ——
   *    `computed(() => ...)` 返回的是只读的 ComputedRef，
   *    若接口声明成 WritableComputedRef 会报 TS2741（缺 [WritableComputedRefSymbol]）。
   */
  isDesktop: ComputedRef<boolean>
}

/**
 * 对外暴露的**模块级**窄屏状态（无生命周期副作用）。
 *
 * ★★ 为什么需要它（而不是只能通过 useMobileLayout() 拿）
 *   `useMobileLayout()` 内部会调 `onBeforeUnmount`（清理监听计数）——
 *   而它只能在**组件 setup 期间**调用。可 store（如 stores/tour.ts）
 *   需要根据窄屏与否选择不同步骤集，却不在组件上下文里，
 *   直接调 useMobileLayout() 会报「onBeforeUnmount is called when there is
 *   no active component instance」。
 *
 *   因此这里把同一份 ref 直接暴露出去，并配一个 `ensureMobileListener()`
 *   让调用方能在无组件上下文时也能把监听接上。
 *   ⚠️ 它**不是**第二个真源：就是下面那个 `isMobile`，只是换了访问方式。
 */
export const isMobileState: Ref<boolean> = isMobile

/**
 * 确保窄屏监听已注册（幂等，可在任意上下文调用）。
 *
 * ⚠️ 调用它会**增加** listenerCount 且不配套减少（见下面 register 的实现），
 *    因此：
 *      · 只应用于「应用级单例」的消费者（如 tour store），它们在应用生命周期内
 *        一直存在，本来就该让监听一直生效；
 *      · 不要在组件里调它 —— 组件请用 `useMobileLayout()`（它会在卸载时正确减计数）。
 *   若将来这里被大量调用，应改成「引用计数 + 上限」而不是简单自增。
 */
export function ensureMobileListener(): void {
  register()
}

/**
 * 检测是否处于移动端（窄屏）布局。
 *
 * 用法：
 * ```ts
 * const { isMobile, isDesktop } = useMobileLayout()
 * ```
 * @param onMobileChange 可选回调（跨越断点时触发，用于关闭抽屉等收尾动作）
 */
export function useMobileLayout(onMobileChange?: (isMobile: boolean) => void): UseMobileLayoutReturn {
  register()

  onBeforeUnmount(() => {
    unregister()
  })

  // 监听变化并在需要时回调（用于「切到桌面布局时关掉抽屉」这类收尾）
  if (onMobileChange) {
    // ★ 用 watch 的返回值作为停止函数（直接调 watch 即可，不需要自定义包装）：
    //   watch 返回 stop handle，注册到 onBeforeUnmount 后组件卸载时自动清理，
    //   不会因为多个组件共享 isMobile 而互相干扰。
    const stop = watch(isMobile, (value) => onMobileChange(value))
    onBeforeUnmount(stop)
  }

  return {
    isMobile,
    isDesktop: computed(() => !isMobile.value),
  }
}
