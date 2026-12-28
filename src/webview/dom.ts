export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attrs?: Record<string, string | number | boolean | undefined>,
  children?: Array<Node | string | null | undefined | false>,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag)
  if (attrs) {
    for (const [key, val] of Object.entries(attrs)) {
      if (val === undefined || val === false) continue
      if (key === 'className') {
        node.className = String(val)
      } else if (key === 'textContent') {
        node.textContent = String(val)
      } else if (val === true) {
        node.setAttribute(key, '')
      } else {
        node.setAttribute(key, String(val))
      }
    }
  }
  if (children) {
    for (const child of children) {
      if (!child) continue
      node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child)
    }
  }
  return node
}

export function clear(node: HTMLElement): void {
  while (node.firstChild) {
    node.removeChild(node.firstChild)
  }
}
