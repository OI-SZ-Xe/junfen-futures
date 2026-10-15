/**
 * 文件路径: frontend/scripts/dom-shim.mjs
 * 用途: 一个**极简 DOM 实现**，让 Vue 3 的 runtime-dom 能在 Node 里把真实组件挂载起来。
 *
 * ★★ 为什么需要它（以及为什么不用 jsdom）
 *   本项目的测试基线要求「不引入任何新依赖」。而组件级测试（点按钮 → 断言请求发出）
 *   必须有一个真实 DOM。jsdom / happy-dom / @vue/test-utils 都**不在**依赖里，
 *   装它们会改动 lockfile、拖慢 CI、并与「零新依赖」的约定冲突。
 *
 *   因此这里手写一个「够 Vue 用」的最小实现。它**不是**通用 DOM，
 *   只覆盖 Vue 运行时真正调用到的那些 API：
 *     节点树操作 / 属性 / class / style / 事件 / textContent / value / querySelector
 *
 * ★★ 必须知道的两个使用约束
 *   1) 必须在 **import Vue 之前**调用 installDom()。
 *      原因：@vue/runtime-dom 在模块初始化时就把 `document` 抓进了闭包
 *      （`const doc = typeof document !== 'undefined' ? document : null`）。
 *      先装 DOM、再动态 import 被测代码，否则所有 createElement 都是 null 调用。
 *   2) 这是**测试替身**，不是产品代码：不要在任何 src/ 下引用它。
 *
 * ★ 已知不支持（用到再补，别默默认为支持）
 *   · HTML 解析（innerHTML 只记录字符串，不会变成节点树）
 *   · CSS 计算（getComputedStyle 返回空壳）
 *   · Shadow DOM / SVG 的命名空间细节
 */

/** 事件监听表：用 WeakMap 挂在不污染节点属性的地方 */
const listeners = new WeakMap()

/** 全 0 矩形：桩里的「默认不可见」盒子 */
const ZERO_RECT = Object.freeze({
  x: 0,
  y: 0,
  top: 0,
  left: 0,
  right: 0,
  bottom: 0,
  width: 0,
  height: 0,
})

class ShimNode {
  constructor(nodeType, nodeName) {
    this.nodeType = nodeType // 1=元素 3=文本 8=注释
    this.nodeName = nodeName
    this.tagName = nodeType === 1 ? nodeName.toUpperCase() : undefined
    this.childNodes = []
    this.parentNode = null
    this.attributes = {}
    this.style = createStyle()
    this._text = ''
    this._value = ''
    this._listeners = {}
    this._data = {} // dataset
    listeners.set(this, this._listeners)
    if (nodeType === 1) {
      // 让 `el.classList.add()` 走的还是同一份 className 状态
      const self = this
      this.classList = {
        add: (...names) => {
          const set = new Set(self._classNames())
          names.forEach((n) => n && set.add(n))
          self.attributes.class = [...set].join(' ')
        },
        remove: (...names) => {
          const set = new Set(self._classNames())
          names.forEach((n) => set.delete(n))
          self.attributes.class = [...set].join(' ')
        },
        contains: (name) => self._classNames().includes(name),
        toggle: (name) => {
          if (self._classNames().includes(name)) self.classList.remove(name)
          else self.classList.add(name)
        },
      }
    }
  }

  // ---------- 便捷读取 ----------
  get children() {
    return this.childNodes.filter((n) => n.nodeType === 1)
  }

  get firstChild() {
    return this.childNodes[0] ?? null
  }

  /**
   * parentElement（DOM 标准）：父节点**是元素**时返回它，否则 null。
   *
   * ★★ 为什么必须补（两个真需求，不是为测试而测试）：
   *   1) lightweight-charts 卸载时会调
   *        el.parentElement.removeChild(el)
   *      桩里没这个属性 → 拿到 `undefined` →
   *      `null !== undefined` 为真 → 调 removeChild 抛 TypeError
   *      → **组件一卸载就崩**，测试根本走不到后面的断言。
   *   2) `KLineChart.markDebugState()` 的 DOM 探测也是：
   *        containerRef.value?.parentElement?.querySelector('[data-kline-legend]')
   *      没这个属性时探测恒为 undefined（诊断报告里就看不出“图例到底在不在 DOM”）。
   *   ★ 必须返回 **null** 而不是 undefined：DOM 规范如此，而库用 `!== null` 判断。
   */
  get parentElement() {
    const parent = this.parentNode
    return parent && parent.nodeType === 1 ? parent : null
  }

  get lastChild() {
    return this.childNodes[this.childNodes.length - 1] ?? null
  }

  get nextSibling() {
    if (!this.parentNode) return null
    const list = this.parentNode.childNodes
    const index = list.indexOf(this)
    return index >= 0 ? (list[index + 1] ?? null) : null
  }

  get previousSibling() {
    if (!this.parentNode) return null
    const list = this.parentNode.childNodes
    const index = list.indexOf(this)
    return index > 0 ? (list[index - 1] ?? null) : null
  }

  get className() {
    return this.attributes.class ?? ''
  }

  set className(value) {
    this.attributes.class = String(value ?? '')
  }

  get value() {
    return this._value
  }

  set value(value) {
    this._value = value == null ? '' : String(value)
  }

  get disabled() {
    // ★★ 必须按**布尔属性**的语义判定（只看“在不在”，不看值是什么）。
    //
    // 旧实现：`attributes.disabled === '' || attributes.disabled === true`。
    // 后果（P25 这轮真实踩到）：Vue 把 `:disabled="true"` 写成了
    // **属性字符串 "true"**（不是空串也不是布尔 true）时，
    // getter 返回 **false** —— 于是“明明禁用了的按钮”，
    // 在测试里看起来是**可点的**。
    // 这是个很危险的偏向：它会让“把按钮写成永远可点”的回归**看起来是绿的**。
    //
    // 真实浏览器里 disabled 是布尔属性：出现即生效，值无关（甚至 `disabled="false"` 也是禁用）。
    // :返回: 属性是否存在
    return Object.prototype.hasOwnProperty.call(this.attributes, 'disabled')
  }

  set disabled(value) {
    if (value) this.attributes.disabled = ''
    else delete this.attributes.disabled
  }

  /**
   * `title`（工具提示）—— 反映到属性上。
   *
   * ★★ 为什么要补（本轮真实踩到，与 disabled 同一类保真度缺口）：
   *   本桩原来**根本没有 title**（全文件 0 处）。而 Vue 在 patchProp 时
   *   先判断 `key in el`：不在就 `setAttribute('title', ...)`。
   *   于是 `el.title` 永远读到 undefined —— 任何「悬停提示是否说明了原因」
   *   的断言都会**假红**（或反过来：把“提示没写上”的回归当成绿的）。
   *   真实浏览器里 title 是一个**反映属性**（attribute ↔ property 双向同步），
   *   所以这里两个方向都要通。
   */
  get title() {
    const raw = this.attributes.title
    return raw === undefined ? '' : String(raw)
  }

  set title(value) {
    if (value == null || value === false) delete this.attributes.title
    else this.attributes.title = String(value)
  }

  get dataset() {
    return this._data
  }

  /** 元素上的所有文本（递归拼接，用于断言「界面上到底显示了什么」）
   *
   * ★★ 为什么必须**排除注释节点**（本轮修正的保真度缺陷）：
   *   真实 DOM 的 textContent 只拼接**文本节点**（nodeType 3），
   *   注释（nodeType 8）不计入。旧实现把注释也拼进去了，后果是：
   *     · 组件里的 `<!-- 注释 -->` 会阫入 textContent →
   *       `textContent.includes('开')` 可能被**注释里的“开”字**满足，
   *       于是断言在“图例根本没渲染”时也会变绿（**假绿**）；
   *     · 而且断言失败时打印出来的文本里混着注释，极难读
   *       （本轮就出现过：“开 / 高 / 低 / 收：均按该根自己的方向着色”
   *         —— 那是注释，不是图例内容）。
   */
  get textContent() {
    if (this.nodeType === 3) return this._text
    if (this.nodeType !== 1) return ''
    return this.childNodes
      .map((c) => (c.nodeType === 1 || c.nodeType === 3 ? c.textContent : ''))
      .join('')
  }

  set textContent(value) {
    // Vue 在 mount 时会用 `container.textContent = ''` 清空容器
    this.childNodes.forEach((c) => (c.parentNode = null))
    this.childNodes = []
    if (value !== '' && value != null && this.nodeType === 1) {
      this.appendChild(createShimText(String(value)))
    } else {
      this._text = String(value ?? '')
    }
  }

  get innerHTML() {
    return this._html ?? ''
  }

  set innerHTML(value) {
    // ⚠️ 不解析 HTML —— 只记录，便于测试断言。真实挂载走 createElement 路径，不依赖它。
    this._html = String(value ?? '')
    this.childNodes.forEach((c) => (c.parentNode = null))
    this.childNodes = []
  }

  /**
   * 元素所属文档。
   *
   * ★ 为什么必须补（真实需求，不是为测试而测试）：
   *   Vue 的 Transition 在 leave 钩子里会调 forceReflow()，其中一行是
   *     targetDocument.body.offsetHeight
   *   而 targetDocument 取自元素的 ownerDocument 属性。桩里没有这个属性 →
   *   undefined.body 抛 TypeError，表现为「组件卸载时报一堆 Vue warn 然后进程崩」。
   */
  get ownerDocument() {
    return globalThis.document ?? this
  }

  /**
   * 布局尺寸。桩里没有布局引擎，默认 0（可用 setRect 指定）。
   * Vue 的 forceReflow 会读 offsetHeight 来触发回流，只要有值就不会抛错。
   */
  get offsetWidth() {
    return this._rect?.width ?? 0
  }

  get offsetHeight() {
    return this._rect?.height ?? 0
  }

  /**
   * clientWidth / clientHeight（**K 线图必须**）。
   *
   * ★★ 为什么补这两个（P1-1 回归测试需要）：
   *   `KLineChart.createChart()` 用 `container.clientWidth / clientHeight`
   *   作为图表初始化尺寸，`handleResize()` 也靠它们判断“容器有没有尺寸”。
   *   本桩以前**没有**这两个属性 → 组件拿到 `undefined` →
   *   `width <= 0` 对 `undefined` 求值为 false（静默穿过判断），
   *   于是 `chart.resize(undefined, undefined)` —— 图是坏的但**不报错**。
   *   语义与 offsetWidth/Height 保持一致（都取 _rect）。
   */
  get clientWidth() {
    if (this._rect) return this._rect.width
    // ★ 与 getBoundingClientRect() 保持一致：开了布局模拟时，没显式 setRect 的节点
    //   也应当有一个“看起来正常”的尺寸。
    //   否则 `createChart({width: container.clientWidth})` 会拿到 0 →
    //   图表 0×0 → **十字光标永远不触发**（而这不是产品 bug，是桩的假象）。
    if (autoLayout.enabled || globalThis.__JF_AUTO_LAYOUT__ === true) {
      if (this._isEffectivelyHidden()) return 0
      return autoLayout.defaultRect.width
    }
    return 0
  }

  get clientHeight() {
    if (this._rect) return this._rect.height
    if (autoLayout.enabled || globalThis.__JF_AUTO_LAYOUT__ === true) {
      if (this._isEffectivelyHidden()) return 0
      return autoLayout.defaultRect.height
    }
    return 0
  }

  /**
   * canvas 的 2D 上下文。
   *
   * ★★ 为什么必须提供（P1-1 回归测试的前提）：
   *   lightweight-charts 是 canvas 渲染库，`canvas.getContext('2d')` 返回 falsy
   *   它就直接不画（有的版本还会抛错）。本桩以前**完全没有**这个方法，
   *   于是“真实组件挂载”型测试根本跑不起来。
   *   上下文用 Proxy 返回：任何未实现的绘图 API 都返回无副作用的函数，
   *   因此库内部无论调什么都不会崩（与 scripts/test-kline-hover.ts 同一套做法 ——
   *   那里已验证这套 Proxy 足以让真实库完成 createChart + setData + 派发十字光标）。
   */
  getContext(type) {
    if (String(this.tagName) !== 'CANVAS') return null
    if (type !== '2d') return null
    if (!this._ctx) {
      const gradient = { addColorStop() {} }
      const canvas = this
      this._ctx = new Proxy(
        { canvas },
        {
          get(target, prop) {
            if (prop in target) return target[prop]
            const name = String(prop)
            if (name === 'measureText') return () => ({ width: 0 })
            if (name === 'createLinearGradient' || name === 'createPattern') return () => gradient
            if (name === 'getImageData' || name === 'createImageData') {
              return () => ({ data: new Uint8ClampedArray(4), width: 1, height: 1 })
            }
            // 其余绘图 API 一律返回无害的空函数
            return () => undefined
          },
          set(target, prop, value) {
            target[prop] = value
            return true
          },
        },
      )
    }
    return this._ctx
  }

  /**
   * 焦点相关。
   *
   * ★ 为什么必须提供：
   *   真实元素有 focus()/blur()，而组件会调它们（如加入页的自动聚焦输入框）。
   *   桩里没有 → `inputRef.value?.focus is not a function`，
   *   报错位置看起来像“组件写错了”，实际上是桩缺能力。
   *   （本测试还要靠它验证「自动聚焦确实生效了」。）
   */
  focus() {
    if (globalThis.document) globalThis.document.activeElement = this
    this._focused = true
  }

  blur() {
    if (globalThis.document && globalThis.document.activeElement === this) {
      globalThis.document.activeElement = globalThis.document.body
    }
    this._focused = false
  }

  /**
   * 极简 getBoundingClientRect。
   *
   * ★ 为什么需要它（真实需求，不是为测试而测试）：
   *   新手引导 AppTour 会测量目标元素的包围盒，并据此判定
   *   「可见 / 不可见」（尺寸是否为 0、是否与视口相交）。
   *   没有这个方法就只能测纯逻辑，**测不到组件级的可见性判定**。
   *
   * 桩里没有布局引擎，默认返回全 0 矩形（= 不可见）；
   * 测试用 setRect(node, {...}) 显式指定一个包围盒。
   *
   * ★★ `enableAutoLayout()` 打开后（P1 新增，默认**关闭**）：
   *   模拟浏览器**最关钢**的一条布局行为 —— **祖先 `display:none` 时尺寸归零**。
   *   为什么需要它：手机端引导有 3 步高亮**抽屉里**的元素，而抽屉是 v-show 控制的。
   *   若尺寸不随 display 变化，测试就无法区分“抽屉开了”与“抽屉没开”，
   *   也就**测不出“引导没把抽屉打开”这个真 bug**（而那正是 P1 要修的）。
   *
   * ⚠️ 默认关闭是为了**不影响既有测试**：它们靠“默认不可见 + setRect 显式标记”
   *    来验证“目标缺失 → 跳过/中止”的分支。
   */
  getBoundingClientRect() {
    // ★★ 开关同时看**模块级 flag 与全局 flag**（为什么要两个：见 enableAutoLayout 的说明）
    if (autoLayout.enabled || globalThis.__JF_AUTO_LAYOUT__ === true) {
      if (this._isEffectivelyHidden()) return ZERO_RECT
      return this._rect ?? autoLayout.defaultRect
    }
    return this._rect ?? ZERO_RECT
  }

  /**
   * getClientRects（DOM 标准里返回“每个行盒一个矩形”的集合）。
   *
   * ★ 库（fancy-canvas 的 DevicePixelContentBoxBinding._invalidateBitmapSize）
   *   会调它来算 canvas 的实际像素尺寸。本桩以前只实现了
   *   getBoundingClientRect → 库直接抛 “getClientRects is not a function”。
   *   这里返回单元素数组（与 0/1 个行盒的真实情形一致）。
   */
  getClientRects() {
    return [this.getBoundingClientRect()]
  }

  /**
   * 自身或任意祖先是否 `display:none`（+ 自身/祖先 `hidden` 属性）。
   *
   * ★ 只认 display 这一条件，**不**模拟 width/height 继承、flex 收缩等：
   *   本测试要回答的问题只是“抽屉开着吗”，而这恰好就是 display 的差别。
   *   多模拟反而会引入与真实布局不一致的假设。
   */
  _isEffectivelyHidden() {
    let node = this
    while (node) {
      if (node.style && node.style.display === 'none') return true
      if (node.attributes && node.attributes.hidden === '') return true
      node = node.parentNode
    }
    return false
  }

  /** 桩里没有滚动容器，忽略即可（真实浏览器会把目标滚进视口） */
  scrollIntoView() {}

  /**
   * `<select>` 的 `options`（数组化的 `<option>` 后代）。
   *
   * ★★ 为什么必须补（真实的保真度缺口，不是为测试而测试）
   *   Vue 的 `v-model` 在 `<select>` 上走的是 **`vModelSelect` 指令**，
   *   它挂载时会做：
   *     for (let i = 0, l = el.options.length; i < l; i++) { ... }
   *   桩里没有 `options` → 读 `undefined.length` → **TypeError**，
   *   而异常发生在指令钩子里，报错信息指向 Vue 内部（“Cannot read
   *   properties of undefined”）—— 排查时很容易误以为是产品代码的错。
   *   实测：手机端下单面板（用原生 `<select>` 选品种）就死在这里。
   *
   * ⚠️ 返回普通数组（真实 `HTMLOptionsCollection` 也支持 length/下标索引，
   *    这里用得上的只有这两点）。
   */
  get options() {
    return this.find('option')
  }

  _classNames() {
    return (this.attributes.class ?? '').split(/\s+/).filter(Boolean)
  }

  // ---------- 树操作 ----------
  appendChild(child) {
    return this.insertBefore(child, null)
  }

  insertBefore(child, anchor) {
    if (child.parentNode) child.parentNode.removeChild(child)
    child.parentNode = this
    if (anchor == null) {
      this.childNodes.push(child)
    } else {
      const index = this.childNodes.indexOf(anchor)
      if (index < 0) this.childNodes.push(child)
      else this.childNodes.splice(index, 0, child)
    }
    return child
  }

  removeChild(child) {
    const index = this.childNodes.indexOf(child)
    if (index >= 0) {
      this.childNodes.splice(index, 1)
      child.parentNode = null
    }
    return child
  }

  /**
   * `Element.remove()` —— 把自身从父节点上摘下。
   *
   * ★★ 【2026-10-15 补】这是桩的一个**保真度缺口**：
   *   真实 DOM 的 Element 有 `remove()`，而本桩只有 `removeChild()`。
   *   缺它的后果很典型：测试里写 `host.remove()` 会在**清理阶段**报
   *   “remove is not a function”，看起来像被测代码出错，
   *   实际上是被测代码根本没错、只是拆除步骤用了标准 API。
   *   （同族问题：以前缺 `disabled` 语义、缺 `click()` ——
   *     都是“桩比真 DOM 少一块”，而不是产品缺陷。）
   *   ⚠️ 纯新增方法，不影响任何已有断言。
   */
  remove() {
    if (this.parentNode) this.parentNode.removeChild(this)
  }

  replaceChild(newChild, oldChild) {
    const index = this.childNodes.indexOf(oldChild)
    if (index < 0) return oldChild
    if (newChild.parentNode) newChild.parentNode.removeChild(newChild)
    this.childNodes[index] = newChild
    newChild.parentNode = this
    oldChild.parentNode = null
    return oldChild
  }

  cloneNode(deep = false) {
    const copy = new ShimNode(this.nodeType, this.nodeName)
    copy.attributes = { ...this.attributes }
    copy._value = this._value
    copy._text = this._text
    if (deep) this.childNodes.forEach((c) => copy.appendChild(c.cloneNode(true)))
    return copy
  }

  /**
   * 真实 DOM 的 `Node.getRootNode()`（Vue 的 vModelText 在 beforeUpdate 里用它判断
   * 元素是否还在文档中）。最小实现：向上走到根。
   */
  getRootNode() {
    let node = this
    while (node.parentNode) node = node.parentNode
    return node
  }

  contains(other) {
    if (!other) return false
    if (other === this) return true
    return this.childNodes.some((c) => c.nodeType === 1 && c.contains(other))
  }

  // ---------- 属性 ----------
  setAttribute(name, value) {
    this.attributes[name] = value == null ? '' : String(value)
    if (name === 'value') this._value = this.attributes[name]
    if (name.startsWith('data-')) {
      const key = name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())
      this._data[key] = this.attributes[name]
    }
  }

  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name)
      ? this.attributes[name]
      : null
  }

  removeAttribute(name) {
    delete this.attributes[name]
  }

  hasAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name)
  }

  /**
   * toggleAttribute（DOM 标准）。
   *
   * ★ lightweight-charts 内置的 TradingView logo 元素会调它
   *   （`el.toggleAttribute('data-dark', ...)`）—— 没有这个方法时
   *   **createChart 整个抛错**，组件挂载直接失败。
   *   返回值与标准一致：切换后属性是否存在。
   */
  toggleAttribute(name, force) {
    const has = this.hasAttribute(name)
    const shouldHave = typeof force === 'boolean' ? force : !has
    if (shouldHave) this.setAttribute(name, '')
    else this.removeAttribute(name)
    return shouldHave
  }

  /** 标准里 element.id 映射到 id 属性（部分库会读） */
  get id() {
    return this.attributes.id ?? ''
  }

  set id(value) {
    this.setAttribute('id', value)
  }

  // ---------- 事件 ----------
  addEventListener(type, handler) {
    if (!this._listeners[type]) this._listeners[type] = []
    this._listeners[type].push(handler)
  }

  /**
   * `el.click()`（DOM 标准）。
   *
   * ★ 为什么需要：组件里 `ref.value.click()` 与测试里“点一下按钮”都会调它。
   *   旧桩没有这个方法时，测试只能写 `dispatchEvent(new Event('click'))` ——
   *   而那不是同一件事：真实 `click()` 会走浏览器原生激活行为（含 `:disabled` 判定），
   *   手写 dispatchEvent 则**能绕过 disabled**，于是“按钮被禁用了”这类回归
   *   在测试里依然会“点得动”。
   *
   * ⚠️ 本桩仍然**没有**完整的原生激活行为：它不会因为 `disabled` 而拒绝触发。
   *   因此用例若要验证“禁用后点不动”，必须**显式断言 disabled**，
   *   不能仅凭“点了没反应”（见 docs/09 附录 B 关于“断言太弱”的坑）。
   */
  click() {
    this.dispatchEvent({ type: 'click' })
  }

  removeEventListener(type, handler) {
    const list = this._listeners[type]
    if (!list) return
    const index = list.indexOf(handler)
    if (index >= 0) list.splice(index, 1)
  }

  /** 触发事件（测试用；会调用全部监听器，同真实 DOM 的冒泡顺序为「自身 → 祖先」） */
  dispatchEvent(event) {
    const type = typeof event === 'string' ? event : event.type
    const payload = typeof event === 'string' ? { type, target: this } : { target: this, ...event }
    let node = this
    while (node) {
      const list = node._listeners[type]
      if (list) for (const handler of [...list]) handler.call(node, payload)
      node = node.parentNode
    }
    return true
  }

  // ---------- 查询 ----------
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null
  }

  querySelectorAll(selector) {
    const out = []
    const matches = (node) => matchesSelector(node, selector)
    const visit = (node) => {
      for (const child of node.childNodes) {
        if (child.nodeType !== 1) continue
        if (matches(child)) out.push(child)
        visit(child)
      }
    }
    visit(this)
    return out
  }

  /** 测试便利方法（非标准）：按标签名收集 */
  find(tagName) {
    const upper = tagName.toUpperCase()
    const out = []
    const visit = (node) => {
      for (const child of node.childNodes) {
        if (child.nodeType !== 1) continue
        if (child.tagName === upper) out.push(child)
        visit(child)
      }
    }
    visit(this)
    return out
  }

  /** 测试便利方法（非标准）：收集「文本里含 needle」的元素 */
  findByText(needle) {
    return this.find('*').filter((el) => el.textContent.includes(needle))
  }
}

/**
 * 让桩节点不被 Vue 的响应式系统包成 Proxy。
 *
 * ★★ 为什么必须加（真正的保真度问题，会静默毁掉一片断言）
 *   Vue 的 `ref()` 对**对象**会做 `toReactive()`，而 `reactive()` 先看目标的
 *   「可代理类型」（`targetTypeMap(toRawType(value))`）：
 *     · 真实 DOM 元素 → `toRawType(el)` = 'HTMLInputElement' → **INVALID** →
 *       **直接返回元素本身**（所以 `inputRef.value === el` 在浏览器里成立）；
 *     · 本桩的元素是**普通对象** → 类型 'Object' → COMMON → **会被包成 Proxy**。
 *
 *   后果（本测试真实踩到，排查花了几轮）：
 *     · `inputRef.value.focus()` 里的 `this` 是 **Proxy** 而不是元素 →
 *       组件记下的 `this` 与外部 `container.find('input')[0]` **不是同一个对象**：
 *       `document.activeElement === 该元素` **假失败**；
 *     · `contains()` / `parentNode` 逐层读也拿到 Proxy，祖先链对不上。
 *
 *   加上 `__v_skip`（就是 Vue `markRaw` 用的那个标记）后，`reactive()` 会
 *   原样返回节点 —— 与真实 DOM 行为一致。
 */
Object.defineProperty(ShimNode.prototype, '__v_skip', {
  value: true,
  enumerable: false,
  writable: false,
})

/** 极简选择器匹配：支持 `tag` / `.class` / `#id` / `[attr]` / `[attr="v"]` */
function matchesSelector(node, selector) {
  if (node.nodeType !== 1) return false
  const sel = selector.trim()
  if (sel.startsWith('[')) {
    const inner = sel.slice(1, -1)
    const [name, rawValue] = inner.split('=')
    if (rawValue === undefined) return node.hasAttribute(name)
    return node.getAttribute(name) === rawValue.replace(/^["']|["']$/g, '')
  }
  if (sel.startsWith('.')) return node._classNames().includes(sel.slice(1))
  if (sel.startsWith('#')) return node.getAttribute('id') === sel.slice(1)
  return node.tagName === sel.toUpperCase()
}

/** 一个「够用」的 style 对象：同时支持 `style.color = x` 与 `style.setProperty('--x', y)` */
function createStyle() {
  const store = {}
  const style = {
    setProperty(name, value) {
      store[name] = value
      style[name] = value
    },
    removeProperty(name) {
      delete store[name]
      delete style[name]
      return ''
    },
    getPropertyValue(name) {
      return store[name] ?? ''
    },
    get cssText() {
      return Object.entries(store)
        .map(([k, v]) => `${k}: ${v}`)
        .join('; ')
    },
    set cssText(value) {
      for (const key of Object.keys(store)) delete store[key]
      String(value ?? '')
        .split(';')
        .forEach((piece) => {
          const index = piece.indexOf(':')
          if (index > 0) store[piece.slice(0, index).trim()] = piece.slice(index + 1).trim()
        })
    },
  }
  return style
}

function createShimText(text) {
  const node = new ShimNode(3, '#text')
  node._text = text
  return node
}

class ShimSVGElement {
  /**
   * SVG 元素的**占位类**（本项目不创建任何 SVG 节点）。
   *
   * ★★ 为什么必须是独立类而不是 `ShimNode`（P25 这轮踩到的真坑）
   *   Vue 用 `container instanceof SVGElement` 判断“这个容器是不是 SVG 根”
   *   （`isSVGContainer`）。若把 SVGElement 也指向 ShimNode，
   *   则**每个节点都是 SVG 元素** → 每个容器都被当成 SVG
   *   → 渲染器的 namespace = 'svg' → `shouldSetAsProp` 直接返回 false
   *   → 所有 prop 都被写成 **HTML 属性**（包括 `:disabled="false"`）。
   *
   *   真实浏览器里 disabled 是布尔属性（存在即禁用），
   *   所以那种写法在浏览器里会让按钮**永远禁用**；而在测试里读 `.disabled`
   *   又会得到相反的结果 —— 两边都错，方向相反，极难排查。
   *
   *   现在：`el instanceof SVGElement` → false（真实语义：它就是 HTML 元素），
   *   prop 回到 `patchDOMProp` 路径，与真浏览器一致。
   */
}

/** ShadowRoot 占位类（本项目不用 Shadow DOM；仅让 `instanceof ShadowRoot` 能求值） */class ShimShadowRoot extends ShimNode {}

class ShimDocument extends ShimNode {
  constructor() {
    super(9, '#document')
    this.body = new ShimNode(1, 'body')
    this.documentElement = new ShimNode(1, 'html')
    this.head = new ShimNode(1, 'head')
    this.documentElement.appendChild(this.head)
    this.documentElement.appendChild(this.body)
    this.appendChild(this.documentElement)
    this.activeElement = null
    this.visibilityState = 'visible'
    /**
     * ★★ `document.defaultView`（= window）。
     *
     * 为什么必须有（踩过的真事）：
     *   lightweight-charts 底层的 fancy-canvas 是通过
     *     canvas.ownerDocument.defaultView
     *   去找 window 的（见 node_modules/fancy-canvas/canvas-element-bitmap-size.js
     *   的 canvasElementWindow()），再用它读 devicePixelRatio。
     *   本桩以前没有这个属性 → 库拿到 `undefined` →
     *   `this._window.devicePixelRatio` 抛 TypeError → **组件挂载直接崩**，
     *   于是“挂真实组件的测试”根本写不下去（只能靠自建 canvas 桩绕开，
     *   而那就绕过了 KLineChart 本身）。
     *   真正赋值在 installDom()（那里才造得出 window）。
     */
    this.defaultView = null
  }

  createElement(tagName) {
    return new ShimNode(1, String(tagName))
  }

  /**
   * `document.elementFromPoint(x, y)` —— 光标位置上“最上面”的那个元素。
   *
   * ★★ 为什么需要它（P1-1 的关键诊断手段）:
   *   「悬停没反应」最常见的原因不是代码没接好，而是**有东西挡在上面**——
   *   本项目就有一个现成的例子：新手引导的遮罩 `fixed inset-0 z-[4000]`，
   *   它在整个视口之上，会接走所有指针事件（彩排的执行器自己就记录了
   *   “引导遮罩会吃掉点击”）。此时**图表看得见、图例永远出不来**，
   *   而 `handlexCrosshairMove` 一条事件也收不到（十字光标从未触发）。
   *
   *   浏览器里这是原生 API，能直接回答“点到的是谁”；
   *   本桩用文档顺序近似“最上面”：遍历全部元素，返回**最后一个**
   *   命中该点的元素（后追加的在后 → 近似 z 顺序）。够测试用了。
   */
  elementFromPoint(x, y) {
    const hits = []
    /**
     * ⚠️ 忽略 `pointer-events: none` 的元素（近似）。
     *
     * 真实浏览器的 elementFromPoint **不会**返回这类元素（它们收不到指针事件）。
     * 本项目里恰好很关键：悬停图例与「悬停查看该根 OHLC」提示都是
     * `pointer-events-none`（故意的，否则鼠标滑上去会卡住十字光标）。
     * 不排除它们的话，探测会把“图例浮在图上”误报成“有遮挡物”。
     * 本桩不解析 CSS，只按 class 名近似判断（只识别 Tailwind 的 pointer-events-none）。
     */
    const isPointerEventsNone = (node) => {
      const cls = String(node.attributes?.class ?? node.className ?? '')
      return cls.includes('pointer-events-none')
    }
    const visit = (node) => {
      for (const child of node.childNodes) {
        if (child.nodeType !== 1) continue
        const rect = child.getBoundingClientRect()
        if (rect && x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom) {
          if (!isPointerEventsNone(child)) hits.push(child)
        }
        visit(child)
      }
    }
    visit(this)
    return hits.length > 0 ? hits[hits.length - 1] : null
  }

  createElementNS(_ns, tagName) {
    return new ShimNode(1, String(tagName))
  }

  createTextNode(text) {
    return createShimText(String(text))
  }

  createComment(text) {
    const node = new ShimNode(8, '#comment')
    node._text = String(text)
    return node
  }

  querySelector(selector) {
    if (selector === 'body') return this.body
    if (selector === 'head') return this.head
    if (selector === 'html') return this.documentElement
    return super.querySelector(selector)
  }

  querySelectorAll(selector) {
    if (selector === 'body') return [this.body]
    return super.querySelectorAll(selector)
  }
}

/**
 * 安装最小 DOM 到全局；返回 { document, window, cleanup }。
 *
 * ⚠️ 必须在 import Vue 之前调用（见文件头）。
 */
// ===========================================================================
// matchMedia（可动态切换 —— 测试需要模拟“窄屏 / 减少动态效果”）
// ===========================================================================
/**
 * ★★ 为什么要做成**可切换**的（而不仅仅是“永远返回 false”）
 *   产品里有两处依赖媒体查询：
 *     · `useMobileLayout` → `(max-width: 1023px)`：决定弹窗用卡片还是抽屉
 *     · `prefers-reduced-motion` → 决定要不要关掉动画
 *   旧桩一律返回 `matches: false`，于是“手机端行为”**根本测不了**
 *   （我曾试图用 `window.innerWidth = 390` 模拟，完全无效 —— 它读的是 matchMedia）。
 *
 * ★ 两份副本的陷阱同样适用于这里：列表存在 `globalThis` 上，
 *   这样 runner 那份与测试包里那份看到的是同一个。
 */
const mediaLists =
  globalThis.__JF_MEDIA_LISTS__ ?? (globalThis.__JF_MEDIA_LISTS__ = new Map())
/**
 * ★★ 还要记一份“**期望值**”（本轮踩到的真坑）
 *   `useMobileLayout` 在最后一个使用者卸载时会 `removeEventListener` 并把自己缓存的
 *   `mediaQueryList` 置为 null；下次使用时**重新调 `window.matchMedia()`** ——
 *   于是桩会**新建一个 list 对象**，`matches` 回到 false。
 *   只改旧对象的 `matches` 会被这步重建静默抹掉（表现：手机端模拟“不生效”）。
 *   所以“期望值”要单独存一份，创建时向它初始化。
 */
const mediaDesired =
  globalThis.__JF_MEDIA_DESIRED__ ?? (globalThis.__JF_MEDIA_DESIRED__ = new Map())

function createMediaQueryList(query) {
  const list = {
    media: query,
    // 新建时向“期望值”初始化（默认 false = 匹配真实浏览器里的常规状态）
    matches: mediaDesired.get(query) ?? false,
    onchange: null,
    _listeners: new Set(),
    addEventListener(type, handler) {
      if (type === 'change' && typeof handler === 'function') list._listeners.add(handler)
    },
    removeEventListener(type, handler) {
      if (type === 'change') list._listeners.delete(handler)
    },
    // 已废弃的旧 API：lightweight-charts 底层 fancy-canvas 用的就是它
    // （`_resolutionMediaQueryList.addListener`）。只给 addEventListener
    // 会让库在挂载时抛 “addListener is not a function” ——
    // 而那是真实浏览器里存在的 API，所以这是**桩的缺口**，不是产品 bug。
    addListener(handler) {
      if (typeof handler === 'function') list._listeners.add(handler)
    },
    removeListener(handler) {
      list._listeners.delete(handler)
    },
    dispatchEvent: () => true,
  }
  mediaLists.set(query, list)
  return list
}

/**
 * 测试便利方法：修改某个媒体查询的匹配结果，并**触发 change 监听**。
 *
 * 用法：`setMatchMedia('(max-width: 1023px)', true)` → 模拟窄屏。
 * ⚠️ 它也支持前缀匹配：传 `'max-width'` 就能命中项目里那条查询。
 */
export function setMatchMedia(queryOrFragment, matches) {
  for (const [query, list] of mediaLists) {
    if (query === queryOrFragment || query.includes(queryOrFragment)) {
      mediaDesired.set(query, Boolean(matches))
      list.matches = Boolean(matches)
      for (const handler of [...list._listeners]) {
        try {
          handler({ matches: list.matches, media: query })
        } catch {
          /* 监听器抛错不阻断其它监听器 */
        }
      }
    }
  }
}

/** 测试便利方法：清空已注册的媒体查询列表（用例隔离） */
export function resetMediaLists() {
  mediaLists.clear()
  mediaDesired.clear()
}

/**
 * 最小 ResizeObserver（测试桩）。
 *
 * ★ 记录所有回调，测试可经 `triggerResizeObservers()` 主动触发 ——
 *   用来验证「容器尺寸从 0 变成有效值后，图表会不会重新 resize」（P1-1 的关键场景：
 *   挂载时拿到的是 0 尺寸 → 若此后没有任何人再调 resize，
 *   画布就是 0×0，十字光标事件永远不会触发）。
 */
const resizeObservers =
  globalThis.__JF_RESIZE_OBSERVERS__ ?? (globalThis.__JF_RESIZE_OBSERVERS__ = new Set())

export class ShimResizeObserver {
  constructor(callback) {
    this.callback = callback
    this._targets = []
    resizeObservers.add(this)
  }

  observe(target) {
    if (!this._targets.includes(target)) this._targets.push(target)
  }

  unobserve(target) {
    this._targets = this._targets.filter((t) => t !== target)
  }

  disconnect() {
    this._targets = []
    resizeObservers.delete(this)
  }
}

/** 测试便利方法：手动触发全部 ResizeObserver 回调（模拟“布局完成了”） */
export function triggerResizeObservers() {
  for (const observer of [...resizeObservers]) {
    observer.callback([], observer)
  }
}

/** 测试便利方法：清空已注册的 observer（用例之间隔离） */
export function resetResizeObservers() {
  resizeObservers.clear()
}

/**
 * 测试便利方法：给节点指定包围盒，供 getBoundingClientRect() 与 client* 返回。
 *
 * 只需给 { width, height, top, left }，right / bottom 自动算出来 ——
 * 与真实 DOMRect 的字段保持一致，避免测试里手算错。
 *
 * 用法：setRect(el, { top: 10, left: 20, width: 300, height: 200 })
 */
export function setRect(node, rect) {
  const { width = 0, height = 0, top = 0, left = 0 } = rect
  node._rect = Object.freeze({
    x: left,
    y: top,
    top,
    left,
    right: left + width,
    bottom: top + height,
    width,
    height,
  })
  return node
}

// ===========================================================================
// 可选：布局模拟（P1 新增）
// ===========================================================================
/**
 * 布局模拟开关。
 *
 * ★★ 打开后的行为（只模拟两件最关键的事）：
 *   1) **祖先 `display:none` → 尺寸归零**（真实浏览器的行为）；
 *   2) 否则目标元素返回一个“看起来正常”的默认矩形（可被 setRect 覆盖）。
 *
 * ⚠️ 为什么做成**显式开关**而不是改默认行为：
 *   既有测试（test-tour-replay 等）依赖“默认不可见”来验证取消/跳过分支。
 *   改默认会让它们全部变绿/变红的含义失真 —— 那是把测试改成适应实现。
 */
export const autoLayout = {
  enabled: false,
  /** 默认矩形：足够大且落在常见视口内（dom-shim 的 innerHeight=800） */
  defaultRect: Object.freeze({
    x: 0,
    y: 100,
    top: 100,
    left: 0,
    right: 375,
    bottom: 300,
    width: 375,
    height: 200,
  }),
}

/**
 * 打开布局模拟（调用方一般是“要验证可见性”的测试）。
 *
 * ★★ 为什么要**同时**设一个全局 flag（这是本轮真实踩到的坑）
 *   测试包是用 esbuild 把测试文件连同它 import 的模块一起打包的 ——
 *   也就是说，**测试包里有一份 dom-shim 的副本**，
 *   而 `installDom()` 是在 runner（`run-test-*.mjs`）里调用的 ——
 *   它用的是**另一份**副本。
 *   于是测试里调 `enableAutoLayout()` 改的是自己那份的 flag，
 *   而**创建 DOM 节点的类是 runner 那份** —— 根本读不到 → 静默失效
 *   （表现为“所有元素都不可见”，而测试会以为已经在模拟布局了）。
 *
 *   把开关也写进 `globalThis` 就跨过模块实例边界了：两份副本读的是同一个值。
 *   （`setRect` 不受影响：它直接改节点对象。）
 */
export function enableAutoLayout() {
  autoLayout.enabled = true
  globalThis.__JF_AUTO_LAYOUT__ = true
}

/** 关闭布局模拟（恢复“默认不可见 + setRect 显式指定”的旧行为） */
export function disableAutoLayout() {
  autoLayout.enabled = false
  globalThis.__JF_AUTO_LAYOUT__ = false
}

export function installDom() {
  const document = new ShimDocument()
  // 焦点默认在 body（与真实浏览器一致）
  document.activeElement = document.body

  /**
   * 最小 history 对象。
   *
   * ★ 为什么必须提供（真实需求，不是为测试而测试）：
   *   vue-router 用 `typeof window !== 'undefined'` 判断是否浏览器环境。
   *   本桩装了 window → 它判定为浏览器 → 导航完成时读 **全局的** `history.state`
   *   （注意：不是 `window.history`）—— 没有这个全局对象就直接
   *   `ReferenceError: history is not defined`，表现是「router.push 直接把测试搞崩」。
   *   （createMemoryHistory 自己维护位置，但最后那一步仍会碰 history.state。）
   */
  const history = {
    state: null,
    length: 1,
    pushState: () => {},
    replaceState: () => {},
    go: () => {},
    back: () => {},
    forward: () => {},
    scrollRestoration: 'auto',
  }

  const window = {
    document,
    history,
    location: { href: 'http://localhost/', search: '', hash: '', pathname: '/' },
    navigator: { userAgent: 'node-shim', language: 'zh-CN' },
    localStorage: createStorage(),
    sessionStorage: createStorage(),
    setTimeout: (fn, ms, ...args) => setTimeout(fn, ms, ...args),
    clearTimeout: (id) => clearTimeout(id),
    setInterval: (fn, ms, ...args) => setInterval(fn, ms, ...args),
    clearInterval: (id) => clearInterval(id),
    requestAnimationFrame: (fn) => setTimeout(() => fn(Date.now()), 0),
    cancelAnimationFrame: (id) => clearTimeout(id),
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => true,
    matchMedia: (query) => createMediaQueryList(String(query)),
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    innerWidth: 1280,
    innerHeight: 800,
    devicePixelRatio: 1,
  }
  window.window = window
  window.self = window
  window.top = window
  // ★ 把 window 挂回 document.defaultView（fancy-canvas / lightweight-charts 靠它）
  document.defaultView = window

  // Element / Node / Document 构造器：Vue 的 vModelText 会用 `instanceof Document`
  // 判断元素是否在文档中（见下面 installDom 里注入的全局类）。
  const globalStore = {
    document,
    window,
    navigator: window.navigator,
    location: window.location,
    // vue-router 读的是**全局** history（见上方说明），必须一起挂上
    history: window.history,
    localStorage: window.localStorage,
    sessionStorage: window.sessionStorage,
    getComputedStyle: window.getComputedStyle,
    requestAnimationFrame: window.requestAnimationFrame,
    cancelAnimationFrame: window.cancelAnimationFrame,
    matchMedia: window.matchMedia,
    // ★ 类必须与真实实例对应：document 是 ShimDocument 的实例，
    //   所以 `document instanceof Document` 必须为 true，否则 Vue 会抛 ReferenceError
    Document: ShimDocument,
    ShadowRoot: ShimShadowRoot,
    Element: ShimNode,
    HTMLElement: ShimNode,
    // ★★ `SVGElement` **必须是一个独立的空类**，不能也是 ShimNode。
    //
    // 旧实现把 `SVGElement` 也指向 ShimNode，后果非常隐蔽（P25 这轮抓到）：
    //   Vue 判断“容器是否是 SVG”用的是 `container instanceof SVGElement`
    //   （runtime-core 的 isSVGContainer）。所有节点都是 ShimNode 的实例
    //   → 于是**每个容器都被当成 SVG 根** → namespace='svg'
    //   → shouldSetAsProp 走 SVG 分支直接 return false
    //   → **所有 prop 都被写成 HTML 属性而不是 DOM 属性**。
    //   实际表现：`:disabled="false"` 在 DOM 上变成 `disabled="false"`。
    //   而 disabled 是**布尔属性**（存在即生效），所以那个按钮“看着没禁用，实际禁用了”——
    //   测试里则相反（属性存在 → 读出来是 true）。
    //   两边都会错，而且方向相反。
    //
    //   换成独立空类后：`instanceof SVGElement` 为 false（本项目不造 SVG 节点，
    //   这就是真实语义）→ namespace 正常 → prop 走 patchDOMProp（与真实浏览器一致）。
    SVGElement: ShimSVGElement,
    Node: ShimNode,
    // ★ ResizeObserver：KLineChart 用它监听容器尺寸变化（onMounted / onBeforeUnmount
    //   各调一次 observe / disconnect）。缺失时组件挂载会直接抛 ReferenceError。
    //   这里给一个记录回调的最小实现（测试可主动触发，见 triggerResizeObservers）。
    ResizeObserver: ShimResizeObserver,
  }

  for (const [key, value] of Object.entries(globalStore)) {
    if (globalThis[key] === undefined) globalThis[key] = value
  }
  // document / window 必须强制覆盖（Node 里本来没有，但有 polyfill 时也要以我们为准）
  globalThis.document = document
  globalThis.window = window

  return {
    document,
    window,
    cleanup() {
      for (const key of Object.keys(globalStore)) {
        if (globalThis[key] === globalStore[key]) delete globalThis[key]
      }
    },
  }
}

function createStorage() {
  const map = new Map()
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => map.set(key, String(value)),
    removeItem: (key) => map.delete(key),
    clear: () => map.clear(),
    key: (index) => [...map.keys()][index] ?? null,
    get length() {
      return map.size
    },
  }
}
