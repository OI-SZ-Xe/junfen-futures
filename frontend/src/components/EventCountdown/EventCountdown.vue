<!--
  文件路径: frontend/src/components/EventCountdown/EventCountdown.vue
  用途: 显示 4 种「按间隔触发」事件的下一次触发倒计时（小测 / 月考 / 期末 / 适应性）。

  为什么需要它
  ------------------------------------------------------------------
    事件是随机的（方向 50/50），玩家事先只知道**大概什么时候会来**。
    不给倒计时，玩家就完全是被动的：刚加满仓就被月考砸一下，只能说“运气不好”。
    给了倒计时，玩家能做最后一次决策（减仓 / 加保），这是**可玩性**而不是外挂 ——
    真实考试也提前公布时间表。

  三条硬性约束（都是玩法层面的，不是实现细节）
  ------------------------------------------------------------------
    1) **黑天鹅不显示**。它是“每 600s 掷 1% 骰子”，一旦给出倒计时，
       一个靠突袭制造戏剧效果的随机事件就变成了可计算的开奖时间。
       后端 `SCHEDULE_EVENT_TYPES` 也不把它列进去（数据层面就取不到）。
    2) **Mode C 不渲染**。Mode C 的事件由导演全手动触发，没有“下一次”可言，
       显示倒计时只会显示一个永远不动（或永远过期）的数字。
    3) **没有数据就不渲染**（`schedule === null`）。
       绝不退化成“4 个 00:00” —— 那会把“不知道”展示成“马上要来了”。

  第四条（tooltip，docs/08 A288~A290）
  ------------------------------------------------------------------
     悬停条目显示「每 X 分钟一次 · 影响 Y 个品种」。
     · X 优先用**运行时反推**的观测值，没有观测时用静态表（开机即可用）；
     · **不显示「上次触发于 X:XX 前」** —— 那需要后端新增 `last_fire_at`，
       本轮约定是零后端改动。
     · 黑天鹅同样没有 tooltip（没那一项，自然也没标题）。
     ★ 这里刻意**引入了一个非零成本的东西**（观测反推）而不是写死数字：
       写死的数字在运维改了 `QUIZ_INTERVAL_S` 后会**静默说错话**（S5/S8）。
       静态表只做兑底，并在 `test-event-countdown.ts` 的 I 段里与后端源码逐项比对。

  为什么不在这里自己建连接 / 自己拉接口
  ------------------------------------------------------------------
    后端规定「同一用户在同一频道只保留一条连接」。本组件若自己开 WS，
    就会与 stores/game 的 /ws/game 互相以 4009 踢掉（见 game store 文件头）。
    因此它**只吃 props**：数据来自 market store（由 game store 转发 WS、
    由 refreshSchedule 走 REST 兜底）。

  每秒刷新为什么用 setInterval 而不是靠 tick
  ------------------------------------------------------------------
    tick 是 500ms 一帧，靠它刷新也能动；但频道页 / 断线时 tick 会停，
    倒计时就会一起停住（而它本来是用来“告诉你还有多久”的，停住就是错的）。
    这里用本地 1 秒定时器现算 `目标时刻 − Date.now()`，不依赖网络，
    也不需要本地递减一个计数（递减会漂）。
    ⚠️ 定时器必须在卸载时清掉，否则每次进出页面都会多一个 interval。
-->

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

/** 倒计时事件（顺序 = 展示顺序） */
interface CountdownEvent {
  /** 后端事件类型（schedule 的键名） */
  key: string
  /** 展示名 */
  label: string
}

/**
 * 4 个事件的定义。
 *
 * ⚠️ 键名必须与后端 `SCHEDULE_EVENT_TYPES` 逐字一致：
 *    后端 `event_type` 是 "quiz" / "monthly" / "final" / "adaptive"
 *    （黑天鹅刻意不在其中）。
 */
const EVENTS: CountdownEvent[] = [
  { key: 'quiz', label: '小测' },
  { key: 'monthly', label: '月考' },
  { key: 'final', label: '期末' },
  { key: 'adaptive', label: '适应' },
]

/** 进入「橙色」的阈值：剩余 ≤ 30 秒 */
const WARN_MS = 30_000
/** 进入「红色 + 闪烁」的阈值：剩余 ≤ 10 秒 */
const DANGER_MS = 10_000

/**
 * tooltip 元信息：频率 + 影响范围（`每 X 分钟一次 · 影响 Y 个品种`）。
 *
 * ★★ 数字来源（不能凭印象写，写错比不写更糟）
 *   · `intervalMinutes` = `backend/.../events.py` 的 `EVENT_INTERVALS_S`
 *     经「对齐到 60s 检查节拍」后的分钟数（docs/08 **A287**）：
 *        quiz 150s → ceil(150/60)*60 = **180s = 3 分钟**
 *        monthly 450s → ceil(450/60)*60 = **480s = 8 分钟**
 *        final 900s → 900s = 15 分钟（整除，无差异）
 *        adaptive 1800s → 1800s = 30 分钟（整除，无差异）
 *     ⚠️ 必须是**对齐后**的值：与顶部倒计时显示的节拍、帮助页「考试事件」章的频率列
 *        三处**必须一致**（docs/08 **A289**）。任意一处不一致 = S8 口径分裂。
 *   · `scopeText` = `events.py` 的 `event_symbol_count()` 规则：
 *        quiz 1~2 / monthly 2~4 / final、adaptive = 池子全量（当前 11 个品种）
 *     写“品种”而不写“科”：事件池里含 3 个班级品种，说“科”会误导玩家以为不砸班级仓。
 *
 * ★★ 为什么不从 `@/utils/constants` 导入
 *   那个文件为了品种兜底表而 import 了 `@/api/symbol`（→ axios）。
 *   本组件是被 `run-test-event-countdown.mjs` 以「零替身」方式单测的，
 *   一旦要联网就会报 `Dynamic require of "util" is not supported`，
 *   而给 runner 加替身会弄脏它“替身越少越不假绿”的约定（docs/09 S20/S24）。
 *   → 宁可这四行写在组件里（它本来就带 EVENTS 表与两个阈值）。
 *
 * ★ 本表是**静态兑底**（开机即可用）；运行时还会从 `schedule` 的跳变反推实际间隔，
 *   观测值优先（见下方 `observedIntervalMs`）——这样运维改了配置也不用改代码。
 *
 * ⚠️ 刻意**没有 black_swan**：它是「每 600s 掷 1% 骰子 + 3600s 冷却」，
 *    不存在「每 X 分钟一次」（docs/08 **A288**）。
 */
const SCHEDULE_EVENT_META: Record<string, { intervalMinutes: number; scopeText: string }> = {
  quiz: { intervalMinutes: 3, scopeText: '影响 1~2 个品种' },
  monthly: { intervalMinutes: 8, scopeText: '影响 2~4 个品种' },
  final: { intervalMinutes: 15, scopeText: '影响全部 11 个品种' },
  adaptive: { intervalMinutes: 30, scopeText: '影响全部 11 个品种' },
}

const props = withDefaults(
  defineProps<{
    /** 事件类型 → 下一次触发时刻（epoch 毫秒）；null = 没有数据（不渲染） */
    schedule: Record<string, number> | null
    /**
     * 频道模式。传 'C' 时不渲染（导演手动触发，倒计时无意义）。
     * Mode A 可省略（默认 'A'）。
     */
    channelMode?: 'A' | 'B' | 'C'
  }>(),
  {
    channelMode: 'A',
  },
)

// ===========================================================================
// 本地时钟
// ===========================================================================
/**
 * 当前时间（毫秒）。每秒自增一次以驱动重算。
 *
 * ★ 为什么用一个 ref 存 `Date.now()` 而不是直接读 `Date.now()`：
 *   Vue 的 computed 只会在**依赖变化**时重算，而 `Date.now()` 不是响应式的 ——
 *   直接读它，倒计时会定在第一帧不动（这是一个非常常见的错觉型 bug）。
 */
const nowMs = ref(Date.now())

let timer: ReturnType<typeof setInterval> | null = null

onMounted(() => {
  // 先立刻对齐一次（避免挂载瞬间用的是 script 执行时刻的旧值）
  nowMs.value = Date.now()
  timer = setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
})

onBeforeUnmount(() => {
  // ⚠️ 必须清：否则每次进出页面都留一个 interval，页面切来切去会积一堆
  //    （表现为越来越卡，而且 Vue 已经卸载了还在改 ref）
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
})

// ===========================================================================
// 渲染判定
// ===========================================================================
/**
 * 是否整体隐藏。
 *
 * 三个条件中**任意一个**成立就不渲染：
 *   · Mode C：没有自动事件
 *   · schedule 为 null / 不是对象：没有数据
 *   · 一个可用时间戳都没有：等同于没有数据
 */
const hidden = computed(() => {
  if (props.channelMode === 'C') return true
  const table = props.schedule
  if (!table || typeof table !== 'object') return true
  return !EVENTS.some((item) => typeof table[item.key] === 'number')
})

/** 已经过去但服务端还没推下一条 → 显示这个（而不是一个乱跳的负数） */
const PENDING_TEXT = '即将触发'

function pad2(value: number): string {
  return value < 10 ? `0${value}` : String(value)
}

/**
 * 把剩余毫秒格式化成 `MM:SS`（超过 1 小时用 `H:MM:SS`）。
 *
 * ★ 用 `Math.ceil` 而不是 `Math.floor`：
 *   剩余 900ms 时显示 "00:01" 更符合直觉（"还有 1 秒"）；
 *   用 floor 会显示 "00:00"，而 00:00 在本组件里表示“即将触发”，语义冲突。
 * ★ 剩余 ≤ 0 → "即将触发"（对应后端“已到点但这一轮检查还没跑到”的窗口）。
 */
function formatRemaining(ms: number | null): string {
  if (ms === null) return '—'
  if (ms <= 0) return PENDING_TEXT
  const totalSeconds = Math.ceil(ms / 1000)
  const hours = Math.floor(totalSeconds / 3600)
  const minutes = Math.floor((totalSeconds % 3600) / 60)
  const seconds = totalSeconds % 60
  if (hours > 0) {
    return `${hours}:${pad2(minutes)}:${pad2(seconds)}`
  }
  return `${pad2(minutes)}:${pad2(seconds)}`
}

/**
 * 单个事件的「剩余毫秒 + 强调等级」。
 *
 * 等级（level）与视觉的对应关系集中在一处，测试也断言这个字段
 * （比断言 class 字符串更稳：class 可以改，语义不该变）：
 *   · 'danger'  剩余 ≤ 10 秒 或 已到点 → 红色 + 闪烁
 *   · 'warn'    剩余 ≤ 30 秒            → 橙色
 *   · 'normal'  其余                     → 次要文字色
 *   · 'none'    该事件没有数据            → 不渲染这一项
 */
interface CountdownItem {
  key: string
  label: string
  text: string
  level: 'normal' | 'warn' | 'danger'
  remaining: number
}

const items = computed<CountdownItem[]>(() => {
  const table = props.schedule
  if (!table) return []
  const current = nowMs.value
  const out: CountdownItem[] = []
  for (const event of EVENTS) {
    const at = table[event.key]
    if (typeof at !== 'number' || !Number.isFinite(at)) continue
    const remaining = at - current
    let level: CountdownItem['level'] = 'normal'
    if (remaining <= DANGER_MS) {
      level = 'danger'
    } else if (remaining <= WARN_MS) {
      level = 'warn'
    }
    out.push({
      key: event.key,
      label: event.label,
      text: formatRemaining(remaining),
      level,
      remaining,
    })
  }
  return out
})

/** 等级 → class（颜色令牌全部是项目已有的；深浅色主题由令牌自己切换） */
function levelClass(level: CountdownItem['level']): string {
  switch (level) {
    case 'danger':
      // 红色 + 闪烁：最后 10 秒值得一眼抓住
      return 'text-danger animate-pulse'
    case 'warn':
      return 'text-warning'
    default:
      return 'text-text-secondary'
  }
}

// ===========================================================================
// tooltip：「每 X 分钟一次 · 影响 Y 个品种」（docs/08 A288~A290）
// ===========================================================================
/**
 * 运行时反推出的「实际间隔」（毫秒），键 = 事件类型。
 *
 * ★★ 为什么要反推，而不是只靠 constants 里的静态值
 *   `SCHEDULE_EVENT_META` 的 3/8/15/30 分钟是从后端配置**拄**过来的，
 *   若有人改了 `QUIZ_INTERVAL_S=300`，静态值就变成谎言（而**不会报错**——
 *   正是 docs/09 **S5 / S8** 那一类：配置改了、展示层没跟上）。
 *
 * ★★ 反推的数学依据（不用改后端、不需要 `last_fire_at`）
 *   后端 `_next_fire_at` 返回 `last_fire + ceil(interval/beat)*beat`。
 *   事件触发那一刻，`schedule_update` 推来新的时刻表，于是：
 *
 *       旧值 = 本次触发时刻 T
 *       新值 = T + 对齐后的间隔
 *       ⇒ 新值 − 旧值 = **对齐后的间隔**（与网络延迟无关，是精确的）
 *
 *   注意：**不能用「新值 − 当前时间」** —— 那会把网络延迟 / 定时器抖动算进去，
 *   而且刚进页面的那次 REST 快照里它是「剩余时间」，拿来当频率就是错的（S13 同类）。
 *
 * ★ 三重过滤（缺一不可）
 *   ① 归一在 [1 分钟, 12 小时] 内；
 *   ② **必须是整分钟**（`_next_fire_at` 的结果总是 beat=60s 的整数倍）——
 *      这一条同时把「任务迟到导致的差值」挡在外面（迟到→差值不是整分钟→丢弃）；
 *   ③ 正数（时间往后的方向）。
 */
const observedIntervalMs = ref<Record<string, number>>({})

/** 可接受的观测区间下界（1 分钟） */
const MIN_OBSERVED_MS = 60_000
/** 可接受的观测区间上界（12 小时） */
const MAX_OBSERVED_MS = 12 * 60 * 60 * 1000

watch(
  () => props.schedule,
  (next, prev) => {
    // 首次拿到数据（或换了数据源）时没有「上一次」，无法做差 → 不动
    if (!next || !prev) return
    const observed: Record<string, number> = { ...observedIntervalMs.value }
    let changed = false
    for (const event of EVENTS) {
      const after = next[event.key]
      const before = prev[event.key]
      if (typeof after !== 'number' || typeof before !== 'number') continue
      const delta = after - before
      // 过滤①②③：见上方说明
      if (delta < MIN_OBSERVED_MS || delta > MAX_OBSERVED_MS) continue
      if (delta % MIN_OBSERVED_MS !== 0) continue
      if (observed[event.key] !== delta) {
        observed[event.key] = delta
        changed = true
      }
    }
    // 没有真变化就不换引用（与 store 里 setSchedule 的浅比较同一条理由）
    if (changed) observedIntervalMs.value = observed
  },
)

/**
 * 单个条目的 tooltip 文本：`每 X 分钟一次 · 影响 Y 个品种`。
 *
 * ★ 优先用**观测值**（自我纠正），没有观测时用静态值（开机即可用）。
 * ★ 不包含「上次触发于 X:XX 前」——那需要后端新增 `last_fire_at`，
 *   而本轮约定是**零后端改动**。
 */
function tooltipFor(item: CountdownItem): string {
  const meta = SCHEDULE_EVENT_META[item.key]
  if (!meta) return item.label
  const observed = observedIntervalMs.value[item.key]
  const minutes = observed ? Math.round(observed / MIN_OBSERVED_MS) : meta.intervalMinutes
  return `每 ${minutes} 分钟一次 · ${meta.scopeText}`
}
</script>

<template>
  <!--
    v-if 而不是 CSS 隐藏：隐藏时不该有任何 DOM。
    ★ flex-wrap：375px 宽下 4 项会换行，而不是挤出容器
      （需求里明确要求“允许换行，不溢出”）。
    ★ shrink-0 由**组件自己**负责：它是一个“贴着页面顶部的窄条”，
      放在父层 flex 列里被压扁就什么也看不到。写在组件里后，
      调用方不用记得加（Home.vue / ChannelPlay.vue 都不再传 class）。
  -->
  <div
    v-if="!hidden && items.length > 0"
    class="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-0.5 border-b border-border bg-bg-secondary px-3 py-1 text-[11px] leading-4"
    data-testid="event-countdown"
    title="下一次事件的大致时间（黑天鹅不提示）"
  >
    <span class="shrink-0 text-text-secondary" aria-hidden="true">⏰</span>
    <span
      v-for="item in items"
      :key="item.key"
      class="num-mono shrink-0"
      :class="levelClass(item.level)"
      :data-event-type="item.key"
      :data-level="item.level"
      data-testid="countdown-item"
      :title="tooltipFor(item)"
    >
      {{ item.label }} {{ item.text }}
    </span>
  </div>
</template>
