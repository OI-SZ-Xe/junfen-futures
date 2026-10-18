/**
 * 文件路径: frontend/src/components/Tour/steps.ts
 * 用途: 新手引导的步骤定义（文案 + 高亮目标）。
 *
 * ★ 为什么用 `data-tour` 属性选择器，而不是给组件加 ref
 *   · 引导需要高亮的元素分散在 5 个不同组件里（行情列表 / K 线 / 下单面板 /
 *     持仓 / 账户摘要）。用 ref 就要把这些组件全部改造成「向上暴露 DOM」，
 *     耦合极强，且每加一步都要动一个业务组件。
 *   · `data-tour="xxx"` 只是一个普通 HTML 属性，对组件零侵入：
 *     删掉引导时业务组件只剩几个多余属性，不会留下必须清理的接口。
 *
 * ★ 为什么步骤可以「找不到目标就跳过」
 *   手机端（<1024px）三栏布局不存在 —— 行情/下单/持仓在抽屉里，
 *   未打开抽屉时 DOM 中根本没有这些元素。若强行等待会卡住整场引导。
 *   所以 AppTour 会**跳过**找不到目标的步骤，而不是报错或空转。
 *   代价：手机端的引导只有 2~3 步，这一点写在 README 的手动验证章节里。
 */

/** 引导步骤 */
export interface TourStep {
  /** 步骤标识（也用于埋点/调试） */
  key: string
  /** 高亮目标的选择器；null = 无目标（居中展示，用于欢迎页与结束页） */
  target: string | null
  /** 标题 */
  title: string
  /** 说明正文 */
  body: string
  /** 提示卡片相对目标的位置（无目标时忽略） */
  placement?: 'top' | 'bottom'
  /**
   * 展示本步前需要打开的**手机端抽屉**（PC 步骤为空）。
   *
   * ★★ 为什么需要它（否则手机端引导会少一半步骤）
   *   手机端是单栏 + 底部抽屉：行情列表、下单面板、持仓**都在抽屉里**，
   *   不打开抽屉时这些元素在 DOM 里存在（v-show）但尺寸为 0 →
   *   会被 guard 判为「不可见」→ 这几步全部被**跳过**。
   *   而那几步（“点品种切 K 线”、“点这里下单”）恰恰是手机端最需要讲的。
   *
   *   因此不只是“高亮抽屉里的元素”，而是**先把抽屉打开**。
   *   打开动作由页面完成（页面才知道怎么写 `mobilePane`），
   *   引导只负责声明意图（tour store 里的 paneRequest）。
   */
  mobilePane?: 'market' | 'order' | 'positions' | 'loan'
}

/** 步骤集的选择依据（与 useMobileLayout 的窄屏定义一致） */
export type TourVariant = 'desktop' | 'mobile'

/**
 * 引导步骤（顺序即展示顺序）。
 *
 * 第 0 步是无目标的欢迎页（需求里的「首次登录弹窗」），
 * 最后一步是无目标的结束页 —— 让引导有明确的开头和收尾，
 * 而不是「讲完最后一条就突然消失」。
 */
export const TOUR_STEPS: TourStep[] = [
  {
    key: 'welcome',
    target: null,
    title: '欢迎来到均分期货',
    body: '30 秒学会交易。下面会用高亮带你认一遍界面，随时可以跳过。',
  },
  {
    key: 'market',
    target: '[data-tour="market-list"]',
    title: '行情列表',
    body: '11 个品种，红涨绿跌。价格每 500 毫秒刷新一次。',
    placement: 'bottom',
  },
  {
    key: 'classes',
    target: '[data-tour="class-symbols"]',
    title: '班级期货',
    body: '素养班 / 平行班 / 差班 这三个是班级期货，可以吃分红，波动比科目小。',
    placement: 'bottom',
  },
  {
    key: 'kline',
    target: '[data-tour="kline"]',
    title: 'K 线图',
    body: '分时图，500 毫秒刷新。红色为涨、绿色为跌，虚线是初始价格。',
    placement: 'bottom',
  },
  {
    // ★ 考试事件（插在 K 线之后）：为什么不再单独圈一个元素？
    //   倒计时条在**页面顶部**，而 K 线在中间 —— 引导卡片的箭头位置要跟着跑，
    //   而且那个条子只有几十像素高，单独圈出来反而看不清是什么。
    //   复用 K 线的高亮框，刚好能把“图会跳”与“顶部倒计时”两件事一起讲。
    //   ⚠️ 与 kline 步 target 相同是有意的（两段文案、同一个高亮区）。
    key: 'events',
    target: '[data-tour="kline"]',
    title: '考试事件',
    body: '系统会随机触发小测/月考/期末，每次让均分波动。黑天鹅最猛，能瞬间打爆高杠杆。看顶部倒计时预判。',
    placement: 'bottom',
  },
  {
    // ★ AI 量化策略（2026-10-16）。
    //
    // target 指向**侧边栏的导航项**（不是页面内的某个区域）：
    //   这是一个“多了一个入口”的引导，玩家需要的第一个信息就是“它在哪”。
    //   ⚠️ 这个属性加在 utils/navItems.ts 的 tour 字段上（单一真源），
    //      并在 AppSidebar 的 router-link 上绑定 ——
    //      若只在模板里写死 "strategy-entry"，将来改路由名就会静默失配。
    //
    // 为什么不放在“考试事件”之后直接讲策略本身：
    //   引导跑在大厅（Home.vue），市场页是另一个路由；中途跳路由会打断引导，
    //   还会让“返回大厅”变成额外一步。所以只讲**入口在哪**，细节留给市场页与帮助页。
    key: 'strategy',
    target: '[data-tour="strategy-entry"]',
    title: 'AI 量化策略',
    body: '不想盯盘？让 AI 帮你交易。三种策略可选，按算力计费。但记住：AI 不是必胜的。',
    placement: 'bottom',
  },
  {
    key: 'order',
    target: '[data-tour="order-panel"]',
    title: '下单面板',
    body: '选品种 → 红买绿卖 → 选杠杆 → 下单。杠杆越高越危险，爆仓线是保证金率 0.5%。',
    placement: 'bottom',
  },
  {
    key: 'positions',
    target: '[data-tour="position-list"]',
    title: '持仓列表',
    body: '这里显示你的持仓与浮动盈亏。红字是赚、绿字是亏。',
    placement: 'top',
  },
  {
    key: 'summary',
    target: '[data-tour="account-summary"]',
    title: '账户摘要',
    body: '余额是能继续下单的可用资金；权益还要算上被冻结的保证金和浮动盈亏；保证金率跌破 0.5% 就会被强平。',
    placement: 'top',
  },
  {
    key: 'done',
    target: null,
    title: '开始吧',
    body: '随时可以在侧边栏「帮助」里重播本引导，或去帮助页看完整规则。',
  },
]

// ===========================================================================
// 手机端步骤集（与 PC **完全不同**的一套）
// ===========================================================================
/**
 * 手机端引导步骤。
 *
 * ★★ 为什么必须**另起一套**，而不是复用 PC 步骤
 *   PC 的 9 步里有 2 步（`class-symbols` 班级期货分组、`account-summary` 账户摘要）
 *   在手机端**根本不存在**：
 *     · 手机上行情列表在抽屉里，且抽屉里是“卡片式”列表，没有独立的分组高亮区域；
 *     · 账户摘要被重排成一行的精简条（不是四格网格）。
 *   PC 的三栏布局在手机上是**不同的信息架构**，不是同一张图的缩小版 ——
 *   所以步骤也得重新讲一遍。
 *
 * ★ 手机步骤的设计取向（针对单栏 + 触摸）
 *   1) **先讲导航**：手机上“东西在哪个 Tab 里”是第一个必须知道的（PC 上不用讲，因为全在一屏）；
 *   2) **讲抽屉**：行情/下单/持仓都在抽屉里，因此这 3 步会**先打开抽屉**
 *      （`mobilePane` 字段，见 TourStep 的说明）；
 *   3) **不讲杠杆与爆仓线**：那些在 PC 引导里已经讲得很细，手机端屏幕小，
 *      一次只讲“在哪、怎么用”；深度规则统一放帮助页（PC 与手机都能看）。
 *
 * ⚠️ 与 PC 步骤的 key 不重名（统一加 `m-` 前缀）：
 *    进度点/埋点用 key 区分，重名会让“哪一步被跳过了”无法判断。
 */
export const MOBILE_TOUR_STEPS: TourStep[] = [
  {
    key: 'm-welcome',
    target: null,
    title: '欢迎来到均分期货',
    body: '手机版的用法很简单：下面用高亮带你认一遍 4 个入口，随时可以跳过。',
  },
  {
    key: 'm-nav',
    target: '[data-tour="mobile-nav"]',
    title: '底部四个入口',
    body: '行情 / 图表 / 下单 / 持仓。它们都以「抽屉」的形式从底部弹出，不占图表空间。',
    placement: 'top',
  },
  {
    key: 'm-market',
    // ★ 打开行情抽屉后再高亮（抽屉未开时该元素尺寸为 0，会被判不可见）
    target: '[data-tour="market-list"]',
    mobilePane: 'market',
    title: '行情列表',
    body: '点任意品种，K 线就会切到它。红涨绿跌，价格每 500 毫秒刷新一次。',
    placement: 'bottom',
  },
  {
    key: 'm-kline',
    target: '[data-tour="mobile-kline"]',
    title: 'K 线图',
    body: '手指按住图表即可看到那一根的具体数据；双指可缩放、单指拖动看历史。',
    placement: 'bottom',
  },
  {
    // ★ 手机版考试事件：与 PC 同理，复用手机 K 线的高亮区（见 TOUR_STEPS 里 events 步的说明）。
    //   ★ 不声明 mobilePane：手机主体区**永远**是 K 线（抽屉盖在上面），
    //     倒计时与 K 线都在这个区域上方，不需要打开抽屉。
    key: 'm-events',
    target: '[data-tour="mobile-kline"]',
    title: '考试事件',
    body: '系统会随机触发小测/月考/期末，每次让均分波动。黑天鹅最猛，能瞬间打爆高杠杆。看顶部倒计时预判。',
    placement: 'bottom',
  },
  {
    key: 'm-order',
    target: '[data-tour="mobile-order-panel"]',
    mobilePane: 'order',
    title: '下单',
    body: '选品种 → 选数量 → 点底部**大红/大绿**按钮。杠杆越高越危险，别一上来就拉满。',
    placement: 'top',
  },
  {
    key: 'm-positions',
    target: '[data-tour="mobile-position-list"]',
    mobilePane: 'positions',
    title: '持仓',
    body: '卡片上直接看得到浮盈亏。**向左滑动卡片**即可平仓（也可点展开后的「平仓」按钮）。',
    placement: 'top',
  },
  {
    key: 'm-summary',
    target: '[data-tour="mobile-summary"]',
    title: '账户摘要',
    body: '余额是能继续下单的钱；保证金率跌破该持仓的爆仓线就会被强平。',
    placement: 'top',
  },
  {
    // ★ AI 量化策略入口（2026-10-16）。
    //
    // ★★ 为什么 target 是 `mobile-nav`（底部导航）而不是菜单里的那一项：
    //   策略入口在 ☰ 菜单里，而菜单未打开时**压根不在 DOM 里**（v-if），
    //   于是“找不到目标就跳过”会把这一步静默跳过 —— 那一步就永远不出现。
    //   实测确认了这一点（test:mobile-p1 的 A3 直接报“锚点缺失”）。
    //   引导引擎目前只支持打开**抽屉**（mobilePane: market/order/positions/loan），
    //   不支持打开菜单；而为了一个引导步骤去改引导引擎不划算。
    //   → 改成指底部导航区域，文案里说清楚“在右上角 ☰ 菜单里”。
    //     这比“指一个不存在的元素”诚实，也不会让引导静默少一步。
    key: 'm-strategy',
    target: '[data-tour="mobile-nav"]',
    title: 'AI 量化策略',
    body: '右上角 ☰ 菜单里有「AI 策略」。三种策略可选，按算力计费。但记住：AI 不是必胜的。',
    placement: 'top',
  },
  {
    key: 'm-done',
    target: null,
    title: '开始吧',
    body: '随时可以在侧边栏「帮助」里重播本引导。规则细节都在帮助页。',
  },
]

/**
 * 按变体取步骤集。
 *
 * ★ 集中在这里做分支，好处：
 *   · stores/tour.ts 只关心“结果”，不必知道两套步骤的存在；
 *   · 新增变体（如平板）只需改这一个函数。
 */
export function tourStepsFor(variant: TourVariant): TourStep[] {
  return variant === 'mobile' ? MOBILE_TOUR_STEPS : TOUR_STEPS
}
