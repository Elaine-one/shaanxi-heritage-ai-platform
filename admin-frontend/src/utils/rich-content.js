import createDOMPurify from 'dompurify'

// Forum editors store HTML. Keep that source intact; only sanitize the read view.
export function createRichContentRenderer(domWindow) {
  const purify = createDOMPurify(domWindow)
  purify.addHook('afterSanitizeAttributes', (node) => {
    for (const attr of ['href', 'src']) {
      if (!node.hasAttribute(attr)) continue
      try {
        const url = new URL(node.getAttribute(attr), 'http://localhost')
        const allowed =
          attr === 'src'
            ? ['http:', 'https:']
            : ['http:', 'https:', 'mailto:', 'tel:']
        if (!allowed.includes(url.protocol)) node.removeAttribute(attr)
      } catch {
        node.removeAttribute(attr)
      }
    }
    if (node.tagName === 'A' && node.hasAttribute('href')) {
      node.setAttribute('target', '_blank')
      node.setAttribute('rel', 'noopener noreferrer nofollow')
    }
  })
  function html(value) {
    return purify.sanitize(String(value ?? ''), {
      ALLOWED_TAGS: [
        'p',
        'br',
        'div',
        'span',
        'strong',
        'b',
        'em',
        'i',
        'u',
        's',
        'del',
        'blockquote',
        'pre',
        'code',
        'h1',
        'h2',
        'h3',
        'h4',
        'h5',
        'h6',
        'ul',
        'ol',
        'li',
        'a',
        'img',
        'table',
        'thead',
        'tbody',
        'tr',
        'th',
        'td',
        'hr',
        'sub',
        'sup',
      ],
      ALLOWED_ATTR: [
        'href',
        'src',
        'alt',
        'title',
        'colspan',
        'rowspan',
        'target',
        'rel',
      ],
      ALLOW_DATA_ATTR: false,
      ALLOW_ARIA_ATTR: false,
    })
  }
  function text(value) {
    const doc = new domWindow.DOMParser().parseFromString(
      html(value),
      'text/html',
    )
    for (const node of doc.body.querySelectorAll(
      'p,div,br,li,h1,h2,h3,h4,h5,h6,tr',
    ))
      node.append(doc.createTextNode(' '))
    return doc.body.textContent.replace(/\s+/g, ' ').trim()
  }
  return { html, text }
}

let renderer
function browserRenderer() {
  return (renderer ||= createRichContentRenderer(window))
}
export function renderRichContent(value) {
  return browserRenderer().html(value)
}
export function richContentText(value) {
  return browserRenderer().text(value)
}
