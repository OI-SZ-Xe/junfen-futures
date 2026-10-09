/**
 * 文件路径: frontend/src/stores/signal.ts
 * 用途: 信号新闻的**唯一消费者与队列** —— 决定每条新闻是 Toast 还是全屏弹窗。
 *
 * 为什么要有这个 store（而不是各组件自己 watch）
 * ------------------------------------------------------------------
 *   `news` 消息有两个来源：全局 `/ws/game` 与频道 `/ws/channel/{id}`。
 *   若两处各自展示、或让弹窗组件与 toast 组件都去 watch 同一个数组，
 *   就会出现两种情况（本项目都踩过）：
 *     · 同一条消息弹两次（两个消费者都消费了它）；
 *     · 谁先注册谁先消费，另一个永远看不到 —— 时序依赖组件挂载顺序，
 *       调换 App.vue 里两行标签就静默失效（见 docs/08 的 F11）。
 *   因此沿用成就系统的做法：**只有这里消费，UI 只读队列**。
 *
 * 分级映射（用户确认的表）
 * ------------------------------------------------------------------
 *   小测        → Toast 3 秒
 *   月考        → Toast 4 秒 + 轻震
 *   期末/适应性 → 全屏弹窗（手动关闭）
 *   黑天鹅      → 全屏弹窗 + 红闪 + 震动（手动关闭）
 *   导演公告    → 全屏弹窗（手动关闭）
 *   插针        → 全屏弹窗（导演手动大幅干预，必须让玩家看到）
 *   分红到账    → Toast 3 秒
 *   强平        → 不走本 store（有独立的强平弹窗）
 *
 * ★ 未知事件类型 → Toast（不是弹窗），并在开发期打警告
 *   理由：全屏弹窗是「抢占整个屏幕」，需求把它**点名**留给期末/适应性/黑天鹅/公告；
 *   其余一律给默认的 Toast。未知类型仍然**可见**（只是不抢屏），
 *   同时 DEV 下 console.warn 提醒开发者去补映射 ——
 *   把「漏配」变成一条看得见的警告，而不是静默降级。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import type { WsNewsData } from '@/types/ws'
import { nowMs } from '@/utils/format'

/** 呈现方式 */
export type SignalLevel = 'toast' | 'modal'

/**
 * 受影响的品种（**含各自的方向**）。
 *
 * ★ 为什么不只存代码字符串：
 *   一次事件里各品种方向**可能不同**（引擎按品种分别给方向）。
 *   若只存代码、只留一个公共 direction，弹窗就只能全部画成同一个颜色——
 *   那就是给玩家看了错的方向（比不显示更糟，且不会报错）。
 */
export interface SignalSymbol {
  code: string
  direction: 'up' | 'down' | 'neutral' | null
}

/** 一条信号通知 */
export interface SignalNotice {
  /** 本地自增 id（列表 key 与关闭时用） */
  id: number
  level: SignalLevel
  /** 后端事件类型（用于合并与标题映射） */
  eventType: string
  /** 标题（如「期末考出分」） */
  title: string
  /** 正文（后端生成的新闻文案） */
  content: string
  /** 受影响的品种（同一事件的 1~3 条新闻会合并到这里，各自带方向） */
  symbols: SignalSymbol[]
  /** 方向（同一事件内取首次出现的；不同品种方向可能不同，故只作参考色） */
  direction: 'up' | 'down' | 'neutral' | null
  /** 事件幅度（%）。来自 `event` 消息，取不到时为 null —— **不编造** */
  magnitude: number | null
  /** 收到时间（本地毫秒） */
  receivedAt: number
  /** Toast 停留时长（modal 忽略此字段） */
  durationMs: number
  /** 是否轻震（月考 / 黑天鹅） */
  shake: boolean
  /** 是否红闪（黑天鹅） */
  flash: boolean
}

/** 每个事件最多生成的新闻条数（后端 NEWS_COUNT_RANGE = (1, 3)） */
const MAX_ITEMS_PER_EVENT = 3

/** 同一事件的多条新闻在这个窗口内会被合并成一条通知 */
const MERGE_WINDOW_MS = 3000

/** Toast 同时最多显示几条（多了会盖住交易区） */
const MAX_TOASTS = 3

/** 事件类型 → 呈现方式与时长的映射表 */
interface SignalSpec {
  level: SignalLevel
  durationMs: number
  shake: boolean
  flash: boolean
  /** 中文标题 */
  title: string
}

const SIGNAL_SPECS: Record<string, SignalSpec> = {
  quiz: { level: 'toast', durationMs: 3000, shake: false, flash: false, title: '小测结束' },
  monthly: { level: 'toast', durationMs: 4000, shake: true, flash: false, title: '月考出分' },
  final: { level: 'modal', durationMs: 0, shake: false, flash: false, title: '期末考出分' },
  adaptive: {
    level: 'modal',
    durationMs: 0,
    shake: false,
    flash: false,
    title: '适应性考试出分',
  },
  black_swan: { level: 'modal', durationMs: 0, shake: true, flash: true, title: '黑天鹅事件' },
  pin: { level: 'modal', durationMs: 0, shake: false, flash: false, title: '行情剧烈波动' },
  announcement: { level: 'modal', durationMs: 0, shake: false, flash: false, title: '导演公告' },
  dividend: { level: 'toast', durationMs: 3000, shake: false, flash: false, title: '分红到账' },
  /**
   * 分红分摊（**只被扣钱、没拿到分红**的浮亏者）。
   *
   * ★ 为什么必须与 `dividend` 分开（A118）：
   *   若这类玩家也收到标题写着「分红到账」的 Toast，而金额是**负的**，
   *   那是自相矛盾的提示 —— 他会以为系统出 bug 了。
   *   后端相应地也会把 `event_type` 改成 `dividend_deducted`（净额为负时）。
   */
  dividend_deducted: {
    level: 'toast',
    durationMs: 3000,
    shake: false,
    flash: false,
    title: '分红分摊',
  },
}

/** 未知类型的默认规格（Toast：可见但不抢屏，见文件头说明） */
const DEFAULT_SPEC: SignalSpec = {
  level: 'toast',
  durationMs: 4000,
  shake: false,
  flash: false,
  title: '市场快讯',
}

/** 出现过但没配映射的事件类型（只在 DEV 提醒一次，避免刷屏） */
const warnedUnknownTypes = new Set<string>()

export const useSignalStore = defineStore('signal', () => {
  // =========================================================================
  // state
  // =========================================================================
  /** Toast 队列（可同时存在几条） */
  const toasts = ref<SignalNotice[]>([])

  /**
   * 全屏弹窗队列。
   *
   * ★ 为什么是**队列**而不是单个：期末与黑天鹅可能几乎同时触发
   *   （事件有冲突裁决，但跨 tick 连续触发是可能的）。
   *   若只存一个，后到的那条会覆盖先到的 —— 而它已经"被消费"过了，
   *   玩家永远看不到，且没有任何报错。
   */
  const modalQueue = ref<SignalNotice[]>([])

  let seq = 0

  // =========================================================================
  // getters
  // =========================================================================
  /** 当前展示的弹窗（队列头） */
  const currentModal = computed<SignalNotice | null>(() => modalQueue.value[0] ?? null)

  /** 是否有弹窗打开（供其它组件让位，如新手引导） */
  const hasModal = computed(() => modalQueue.value.length > 0)

  /** 弹窗排队条数（UI 可提示「还有 N 条」） */
  const pendingModalCount = computed(() => Math.max(0, modalQueue.value.length - 1))

  // =========================================================================
  // 内部
  // =========================================================================
  /** 取规格；未知类型在 DEV 下警告一次 */
  function specOf(eventType: string): SignalSpec {
    const spec = SIGNAL_SPECS[eventType]
    if (spec) return spec

    if (import.meta.env.DEV && !warnedUnknownTypes.has(eventType)) {
      warnedUnknownTypes.add(eventType)
      // eslint-disable-next-line no-console
      console.warn(
        `[signal] 未配置呈现方式的事件类型：${eventType}，已按默认 Toast 处理。` +
          `若要改成全屏弹窗，请在 stores/signal.ts 的 SIGNAL_SPECS 里补一条。`,
      )
    }
    return DEFAULT_SPEC
  }

  /** 往队列里塞一条（Toast 与 modal 分开） */
  function enqueue(notice: SignalNotice): void {
    if (notice.level === 'toast') {
      toasts.value = [...toasts.value, notice].slice(-MAX_TOASTS)
      return
    }
    modalQueue.value = [...modalQueue.value, notice]
  }

  /**
   * 尝试把一条新闻**合并**进已有的同类通知。
   *
   * ★★★ 为什么必须合并：
   *   后端一次事件会生成 **1~3 条**新闻（`NEWS_COUNT_RANGE`），
   *   且 `broadcast_news` 是**逐条推送**的。
   *   若不合并，一次「期末」会让玩家连看 2~3 个全屏弹窗 ——
   *   每个都写着同一件事，只是品种不同。
   *   合并后一个弹窗列出全部受影响品种，这才符合"一件事通知一次"。
   *
   * @return 是否合并成功（false 表示需要新建一条）
   */
  function tryMerge(data: WsNewsData, spec: SignalSpec, magnitude: number | null): boolean {
    const target =
      spec.level === 'modal' ? modalQueue.value[modalQueue.value.length - 1] : toasts.value[toasts.value.length - 1]

    if (!target) return false
    // 只合并「同一事件类型」且「刚刚收到」的
    if (target.eventType !== (data.event_type ?? '')) return false
    if (nowMs() - target.receivedAt > MERGE_WINDOW_MS) return false
    // 已经合并到上限就不再合并（多出来的当作新事件处理，宁可多弹一次也不丢信息）
    if (target.symbols.length >= MAX_ITEMS_PER_EVENT) return false

    const symbol = data.symbol ?? null
    const direction = normalizeDirection(data.direction)
    // 按品种去重（同一事件的多条新闻可能重复提到同一个品种），
    // 同时**各自保留方向** —— 合并时不能把方向抹平成同一个值。
    const symbols =
      symbol && !target.symbols.some((item) => item.code === symbol)
        ? [...target.symbols, { code: symbol, direction }]
        : target.symbols

    const merged: SignalNotice = {
      ...target,
      // 正文按换行拼接：一个弹窗里能看到全部相关文案
      content: target.content.includes(data.content) ? target.content : `${target.content}\n${data.content}`,
      symbols,
      magnitude: target.magnitude ?? magnitude,
    }

    if (spec.level === 'modal') {
      modalQueue.value = [...modalQueue.value.slice(0, -1), merged]
    } else {
      toasts.value = [...toasts.value.slice(0, -1), merged]
    }
    return true
  }

  /** 后端方向字符串 → 联合类型（未知一律 neutral，不做猜测） */
  function normalizeDirection(value?: string | null): 'up' | 'down' | 'neutral' | null {
    if (value === 'up' || value === 'down' || value === 'neutral') return value
    return null
  }

  // =========================================================================
  // actions
  // =========================================================================
  /**
   * 处理一条 **signal 类** 新闻（flavor 类由滚动条自己处理，不要调这里）。
   *
   * @param data      后端 news 载荷
   * @param magnitude 事件幅度（%）；由调用方从 game store 的 activeEvent 取，
   *                  取不到就传 null —— **不要猜**，编号错了不如不显示
   */
  function pushSignalNews(data: WsNewsData, magnitude: number | null = null): void {
    const eventType = data.event_type ?? ''
    // 公告没有 event_type，统一按 announcement 处理（弹窗）
    const spec = specOf(eventType)

    if (tryMerge(data, spec, magnitude)) return

    seq += 1
    enqueue({
      id: seq,
      level: spec.level,
      eventType,
      title: spec.title,
      content: data.content,
      symbols: data.symbol ? [{ code: data.symbol, direction: normalizeDirection(data.direction) }] : [],
      direction: normalizeDirection(data.direction),
      magnitude,
      receivedAt: nowMs(),
      durationMs: spec.durationMs,
      shake: spec.shake,
      flash: spec.flash,
    })
  }

  /**
   * 处理导演公告（`announcement` 消息，载荷只有 content）。
   *
   * ★ 为什么公告走**弹窗**而不是滚动条：
   *   公告是导演**主动要对所有人说的话**（"这轮要搞事了"），
   *   滚过去没看见就等于没说。这与"氛围新闻滚过去就行"是不同的意图。
   */
  function pushAnnouncement(content: string): void {
    const spec = SIGNAL_SPECS.announcement
    const last = modalQueue.value[modalQueue.value.length - 1]
    // 公告不做内容合并（每条都是独立的意图），但同一秒内的重复推送要挡掉
    if (last && last.eventType === 'announcement' && last.content === content && nowMs() - last.receivedAt < 1000) {
      return
    }

    seq += 1
    enqueue({
      id: seq,
      level: 'modal',
      eventType: 'announcement',
      title: spec.title,
      content,
      symbols: [],
      direction: null,
      magnitude: null,
      receivedAt: nowMs(),
      durationMs: 0,
      shake: false,
      flash: false,
    })
  }

  /** 关闭一个 Toast（组件倒计时结束或玩家点关闭） */
  function dismissToast(id: number): void {
    toasts.value = toasts.value.filter((item) => item.id !== id)
  }

  /** 关闭当前弹窗（点「知道了」），队列里还有则自动显示下一条 */
  function dismissModal(): void {
    modalQueue.value = modalQueue.value.slice(1)
  }

  /** 清空（切换账号 / 登出时调用，避免上一个人的事件弹给下一个人） */
  function reset(): void {
    toasts.value = []
    modalQueue.value = []
  }

  return {
    // state
    toasts,
    modalQueue,
    // getters
    currentModal,
    hasModal,
    pendingModalCount,
    // actions
    pushSignalNews,
    pushAnnouncement,
    dismissToast,
    dismissModal,
    reset,
  }
})
