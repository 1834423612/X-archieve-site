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
  function showChoices(photos, index) {
    const dialog = element("dialog", null, "fixed inset-0 m-0 h-dvh max-h-dvh w-full max-w-full overflow-hidden overscroll-none border-0 bg-black p-0 text-white open:flex open:flex-col");
    dialog.setAttribute("aria-label", "媒体查看器");
    const bar = element("div", null, "flex items-center gap-3 p-3 text-sm");
    const position = element("span");
    const photo = element("img", null, "min-h-0 w-full flex-1 touch-pinch-zoom object-contain");
    const caption = element("p", null, "max-h-24 overflow-auto p-3 text-center wrap-anywhere");
    caption.setAttribute("aria-live", "polite");
    function button(label, icon, action) {
      const control = element("button", icon, "size-11 rounded-full bg-white/15 text-xl disabled:opacity-40");
      control.setAttribute("aria-label", label);
      control.onclick = action;
      return control;
    }
    const prev = button("上一张配图", "↑", () => step(-1));
    const next = button("下一张配图", "↓", () => step(1));
    bar.append(button("关闭媒体", "×", () => dialog.close()), position,
      element("div", null, "flex-1"), prev, next);
    dialog.append(bar, photo, caption);
    function step(delta) {
      if (!photos[index + delta]) return;
      index += delta;
      const { image, label } = photos[index];
      photo.src = image;
      photo.alt = label + "配图";
      position.textContent = (index + 1) + " / " + photos.length;
      caption.textContent = label;
      prev.disabled = !index;
      next.disabled = index === photos.length - 1;
    }
    dialog.onkeydown = (e) => {
      if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(e.key)) return;
      e.preventDefault();
      step(e.key === "ArrowUp" || e.key === "ArrowLeft" ? -1 : 1);
    };
    let start, lastWheel = -Infinity;
    photo.onwheel = (e) => {
      if (e.ctrlKey || e.metaKey || !e.deltaY) return;
      const first = e.timeStamp - lastWheel > 200;
      lastWheel = e.timeStamp;
      if (first) step(Math.sign(e.deltaY));
    };
    photo.ontouchstart = (e) => {
      start = e.touches.length === 1 && !(window.visualViewport?.scale > 1.01) ? e.touches[0] : null;
    };
    photo.ontouchcancel = () => { start = null; };
    photo.ontouchend = (e) => {
      if (!start || e.touches.length || !e.changedTouches.length) return;
      const dy = e.changedTouches[0].clientY - start.clientY;
      const dx = e.changedTouches[0].clientX - start.clientX;
      start = null;
      if (Math.abs(dy) < Math.max(50, Math.abs(dx) * 1.25)) return;
      if (dy > 0 && !index) dialog.close();
      else step(dy > 0 ? -1 : 1);
    };
    dialog.onclose = () => dialog.remove();
    step(0);
    document.body.append(dialog);
    dialog.showModal();
  }
  function addPoll(parent, poll) {
    if (poll?.incomplete) {
      parent.append(element("div", "投票 · 选项记录不完整", "pt-2 text-sm text-secondary"));
      return;
    }
    const choices = poll?.choices;
    if (!Array.isArray(choices) || choices.length < 2 || choices.length > 4 ||
        !choices.every((c) => typeof c?.label === "string")) return;
    const count = (n) => Number.isSafeInteger(n) && n >= 0;
    const total = count(poll.totalVotes) ? poll.totalVotes
      : choices.every((c) => count(c.votes)) ? choices.reduce((n, c) => n + c.votes, 0) : null;
    const shares = choices.map(({ votes, percentage }) => {
      if (total === 0) return 0;
      if (total && count(votes) && votes <= total) return 100 * votes / total;
      return Number.isFinite(percentage) && percentage >= 0 && percentage <= 100 ? percentage : null;
    });
    const highest = shares.every(Number.isFinite) ? Math.max(...shares) : 0;
    const photos = choices.filter((c) => objectPath(c.image));
    const group = element("div", null, "space-y-1 pt-2");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", "投票");
    choices.forEach((choice, i) => {
      const { label, image, votes } = choice;
      const row = element("div", null, "flex items-center gap-1");
      if (objectPath(image)) {
        const photo = element("img", null, "size-10 shrink-0 rounded object-cover");
        photo.alt = label + "配图";
        photo.loading = "lazy";
        photo.src = image;
        const preview = element("button", null, "size-10 shrink-0 cursor-zoom-in rounded");
        preview.setAttribute("aria-label", "查看投票配图，" + label);
        preview.setAttribute("aria-haspopup", "dialog");
        preview.onclick = () => showChoices(photos, photos.indexOf(choice));
        preview.append(photo);
        row.append(preview);
      } else if (photos.length) {
        row.append(element("span", null, "size-10 shrink-0"));
      }
      const share = shares[i];
      const option = element("div", null, "relative isolate flex min-h-9 min-w-0 flex-1 items-center justify-between gap-2 px-3 py-1.5 leading-5");
      if (share > 0) {
        const bar = element("span", null, "absolute inset-y-0 left-0 -z-10 rounded-lg " +
          (share === highest ? "bg-accent/55" : "bg-outline"));
        bar.style.width = share + "%";
        option.append(bar);
      }
      const name = element("span", label, "min-w-0 whitespace-pre-wrap wrap-anywhere");
      name.dir = "auto";
      option.append(name);
      if (count(votes)) option.title = votes.toLocaleString("zh-CN") + " 票";
      if (share !== null || count(votes))
        option.append(element("span", share !== null ? Math.round(share) + "%" : option.title,
          "shrink-0 tabular-nums"));
      row.append(option);
      group.append(row);
    });
    let note = total !== null ? total.toLocaleString("zh-CN") + " 票 · " : "";
    note += poll.final === true ? "最终结果" : poll.final === false ? "抓取时进行中" : "投票快照";
    if (poll.final !== true && poll.endsAt && Number.isFinite(Date.parse(poll.endsAt)))
      note += " · 截至 " + new Date(poll.endsAt).toLocaleString("zh-CN");
    group.append(element("p", note, "pt-1.5 text-[13px] leading-5 text-secondary"));
    parent.append(group);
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
    addPoll(item, p.poll);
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
