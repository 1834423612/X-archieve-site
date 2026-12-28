// The marks endpoint accepts absolute, partial updates. Serialize writes for
// each (post, field), including across feed cards, overlays and route changes.
export function createPostMarks(write, commit) {
  const posts = new Map();

  function entry(id) {
    if (!posts.has(id))
      posts.set(id, {
        listeners: new Set(),
        writing: new Set(),
        snapshot: null,
      });
    return posts.get(id);
  }

  function release(id, post) {
    if (!post.listeners.size && !post.writing.size) posts.delete(id);
  }

  function publish(post, key, value, error = "") {
    post.snapshot = {
      values: { ...post.snapshot?.values, [key]: value },
      error,
    };
    for (const listener of post.listeners) listener();
  }

  async function save(id, post, key, confirmed) {
    post.writing.add(key);
    try {
      while (true) {
        const sent = post.snapshot.values[key];
        try {
          await write(id, { [key]: sent });
          confirmed = sent;
        } catch (error) {
          // An earlier write can fail after the user has reversed it. Send
          // the latest absolute value even if the failed response was lost.
          if (post.snapshot.values[key] !== sent) continue;
          publish(post, key, confirmed, error.message);
          commit(id, { [key]: confirmed }, false);
          return;
        }
        if (post.snapshot.values[key] === sent) {
          commit(id, { [key]: sent }, true);
          return;
        }
      }
    } finally {
      post.writing.delete(key);
      release(id, post);
    }
  }

  return {
    read: (id) => posts.get(id)?.snapshot ?? null,
    subscribe(id, listener) {
      const post = entry(id);
      post.listeners.add(listener);
      return () => {
        post.listeners.delete(listener);
        release(id, post);
      };
    },
    toggle(id, key, initial) {
      const post = entry(id);
      const prior = post.snapshot?.values[key] ?? initial;
      publish(post, key, !prior);
      if (!post.writing.has(key)) void save(id, post, key, prior);
    },
  };
}
