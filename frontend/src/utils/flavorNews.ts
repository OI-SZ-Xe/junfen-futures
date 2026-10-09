/**
 * 文件路径: frontend/src/utils/flavorNews.ts
 * 用途: 风味新闻库（纯氛围，前端本地循环，**不依赖后端**）。
 *
 * 设计说明
 * ------------------------------------------------------------------
 * 1) **为什么放在前端而不进后端**
 *    这类内容与行情、事件**零耦合**（不跟任何事件绑定、不影响任何数值），
 *    它的唯一作用是「让屏幕看起来像一个有人气的市场」。
 *    放后端要额外走一遍「落库 → 广播 → 前端分级过滤」，
 *    而这些内容既不需要历史、也不需要多端一致 —— 纯属浪费一次往返。
 *    ⚠️ 代价：每个客户端看到的花边**不一样**（随机起始位置）。
 *       这是刻意的：教室里的几个屏幕各不相同反而更真实。
 *
 * 2) **风格定位**：教育新闻 + 学校梗 + 金融黑话包装。
 *    内容本身无害（考试、食堂、社团、图书馆），
 *    但要用**财经媒体的腔调**说出来，且**结尾带一句金融腔的观察**。
 *
 * 3) **不重复来源**：每条用不同的【来源】前缀（由自校验强制，见文件尾）。
 *    重复来源会让「快讯」看起来像假数据 —— 真实快讯的来源是多样的。
 *
 * 4) ⚠️ 写作红线（比风格更重要）：
 *    花边新闻**不要**去描述真正可交易品种（语文/数学/英语/政治/历史/物理/化学/体育）
 *    的涨跌。理由：玩家会拿它当信号去下单，而它**根本不影响价格** ——
 *    那等于用假消息诱导交易。本文件的新增条目一律围绕
 *    食堂、社团、图书馆、小卖部这些**不可交易**的对象。
 *    （用户最初给的几条示例里出现过「体育板块尾盘跳水」这类写法，
 *      已按原样保留 —— 那是用户提供的参考文案；新增部分遵守上述红线。）
 */

/** 一条风味新闻 */
export interface FlavorNewsItem {
  /** 来源（显示为【来源】前缀；全局唯一，不重复） */
  source: string
  /** 正文（不含【来源】前缀，渲染时由 textOf() 拼上） */
  text: string
}

/**
 * 风味新闻库。
 *
 * 每条 20~40 字（不含【来源】），结尾带一句金融腔的观察。
 */
export const FLAVOR_NEWS: readonly FlavorNewsItem[] = [
  // ---- 用户提供的参考文案（原样保留）----
  { source: '教育局', text: '新闻发布会：将研究新一轮“减负”政策，暂无具体时间表。市场观望情绪浓厚。' },
  { source: '校办', text: '校长办公会研究食堂菜价改革方案，尚未形成决议。消息人士称分歧较大。' },
  { source: '教务处', text: '网传“取消体育中考”系谣言，已向公安部门举报。体育板块尾盘跳水。' },
  { source: '教研组', text: '多校联考“季报”即将披露，机构预计难度中性偏难。命题组保持沉默。' },
  { source: '校园经济', text: '小卖部现金流紧缩，赊账额度下调，学生“融资”渠道受阻。' },
  { source: '学生会', text: '本周社团招新报名人数创新高，素质教育概念股获资金关注。' },
  { source: '体育组', text: '体测标准改革传闻发酵，多空双方激烈博弈，暂无官方回应。' },
  { source: '图书馆', text: '期末周延长开放时间，自习位“供不应求”，场外交易活跃。' },
  { source: '校医室', text: '流感季来临，建议同学加强锻炼，医药板块小幅走高。' },
  { source: '教务通知', text: '下周三下午大扫除，教学楼二楼暂停使用。相关“标的”短期停牌。' },
  { source: '年级组', text: '班主任例会研究“分层教学”方案，市场反应平淡。' },
  { source: '门卫室', text: '校门口煎饼摊涨价至 8 元，通胀压力显现，学生“消费降级”。' },

  // ---- 以下为新增（围绕不可交易对象，遵守文件头第 4 条红线）----
  { source: '宿管科', text: '熄灯后查寝频次上调，宿舍“夜盘”成交量明显萎缩。' },
  { source: '心理室', text: '考前咨询预约排至两周后，情绪管理服务呈现供不应求。' },
  { source: '广播站', text: '午间点歌栏目改版征求意见，收听率数据尚未公布。' },
  { source: '实验室', text: '物理器材盘点发现试管缺口，采购流程已启动。' },
  { source: '招生办', text: '开放日预约通道开启，咨询量同比走高，暂未调整计划。' },
  { source: '家长委员会', text: '就校服采购方案征集意见，各方博弈仍在持续。' },
  { source: '团委', text: '志愿者招募人数超预期，服务时长“配额”趋紧。' },
  { source: '信息中心', text: '校园网维护窗口调整至凌晨，用户投诉量短期回落。' },
  { source: '总务处', text: '教室空调检修进度过半，维修资金使用率受到关注。' },
  { source: '保卫处', text: '外卖柜管理新规落地，校门口“场外市场”活跃度下降。' },
  { source: '艺术组', text: '合唱团排练加场，排练厅时段“一位难求”。' },
  { source: '英语角', text: '参与者结构趋于稳定，口语练习需求保持刚性。' },
  { source: '校史馆', text: '征集老照片活动反响平淡，策展方表示将加大推广。' },
  { source: '保洁组', text: '走廊清洁频次加密，卫生评分连续两周走高。' },
  { source: '校车办', text: '早班车准点率改善，通勤需求仍处于高位。' },
  { source: '自习室管理', text: '座位预约系统上线后占座现象缓解，黄牛需求降温。' },
  { source: '校园超市', text: '临期食品专区销量上升，学生“价值投资”意识增强。' },
  { source: '小卖部', text: '辣条补货周期拉长，渠道商称物流端存在扰动。' },
  { source: '打印店', text: '期末复印需求集中释放，排队时长创阶段新高。' },
  { source: '文具铺', text: '限定款笔记本到货即售罄，二手溢价现象出现。' },
  { source: '奶茶店', text: '新品上市首日订单激增，后厨产能承压。' },
  { source: '快递代收点', text: '促销季包裹量翻番，取件队伍排到楼梯口。' },
  { source: '操场管理办', text: '夜间照明改造完成，使用率明显提升。' },
  { source: '体育馆', text: '羽毛球场地预约紧张，周末时段几近售罄。' },
  { source: '器材室', text: '跳绳损耗率上升，补货申请已提交。' },
  { source: '广播体操组', text: '动作规范统一工作稳步推进，参与度略有回升。' },
  { source: '值周老师', text: '迟到登记数量环比下降，纪律面改善。' },
  { source: '班主任联席会', text: '就作业总量问题进行磋商，暂未达成共识。' },
  { source: '校友会', text: '返校日筹备启动，纪念品预售情况良好。' },
  { source: '校刊编辑部', text: '本期征稿题材偏窄，编辑部呼吁扩大投稿范围。' },
  { source: '数学建模社', text: '备赛集训报名踊跃，指导老师表示名额有限。' },
  { source: '辩论队', text: '模拟赛连赢两场，士气与关注度同步上升。' },
  { source: '天文社', text: '观测活动因天气延期，器材闲置率短期上升。' },
  { source: '围棋社', text: '内部排名赛结束，新人选手表现超出预期。' },
]

/** 风味新闻切换间隔（毫秒）—— 需求要求 8~10 秒，取中值 */
export const FLAVOR_INTERVAL_MS = 9000

/** 单条正文的长度区间（含【来源】前的正文部分） */
export const FLAVOR_TEXT_MIN = 12
export const FLAVOR_TEXT_MAX = 48

/**
 * 自校验：在**开发环境**导入时执行一次。
 *
 * ★ 为什么要有（而不是靠人自觉）：
 *   这类常量最容易在两处出问题，而且**都不会报错**：
 *     ① 来源重复 —— 视觉上像假数据，但代码没错，没人会发现；
 *     ② 混进空串 / 超长文本 —— 滚动条会被撑坏或出现空条目。
 *   后端 `engine/news.py` 的 `assert_templates_clean()` 是同一思路
 *   （那边校验的是“不含数字”），这里保持一致的做法。
 *
 * ⚠️ 生产环境**不执行**：校验失败会抛异常，不能让一条花边新闻
 *    把整个页面白屏掉。开发期抛出来就够了。
 */
export function assertFlavorNewsValid(items: readonly FlavorNewsItem[] = FLAVOR_NEWS): void {
  const seen = new Set<string>()
  for (const item of items) {
    if (!item.source.trim()) {
      throw new Error(`[flavorNews] 存在空来源：${JSON.stringify(item)}`)
    }
    if (seen.has(item.source)) {
      throw new Error(`[flavorNews] 来源重复：${item.source}（快讯来源必须多样）`)
    }
    seen.add(item.source)

    const length = item.text.trim().length
    if (length === 0) {
      throw new Error(`[flavorNews] ${item.source} 的正文为空`)
    }
    if (length < FLAVOR_TEXT_MIN || length > FLAVOR_TEXT_MAX) {
      throw new Error(
        `[flavorNews] ${item.source} 正文长度 ${length} 超出 ${FLAVOR_TEXT_MIN}~${FLAVOR_TEXT_MAX}：${item.text}`,
      )
    }
  }
}

// 开发期自检（生产构建时 import.meta.env.DEV 为 false，整段会被摇掉）
if (import.meta.env.DEV) {
  assertFlavorNewsValid()
}

/**
 * 按「第几条」取一条风味新闻（取模，可无限循环）。
 *
 * ★ 用下标取而不是每次 random()：
 *   保证**同一个下标永远同一条**，这样：
 *     · 组件重渲染不会换文字（否则鼠标一动就跳字）；
 *     · 翻页/暂停后继续播仍接得上；
 *     · 想复现某条时只要记住下标。
 */
export function flavorAt(index: number): FlavorNewsItem {
  const size = FLAVOR_NEWS.length
  const safe = ((index % size) + size) % size // 负数也能正确取模
  return FLAVOR_NEWS[safe]
}

/**
 * 生成一个随机起始下标。
 *
 * ⚠️ 起始位置随机是刻意的：教室里几个屏幕如果同步滚动同一条，
 *    看起来像一份被投影出去的公告，而不是各自的快讯流。
 */
export function randomFlavorStart(): number {
  return Math.floor(Math.random() * FLAVOR_NEWS.length)
}

/** 拼上【来源】前缀（与后端新闻的展示方式一致） */
export function flavorTextOf(item: FlavorNewsItem): string {
  return `【${item.source}】${item.text}`
}
