/**
 * 文件路径: frontend/scripts/diag-kline-console.js
 * 用途: 【现场诊断脚本】在浏览器 Console 里**直接粘贴运行**，用来定位
 *       「K 线悬浮 tooltip 不显示」到底卡在哪一层。
 *
 * 无需改代码、无需刷新、无需构建。运行后它会：
 *   1. 检查当前页面上跑的是不是**带修复的构建**（看 window.__KLINE_DEBUG__ 与版本号）
 *   2. 用 MutationObserver 盯着「图例元素是否出现/被移除」（带时间戳）
 *   3. 检查图表容器：canvas 数量、尺寸、图例的 CSS 是否被隐藏
 *   4. 5 秒后自动打印一份**带结论**的报告
 *
 * 用法：
 *   ① 打开交易页（有 K 线图的那个页面）
 *   ② F12 → Console → 粘贴本文件全部内容 → 回车
 *   ③ **立刻把鼠标在 K 线图上慢慢来回移动 5 秒**（别停）
 *   ④ 看 Console 输出，把结果发回
 *
 * 备用（更深的信息，需要刷新一次）：
 *   localStorage.setItem('kline:debug','1'); location.reload()
 *   然后悬停 → Console 执行 __KLINE_DEBUG__.report()
 */

(() => {
  'use strict'

  const LOG = (msg) => console.log('%c[K线诊断] ' + msg, 'color:#58a6ff')
  const OK = (msg) => console.log('%c[K线诊断] ✅ ' + msg, 'color:#3fb950')
  const BAD = (msg) => console.log('%c[K线诊断] ❌ ' + msg, 'color:#f85149;font-weight:bold')
  const WARN = (msg) => console.log('%c[K线诊断] ⚠️ ' + msg, 'color:#d29922')

  // -------------------------------------------------------------------------
  // 一、先确认“跑的是哪一版”
  // -------------------------------------------------------------------------
  console.log('%c========== K 线悬浮图例 · 现场诊断 ==========', 'color:#58a6ff;font-weight:bold')

  const dbg = window.__KLINE_DEBUG__
  if (dbg) {
    OK(
      '页面已加载带诊断通道的构建（行为版本 = ' +
        (dbg.state && dbg.state.build ? dbg.state.build : '（尚未记录）') +
        '）',
    )
  } else {
    BAD(
      'window.__KLINE_DEBUG__ 不存在 → **当前浏览器里跑的很可能不是带修复的构建**。\n' +
        '     请先确认前端已重新部署，然后强制刷新（Ctrl+F5 / InPrivate 也请确认 URL 是生产域名）。',
    )
    WARN('下面仍会继续检查 DOM，但结论可能对不上最新代码。')
  }

  // -------------------------------------------------------------------------
  // 二、找到图表容器与图例
  // -------------------------------------------------------------------------
  const findChartRoot = () => {
    // 图表容器里会有 lightweight-charts 插入的 canvas
    const canvases = Array.from(document.querySelectorAll('canvas'))
    if (canvases.length === 0) return null
    // 取最大的那个 canvas 所在的容器（图表主画布）
    let best = canvases[0]
    canvases.forEach((c) => {
      const a = (c.clientWidth || 0) * (c.clientHeight || 0)
      const b = (best.clientWidth || 0) * (best.clientHeight || 0)
      if (a > b) best = c
    })
    return best.closest('div.relative') || best.parentElement
  }

  const root = findChartRoot()
  if (!root) {
    BAD('页面上没有找到 canvas → 可能这个页面没有 K 线图（请在有图表的交易页运行）')
  } else {
    const rect = root.getBoundingClientRect()
    OK(`找到图表容器：${Math.round(rect.width)} × ${Math.round(rect.height)} px`)
    if (rect.width < 80 || rect.height < 80) {
      WARN('图表容器尺寸过小 → 图表可能根本没画出来（此时不会有 tooltip）')
    }
  }

  const legendNow = document.querySelector('[data-kline-legend]')
  LOG('检查时图例元素：' + (legendNow ? '存在' : '不存在（如果你此刻正悬停在图上，就已经是问题了）'))

  // -------------------------------------------------------------------------
  // 三、盯住图例的“出现 / 消失”时间线（最关键的证据）
  // -------------------------------------------------------------------------
  const t0 = performance.now()
  const timeline = []
  const seen = { added: 0, removed: 0 }

  const observer = new MutationObserver((records) => {
    for (const rec of records) {
      // 新增节点里有没有图例
      for (const node of rec.addedNodes) {
        if (node.nodeType !== 1) continue
        if (node.matches?.('[data-kline-legend]') || node.querySelector?.('[data-kline-legend]')) {
          seen.added++
          timeline.push(`+${((performance.now() - t0) / 1000).toFixed(2)}s 图例**出现**`)
        }
      }
      // 移除节点里有没有图例
      for (const node of rec.removedNodes) {
        if (node.nodeType !== 1) continue
        if (node.matches?.('[data-kline-legend]') || node.querySelector?.('[data-kline-legend]')) {
          seen.removed++
          timeline.push(`+${((performance.now() - t0) / 1000).toFixed(2)}s 图例**被移除**`)
        }
      }
    }
  })
  if (root) {
    observer.observe(root, { childList: true, subtree: true })
  }

  LOG('开始监听 5 秒…… 请**立刻把鼠标在 K 线图上慢慢来回移动**（不要停在原地）')

  setTimeout(() => {
    observer.disconnect()
    console.log('%c---------- 5 秒结束，结论如下 ----------', 'color:#58a6ff;font-weight:bold')

    console.log(
      `图例出现次数=${seen.added}  被移除次数=${seen.removed}` +
        (timeline.length ? '\n时间线：\n  ' + timeline.slice(0, 12).join('\n  ') : ''),
    )

    // 深层：如果装了调试通道，直接调它的报告
    if (window.__KLINE_DEBUG__ && typeof window.__KLINE_DEBUG__.report === 'function') {
      console.log('%c--- 以下是应用内诊断（更细） ---', 'color:#8b949e')
      try {
        window.__KLINE_DEBUG__.report()
      } catch (err) {
        BAD('应用内诊断报告失败：' + err)
      }
    }

    console.log('%c---------- 怎么读 ----------', 'color:#58a6ff;font-weight:bold')
    if (seen.added === 0 && seen.removed === 0) {
      BAD(
        '图例**从未**出现在 DOM 里 → 问题在“状态没更新”这一层，不是 CSS 隐藏。\n' +
          '     最可能：① 库的回调没进来（十字线在动 ≠ 我们的回调在跑）\n' +
          '             ② 或取值三条来源都失败（见应用内诊断里的“未更新原因”）\n' +
          '     请把本屏全部输出发回。',
      )
    } else if (seen.added > 0 && seen.removed > seen.added / 2) {
      WARN(
        '图例反复出现又消失 → 疑似“误清除”（例如把右侧留白当成离开图表），\n' +
          '     或数据每次刷新都把状态顶掉。请看时间线里两者的间隔。',
      )
    } else if (seen.added > 0) {
      OK(
        '图例确实被插进 DOM 了（出现 ' +
          seen.added +
          ' 次）。若肉眼仍看不到，就是**样式/位置**问题：\n' +
          '     请看下面的样式检查。',
      )
      const el = document.querySelector('[data-kline-legend]')
      if (el) {
        const cs = getComputedStyle(el)
        const r = el.getBoundingClientRect()
        console.log('图例样式：', {
          display: cs.display,
          visibility: cs.visibility,
          opacity: cs.opacity,
          position: cs.position,
          zIndex: cs.zIndex,
          backgroundColor: cs.backgroundColor,
          color: cs.color,
          rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
        })
        if (cs.display === 'none' || cs.visibility === 'hidden' || Number(cs.opacity) === 0) {
          BAD('CSS 把图例隐藏了（display/visibility/opacity）')
        } else if (r.width === 0 || r.height === 0) {
          BAD('图例尺寸为 0 → 位置或布局有问题')
        } else if (r.width < 60 || r.height < 20) {
          WARN('图例尺寸异常地小，可能被压扁了')
        } else {
          OK('图例样式与尺寸看起来正常（若肉眼看不到，请截图发回）')
        }
      }
    }

    // 把结果也挂到 window 上，方便用户直接复制
    window.__KLINE_DIAG__ = { seen, timeline, hasDebugChannel: Boolean(window.__KLINE_DEBUG__) }
    LOG('结果已存放在 window.__KLINE_DIAG__（可 copy(JSON.stringify(__KLINE_DIAG__)) 复制）')
  }, 5000)
})()
