export function canVerifyAuthor(job) {
  return (
    job.mode === "timeline" &&
    job.provider === "fxembed" &&
    ["paused", "dead_letter"].includes(job.state) &&
    job.pages === 0 &&
    !job.recoveryRoute &&
    /^(?:http_(?:404|500|502|503|504)|SourceError|profile_unconfirmed|profile_suspended|profile_mismatch|anchor_mismatch|timeline_owner_mismatch|status_unavailable|invalid_response|invalid_cursor|missing_replies|source_unavailable)$/.test(
      job.error,
    )
  );
}

// The server verifies the author against the public post, including for /i/ links.
export function anchorRequest(handle, value) {
  const match = value
    .trim()
    .match(
      /^https:\/\/(?:(?:www|mobile)\.)?(?:x|twitter)\.com\/([a-z0-9_]{1,15}|i\/web)\/status\/([1-9][0-9]{0,31})(?:\/(?:photo|video)\/[1-4])?\/?(?:[?#]\S*)?$/i,
    );
  if (
    !match ||
    ![handle.toLowerCase(), "i", "i/web"].includes(match[1].toLowerCase())
  )
    throw new Error("请粘贴 @" + handle + " 本人发布的公开帖子链接。");
  return { text: "@" + handle, anchorPostId: match[2] };
}
