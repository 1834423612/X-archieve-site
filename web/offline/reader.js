(() => {
  const rows = window.archiveEvents;
  const get = (id) => document.getElementById(id);
  const byId = new Map(rows.map((p) => [p.id, p]));
  const objectPath = (value) => typeof value === "string" && /^objects\/[a-f0-9]{64}\.[a-z0-9]+$/.test(value);

  function element(tag, text, classes) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (classes) el.className = classes;
    return el;
  }
  function jump(text, id) {
    const link = element("a", text, "text-link hover:underline");
    link.href = "#post-" + id;
    return link;
  }
  function authorName(author) {
    const name = element("strong", author.name || "未知作者");
    if (author.protected) {
      const ns = "http://www.w3.org/2000/svg";
      const badge = document.createElementNS(ns, "svg");
      badge.setAttribute("viewBox", "0 0 24 24");
      badge.setAttribute("class", "ms-1 inline-block size-[1.1em] align-[-0.15em]");
      badge.setAttribute("role", "img");
      badge.setAttribute("aria-label", "受保护账号");
      const lock = document.createElementNS(ns, "path");
      lock.setAttribute("fill", "currentColor");
      lock.setAttribute("fill-rule", "evenodd");
      lock.setAttribute("d", "M5.5 10V7.5a6.5 6.5 0 1 1 13 0V10h.5a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2zm2.5 0h8V7.5a4 4 0 0 0-8 0z");
      badge.append(lock);
      name.append(badge);
    }
    return name;
  }
  function card(p) {
    const item = element("article", null, "space-y-2 px-4 py-3");
    const meta = element("header", null, "flex items-center gap-2");
    const author = p.repostAuthor || p.author;
    const unnamed = p.repostAuthor && !author.name;
    if (objectPath(author.avatar)) {
      const avatar = element("img", null, "size-10 rounded-full object-cover");
      avatar.alt = ""; avatar.src = author.avatar;
      meta.append(avatar);
    } else if (unnamed) {
      const initial = author.handle?.[0]?.toUpperCase() || "?";
      const avatar = element("span", initial, "grid size-10 shrink-0 place-items-center rounded-full bg-avatar font-bold text-white");
      avatar.setAttribute("aria-hidden", "true");
      meta.append(avatar);
    }
    const info = element("div");
    info.append(authorName(unnamed
      ? { ...author, name: author.handle ? "@" + author.handle : "原帖作者不可用" } : author));
    if (!unnamed && author.handle) info.append(element("span", " @" + author.handle, "text-sm text-secondary"));
    const date = p.repostAuthor ? p.repostCreatedAt : p.createdAt || p.eventAt;
    if (date) info.append(element("div", new Date(date).toLocaleString("zh-CN"), "text-xs text-secondary"));
    meta.append(info);
    if (p.kind === "repost" || p.repostAuthor) {
      const repost = element("p", null, "text-sm text-secondary");
      const owner = p.owner || (p.repostAuthor && p.author);
      if (owner) repost.append(authorName(owner), " 已转帖");
      else repost.append("转帖");
      item.append(repost);
    }
    item.append(meta, element("p", p.text || "", "whitespace-pre-wrap wrap-anywhere"));
    if (p.article) {
      const article = element("details", null, "rounded-lg border border-line p-3");
      article.append(element("summary", "阅读全文", "font-semibold"), element("p", p.article, "mt-2 whitespace-pre-wrap wrap-anywhere"));
      item.append(article);
    }
    for (const m of p.media) {
      if (!objectPath(m.url)) { item.append(element("p","附件尚未归档","text-sm text-secondary")); continue; }
      const video = m.kind === "video";
      const media = element(video ? "video" : "img", null, "max-h-[65vh] w-full rounded-xl border border-line object-contain");
      media.src = m.url;
      if (video) { media.controls = true; media.preload = "metadata"; media.playsInline = true; }
      else { media.alt = m.alt || ""; media.loading = "lazy"; }
      item.append(media);
    }
    for (const [label, id] of [["引用",p.quoteId],["回复",p.replyTo]]) {
      if (id) item.append(byId.has(id) ? jump(label + "的帖子", id) : element("p", label + "的帖子未收录 · " + id, "text-sm text-secondary"));
    }
    return item;
  }
  let matches = [], shown = 0;
  function more() {
    const next = matches.slice(shown, shown + 40);
    get("feed").append(...next.map(card));
    shown += next.length;
    get("more").hidden = shown >= matches.length;
  }
  function display() {
    const fragment = /^#post-([0-9]+)$/.exec(location.hash);
    const term = get("query").value.trim().toLocaleLowerCase();
    const collection = get("collection").value;
    matches = rows.filter((p) => {
      if (fragment) return p.id === fragment[1];
      if (collection === "media" ? !p.media.length : collection && !p[collection]) return false;
      return !term || [p.text, p.article, p.author.handle, p.author.name,
        p.repostAuthor?.handle, p.repostAuthor?.name, p.owner?.handle, p.owner?.name
      ].some((s) => s?.toLocaleLowerCase().includes(term));
    });
    if (fragment) matches = matches.slice(0, 1);
    get("feed").replaceChildren();
    get("back").hidden = !fragment;
    get("count").textContent = matches.length + " 条记录";
    if (!matches.length) get("feed").append(element("p", "没有找到帖子。", "p-6 text-center text-secondary"));
    shown = 0; more();
  }
  function filter() {
    if (location.hash) location.hash = ""; else display();
  }
  get("title").textContent = window.archiveTitle;
  document.title = window.archiveTitle;
  get("query").addEventListener("input",filter);
  get("collection").addEventListener("change",filter);
  get("more").addEventListener("click",more);
  window.addEventListener("hashchange",display);
  display();
})();
