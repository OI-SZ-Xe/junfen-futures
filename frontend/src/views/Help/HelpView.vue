<!--
  文件路径: frontend/src/views/Help/HelpView.vue
  用途: 帮助页（/help）—— 8 个章节讲清规则。

  设计说明
  ------------------------------------------------------------------
  1) **所有数字都来自后端，不凭印象写**
     本页出现的价格、手续费、杠杆分级、分红比例、爆仓线，逐个核对过：
       · 品种与初始价 → backend/app/services/engine/symbols.py
       · 手续费 / 初始资金 / 爆仓线 / 贷款参数 → backend/app/core/config.py
       · 杠杆分级 → backend/app/services/trade.py 的 LEVERAGE_TIERS
       · 分红比例 → backend/app/services/dividend.py 的 DIVIDEND_RULES
     帮助页写错数字比没有帮助页更糟 —— 玩家会照着错规则下注。
     ⚠️ 若将来改这些常量，**必须同步本页**（已在各章标注对应后端文件）。

  2) **左侧目录 + 右侧内容；手机端目录变成横向滚动条**
     帮助页是长文档，没有目录就得一直滚。手机端两栏会挤成一团，
     所以窄屏下目录改为顶部的横向可滑条。

  3) **免责声明常驻页脚**
     项目硬性要求（片头片尾都要有），帮助页是「片尾」的一部分。

  4) **章节序号只存在于注释里，界面上不显示**
     页面靠标题与左侧目录定位（图标 + 标题），不写“第 N 章”——
     因为章节会随需求增删，写在界面上反而容易漏改。
     但模板里的 `<!-- ================= N. xxx ================= -->` 注释
     **是带序号的**：新增章节时要把后面各章的序号顺延 +1（否则后人按注释找章节会数错）。
-->
<script setup lang="ts">
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { waitForAnyTourTarget } from '@/components/Tour/guard'
import { useTourStore } from '@/stores/tour'

const tourStore = useTourStore()
const route = useRoute()
const router = useRouter()

/** 章节定义（顺序即目录顺序；id 用于锚点滚动） */
interface Chapter {
  id: string
  icon: string
  title: string
}

const chapters: Chapter[] = [
  { id: 'what', icon: '📈', title: '什么是均分期货' },
  { id: 'class', icon: '🏫', title: '班级期货是什么' },
  { id: 'side', icon: '↕️', title: '怎么做多做空' },
  { id: 'leverage', icon: '⚖️', title: '杠杆是什么' },
  { id: 'liquidation', icon: '💥', title: '什么时候会爆仓' },
  { id: 'loan', icon: '🏦', title: '贷款规则' },
  // ★ AI 量化策略（2026-10-16）：插在「贷款规则」之后、「三种结局」之前。
  //   放在这里的理由：它排在“钱”的几章（杠杆/爆仓/贷款）之后、
  //   结局之前 —— 玩家已经知道怎么亏钱了，再看一个“会自己亏钱的东西”才看得懂。
  { id: 'ai-strategy', icon: '🤖', title: 'AI 量化策略' },
  { id: 'endings', icon: '🚪', title: '三种结局' },
  // ★ 新增：考试事件（插在「三种结局」与「常见问题」之间，见模板里的 help-events 段）
  { id: 'events', icon: '📝', title: '考试事件' },
  { id: 'faq', icon: '❓', title: '常见问题' },
  // ★ 新增：成为导演（真实申请入口，见模板里的 help-director 段）
  { id: 'director', icon: '🎬', title: '成为导演' },
]

/** 当前高亮章节（点击目录时设置） */
const activeId = ref<string>(chapters[0].id)

/** 滚动到指定章节 */
function scrollTo(id: string): void {
  activeId.value = id
  const el = document.getElementById(`help-${id}`)
  el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

/**
 * 重播新手引导。
 *
 * ★★ 必须先回到交易大厅再启动（本次 bug 的修复点）
 *   引导要逐步高亮的元素（行情列表 / 班级组 / K 线 / 下单面板 / 持仓 / 账户摘要）
 *   **全部在 `/`（交易大厅）**。而本按钮在**帮助页**上 ——
 *   那里一个目标都没有，直接启动就会让每一步都「找不到目标」而被跳过，
 *   一路跳到最后的「开始吧」结束页。玩家看到的现象正是：
 *     「点重播 → 直接跳到最好一步（跳过前面所有步骤）」。
 *
 *   ⚠️ App.vue 的**自动启动**路径本来就有守卫（`path !== '/'` 就不启动），
 *      注释里甚至写明「在其他页面启动会导致大部分步骤因找不到目标而被跳过，
 *      玩家只看到两步就完了，反而以为功能坏了」——
 *      但**重播**路径漏了。两处入口只护住了一处。
 *
 * ★ 为什么要 waitForAnyTourTarget 而不能等一个 tick
 *   大厅的行情列表依赖接口数据，挂载完成 ≠ 渲染完成。
 *   只等一个 tick 很可能目标还没出现就启动了，于是又被判为「目标缺失」，
 *   绕回同一个 bug。等目标真正可见再启动才是稳定的。
 *   超时（极端布局）不会卡死：引导会走中止分支并告知玩家原因。
 */
async function replayTour(): Promise<void> {
  if (route.path !== '/') {
    await router.push('/')
    await waitForAnyTourTarget({ timeoutMs: 2000 })
  }
  tourStore.start(true)
}

// ---------------------------------------------------------------------------
// 展示用常量（★ 每一项都注明后端来源，改动时必须同步）
// ---------------------------------------------------------------------------
/**
 * 科目：代码 / 名称 / **初始价** / **初始均分**。
 *
 * ⚠️ 这是帮助页的**静态参考表**，列的是**开局值**（= 价格 × 10 在开局时成立，
 *    因为初始价恰好等于初始均分 ÷ 10）。
 *    考试后当前均分会变（见 /api/symbols 的 current_average 与 WS 的 tick.averages），
 *    但帮助页介绍的是“品种定义”，因此固定展示开局值。
 * ★ 旧注释写的是「隐含均分（= 价格 × 10）」—— 那是错的：
 *   价格每 500ms 都在变，而分数只在考试时变，两者不是同一个量。
 */
const subjects = [
  { code: 'CHN', name: '语文', price: '8.00', avg: '80' },
  { code: 'MAT', name: '数学', price: '8.10', avg: '81' },
  { code: 'ENG', name: '英语', price: '8.50', avg: '85' },
  { code: 'POL', name: '政治', price: '4.10', avg: '41' },
  { code: 'HIS', name: '历史', price: '5.35', avg: '53.5' },
  { code: 'PHY', name: '物理', price: '5.50', avg: '55' },
  { code: 'CHE', name: '化学', price: '5.50', avg: '55' },
  { code: 'PE', name: '体育', price: '4.90', avg: '49' },
]

/** 班级：初始价独立给定（不是均分 ÷ 10），并派发分红 */
const classes = [
  { code: 'CLS1', name: '素养班', price: '50.00', total: '600', dividend: '5% / 5 分钟', sigma: '万分之二' },
  { code: 'CLS5', name: '平行班', price: '25.00', total: '545', dividend: '2.5% / 5 分钟', sigma: '万分之五' },
  { code: 'CLS8', name: '差班', price: '10.00', total: '430', dividend: '1% / 5 分钟', sigma: '千分之一' },
]

/** 杠杆分级（trade.py LEVERAGE_TIERS） */
const leverageTiers = [
  { pure: '≥ 500,000', max: '0 ~ 1000 倍' },
  { pure: '100,000 ~ 499,999', max: '0 ~ 500 倍' },
  { pure: '0 ~ 99,999', max: '0 ~ 100 倍' },
]

/** 常见问题 */
const faqs = [
  {
    q: '为什么我的杠杆上限突然从 500 降到 100 了？',
    a: '杠杆上限按「纯资金」分级，而纯资金 = 余额 − 贷款本金 − 未还利息 − 浮盈。手续费与保证金会在下单后立刻扣掉，所以下单本身就是纯资金下降的动作。如果你原本恰好卡在 10 万门槛上，一笔很小的单就可能把纯资金压到 10 万以下，上限随之从 500 掉到 100。这是设计规则，不是 bug。',
  },
  {
    q: '为什么持仓里「强平价」有时显示「—」？',
    a: '因为爆仓是「账户级」判定：保证金率 =（权益 − 全部保证金）÷ 全部保证金 ≤ 0.5% 时，整个账户一起被强平。所以「某一笔持仓自己的强平价」在多笔持仓时并不存在。只有账户里恰好只有一笔持仓时才会显示精确数字；多笔时显示「—」，避免给出一个看起来精确、实际错误的数字。',
    // ⚠️ 本数组的内容用 {{ }} 渲染（会被 HTML 转义）。
    //    因此**不要**在这里写 <b> / <br> 之类的标签 —— 它们会原样显示出来。
    //    需要强调就用「」或直接写清楚。
    //    （有人可能会想改用 v-html 解决；本项目从未使用 v-html，
    //     为了帮助页的一处加粗引入新的渲染模式并不值得。）
  },
  {
    q: '重置（重新开始）后结算单和成就会消失吗？',
    a: '不会。重置只恢复余额、清除持仓、取消挂单、结清欠款。成交记录、结算单与已解锁成就都会保留（成就统计需要它们）。所以「爆仓次数」是生涯累计，重置后不会归零。资金榜与盈利榜会从重置时刻重新开始统计。',
  },
  {
    q: '频道里的价格和主市场为什么不一样？',
    a: '频道由导演控制，走独立的引擎与价格序列。主市场（Mode A）是纯随机模拟；频道里导演可以设定趋势、插针、触发事件。两边互不影响。另外频道内没有进场前的 K 线历史，图表是从你进入后由实时行情累积的。',
  },
  {
    q: '分红是怎么发的？',
    a: '持有班级品种或体育即可按持有数量获得分红（按持仓市值 × 比例）。分红直接加到余额，不产生结算单。素养班 5% / 5 分钟、平行班 2.5% / 5 分钟、差班 1% / 5 分钟、体育 1% / 10 分钟。分红是全局的，与所在频道无关。',
  },
  {
    q: '为什么我下单后余额立刻变少了？',
    a: '市价单成交会立刻扣两笔钱：手续费（成交金额 × 0.01%）与保证金（名义价值 ÷ 杠杆）。平仓时会再收一次手续费。浮动盈亏不计入余额，只影响「账户权益」。',
  },
  {
    q: '我已经有账号了，能直接变成导演吗？',
    a: '不能。导演不是账号里的一个可切换选项，而是一条独立的申请流程：提交的是「未来的导演账号」的用户名与密码，要等超级导演审批通过、系统才开始建号（申请时不能用已注册的用户名，否则会被拒）。所以走申请流程的结果是「多一个导演账号」，而不是把现有玩家号升级。如果你只是自己玩单机版或拍摄自用，直接用超级导演账号即可 —— 它本身就能建频道、进导演控制台，不需要审批。申请入口在登录页与注册页的底部，本页末尾也有一个按钮。',
    // ⚠️ 本条**故意不写页面地址**（如 /director/apply）：
    //    · 写了就是第二个真源 —— 路由表改了路径，这段用户可见的文案会静默过时；
    //    · 而且它是一条字符串，测试很难把它与真正的跳转目标区分开；
    //    · 现在三个页面都有可点的入口，不再需要用户手输网址。
    //   （E2 断言已收紧为「这三个页面里任何位置都不允许出现该路径」。）
  },
]
</script>

<template>
  <div class="flex h-full min-h-0 flex-col bg-bg-primary">
    <!-- ================= 顶部标题 ================= -->
    <header class="flex h-12 shrink-0 items-center justify-between border-b border-border px-4">
      <h1 class="text-title-sm text-text-primary">帮助 · 规则说明</h1>
      <button
        type="button"
        class="rounded-btn border border-border px-3 py-1 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
        @click="replayTour"
      >
        重播新手引导
      </button>
    </header>

    <div class="flex min-h-0 flex-1">
      <!-- ================= 左：目录 ================= -->
      <!--
        ⚠️ 窄屏下改成顶部横向滚动条（见下方 lg: 断点）：
           两栏在手机上会把正文挤成一条竖线。
      -->
      <nav
        class="scrollbar-thin hidden w-48 shrink-0 overflow-y-auto border-r border-border bg-bg-secondary p-2 lg:block"
      >
        <button
          v-for="chapter in chapters"
          :key="chapter.id"
          type="button"
          class="mb-1 flex w-full items-center gap-2 rounded-btn px-2 py-1.5 text-left text-caption transition-colors"
          :class="
            activeId === chapter.id
              ? 'bg-accent/10 text-accent'
              : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
          "
          @click="scrollTo(chapter.id)"
        >
          <span>{{ chapter.icon }}</span>
          <span>{{ chapter.title }}</span>
        </button>
      </nav>

      <!-- ================= 右：正文 ================= -->
      <div class="scrollbar-thin min-h-0 flex-1 overflow-y-auto">
        <!-- 手机端目录 -->
        <div class="scrollbar-thin flex gap-1.5 overflow-x-auto border-b border-border p-2 lg:hidden">
          <button
            v-for="chapter in chapters"
            :key="chapter.id"
            type="button"
            class="shrink-0 whitespace-nowrap rounded-tag border px-2 py-1 text-[11px]"
            :class="
              activeId === chapter.id
                ? 'border-accent/50 bg-accent/10 text-accent'
                : 'border-border text-text-secondary'
            "
            @click="scrollTo(chapter.id)"
          >
            {{ chapter.icon }} {{ chapter.title }}
          </button>
        </div>

        <div class="mx-auto flex max-w-3xl flex-col gap-8 p-4 pb-16">
          <!-- ================= 1. 什么是均分期货 ================= -->
          <section :id="'help-what'">
            <h2 class="mb-3 text-title text-text-primary">📈 什么是均分期货</h2>
            <div class="help-card">
              <p>
                这是一场<b>模拟</b>游戏：把每次考试的<b>各科平均分</b>当成期货标的，
                用虚拟币买卖它的涨跌。所有价格 = <b>均分 ÷ 10</b>
                （例如数学均分 81 → 价格 8.10）。
              </p>
              <p>
                它不是真实交易、不接任何支付，价格由内置引擎随机游走
                （或由导演控制）产生。<b>注意：成绩要自己考，模拟盘里赚多少都换不来分数。</b>
              </p>
              <ul>
                <li>初始资金：<b class="num-mono">100,000</b> 虚拟币</li>
                <li>行情刷新：每 <b class="num-mono">500</b> 毫秒一次</li>
                <li>手续费：成交金额的 <b class="num-mono">0.01%</b>，开仓、平仓各收一次</li>
                <li>不设滑点：按当前价格成交</li>
                <li>1 手 = 1 币；数量最小 1，可以为小数</li>
              </ul>
              <p class="help-src">
                来源：core/config.py（FEE_RATE / INITIAL_BALANCE / TICK_INTERVAL_MS）
              </p>
            </div>

            <!-- 科目价格表 -->
            <div class="mt-3 overflow-hidden rounded-card border border-border">
              <table class="help-table">
                <thead>
                  <tr>
                    <th>科目</th>
                    <th>代码</th>
                    <th class="text-right">初始价</th>
                    <th class="text-right">对应均分</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in subjects" :key="item.code">
                    <td>{{ item.name }}</td>
                    <td class="num-mono text-text-secondary">{{ item.code }}</td>
                    <td class="num-mono text-right">{{ item.price }}</td>
                    <td class="num-mono text-right text-text-secondary">{{ item.avg }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <!-- ================= 2. 班级期货 ================= -->
          <section :id="'help-class'">
            <h2 class="mb-3 text-title text-text-primary">🏫 班级期货是什么</h2>
            <div class="help-card">
              <p>
                除了 8 个科目，还有 3 个<b>班级</b>品种。它们和科目有两点关键区别：
              </p>
              <ol>
                <li>
                  <b>价格不是「均分 ÷ 10」</b>，而是独立给定的初始价
                  （素养班 50.00、平行班 25.00、差班 10.00）。
                  表格里的「平均总分」只是登记值，不参与价格计算。
                </li>
                <li>
                  <b>持有即可按周期分红</b>（按持仓市值 × 比例），分红直接加到余额。
                </li>
              </ol>
              <p>
                波动幅度由「sigma（波动率）」决定：数字越大越剧烈。
                差班的波动比素养班大 5 倍 —— 分红高一些，但风险也高得多。
              </p>
              <p class="help-example">
                <b>例子：</b>假设你持有素养班 10 手（市值 50.00 × 10 = 500），
                分红比例 5% / 5 分钟 → 每 5 分钟到账 500 × 5% =
                <span class="num-mono">25</span>。而差班同样的市值只给 1%（5/5 分钟），
                但差班的价格波动是素养班的 5 倍。<b>高分红对应高波动</b>，不是白拿的。
              </p>
              <p class="help-src">
                来源：services/engine/symbols.py（初始价与 sigma）、
                services/dividend.py（分红比例）
              </p>
            </div>

            <div class="mt-3 overflow-hidden rounded-card border border-border">
              <table class="help-table">
                <thead>
                  <tr>
                    <th>班级</th>
                    <th class="text-right">初始价</th>
                    <th class="text-right">平均总分</th>
                    <th>分红</th>
                    <th>波动</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in classes" :key="item.code">
                    <td>{{ item.name }}</td>
                    <td class="num-mono text-right">{{ item.price }}</td>
                    <td class="num-mono text-right text-text-secondary">{{ item.total }}</td>
                    <td class="num-mono">{{ item.dividend }}</td>
                    <td class="text-text-secondary">{{ item.sigma }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="mt-2 text-[11px] leading-relaxed text-text-disabled">
              另外：<b>体育</b>虽然属于科目，但也派发分红（1% / 10 分钟）。
              分红是全局的，与你是否在某个频道无关。
            </p>
          </section>

          <!-- ================= 3. 做多做空 ================= -->
          <section :id="'help-side'">
            <h2 class="mb-3 text-title text-text-primary">↕️ 怎么做多做空</h2>
            <div class="help-card">
              <p>
                本系统只有两个方向，用<b>买入 / 卖出</b>两个按钮决定
                （点下去即选中方向并下单，与国内交易软件一致）：
              </p>
              <ul class="help-list-plain">
                <li>
                  <b class="help-up">买入（做多）</b>：
                  你认为价格会<b>涨</b>。涨了赚，跌了亏。
                </li>
                <li>
                  <b class="help-down">卖出（做空）</b>：
                  你认为价格会<b>跌</b>。跌了赚，涨了亏。
                </li>
              </ul>
              <p>
                <b>红涨绿跌</b>（中国市场习惯）：红色代表上涨，绿色代表下跌。
                界面上所有红绿都是这个含义，包括按钮。
              </p>
              <p>
                订单有两种：
              </p>
              <ul>
                <li>
                  <b>市价单</b>：立即按当前价成交。
                </li>
                <li>
                  <b>限价单</b>：指定一个价格挂单，价格触及时才成交；
                  <b>有效期 3 分钟</b>，过期自动取消。
                </li>
              </ul>
            </div>
          </section>

          <!-- ================= 4. 杠杆 ================= -->
          <section :id="'help-leverage'">
            <h2 class="mb-3 text-title text-text-primary">⚖️ 杠杆是什么</h2>
            <div class="help-card">
              <p>
                杠杆决定你<b>用多少钱撬动多少仓位</b>。
                杠杆越高，同样的资金能开越大的仓位，<b>但爆仓也越快</b>。
              </p>
              <p class="help-example">
                <b>例子：</b>你想买 10 手数学（价格 8.10，名义价值 81）。
                <br />· 用 <span class="num-mono">1</span> 倍：需要保证金 81 ÷ 1 =
                <span class="num-mono">81</span>（占你近全部资金，价格小跌就爆）
                <br />· 用 <span class="num-mono">100</span> 倍：只需要
                <span class="num-mono">0.81</span> 的保证金，但价格反向波动约 0.5%
                就会让你这 0.81 亏光。
              </p>
              <p><b>杠杆上限按「纯资金」分级：</b></p>
              <div class="mt-2 overflow-hidden rounded-card border border-border">
                <table class="help-table">
                  <thead>
                    <tr>
                      <th>纯资金</th>
                      <th>可用杠杆</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="tier in leverageTiers" :key="tier.pure">
                      <td class="num-mono">{{ tier.pure }}</td>
                      <td class="num-mono">{{ tier.max }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p class="mt-3">
                <b>纯资金 = 余额 − 贷款本金 − 未还利息 − 浮动盈亏。</b>
                新账号有 10 万，所以一开始可以用 0~500 倍。
              </p>
              <p>
                <b>杠杆 0 倍</b>表示「不加杠杆」：保证金 = 全额名义价值，
                与 1 倍等价（滑块允许选 0，系统内部按 1 倍处理）。
              </p>
              <p class="help-src">
                来源：services/trade.py（LEVERAGE_TIERS / ZERO_LEVERAGE_EFFECTIVE）
              </p>
            </div>
          </section>

          <!-- ================= 5. 爆仓 ================= -->
          <section :id="'help-liquidation'">
            <h2 class="mb-3 text-title text-text-primary">💥 什么时候会爆仓</h2>
            <div class="help-card">
              <p>系统每 500 毫秒检查一次保证金率：</p>
              <p class="help-formula num-mono">
                保证金率 =（账户权益 − 全部占用保证金）÷ 全部占用保证金
              </p>
              <p>
                当保证金率 <b class="num-mono">≤ 0.5%</b> 时触发强平：
                系统会<b>先平掉亏损最大的持仓</b>，平完重新计算；
                只要保证金率回升到 0.5% 以上就立刻停止，不会一路平到底。
              </p>
              <p>
                <b>账户权益（净值）= 可用余额 + 占用保证金 + 全部持仓浮动盈亏</b>。
                注意：开仓时保证金会从余额里<b>冻结</b>（所以「余额」是能继续下单的可用资金，
                不是总资产），它仍然算在你的权益里；浮动盈亏不进余额，但会立刻影响权益 ——
                所以「保证金率」才是离爆仓有多远的真实指标，界面底部常驻显示它。
              </p>
              <p>
                換个说法更直观：保证金率 =（可用余额 + 浮盈）÷ 占用保证金。
                也就是“剩下的缓冲还能盖住保证金的多少倍”——
                1 倍杆杆开满仓就是接近 0%，所以一定会被平掉；
                同样仓位下杆杆越高，只需很小的反向波动就会归零。
              </p>
              <p>
                <b>强平会收费吗？</b>会，和普通平仓一样按成交金额收 0.01%。
                所以穿仓时你欠的钱可能比想象的还多一点。
              </p>
              <p class="help-src">
                来源：core/config.py（MAINTENANCE_MARGIN=0.005）、
                services/liquidation.py（先平亏损最大）
              </p>
            </div>
          </section>

          <!-- ================= 6. 贷款 ================= -->
          <section :id="'help-loan'">
            <h2 class="mb-3 text-title text-text-primary">🏦 贷款规则</h2>
            <div class="help-card">
              <ul>
                <li>最高可借：<b class="num-mono">200,000</b></li>
                <li>
                  利息：<b class="num-mono">5% / 30 秒</b>，<b>单利</b>，先还本金；
                  本金还完后利息冻结（不再增长）
                </li>
                <li>
                  单笔借款超过 <b class="num-mono">100,000</b> 时，
                  必须在 <b>1 小时</b>内还清，否则会被强制平仓
                </li>
                <li>借款<b>不会</b>立刻降低你的杠杆上限 —— 但利息会计入「欠款」，
                  从而减少纯资金（见第 4 章）</li>
              </ul>
              <p class="help-warn">
                ⚠️ 5% / 30 秒听起来很多，但它是<b>复利式的紧迫感</b>：
                借 20 万后仅仅 5 分钟，利息就已经累积到约
                <span class="num-mono">10,000</span>。
                贷款不是「多一条命」，而是「把爆仓线往你这边推」。
              </p>
            </div>
          </section>

          <!-- ================= 7. AI 量化策略 ================= -->
          <section :id="'help-ai-strategy'">
            <h2 class="mb-3 text-title text-text-primary">🤖 AI 量化策略</h2>

            <!-- 7.1 什么是 -->
            <div class="help-card">
              <h3 class="mb-2 text-title-sm text-text-primary">什么是 AI 量化策略</h3>
              <p>
                你不需要自己盯盘。AI 策略会每分钟分析一次行情，
                在它认为合适的时机自动开仓、平仓。你只需要选择策略、配置参数、投入算力点。
              </p>
              <p class="help-src">
                注意：AI 分析的是<b>模拟行情</b>，它不会真的替你考试，也不会提高你的成绩。
                它只是一个把「规则」写成代码的工具。
              </p>
            </div>

            <!-- 7.2 三种引擎 -->
            <div class="help-card">
              <h3 class="mb-2 text-title-sm text-text-primary">三种 AI 引擎</h3>
              <div class="mt-3 overflow-hidden rounded-card border border-border"><table class="help-table">
                <thead>
                  <tr>
                    <th>引擎</th>
                    <th>适合行情</th>
                    <th class="text-right">单次算力</th>
                    <th class="text-right">解锁价</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td>T1 · AI 趋势感知引擎</td>
                    <td>单边行情</td>
                    <td class="num-mono text-right">1 点/分钟</td>
                    <td class="num-mono text-right">免费</td>
                  </tr>
                  <tr>
                    <td>T2 · AI 波动套利引擎</td>
                    <td>震荡行情</td>
                    <td class="num-mono text-right">3 点/分钟</td>
                    <td class="num-mono text-right">1,000 币</td>
                  </tr>
                  <tr>
                    <td>T3 · AI 多因子融合引擎</td>
                    <td>各类行情</td>
                    <td class="num-mono text-right">10 点/分钟</td>
                    <td class="num-mono text-right">5,000 币</td>
                  </tr>
                </tbody>
              </table></div>

              <!-- 三段 AI 自述（与策略市场卡片上的文案**逐字一致**） -->
              <ul class="help-list-plain mt-3">
                <li>
                  <b>T1</b> ——
                  <span class="italic text-text-secondary">
                    “我擅长在趋势启动时跟进。但如果你在横盘里用我，
                    我会频繁误判——别怪我，是你的行情太无聊。”
                  </span>
                </li>
                <li>
                  <b>T2</b> ——
                  <span class="italic text-text-secondary">
                    “我擅长在价格偏离均值时反向布局。但如果遇到单边暴跌，
                    我会过早抄底——那时候，你最好手动接管。”
                  </span>
                </li>
                <li>
                  <b>T3</b> ——
                  <span class="italic text-text-secondary">
                    “我同时看三个维度，只在它们意见一致时才出手。
                    所以我出手少、错得少。但我的参数需要你耐心调——
                    调不好，我等于不存在。”
                  </span>
                </li>
              </ul>
            </div>

            <!-- 7.3 算力计费 -->
            <div class="help-card">
              <h3 class="mb-2 text-title-sm text-text-primary">算力计费</h3>
              <p>
                AI 每 <b>60 秒</b>分析一次行情，每次扣除相应算力点（<b>1 点 = 1 币</b>）。
                算力点要从你的主账户转入策略池，策略只花池子里的钱。
              </p>
              <div class="mt-3 overflow-hidden rounded-card border border-border"><table class="help-table">
                <thead>
                  <tr>
                    <th>策略</th>
                    <th class="text-right">每分钟</th>
                    <th class="text-right">投 10,000 点可跑</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td>T1</td>
                    <td class="num-mono text-right">1 点</td>
                    <td class="num-mono text-right">约 7 天</td>
                  </tr>
                  <tr>
                    <td>T2</td>
                    <td class="num-mono text-right">3 点</td>
                    <td class="num-mono text-right">约 2.3 天</td>
                  </tr>
                  <tr>
                    <td>T3</td>
                    <td class="num-mono text-right">10 点</td>
                    <td class="num-mono text-right">约 16 小时</td>
                  </tr>
                </tbody>
              </table></div>
              <p class="help-src">
                池子算力耗尽时，AI 会自动暂停（状态变成「算力不足」）。
                这时候按「恢复」是没用的 —— 必须先入金。
              </p>
            </div>

            <!-- 7.4 独立保证金池 -->
            <div class="help-card">
              <h3 class="mb-2 text-title-sm text-text-primary">独立保证金池</h3>
              <p>
                策略的钱和手动仓<b>完全隔离</b>。策略爆仓只亏池子里的钱，不影响主账户。
                池子的钱随时可以转出（需要密码），但<b>还有持仓时不能出金</b>
                —— 得等 AI 自己平仓，否则那笔仓会没人管。
              </p>
              <p>
                同样地，<b>策略仓不能手动平仓</b>。在持仓页里它们会单独列出，
                显示「AI 持有」而不是平仓按钮。
              </p>
            </div>

            <!-- 7.5 AI 不是必胜的 -->
            <div class="help-card">
              <h3 class="mb-2 text-title-sm text-text-primary">AI 不是必胜的</h3>
              <p>
                策略基于历史价格，遇到极端行情会失效。
                趋势策略在震荡市频繁误判；波动策略在单边市过早反向；
                多因子策略参数复杂，调不好等于没有。
              </p>
              <p class="help-warn">
                AI 是工具，不是答案。它不会替你考试，也不会让成绩变好 ——
                <b>成绩请靠踏实努力获得。</b>
              </p>
            </div>

            <!-- 7.6 常见问题 -->
            <div class="help-card">
              <h3 class="mb-2 text-title-sm text-text-primary">常见问题</h3>
              <ul class="help-list-plain">
                <li>
                  <b>为什么策略没下单？</b>
                  —— 可能没信号、可能算力不足、可能你离线了（离线会自动暂停策略）。
                </li>
                <li>
                  <b>为什么策略亏钱？</b>
                  —— AI 不是必胜，行情和策略不匹配时它就会亏。
                  这也是为什么参数需要调。
                </li>
                <li>
                  <b>能同时跑两个策略吗？</b>
                  —— 不能。每人同时最多 1 个活跃策略。
                </li>
                <li>
                  <b>策略仓会被强平吗？</b>
                  —— 会，和手动仓一样的规则。爆仓后池子清零，策略停止。
                </li>
                <li>
                  <b>策略仓会吃分红吗？</b>
                  —— 不会。分红是长期持有的奖励，策略高频进出不参与。
                </li>
              </ul>
            </div>
          </section>

          <!-- ================= 8. 三种结局 ================= -->
          <section :id="'help-endings'">
            <h2 class="mb-3 text-title text-text-primary">🚪 三种结局</h2>
            <div class="help-card">
              <p>
                无论你是爆仓、还是自己点「重新开始」，系统都会依据
                <b>总资产</b>与<b>总欠款</b>判定这一轮以什么结局结束：
              </p>
              <ul class="help-list-plain">
                <li>
                  <b class="help-stay">留在深圳实验</b> ——
                  没有欠款且还有余额，或者还清欠款后还有剩余。
                </li>
                <li>
                  <b>离开鹏城实验，前往布吉中学</b> ——
                  归零：没有欠款但资产已为 0，或还清欠款后正好归零。
                </li>
                <li>
                  <b class="help-roof">上天台</b> ——
                  穿仓：资产已经是负数，或者欠款超过全部资产（还不上了）。
                </li>
              </ul>
              <p class="help-warn">
                ⚠️ 一个容易误解的点：<b>「余额是负数」就是穿仓，直接上天台</b>。
                判定看的是「资产是否为负」与「还不还得上」两件事 ——
                只要余额跌成负数（不管有没有欠款、欠款是多少），结局就是上天台；
                而<b>归零</b>（资产正好为 0 且无欠款）才是去布吉。
              </p>
              <p>
                三种结局都是虚构叙事。<b>现实中，成绩靠踏实努力获得，没有重开。</b>
              </p>
            </div>
          </section>

          <!-- ================= 9. 考试事件 ================= -->
          <!--
            ★ 本章为什么存在：考试事件是玩家「莫名其妙就亏了」的第一现场，
              而它的频率与幅度又**不能凭玩家自己猜**（只能看到顶部的倒计时）。
              不写清楚两件事：① 方向是 50/50 而不是“总是跌”；
                             ② 各事件间隔不一样（小测 3 分钟一次 vs 适应 30 分钟）。

            ★★ 本章所有数字的取值原则（与本章其余章节一致：不凭印象写）
              · 频率 = **顶部倒计时实际显示的节拍值**（不是配置里的原始间隔）
                配置是 150/450/900/1800s，但事件检查是 60s 一跳，
                所以小测实际落在 **180s（3 分钟）**、月考 **480s（8 分钟）**，
                期末/适应刚好整除 → 15/30 分钟不变。
                （倒计时已对齐到节拍，因此倒计时归零那一刻就是事件真正发生时刻。）
                ⚠️ 若将来把 EVENT_CHECK_INTERVAL_S 改大（如 300s），
                   本表的“约 3 分钟 / 约 8 分钟”会跟着变，**必须同步改这里**。
              · 影响范围 → events.event_symbol_count()
              · 幅度 → events.MAGNITUDE_BANDS（已按 A284 加法冲击口径描述）

            ★ 黑天鹅只写“每小时最多 1 次”，**不给更具体的频率**：
              它是「每 600s 损一次 1% 骰子 + 3600s 冷却」，不存在“平均几分钟一次”；
              写一个具体数字等于暗示玩家可以卡时间（而且那个数字对玩家毫无意义）。
          -->
          <section :id="'help-events'">
            <h2 class="mb-3 text-title text-text-primary">📝 考试事件</h2>

            <div class="help-card">
              <p>
                考试事件是系统<b>随机触发</b>的行情冲击：每次事件让某些科目的均分瞬间变化，
                价格随之跳动。就像现实中公布成绩那一刻，家长群直接炸锅。
              </p>
              <p>
                事件不需要你做任何事，它自己会来。你能做的只有两件：
                <b>控住仓位</b>，以及<b>看顶部倒计时预判</b>。
              </p>
              <p class="help-example">
                例子：数学均分 81，一次小测把它打了 0.75% → 均分变成约
                <b class="num-mono">80.39</b>，价格从 <b class="num-mono">8.10</b>
                变成约 <b class="num-mono">8.04</b>。你手上如果拿着 100 倍的数学多单，
                这一下就是 75% 的本金浮动。
              </p>
            </div>

            <div class="mt-3 overflow-hidden rounded-card border border-border">
              <table class="help-table">
                <thead>
                  <tr>
                    <th>事件</th>
                    <th>频率</th>
                    <th>影响范围</th>
                    <th class="text-right">幅度</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td>小测</td>
                    <td class="num-mono">约 3 分钟</td>
                    <td>1~2 个品种</td>
                    <td class="num-mono text-right">多数 ≤0.75%，最高 3%</td>
                  </tr>
                  <tr>
                    <td>月考</td>
                    <td class="num-mono">约 8 分钟</td>
                    <td>2~4 个品种</td>
                    <td class="num-mono text-right">多数 ≤1%，最高 3%</td>
                  </tr>
                  <tr>
                    <td>期末</td>
                    <td class="num-mono">15 分钟</td>
                    <td><b>全部品种</b></td>
                    <td class="num-mono text-right">多数 ≤1.5%，最高 4.5%</td>
                  </tr>
                  <tr>
                    <td>适应性考试</td>
                    <td class="num-mono">30 分钟</td>
                    <td><b>全部品种</b></td>
                    <td class="num-mono text-right">多数 ≤2%，最高 6%</td>
                  </tr>
                  <tr>
                    <td>黑天鹅</td>
                    <td class="num-mono">每小时最多 1 次</td>
                    <td>1 个 ~ 全部</td>
                    <td class="num-mono text-right"><b>5% ~ 10%</b></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="mt-2 text-caption text-text-secondary">
              幅度为相对初始均分的冲击比例，价格变动幅度与之相当。规则见 docs/08 A284。
            </p>
            <p class="help-src">
              来源：events.py（EVENT_INTERVALS_S / MAGNITUDE_BANDS / event_symbol_count）；
              频率列取「事件检查节拍对齐后」的值（见 docs/08 A287）
            </p>

            <div class="help-card mt-3">
              <p>
                <b>事件的方向</b><br />
                每次事件的涨跌方向是<b>独立随机</b>的：<b class="num-mono">50%</b> 涨、
                <b class="num-mono">50%</b> 跌，与你持什么仓、当时价格高低都无关。
                所以涨的时候做多赚，跌的时候做空赚；猜错方向就是双倍代价
                （价格逆行 + 还占着保证金）。
              </p>
              <p>
                <b>为什么要关注</b><br />
                高杠杆玩家的爆仓几乎都发生在事件那一刻：价格一次跳动就足以把保证金率打到
                <b class="num-mono">0.5%</b> 以下。
                <b>一次黑天鹅（5%~10%）足以打爆 100 倍杠杆</b>；
                而期末与适应性考试<b>波及全部持仓</b>，没地方躲。
              </p>
              <p>
                <b>事件倒计时</b><br />
                交易界面顶部会显示「下一次事件倒计时」（小测 / 月考 / 期末 / 适应）。
                <b>黑天鹅不显示</b> —— 它是随机触发的，能预判就不叫黑天鹅了。
                倒计时<b>剩余 30 秒内变橙色</b>、<b>剩余 10 秒内变红色并闪烁</b>；
                归零那一刻显示「即将触发」—— 这就是事件真正生效的瞬间。
                （导演全手动控制的频道没有自动事件，因此不显示倒计时。）
              </p>
              <p>
                <b>冲突规则</b><br />
                多个事件同时到点时，只有一个生效。优先级是<b>全序</b>（从高到低）：
              </p>
              <p class="help-formula">
                黑天鹅 &gt; 适应性考试 &gt; 期末 &gt; 小测 &gt; 月考
              </p>
              <p>
                被比下去的事件<b>本次作废</b>，并从此刻起重新计时（不是攒到下一轮一起发），
                所以不会出现「两次小测抵消一次期末」这种叠加。
              </p>
              <p class="help-src">
                来源：events.EVENT_PRIORITY（docs/08 决策 #5）；
                倒计时颜色与阈值见 components/EventCountdown
              </p>
            </div>
          </section>

          <!-- ================= 10. 常见问题 ================= -->
          <section :id="'help-faq'">
            <h2 class="mb-3 text-title text-text-primary">❓ 常见问题</h2>
            <div class="flex flex-col gap-2">
              <details v-for="(item, index) in faqs" :key="index" class="help-faq">
                <summary>{{ item.q }}</summary>
                <p>{{ item.a }}</p>
              </details>
            </div>
          </section>

          <!-- ================= 11. 成为导演（申请入口） ================= -->
          <!--
            ★ 为什么这一段不只是文字，而是真的放了一个可点链接：
              帮助页是玩家“找答案”的地方，“怎么当导演”必然会被问到，
              但只有文字说明而没入口，等于把用户赶到手输网址 —— 那还是没入口。
            ★ 用 router-link + 路由名（不写路径字面量），与登录/注册页同一惯例。
          -->
          <section :id="'help-director'">
            <h2 class="mb-3 text-title text-text-primary">🎬 成为导演</h2>
            <div class="help-card">
              <p>
                导演可以自己开一个频道：设定初始资金、控制行情趋势、插针、
                触发考试事件、管理频道内的玩家。
              </p>
              <p>
                <b>申请方式</b>：提交一套新账号（用户名 + 密码 + 申请理由）。
                提交后<strong>不会立即生效</strong>，需要超级导演在后台审批；
                审批通过时系统才用你提交的这套账号创建导演身份。
              </p>
              <router-link
                :to="{ name: 'director-apply' }"
                data-director-apply-entry="help"
                class="mt-1 inline-flex min-h-[44px] items-center rounded-btn border border-accent/40 bg-accent/10 px-4 text-body text-accent transition-colors hover:bg-accent/20"
              >
                申请成为导演 →
              </router-link>
              <p class="help-warn">
                申请时不能用已有的玩家用户名（会被拒：“用户名已被占用”）。
                也就是说“把现有账号升级成导演”这条路<b>不存在</b> ——
                走申请流程的结果是另得一个导演账号。
                自己拍摄自用的话，直接用超级导演账号即可：它本身就能建频道、
                进导演控制台，不需要审批。
              </p>
            </div>
          </section>

          <!-- ================= 免责声明 ================= -->
          <footer
            class="rounded-card border border-border bg-bg-secondary px-4 py-3 text-[11px] leading-relaxed text-text-disabled"
          >
            本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。成绩请靠踏实努力获得。
          </footer>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/*
  帮助页的正文样式集中在这里（而不是散落在模板里写几十个 class），
  因为它是长文档：字号、行距、列表缩进需要整体一致。
  ⚠️ 颜色全部走主题变量，深浅色都能读。
*/

.help-card {
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--bg-secondary);
  padding: 12px 14px;
  font-size: 13px;
  line-height: 1.85;
  color: var(--text-primary);
}

.help-card p {
  margin: 0 0 8px;
}

.help-card p:last-child {
  margin-bottom: 0;
}

.help-card ul,
.help-card ol {
  margin: 6px 0 8px;
  padding-left: 1.25rem;
  list-style: disc;
}

.help-card ol {
  list-style: decimal;
}

.help-card li {
  margin-bottom: 4px;
}

.help-list-plain {
  list-style: none !important;
  padding-left: 0 !important;
}

/* 来源标注：小字、弱化，但必须存在（便于核对与同步） */
.help-src {
  margin-top: 10px !important;
  font-size: 10px;
  color: var(--text-disabled);
}

/* 例子块：左侧强调色竖线，与普通段落区分 */
.help-example {
  border-left: 2px solid var(--color-accent);
  background: color-mix(in srgb, var(--color-accent) 8%, transparent);
  padding: 8px 10px;
  border-radius: 0 6px 6px 0;
}

/* 警告块 */
.help-warn {
  border-left: 2px solid var(--color-warning);
  background: color-mix(in srgb, var(--color-warning) 10%, transparent);
  padding: 8px 10px;
  border-radius: 0 6px 6px 0;
}

.help-formula {
  /*
    ⚠️ 字体不再在这里写 font-family：
       本项目**没有** --font-mono 这个 CSS 变量（曾经写过 var(--font-mono, monospace)，
       虽因带回退值不会坏，但等于自造了一套字体定义，与全局不一致）。
       等宽字体的唯一定义在 global.css 的 .num-mono，模板里直接加该类即可。
  */
  font-size: 12px;
  text-align: center;
  padding: 6px;
  border-radius: 6px;
  background: var(--bg-tertiary);
  color: var(--text-secondary);
}

/* 方向色：红涨绿跌（与全局一致） */
.help-up {
  color: var(--color-up);
}

.help-down {
  color: var(--color-down);
}

.help-stay {
  color: var(--color-down);
}

.help-roof {
  color: var(--color-up);
}

/* 表格 */
.help-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}

.help-table th,
.help-table td {
  padding: 6px 10px;
  border-bottom: 1px solid var(--border);
  text-align: left;
}

.help-table th {
  background: var(--bg-tertiary);
  color: var(--text-secondary);
  font-weight: 500;
}

.help-table tr:last-child td {
  border-bottom: none;
}

/* FAQ */
.help-faq {
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--bg-secondary);
  padding: 10px 12px;
}

.help-faq summary {
  cursor: pointer;
  font-size: 13px;
  color: var(--text-primary);
  list-style: none;
}

.help-faq summary::-webkit-details-marker {
  display: none;
}

.help-faq summary::before {
  content: '▸ ';
  color: var(--text-disabled);
}

.help-faq[open] summary::before {
  content: '▾ ';
}

.help-faq p {
  margin: 8px 0 0;
  font-size: 12px;
  line-height: 1.8;
  color: var(--text-secondary);
}
</style>
