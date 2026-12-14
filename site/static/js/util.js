/** @param {string} href */
function allowedLink(href) {
    // Browsers can discard controls or interpret a backslash as a slash.
    if (href !== href.trim() || /[\u0000-\u001f\u007f\\]/.test(href) || href.startsWith("//"))
        return false;
    if (!/^[a-z][a-z0-9+.-]*:/i.test(href)) return true; // relative path, query or fragment
    if (/^mailto:/i.test(href)) return true;
    if (!/^https:\/\//i.test(href)) return false;
    try {
        return new URL(href).protocol === "https:";
    } catch {
        return false;
    }
}


/**
 * @template {keyof HTMLElementTagNameMap} Tag
 * @param {Tag} tag
 * @param {ElementAttributes} attrs
 * @param {(ElementChild | ElementChild[])[]} children
 */
export function el(tag, attrs = {}, children = []) {
    /** @type {HTMLElementTagNameMap[Tag] & Pick<HTMLAnchorElement, 'relList'>} */
    // @ts-expect-error relList is only used in the tag === "a" branches; TypeScript cannot correlate tag and node.
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
        if (value === null || value === undefined || value === false) continue;
        if (key === "class") node.className = String(value);
        else if (key === "id") node.id = String(value);
        else if (key.startsWith("data-")) node.setAttribute(key, String(value));
        else if (key.startsWith("aria-") || key === "role" || key === "title")
            node.setAttribute(key, String(value));
        else if (key === "tabindex")
            node.setAttribute("tabindex", String(value));
        else if (key === "href" && tag === "a") {
            const url = String(value);
            if (!allowedLink(url))
                throw new Error(`Refused unsafe href: ${url}`);
            node.setAttribute("href", url);
        }
        else if (key === "target" && tag === "a") {
            node.setAttribute("target", String(value));
            // Prevent opener access from new-tab links.
            if (String(value) === "_blank") node.relList.add("noopener");
        }
        else if (key === "rel" && tag === "a")
            String(value).split(/\s+/).forEach(t => t && node.relList.add(t));
        else if (["src", "alt", "width", "height"].includes(key) && tag === "img")
            node.setAttribute(key, String(value));
        else if (["type", "value", "placeholder", "name"].includes(key)
                 && ["input", "textarea", "select"].includes(tag))
            node.setAttribute(key, String(value));
        else if (key === "for" && tag === "label")
            node.setAttribute("for", String(value));
        else if (key === "datetime" && tag === "time")
            node.setAttribute("datetime", String(value));
        else if (key === "onClick") node.addEventListener("click", value);
        else if (key === "onChange") node.addEventListener("change", value);
        else if (key === "onInput") node.addEventListener("input", value);
        else if (key === "onSubmit") node.addEventListener("submit", value);
        else if (key === "onKeyDown") node.addEventListener("keydown", value);
        else throw new Error(`Unsafe or unsupported attribute: ${key} on <${tag}>`);
    }
    for (const child of children.flat()) {
        if (child === null || child === undefined || child === false) continue;
        node.appendChild(
            typeof child === "string" || typeof child === "number"
                ? document.createTextNode(String(child)) : child);
    }
    return node;
}

/** Replace a target's contents with one child tree. */
/**
 * @param {Element} target
 * @param {Node | null | undefined} newChild
 */
export function replaceContent(target, newChild) {
    target.replaceChildren();
    if (newChild) target.appendChild(newChild);
}

/** Replace contents with several children. */
/**
 * @param {Element} target
 * @param {Node[]} children
 */
export function replaceContents(target, children) {
    target.replaceChildren(...children.filter(Boolean));
}
